from __future__ import annotations
import asyncio,hmac,json,os,uuid,hashlib,secrets,re,csv,io,time,logging
from collections import Counter
from contextlib import asynccontextmanager
import unicodedata
from urllib.parse import urlparse
from datetime import datetime,timedelta,timezone
from decimal import Decimal
from pathlib import Path
from fastapi import FastAPI,Request,HTTPException
from fastapi.responses import FileResponse,JSONResponse,Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select,func,exists,bindparam,or_
from starlette.concurrency import run_in_threadpool
from .db import (Database,batches,invitations,jobs,reports,deliveries,worker_runs,events,now,
    admin_users,admin_invites,email_templates,questionnaires,report_reviews,submissions,candidates as candidate_table,
    contacts as contact_table,
    invitation_generation_batches,invitation_generation_items)
from . import auth,service
from .consent import record_owner_identity_binding,approve_manual_respondent_review
from .migrate import dump,parse
from outreach_agent.google_forms_integration import FORM_VIEW_URL,INVITATION_REFERENCE_ENTRY
from outreach_agent.report_quality import LEGACY_ISSUE, RENDERER as BUSINESS_RENDERER

STATIC=Path(__file__).parent/'static'
COOKIE='outreach_v2_session';CSRF='outreach_v2_csrf'
EMAIL_RE=re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
logger=logging.getLogger(__name__)

def _verified_invitation_senders():
    """Explicit deployment allowlist; ADMIN status alone never grants SendAs."""
    return {address.strip().casefold() for address in
        os.environ.get('OUTREACH_VERIFIED_INVITATION_SENDERS','').split(',') if address.strip()}

def _invitation_sender_choices(connection):
    configured=os.environ.get('OUTREACH_INVITATION_SENDER','').strip()
    configured_name=os.environ.get('OUTREACH_INVITATION_SENDER_NAME','').strip()
    admins=connection.execute(select(admin_users.c.email).where(
        admin_users.c.role=='ADMIN',admin_users.c.status=='ACTIVE').order_by(admin_users.c.email)).scalars().all()
    choices=[];seen=set();verified=_verified_invitation_senders()
    saved_identities=connection.execute(select(email_templates.c.sender,email_templates.c.sender_name,
        email_templates.c.reply_to,email_templates.c.version,email_templates.c.active).where(
            email_templates.c.template_kind=='INVITATION').order_by(email_templates.c.active.desc(),
                email_templates.c.version.desc())).mappings().all()
    identities=[(configured,'CONFIGURED_INVITATION_SENDER'),*((email,'ACTIVE_ADMIN') for email in admins)]
    fallback_admin=os.environ.get('OUTREACH_ADMIN_EMAIL','chen.yuxuan9@northeastern.edu').strip()
    if fallback_admin and fallback_admin.casefold() not in {str(email).casefold() for email in admins}:
        identities.append((fallback_admin,'ACTIVE_ADMIN'))
    for address,source in identities:
        address=str(address or '').strip();key=address.casefold()
        if not address or key in seen:continue
        seen.add(key);mailbox_delivery_authorized=key in verified
        if mailbox_delivery_authorized:status='Mailbox delivery authorization is configured'
        elif source=='CONFIGURED_INVITATION_SENDER':status='Configured Outlook identity; mailbox sending permission is not verified'
        else:status='Active project identity; mailbox delivery authorization is not configured'
        saved=next((row for row in saved_identities if str(row['sender'] or '').strip().casefold()==key),None)
        sender_name=(configured_name if key==configured.casefold() else '') or (str(saved['sender_name'] or '').strip() if saved else '')
        reply_to=(str(saved['reply_to'] or '').strip() if saved else '') or (os.environ.get('OUTREACH_REPLY_TO','').strip() if key==configured.casefold() else '') or address
        choices.append({'kind':'INVITATION','email':address,'sender_name':sender_name,'reply_to':reply_to,
            'display_name':sender_name if sender_name else (configured_name if key==configured.casefold() else ''),
            'identity_source':source,'selectable':True,'project_authorized':True,
            'mailbox_delivery_authorized':mailbox_delivery_authorized,'delivery_authorized':mailbox_delivery_authorized,
            'mailbox_delivery_status':status,'delivery_status':status,'authorization':status})
    return choices

def _invitation_sender_allowed(connection,sender):
    target=str(sender or '').strip().casefold()
    return any(choice['email'].casefold()==target for choice in _invitation_sender_choices(connection))

def _resolve_invitation_sender(connection,sender):
    target=str(sender or '').strip().casefold()
    choice=next((item for item in _invitation_sender_choices(connection)
        if item['email'].casefold()==target and item['selectable'] and item['project_authorized']),None)
    if not choice:raise ValueError('Choose an active, project-authorized invitation identity')
    if not choice['sender_name']:raise ValueError('Selected project identity needs a saved full name before batch generation')
    if not EMAIL_RE.fullmatch(choice['reply_to']):raise ValueError('Selected project identity has invalid reply-to metadata')
    return {'email':choice['email'],'full_name':choice['sender_name'],'sender_name':choice['sender_name'],
        'reply_to':choice['reply_to'],'project_authorized':True,
        'mailbox_delivery_authorized':choice['mailbox_delivery_authorized']}

def create_app(database=None):
    db=database or Database()
    @asynccontextmanager
    async def lifespan(app):
        app.state.invitation_generation_runner_status='DISABLED'
        app.state.invitation_generation_runner_task=None
        app.state.contact_discovery_runner_status='DISABLED'
        app.state.contact_discovery_runner_task=None
        from . import business_worker_runner
        app.state.business_worker_runner_status=business_worker_runner.ensure_started(app,db)
        from .invitation_generation_runner import ensure_started
        app.state.invitation_generation_runner_status=ensure_started(app,db)
        from . import contact_discovery
        if contact_discovery.enabled() and not db.postgres:
            app.state.contact_discovery_runner_status='UNAVAILABLE_DATABASE_LOCKING'
        elif contact_discovery.enabled():
            try:contact_interval=int(os.environ.get('OUTREACH_CONTACT_DISCOVERY_POLL_SECONDS','15'))
            except (ValueError,TypeError):contact_interval=0
            if not 5<=contact_interval<=60:app.state.contact_discovery_runner_status='INVALID_CONFIGURATION'
            else:
                app.state.contact_discovery_runner_stop=asyncio.Event()
                app.state.contact_discovery_runner_task=asyncio.create_task(
                    contact_discovery.poll_loop(db,app.state.contact_discovery_runner_stop,interval=contact_interval))
                app.state.contact_discovery_runner_status='RUNNING'
        try:yield
        finally:
            for prefix in ('invitation_generation_runner','contact_discovery_runner','business_worker_runner'):
                stop=getattr(app.state,f'{prefix}_stop',None);task=getattr(app.state,f'{prefix}_task',None)
                if stop is not None:stop.set()
                if task is not None:
                    task.cancel()
                    try:await task
                    except asyncio.CancelledError:pass
    app=FastAPI(title='GEO Research Outreach',docs_url=None,redoc_url=None,openapi_url=None,lifespan=lifespan)
    app.state.db=db
    secure=os.environ.get('OUTREACH_COOKIE_SECURE','true').lower()!='false'
    @app.middleware('http')
    async def protect(request,call_next):
        path=request.url.path
        started=time.perf_counter()
        watched=(path in {'/api/candidates','/api/admin/contact-readiness','/api/batches','/api/batches/preview'}
            or (path.startswith('/api/batches/') and path.endswith(('/approve','/review'))))
        try:
            if path.startswith('/api/') and path not in {'/api/auth/login','/api/auth/session','/api/internal/worker-tick','/api/internal/invitation-generation-tick','/api/internal/historical-screening-recovery-tick','/api/admin/invites/accept'}:
                current=auth.session(db,request.cookies.get(COOKIE))
                if not current:return JSONResponse({'error':'Your administrator session has expired. Please sign in.'},401)
                request.state.session=current
                if request.method not in {'GET','HEAD'} and not auth.csrf_valid(current,request.headers.get('x-csrf-token')):
                    return JSONResponse({'error':'Invalid CSRF token; refresh and try again.'},403)
            if request.method not in {'GET','HEAD','OPTIONS'}:
                origin=request.headers.get('origin')
                expected=os.environ.get('OUTREACH_PUBLIC_ORIGIN') or str(request.base_url).rstrip('/')
                if origin and origin!=expected:return JSONResponse({'error':'Origin is not allowed'},403)
            response=await call_next(request)
        except Exception as exc:
            # Do not leak SQL parameters, credentials or company data in failures.
            if watched:logger.error('Request failed method=%s path=%s exception=%s duration_ms=%.1f',
                request.method,path,type(exc).__name__,(time.perf_counter()-started)*1000)
            response=JSONResponse({'error':'Service unavailable. Check the configured database and server logs.'},503)
        if watched:logger.info('Request complete method=%s path=%s status=%s duration_ms=%.1f',
            request.method,path,response.status_code,(time.perf_counter()-started)*1000)
        response.headers['Cache-Control']='no-store'
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['Referrer-Policy']='same-origin'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response
    @app.exception_handler(ValueError)
    async def validation_error(request,exc):return JSONResponse({'error':str(exc)},422)
    @app.exception_handler(LookupError)
    async def missing(request,exc):return JSONResponse({'error':str(exc)},404)
    @app.exception_handler(PermissionError)
    async def denied(request,exc):return JSONResponse({'error':str(exc)},403)
    @app.get('/health')
    def health():
        with db.transaction() as c:c.execute(select(1))
        return {'status':'healthy','service':'outreach-v2','commit':os.environ.get('RENDER_GIT_COMMIT','local')}
    @app.get('/')
    def index():return FileResponse(STATIC/'index.html')
    app.mount('/static',StaticFiles(directory=STATIC),name='static')
    @app.post('/api/auth/login')
    async def login(request:Request):
        body=await request.json()
        if len(str(body.get('password','')))>1024:raise ValueError('Invalid credentials')
        result=auth.login(db,str(body.get('email','')),str(body.get('password','')),request.client.host)
        response=JSONResponse({'authenticated':True,'email':result['email'],'role':result['role'],'csrf':result['csrf']})
        response.set_cookie(COOKIE,result['token'],max_age=43200,httponly=True,secure=secure,samesite='strict',path='/')
        response.set_cookie(CSRF,result['csrf'],max_age=43200,httponly=True,secure=secure,samesite='strict',path='/')
        return response
    @app.get('/api/auth/session')
    def current(request:Request):
        row=auth.session(db,request.cookies.get(COOKIE));csrf=request.cookies.get(CSRF)
        if not row or not auth.csrf_valid(row,csrf):return JSONResponse({'authenticated':False},401)
        return {'authenticated':True,'email':row['email'],'role':row.get('role'),'csrf':csrf}
    @app.post('/api/auth/logout')
    def logout(request:Request):
        auth.logout(db,request.cookies.get(COOKIE,''));response=JSONResponse({'authenticated':False})
        for cookie in [COOKIE,CSRF]:response.delete_cookie(cookie,path='/',secure=secure,httponly=True,samesite='strict')
        return response
    @app.get('/api/dashboard')
    def dashboard():return service.dashboard(db)
    @app.get('/api/candidates')
    def candidates(request:Request):
        params=dict(request.query_params);page=int(params.pop('page',1));size=int(params.pop('page_size',50));cursor=params.pop('cursor',None)
        return service.list_candidates(db,params,page,size,cursor=cursor)
    @app.get('/api/candidates/{ident:path}')
    def candidate(ident:str):return service.detail(db,ident)
    @app.post('/api/admin/contacts/discover')
    async def discover_first_party_contact(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or set(body)!={'candidate_id','email','source_url'}:
            raise ValueError('Provide exactly candidate_id, email, and source_url')
        return service.add_contact_from_first_party_page(db,str(body['candidate_id']),str(body['email']),str(body['source_url']))
    @app.get('/api/admin/invitations/reconciliation')
    def invitation_reconciliation(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        return service.invitation_history_reconciliation(db)
    @app.get('/api/admin/contact-readiness')
    def admin_contact_readiness(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        return service.contact_readiness_counts(db)
    @app.post('/api/admin/contacts/recover')
    async def recover_saved_contacts(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or set(body)-{'limit'}:
            raise ValueError('Only a bounded recovery limit may be provided')
        from .service import recover_saved_first_party_contacts
        return recover_saved_first_party_contacts(db,int(body.get('limit',25)))
    @app.get('/api/admin/contact-discovery')
    def contact_discovery_overview(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from . import contact_discovery
        result=contact_discovery.preview(db)
        result['runner_status']=getattr(request.app.state,'contact_discovery_runner_status','DISABLED')
        result['campaigns']=contact_discovery.list_campaigns(db,limit=20)['rows']
        return result
    @app.post('/api/admin/contact-discovery/campaigns')
    async def start_contact_discovery(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or set(body)!={'scope','candidate_limit','concurrency','domain_delay_seconds'}:
            raise ValueError('Provide scope, candidate_limit, concurrency, and domain_delay_seconds')
        from . import contact_discovery
        return contact_discovery.start_campaign(db,scope=body['scope'],candidate_limit=body['candidate_limit'],
            concurrency=body['concurrency'],domain_delay_seconds=body['domain_delay_seconds'],
            actor=request.state.session['email'])
    @app.get('/api/admin/contact-discovery/campaigns/{ident}')
    def contact_discovery_campaign(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from . import contact_discovery
        return contact_discovery.campaign_status(db,ident)
    @app.get('/api/admin/contact-discovery/campaigns/{ident}/items')
    def contact_discovery_campaign_items(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from . import contact_discovery
        params=request.query_params
        return contact_discovery.campaign_items(db,ident,page=int(params.get('page',1)),
            page_size=int(params.get('page_size',50)),status=params.get('status'),finding_status=params.get('finding_status'))
    async def contact_discovery_action(ident,request,action):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if body not in ({},None):raise ValueError('This action accepts an empty JSON object')
        from . import contact_discovery
        operation={'pause':contact_discovery.pause_campaign,'resume':contact_discovery.resume_campaign,
            'cancel':contact_discovery.cancel_campaign}[action]
        return operation(db,ident,request.state.session['email'])
    @app.post('/api/admin/contact-discovery/campaigns/{ident}/pause')
    async def pause_contact_discovery(ident:str,request:Request):return await contact_discovery_action(ident,request,'pause')
    @app.post('/api/admin/contact-discovery/campaigns/{ident}/resume')
    async def resume_contact_discovery(ident:str,request:Request):return await contact_discovery_action(ident,request,'resume')
    @app.post('/api/admin/contact-discovery/campaigns/{ident}/cancel')
    async def cancel_contact_discovery(ident:str,request:Request):return await contact_discovery_action(ident,request,'cancel')
    @app.get('/api/invitation-senders')
    def invitation_senders(request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR','APPROVER')
        with db.transaction() as c:
            choices=_invitation_sender_choices(c)
        return {'senders':[{'email':item['email'],'sender_name':item['sender_name'],
            'reply_to':item['reply_to'],'project_authorized':True,
            'mailbox_delivery_authorized':item['mailbox_delivery_authorized'],
            'mailbox_delivery_status':item['mailbox_delivery_status']}
            for item in choices if item['selectable'] and item['project_authorized'] and item['sender_name']]}

    @app.post('/api/batches/preview')
    async def preview_invitation_batch(request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR')
        body=await request.json()
        started=time.perf_counter()
        logger.info('Recipient preview started all_matching=%s selected_ids=%s',
            bool(body.get('all_matching')),len(body.get('ids') or []))
        # Recipient previews can evaluate thousands of current contact and
        # invitation records.  Keep this synchronous database work off the
        # ASGI event loop so health checks and other requests remain responsive.
        result=await run_in_threadpool(service.preview_generation,db,body)
        logger.info('Recipient preview finished selected=%s eligible=%s excluded=%s duration_ms=%.1f',
            result['selected_total'],result['valid_recipient_count'],result['excluded_count'],
            (time.perf_counter()-started)*1000)
        return result
    @app.post('/api/batches')
    async def generate(request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR')
        body = await request.json()
        sender_email=str(body.get('sender_email') or '').strip()
        if not sender_email:raise ValueError('Choose the sender in Send from before generating a batch')
        with db.transaction() as c:
            sender_identity=_resolve_invitation_sender(c,sender_email)
        return await run_in_threadpool(prepare_batch, body, request.headers.get('idempotency-key'),sender_identity)

    def prepare_batch(body, request_key, sender_identity):
        from .invitation_generation import enqueue
        result = enqueue(db, body, request_key, sender_identity=sender_identity)
        with db.transaction() as c:
            lifecycle=service.batch_invitation_state_summary(c,result['batch_id'])
        return result|{'review_status':'GENERATING' if result['generation_status'] not in {'COMPLETED','COMPLETED_WITH_EXCLUSIONS'} else 'PENDING_REVIEW',
            'send_status':lifecycle,'lifecycle_status':lifecycle,'status_label':service.INVITATION_STATES.get(lifecycle,'Draft Generated'),
            'download_available':False,'sent':False}
    @app.get('/api/batches')
    def batch_list(request:Request,page:int=1,page_size:int=20,include_discarded:bool=False,discarded_only:bool=False):
        auth.require_role(request.state.session,'ADMIN','APPROVER','OPERATOR')
        if page<1 or page_size<1 or page_size>100:raise ValueError('Batch pagination must use page >= 1 and page_size from 1 to 100')
        with db.transaction() as c:
            query=select(*[x for x in batches.c if x.name not in {'package','excluded'}],
                batches.c.excluded.label('excluded_raw'),
                invitation_generation_batches.c.status.label('generation_status'),
                invitation_generation_batches.c.completed_items.label('generation_completed'),
                invitation_generation_batches.c.total_items.label('generation_total'),
                invitation_generation_batches.c.error.label('generation_error'),
                invitation_generation_batches.c.last_heartbeat_at.label('generation_last_heartbeat_at'),
                invitation_generation_batches.c.updated_at.label('generation_checkpoint_at')).select_from(
                    batches.outerjoin(invitation_generation_batches,
                        invitation_generation_batches.c.batch_id==batches.c.id))
            if discarded_only:query=query.where(batches.c.discarded_at.is_not(None))
            elif not include_discarded:query=query.where(batches.c.discarded_at.is_(None))
            count_query=select(func.count()).select_from(batches)
            if discarded_only:count_query=count_query.where(batches.c.discarded_at.is_not(None))
            elif not include_discarded:count_query=count_query.where(batches.c.discarded_at.is_(None))
            total=c.scalar(count_query) or 0
            rows=[dict(r) for r in c.execute(query.order_by(batches.c.created_at.desc(),batches.c.id)
                .limit(page_size).offset((page-1)*page_size)).mappings()]
            ids=[item['id'] for item in rows]
            state_counts={ident:Counter() for ident in ids}
            send_blocked_counts={ident:0 for ident in ids}
            generation_item_counts={ident:Counter() for ident in ids}
            authorized_senders=_verified_invitation_senders()
            if ids:
                for item_count in c.execute(select(invitation_generation_items.c.batch_id,
                        invitation_generation_items.c.status,func.count().label('item_count')).where(
                        invitation_generation_items.c.batch_id.in_(ids)).group_by(
                            invitation_generation_items.c.batch_id,invitation_generation_items.c.status)).all():
                    generation_item_counts[item_count.batch_id][item_count.status]=int(item_count.item_count)
                for row in c.execute(select(invitations.c.batch_id,invitations.c.sender_email,
                        service.invitation_state_expression().label('state')).select_from(
                        invitations.join(batches,invitations.c.batch_id==batches.c.id))
                        .where(invitations.c.batch_id.in_(ids))).all():
                    if row.state:
                        state_counts[row.batch_id][row.state]+=1
                        if row.state in {'INVITATION_DRAFT','INVITATION_PENDING_REVIEW'} and (
                                not row.sender_email or row.sender_email.strip().casefold() not in authorized_senders):
                            send_blocked_counts[row.batch_id]+=1
            from .invitation_generation import generation_display_status
            from .invitation_generation_runner import available as generation_runner_available
            generation_task=getattr(request.app.state,'invitation_generation_runner_task',None)
            for item in rows:
                counts=state_counts[item['id']]
                item['invitation_counts']={key:int(counts[key]) for key in service.INVITATION_STATES if counts.get(key,0)}
                item['invitation_count']=sum(counts.values())
                item['excluded_count']=service.recipient_exclusion_count(json.loads(item.pop('excluded_raw','[]') or '[]'))
                # The large serialized exclusion list is not part of the compact summary.
                item['send_status']=service.batch_state_from_counts(counts)
                item['send_status_label']=('Partially Sent' if item['send_status']=='PARTIALLY_SENT'
                    else service.INVITATION_STATES.get(item['send_status'],'Draft Generated'))
                item['download_available']=item['pilot_review_status']=='APPROVED' and not item['discarded_at']
                item['unsent_count']=sum(item['invitation_counts'].get(key,0) for key in
                    ('INVITATION_DRAFT','INVITATION_PENDING_REVIEW'))
                item['generation_active']=item.get('generation_status') in {'QUEUED','PROCESSING','RETRY_PENDING','FINALIZING'}
                item['generation_display_status']=generation_display_status({
                    'status':item.get('generation_status'),
                    'last_heartbeat_at':item.get('generation_last_heartbeat_at'),
                    'updated_at':item.get('generation_checkpoint_at'),
                    'created_at':item.get('created_at')}) if item.get('generation_status') else 'COMPLETED'
                item['generation_runner_enabled']=generation_runner_available(db)
                item['generation_runner_task_active']=bool(generation_task and not generation_task.done())
                item['generation_pending_count']=generation_item_counts[item['id']].get('PENDING',0)
                item['generation_processing_count']=generation_item_counts[item['id']].get('PROCESSING',0)
                item['generation_generated_count']=generation_item_counts[item['id']].get('GENERATED',0)
                item['generation_failed_count']=generation_item_counts[item['id']].get('FAILED',0)
                item['generation_skipped_count']=generation_item_counts[item['id']].get('SKIPPED',0)
                item['manual_send_blocked_count']=send_blocked_counts[item['id']]
                item['mark_sent_available']=item['pilot_review_status']=='APPROVED' and not item['discarded_at'] and item['unsent_count']>0 and item['manual_send_blocked_count']==0
                item['partial_send_available']=item['pilot_review_status']=='APPROVED' and not item['discarded_at'] and item['unsent_count']>item['manual_send_blocked_count']
                item['discard_available']=not item['discarded_at'] and not item['generation_active']
            return {'rows':rows,'page':page,'page_size':page_size,'total':int(total),
                'has_more':page*page_size<total,'include_discarded':include_discarded,'discarded_only':discarded_only}
    @app.get('/api/batches/{ident}/generation')
    def batch_generation_status(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR','APPROVER')
        from .invitation_generation import progress
        from .invitation_generation_runner import available as generation_runner_available
        task=getattr(request.app.state,'invitation_generation_runner_task',None)
        return progress(db,ident)|{'runner_enabled':generation_runner_available(db),
            'runner_task_active':bool(task and not task.done()),
            'runner_status':getattr(request.app.state,'invitation_generation_runner_status','DISABLED')}
    @app.post('/api/batches/{ident}/resume-generation')
    async def resume_invitation_generation(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR')
        body=await request.json()
        if not isinstance(body,dict) or body!={'confirm_recovery':True}:
            raise ValueError('Explicit confirmation is required to resume the same invitation snapshot')
        from .invitation_generation import resume
        return resume(db,ident)
    @app.post('/api/batches/{ident}/recover-finalization')
    async def recover_invitation_finalization(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR')
        body=await request.json()
        if not isinstance(body,dict) or body!={'confirm_finalization_recovery':True}:
            raise ValueError('Explicit confirmation is required to recover finalization from saved invitation results')
        from .invitation_generation import recover_finalization
        result=recover_finalization(db,ident,request.state.session['email'])
        from .invitation_generation_runner import ensure_started
        request.app.state.invitation_generation_runner_status=ensure_started(request.app,db)
        return result|{'runner_status':request.app.state.invitation_generation_runner_status}
    @app.get('/api/batches/by-request-key/{key}')
    def batch_by_request_key(key:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR')
        with db.transaction() as c:
            batch=c.execute(select(batches).where(batches.c.request_key==key)).mappings().first()
            if not batch:raise LookupError('No saved invitation batch exists for this request key')
            generation=c.execute(select(invitation_generation_batches).where(
                invitation_generation_batches.c.batch_id==batch['id'])).mappings().first()
            if generation:
                count=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==batch['id'])) or 0
                failed=c.scalar(select(func.count()).select_from(invitation_generation_items).where(
                    invitation_generation_items.c.batch_id==batch['id'],invitation_generation_items.c.status=='FAILED')) or 0
                return {'batch_id':batch['id'],'generation_status':generation['status'],
                    'completed_items':generation['completed_items'],'total_items':generation['total_items'],
                    'invitation_count':count,'generated_count':count,'skipped_count':service.recipient_exclusion_count(json.loads(batch.get('excluded') or '[]')),
                    'failed_count':failed,'review_status':batch['pilot_review_status']}
        result=service.batch_by_request_key(db,key)
        excluded=json.loads(result.get('excluded') or '[]')
        import io,zipfile
        with zipfile.ZipFile(io.BytesIO(result['package'])) as package:
            manifest=json.loads(package.read('manifest.json'))
        return {'batch_id':result['id'],'review_status':result.get('pilot_review_status','PENDING_REVIEW'),
            'invitation_count':manifest['count'],'generated_count':manifest['count'],
            'skipped_count':service.recipient_exclusion_count(excluded),'failed_count':0,'excluded_count':service.recipient_exclusion_count(excluded),
            'batch_review_url':f"/api/batches/{result['id']}/review",'reused_existing_batch':True,
            'download_available':result.get('pilot_review_status')=='APPROVED','sent':False}
    def _ensure_sending_group_rows(c,rows):
        missing=[(index,row) for index,row in enumerate(rows) if row.get('sending_group') is None]
        if missing:
            assignments=[{'_id':row['id'],'_group':index//250+1} for index,row in missing]
            c.execute(invitations.update().where(invitations.c.id==bindparam('_id'),
                invitations.c.sending_group.is_(None)).values(sending_group=bindparam('_group')),assignments)
            for index,row in missing:row['sending_group']=index//250+1
        return rows

    def _package_has_group_split(payload,rows):
        import zipfile
        expected={int(row['sending_group']) for row in rows}
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                names=archive.namelist()
                parts={int(match.group(1)):name for name in names
                    if (match:=re.fullmatch(r'Part_(\d+)\.xlsx',Path(name).name))}
                return ('Invitation_Template.docx' in names
                    and not any(name.endswith('.docx') and name!='Invitation_Template.docx' for name in names)
                    and {name for name in names if name.endswith('.xlsx')}==set(parts.values())
                    and set(parts)==expected)
        except (OSError,ValueError,KeyError,zipfile.BadZipFile):
            return False

    @app.get('/api/batches/{ident}/download')
    def download(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','APPROVER','OPERATOR')
        with db.transaction(serialized=True) as c:
            row=c.execute(select(batches).where(batches.c.id==ident)).mappings().first()
            if not row:raise LookupError('Batch not found')
            if row['discarded_at']:raise PermissionError('Discarded invitation batches cannot be exported')
            if row['pilot_review_status']!='APPROVED':
                raise PermissionError('Invitation package is not available until the exact batch receives human approval')
            approved_sha=row['pilot_review_sha256']
            if hashlib.sha256(row['package'] or b'').hexdigest()!=approved_sha:
                raise PermissionError('Approved invitation package hash no longer matches; approval is invalidated')
            invitation_rows=[dict(item) for item in c.execute(select(invitations).where(
                invitations.c.batch_id==ident).order_by(invitations.c.generated_at,invitations.c.id)).mappings()]
            invitation_rows=_ensure_sending_group_rows(c,invitation_rows)
            original_package=row['package'] or b''
            bulk_subject=row['bulk_subject'] or ''
            excluded=json.loads(row['excluded'] or '[]')
        compatibility_split=not _package_has_group_split(original_package,invitation_rows)
        payload=original_package
        if compatibility_split:
            from .package import build_package
            payload=build_package(invitation_rows,excluded,bulk_subject,recipients_per_file=250)
        return Response(payload,media_type='application/zip',headers={'Content-Disposition':f'attachment; filename="{ident}.zip"'})
    @app.get('/api/batches/{ident}/review')
    def review_batch(ident:str,request:Request,page:int=1,page_size:int=50):
        auth.require_role(request.state.session,'ADMIN','APPROVER','OPERATOR')
        if page<1 or page_size<1 or page_size>100:raise ValueError('Invitation pagination must use page >= 1 and page_size from 1 to 100')
        with db.transaction() as c:
            batch=c.execute(select(batches).where(batches.c.id==ident)).mappings().first()
            if not batch:raise LookupError('Batch not found')
            if batch['pilot_review_status']=='GENERATING':raise ValueError('Invitation package is still being generated')
            invitation_total=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==ident)) or 0
            rows=c.execute(select(invitations.c.id,invitations.c.candidate_id,invitations.c.batch_id,
                invitations.c.reference,invitations.c.recipient,invitations.c.website,invitations.c.company_name,
                invitations.c.generated_at,invitations.c.template_version,
                invitations.c.form_url,invitations.c.sender_email,invitations.c.send_status,invitations.c.manual_sent_at,
                invitations.c.manual_sent_by,invitations.c.manual_send_note,invitations.c.provider_message_id,
                batches.c.discarded_at,batches.c.discarded_by,
                service.invitation_state_expression().label('lifecycle_status')).select_from(invitations.join(candidate_table,
                candidate_table.c.id==invitations.c.candidate_id).join(batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.batch_id==ident)
                .order_by(invitations.c.company_name,invitations.c.id).limit(page_size).offset((page-1)*page_size)).mappings().all()
            items=[]
            for row in rows:
                item=dict(row);state=item.pop('lifecycle_status');item.update(service.invitation_status_payload(item,item,state=state))
                items.append(item)
            excluded=json.loads(batch['excluded'] or '[]')
            return {'batch_id':ident,'status':batch['pilot_review_status'],'package_sha256':hashlib.sha256(batch['package'] or b'').hexdigest(),
                'excluded':excluded,'excluded_count':service.recipient_exclusion_count(excluded),'invitations':items,
                'page':page,'page_size':page_size,'invitation_total':int(invitation_total),
                'has_more':page*page_size<invitation_total,
                'download_available':batch['pilot_review_status']=='APPROVED' and not batch['discarded_at'],
                'discarded_at':batch['discarded_at'],
                'discarded_by':batch['discarded_by'],'discard_reason':batch['discard_reason'],
                'send_status':service.batch_invitation_state_summary(c,ident)}
    @app.get('/api/batches/{ident}/invitations')
    def batch_invitations(ident:str,request:Request,page:int=1,page_size:int=50):
        """Paginated batch rows omit subject and body; previews load those fields on demand."""
        auth.require_role(request.state.session,'ADMIN','APPROVER','OPERATOR')
        if page<1 or page_size<1 or page_size>100:raise ValueError('Invitation pagination must use page >= 1 and page_size from 1 to 100')
        with db.transaction() as c:
            batch=c.execute(select(batches.c.id,batches.c.pilot_review_status,batches.c.discarded_at).where(batches.c.id==ident)).mappings().first()
            if not batch:raise LookupError('Batch not found')
            total=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==ident)) or 0
            rows=c.execute(select(invitations.c.id,invitations.c.candidate_id,invitations.c.company_name,
                invitations.c.recipient,invitations.c.website,invitations.c.reference,
                invitations.c.form_url,invitations.c.sender_email,invitations.c.send_status,invitations.c.manual_sent_at,
                invitations.c.manual_sent_by,invitations.c.manual_send_note,invitations.c.provider_message_id,
                service.invitation_state_expression().label('lifecycle_status')).select_from(invitations.join(
                candidate_table,candidate_table.c.id==invitations.c.candidate_id).join(
                batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.batch_id==ident)
                .order_by(invitations.c.company_name,invitations.c.id).limit(page_size).offset((page-1)*page_size)).mappings().all()
            items=[]
            for row in rows:
                item=dict(row);state=item.pop('lifecycle_status')
                item['manual_send_available']=bool(item.get('sender_email') and
                    item['sender_email'].strip().casefold() in _verified_invitation_senders())
                item.update(service.invitation_status_payload(item,batch,state=state));items.append(item)
            return {'batch_id':ident,'rows':items,'page':page,'page_size':page_size,
                'total':int(total),'has_more':page*page_size<total,
                'status':batch['pilot_review_status'],'discarded_at':batch['discarded_at']}
    @app.get('/api/invitations/{ident}/content')
    def invitation_content(ident:str,request:Request,part:str):
        """Return exactly one email field to support independent lazy previews."""
        auth.require_role(request.state.session,'ADMIN','APPROVER','OPERATOR')
        if part not in {'subject','body'}:raise ValueError('Preview part must be subject or body')
        column=invitations.c.subject if part=='subject' else invitations.c.body
        with db.transaction() as c:
            row=c.execute(select(invitations.c.id,invitations.c.company_name,column.label('content')).where(
                invitations.c.id==ident)).mappings().first()
            if not row:raise LookupError('Invitation not found')
            return {'invitation_id':ident,'company_name':row['company_name'],'part':part,'content':row['content'] or ''}
    @app.post('/api/batches/{ident}/approve')
    async def approve_batch(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','APPROVER')
        body=await request.json();provided=str(body.get('package_sha256') or '')
        if body.get('confirm_reviewed') is not True:raise ValueError('Reviewer must confirm the complete invitation batch was reviewed')
        actor=request.state.session['email']
        return await run_in_threadpool(approve_batch_sync,ident,provided,actor)

    def approve_batch_sync(ident,provided,actor):
        with db.transaction(serialized=True) as c:
            batch=c.execute(select(batches).where(batches.c.id==ident)).mappings().first()
            if not batch:raise LookupError('Batch not found')
            if batch['pilot_review_status'] not in {'PENDING_REVIEW','BLOCKED_INCOMPLETE','NOT_REQUIRED'}:raise ValueError('Batch is not awaiting review')
            digest=hashlib.sha256(batch['package'] or b'').hexdigest()
            if not provided or not hmac.compare_digest(provided,digest):raise ValueError('Approval must match the current complete package SHA-256')
            rows=c.execute(select(invitations.c.id,invitations.c.recipient,invitations.c.subject,invitations.c.body,
                invitations.c.reference,invitations.c.sending_group).where(invitations.c.batch_id==ident)).all()
            if not rows:raise ValueError('Empty invitation batch cannot be approved')
            stamp=now()
            c.execute(batches.update().where(batches.c.id==ident).values(pilot_review_status='APPROVED',pilot_review_sha256=digest,
                pilot_reviewed_by=actor,pilot_reviewed_at=stamp))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='INVITATION_BATCH_APPROVED',
                detail=json.dumps({'sha256':digest,'count':len(rows),'reviewer':actor},sort_keys=True),created_at=stamp))
        return {'batch_id':ident,'status':'APPROVED','package_sha256':digest,'send_status':'INVITATION_DRAFT',
            'lifecycle_status':'INVITATION_DRAFT','status_label':'Draft Generated','sent':False}
    @app.post('/api/batches/{ident}/mark-sent')
    async def mark_invitations_sent(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR')
        body=await request.json()
        if not isinstance(body,dict) or set(body)-{'invitation_ids','whole_batch','confirm_sent','note','request_id','sending_group'}:
            raise ValueError('Invalid manual sent confirmation payload')
        ids=body.get('invitation_ids');whole_batch=body.get('whole_batch') is True;group_mode=body.get('sending_group') is not None;note=str(body.get('note') or '').strip()
        selection_mode=isinstance(ids,list)
        if (body.get('confirm_sent') is not True or whole_batch and (group_mode or selection_mode)
                or not whole_batch and not group_mode and not selection_mode
                or selection_mode and (not ids or len(ids)!=len(set(ids)))):
            raise ValueError('Explicitly confirm the whole batch, one sending group, or a unique selected invitation subset')
        with db.transaction(serialized=True) as c:
            batch=c.execute(select(batches).where(batches.c.id==ident)).mappings().first()
            if not batch:raise LookupError('Batch not found')
            if batch['discarded_at']:raise ValueError('Discarded batch cannot be marked sent')
            if batch['pilot_review_status']!='APPROVED':raise PermissionError('Invitation batch must be approved before recording an external send')
            if whole_batch:
                eligible_states=('INVITATION_DRAFT','INVITATION_PENDING_REVIEW')
                rows=c.execute(select(invitations.c.id,invitations.c.send_status,
                    service.invitation_state_expression().label('lifecycle_status')).select_from(
                    invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
                    invitations.c.batch_id==ident,service.invitation_state_expression().in_(eligible_states))
                    .order_by(invitations.c.id)).all()
                ids=[row.id for row in rows]
            elif body.get('sending_group') is not None:
                group=body.get('sending_group')
                if type(group) is not int or group<1:raise ValueError('Sending group number must be positive')
                group_ids=c.execute(select(invitations.c.id).where(invitations.c.batch_id==ident,
                    invitations.c.sending_group==group)).scalars().all()
                if not group_ids:raise ValueError('Sending group does not exist in this batch')
                ids=ids if selection_mode else group_ids
                if any(value not in group_ids for value in ids):raise ValueError('Selected invitations must belong to the selected sending group')
                rows=c.execute(select(invitations.c.id,invitations.c.send_status,
                    service.invitation_state_expression().label('lifecycle_status')).select_from(
                    invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
                    invitations.c.batch_id==ident,invitations.c.id.in_(ids))).all()
            else:
                rows=c.execute(select(invitations.c.id,invitations.c.send_status,
                    service.invitation_state_expression().label('lifecycle_status')).select_from(
                    invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
                    invitations.c.batch_id==ident,invitations.c.id.in_(ids))).all()
            if len(rows)!=len(ids):raise ValueError('Every selected invitation must belong to this batch')
            if not rows and (group_mode or whole_batch):
                total=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==ident)) or 0
                confirmed=c.scalar(select(func.count()).select_from(invitations.join(batches,
                    invitations.c.batch_id==batches.c.id)).where(invitations.c.batch_id==ident,
                    service.invitation_state_expression().in_(('INVITATION_MANUALLY_SENT','INVITATION_PROVIDER_SENT')))) or 0
                state_counts={row.state:int(row.count) for row in c.execute(select(
                    service.invitation_state_expression().label('state'),func.count().label('count')).select_from(
                    invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
                    invitations.c.batch_id==ident).group_by(service.invitation_state_expression())).all()}
                return {'status':'INVITATION_MANUALLY_SENT' if confirmed==total else 'PARTIALLY_SENT',
                    'send_status':'INVITATION_MANUALLY_SENT' if confirmed==total else 'PARTIALLY_SENT',
                    'status_label':'Already confirmed','selected_count':0,'sent_count':confirmed,
                    'total_count':total,'invitation_counts':state_counts,'verified_delivery':False,
                    'actor':request.state.session['email'],'recorded_at':now(),'idempotent_replay':True}
            if not rows:raise ValueError('No unconfirmed invitations are available to mark as sent')
            active_states={'INVITATION_DRAFT','INVITATION_PENDING_REVIEW'}
            sent_states={'INVITATION_MANUALLY_SENT','INVITATION_PROVIDER_SENT'}
            if any(row.lifecycle_status not in active_states|sent_states for row in rows):
                raise ValueError('A selected invitation is already sent or discarded; only active unsent invitations may be marked')
            rows=[row for row in rows if row.lifecycle_status in active_states]
            if not rows:
                state_counts={row.state:int(row.count) for row in c.execute(select(
                    service.invitation_state_expression().label('state'),func.count().label('count')).select_from(
                    invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
                    invitations.c.batch_id==ident).group_by(service.invitation_state_expression())).all()}
                return {'status':'PARTIALLY_SENT','send_status':'PARTIALLY_SENT','status_label':'Already confirmed',
                    'selected_count':0,'sent_count':len(ids),'total_count':len(ids),'invitation_counts':state_counts,'verified_delivery':False,
                    'actor':request.state.session['email'],'recorded_at':now(),'idempotent_replay':True}
            ids=[row.id for row in rows]
            selected_senders=c.execute(select(invitations.c.sender_email).where(
                invitations.c.batch_id==ident,invitations.c.id.in_(ids))).scalars().all()
            verified=_verified_invitation_senders()
            if not selected_senders or any(not address or str(address).casefold() not in verified for address in selected_senders):
                raise PermissionError('Manual sent confirmation is limited to invitations addressed from an authorized sender account')
            stamp=now();actor=request.state.session['email']
            for row in rows:
                c.execute(invitations.update().where(invitations.c.id==row.id).values(
                    send_status='MANUALLY_CONFIRMED_SENT',manual_sent_at=stamp,manual_sent_by=actor,manual_send_note=note or None))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=row.id,event='INVITATION_MANUALLY_MARKED_SENT',
                    detail=dump({'actor':actor,'timestamp':stamp,'batch_id':ident,'note':note or None,
                        'request_id':body.get('request_id')}),created_at=stamp))
            total=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==ident)) or 0
            manually_sent=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==ident,
                invitations.c.send_status=='MANUALLY_CONFIRMED_SENT')) or 0
            provider_sent=c.scalar(select(func.count()).select_from(invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.batch_id==ident,
                service.invitation_state_expression()=='INVITATION_PROVIDER_SENT')) or 0
            confirmed_sent=manually_sent+provider_sent
            state_counts={row.state:int(row.count) for row in c.execute(select(
                service.invitation_state_expression().label('state'),func.count().label('count')).select_from(
                invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
                invitations.c.batch_id==ident).group_by(service.invitation_state_expression())).all()}
            c.execute(batches.update().where(batches.c.id==ident).values(send_status='OPERATOR_REPORTED' if confirmed_sent==total else 'PARTIALLY_SENT',
                send_evidence=note or 'Selected invitation(s) manually confirmed sent',send_recorded_at=stamp))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='INVITATION_BATCH_PARTIALLY_SENT' if confirmed_sent<total else 'INVITATION_BATCH_MANUALLY_CONFIRMED_SENT',
                detail=dump({'actor':actor,'timestamp':stamp,'selected_invitation_ids':ids,'sent_count':confirmed_sent,'total_count':total,'note':note or None,'whole_batch_confirmation':whole_batch}),created_at=stamp))
        state='PARTIALLY_SENT' if confirmed_sent<total else 'INVITATION_MANUALLY_SENT'
        return {'status':state,'send_status':state,'status_label':('Partially Sent' if confirmed_sent<total else 'Sent (Manually Confirmed)'),
            'selected_count':len(ids),'sent_count':confirmed_sent,'total_count':total,'invitation_counts':state_counts,'verified_delivery':False,
            'actor':actor,'recorded_at':stamp}

    @app.get('/api/batches/{ident}/sending-groups')
    def invitation_sending_groups(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','APPROVER','OPERATOR')
        with db.transaction(serialized=True) as c:
            batch=c.execute(select(batches.c.id,batches.c.pilot_review_status,batches.c.discarded_at).where(
                batches.c.id==ident)).mappings().first()
            if not batch:raise LookupError('Batch not found')
            rows=c.execute(select(invitations.c.id,invitations.c.send_status,invitations.c.generated_at,
                invitations.c.sending_group,service.invitation_state_expression().label('state')).select_from(
                invitations.join(batches,batches.c.id==invitations.c.batch_id)).where(invitations.c.batch_id==ident)
                .order_by(invitations.c.generated_at,invitations.c.id)).mappings().all()
            rows=_ensure_sending_group_rows(c,[dict(row) for row in rows])
            groups={}
            for row in rows:
                g=groups.setdefault(row['sending_group'],{'group_number':row['sending_group'],'recipient_count':0,'sent_count':0})
                g['recipient_count']+=1
                if row['state'] in {'INVITATION_MANUALLY_SENT','INVITATION_PROVIDER_SENT'}:g['sent_count']+=1
            result=[]
            for group in sorted(groups.values(),key=lambda x:x['group_number']):
                group['remaining_count']=group['recipient_count']-group['sent_count']
                group['mark_sent_available']=batch['pilot_review_status']=='APPROVED' and not batch['discarded_at'] and group['remaining_count']>0
                result.append(group)
            return {'batch_id':ident,'groups':result,'recipient_count':len(rows),
                'sent_count':sum(g['sent_count'] for g in result),
                'remaining_count':sum(g['remaining_count'] for g in result)}

    @app.post('/api/batches/{ident}/discard')
    async def discard_batch(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR')
        body=await request.json()
        if not isinstance(body,dict) or set(body)-{'confirm_discard','reason'} or body.get('confirm_discard') is not True:
            raise ValueError('Explicit confirmation is required to discard this batch')
        stamp=now();actor=request.state.session['email'];reason=str(body.get('reason') or '').strip()
        with db.transaction(serialized=True) as c:
            batch=c.execute(select(batches).where(batches.c.id==ident)).mappings().first()
            if not batch:raise LookupError('Batch not found')
            if batch['discarded_at']:return {'batch_id':ident,'status':'DISCARDED','idempotent':True}
            generation_status=c.scalar(select(invitation_generation_batches.c.status).where(
                invitation_generation_batches.c.batch_id==ident))
            if generation_status in {'QUEUED','PROCESSING','RETRY_PENDING','FINALIZING'}:
                raise ValueError('An in-progress invitation batch cannot be discarded')
            c.execute(batches.update().where(batches.c.id==ident).values(discarded_at=stamp,discarded_by=actor,discard_reason=reason or None))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='INVITATION_BATCH_DISCARDED',
                detail=dump({'actor':actor,'timestamp':stamp,'reason':reason or None,'invitation_count':c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==ident))}),created_at=stamp))
        return {'batch_id':ident,'status':'DISCARDED','discarded_at':stamp,'discarded_by':actor}
    @app.post('/api/invitations/{ident}/correct-manual-send')
    async def correct_manual_send(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or set(body)-{'confirm_correction','reason'} or body.get('confirm_correction') is not True:
            raise ValueError('Explicit correction confirmation is required')
        reason=str(body.get('reason') or '').strip()
        if not reason:raise ValueError('A correction reason is required')
        actor=request.state.session['email'];stamp=now()
        with db.transaction(serialized=True) as c:
            row=c.execute(select(invitations).where(invitations.c.id==ident)).mappings().first()
            if not row:raise LookupError('Invitation not found')
            batch=c.execute(select(batches).where(batches.c.id==row['batch_id'])).mappings().one()
            current_state=c.scalar(select(service.invitation_state_expression()).select_from(
                invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.id==ident))
            if current_state!='INVITATION_MANUALLY_SENT':raise ValueError('No current manual confirmation exists')
            c.execute(invitations.update().where(invitations.c.id==ident).values(send_status='DRAFT_GENERATED',
                manual_sent_at=None,manual_sent_by=None,manual_send_note=None,manual_send_corrected_at=stamp,
                manual_send_corrected_by=actor))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='INVITATION_MANUAL_SEND_CONFIRMATION_CORRECTED',
                detail=dump({'actor':actor,'timestamp':stamp,'reason':reason,
                    'previous_manual_sent_at':row['manual_sent_at'] or batch['send_recorded_at'],
                    'previous_manual_sent_by':row['manual_sent_by'],'legacy_batch_evidence':batch['send_evidence']}),created_at=stamp))
            batch_id=row['batch_id']
            legacy_attestation=c.scalar(select(func.count()).select_from(events).where(
                events.c.entity_id==batch_id,events.c.event=='OPERATOR_REPORTED_SEND')) or 0
            sent_count=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==batch_id,
                invitations.c.send_status=='MANUALLY_CONFIRMED_SENT')) or 0
            total_count=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==batch_id)) or 0
            if not legacy_attestation:
                c.execute(batches.update().where(batches.c.id==batch_id).values(
                    send_status=('OPERATOR_REPORTED' if sent_count==total_count else 'PARTIALLY_SENT' if sent_count else 'UNVERIFIED'),
                    send_recorded_at=stamp if sent_count else None,
                    send_evidence='Some invitations were manually confirmed sent' if sent_count else None))
            lifecycle=c.scalar(select(service.invitation_state_expression()).select_from(
                invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.id==ident))
        return {'invitation_id':ident,'status':'CORRECTED','lifecycle_status':lifecycle,
            'status_label':service.INVITATION_STATES.get(lifecycle,'Draft Generated'),'audit_preserved':True}
    @app.get('/api/invitations')
    def invitation_list(page:int=1,include_discarded:bool=False):
        with db.transaction() as c:
            query=select(invitations,batches.c.discarded_at,
                batches.c.discarded_by,batches.c.pilot_review_status,service.invitation_state_expression().label('lifecycle_status')).select_from(
                    invitations.join(batches,invitations.c.batch_id==batches.c.id))
            if not include_discarded:query=query.where(batches.c.discarded_at.is_(None))
            rows=[]
            for r in c.execute(query.order_by(invitations.c.generated_at.desc()).limit(50).offset((max(page,1)-1)*50)).mappings():
                item=dict(r);state=item.pop('lifecycle_status');item.update(service.invitation_status_payload(item,item,state=state));rows.append(item)
            return {'rows':rows}
    @app.post('/api/invitations/{ident}/owner-test-identity-binding')
    async def owner_test_identity_binding(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or set(body)!={'verified_respondent_email'}:
            raise ValueError('Only the verified respondent email may be supplied')
        status=record_owner_identity_binding(db,ident,body['verified_respondent_email'],request.state.session['email'])
        return {'status':status,'identity_source':'GOOGLE_FORMS_VERIFIED_RESPONDENT_EMAIL'}
    @app.post('/api/admin/identity-reviews/import')
    async def identity_review_import(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        reference=str(body.get('response_reference') or '').strip() if isinstance(body,dict) and set(body)=={'response_reference'} else ''
        if not reference or len(reference)>200:
            raise HTTPException(status_code=400,detail='Provide one exact invitation reference to import')
        from .worker import tick
        with db.worker_lock() as acquired:
            if not acquired:
                raise HTTPException(status_code=409,detail='Another worker invocation is active; retry this exact response import')
            ingestion=await run_in_threadpool(tick,db,max_jobs=0,response_reference=reference)
            with db.transaction() as c:
                match=c.execute(select(submissions.c.id,submissions.c.status,jobs.c.id.label('job_id'),jobs.c.idempotency_key)
                    .select_from(submissions.join(invitations,submissions.c.invitation_id==invitations.c.id)
                        .outerjoin(jobs,jobs.c.invitation_id==invitations.c.id))
                    .where(invitations.c.reference==reference)
                    .order_by(submissions.c.received_at.desc()).limit(1)).mappings().first()
            execution=None
            if match and match['status']=='AUTHORIZED' and match['job_id']:
                execution=await run_in_threadpool(tick,db,max_jobs=1,job_id=match['job_id'],
                    idempotency_key=match['idempotency_key'],stage='RESEARCH')
        return {'response_reference':reference,'ingestion':ingestion,
            'research_execution':execution,'submission_status':match['status'] if match else None,
            'job_id':match['job_id'] if match else None}

    @app.get('/api/admin/identity-reviews')
    def identity_review_queue(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        with db.transaction() as c:
            rows=c.execute(select(*[col for col in submissions.c if col.name!='reference'],
                submissions.c.reference.label('submitted_reference'),invitations.c.recipient,
                invitations.c.website,invitations.c.company_name,
                invitations.c.reference.label('matched_invitation_reference'),candidate_table.c.name.label('candidate_name'))
                .select_from(submissions.outerjoin(invitations,submissions.c.invitation_id==invitations.c.id)
                    .outerjoin(candidate_table,invitations.c.candidate_id==candidate_table.c.id))
                .where(submissions.c.status.in_(['BLOCKED_IDENTITY','BLOCKED_REFERENCE','BLOCKED_SCOPE','BLOCKED_CONFLICT','BLOCKED_CONSENT']))
                .order_by(submissions.c.received_at.desc()).limit(100)).mappings().all()
        output=[]
        for row in rows:
            raw=parse(row['raw']) or {};identity=raw.get('verified_identity') or {}
            output.append({'submission_id':row['id'],'company':row['company_name'] or row['candidate_name'] or 'Unmatched response',
                'website':row['website'],'candidate_name':row['candidate_name'],
                'invitation_reference':row['matched_invitation_reference'],
                'submitted_reference':row['submitted_reference'],
                'invitation_recipient':row['recipient'],'submitted_email':row['representative_email'],
                'respondent_name':row['representative_name'],'respondent_role':row['representative_role'],
                'research_authorization':row['authorization'],'submitted_at':row['submitted_at'],
                'forms_response_id':identity.get('response_id') or raw.get('source_response_id'),
                'review_status':row['status'],'reason':row['reason']})
        return {'rows':output}
    @app.post('/api/admin/identity-reviews/{submission_id}/approve')
    async def identity_review_approve(submission_id:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or set(body)!={'confirm_identity','review_note'} or body.get('confirm_identity') is not True:
            raise ValueError('ADMIN must confirm the ambiguous form response and provide a short review note')
        result=approve_manual_respondent_review(db,submission_id,request.state.session['email'],body['review_note'])
        from .worker import tick
        with db.worker_lock() as acquired:
            if acquired:
                execution=await run_in_threadpool(tick,db,max_jobs=1,job_id=result['job_id'],
                    idempotency_key=result['idempotency_key'],stage='RESEARCH')
            else:execution={'status':'QUEUED','reason':'Another worker currently holds the durable worker lock'}
        return {**result,'research_execution':execution}
    @app.get('/api/research')
    def research(request:Request,page:int=1,q:str=''):
        from .report_editions import PRESENTATION_VERSION, edition_pair_metadata
        from .worker import (BUSINESS_REVIEW_STAGE, BUSINESS_EDITION_STAGE, CONTROLLED_REPORT_VERSIONS, EXPERIMENT_VERSIONS, ROUTINE_VERSION,
                             EXPERIMENT_FOLLOWUP_PARENTS,EXPERIMENT_SOURCE_VERSION,EXPERIMENT_LOCKED_VERSION,EXPERIMENT_FINAL_VERSION,EXPERIMENT_GROUNDED_RETRY_VERSION,next_controlled_report_version,
                             report_admission,matching_report_delivery_authority,source_only_parent_eligible,source_locked_parent_eligible,final_parent_eligible,grounded_retry_parent_eligible)
        with db.transaction() as c:
            query=select(*[x for x in jobs.c if x.name!='result'],invitations.c.company_name,invitations.c.recipient,
                invitations.c.website.label('business_website'),invitations.c.reference.label('invitation_reference'),
                reports.c.id.label('report_id'),reports.c.sha256.label('report_sha256'),
                reports.c.renderer_version,deliveries.c.status.label('delivery_status'),
                deliveries.c.provider_message_id,invitations.c.consent_status,
                candidate_table.c.fixture,candidate_table.c.suppressed).select_from(jobs).join(
                    invitations,jobs.c.invitation_id==invitations.c.id).join(
                    candidate_table,candidate_table.c.id==invitations.c.candidate_id).outerjoin(reports,
                    (reports.c.job_id==jobs.c.id)&reports.c.is_active.is_(True)).outerjoin(deliveries,deliveries.c.report_id==reports.c.id)
            term=q.strip().lower()[:120]
            if term:
                query=query.where(func.lower(invitations.c.company_name).contains(term,autoescape=True))
            rows=[dict(r) for r in c.execute(query.order_by(jobs.c.created_at.desc()).limit(50).offset((max(page,1)-1)*50)).mappings()]
            for row in rows:
                latest=c.execute(select(report_reviews.c.id,report_reviews.c.decision,report_reviews.c.reviewer_email,report_reviews.c.reviewed_at)
                    .where(report_reviews.c.report_id==row['report_id'],report_reviews.c.document_sha256==row['report_sha256'])
                    .order_by(report_reviews.c.reviewed_at.desc()).limit(1)).mappings().first() if row['report_id'] else None
                row['review_status']=latest['decision'] if latest else ('PENDING_REVIEW' if row['report_id'] else None)
                row['reviewer_email']=latest['reviewer_email'] if latest else None
                prior_version=next((version for version in (*CONTROLLED_REPORT_VERSIONS,ROUTINE_VERSION)
                                    if (row['result_id'] or '').endswith(':'+version)),None)
                next_version=next_controlled_report_version(prior_version,row['status'])
                if next_version in (EXPERIMENT_SOURCE_VERSION,EXPERIMENT_LOCKED_VERSION,EXPERIMENT_FINAL_VERSION,EXPERIMENT_GROUNDED_RETRY_VERSION) and request.state.session.get('role')=='ADMIN':
                    saved=c.scalar(select(jobs.c.result).where(jobs.c.id==row['id']))
                    check={EXPERIMENT_SOURCE_VERSION:source_only_parent_eligible,
                           EXPERIMENT_LOCKED_VERSION:source_locked_parent_eligible,EXPERIMENT_FINAL_VERSION:final_parent_eligible,
                           EXPERIMENT_GROUNDED_RETRY_VERSION:grounded_retry_parent_eligible}[next_version]
                    if not check(parse(saved)):
                        next_version=None

                row['business_report_action_allowed'] = (
                    bool(next_version) and (next_version not in EXPERIMENT_FOLLOWUP_PARENTS
                                            or (row['report_id'] and row['stage']==BUSINESS_REVIEW_STAGE)) and
                    request.state.session.get('role')=='ADMIN' and bool(row['result_id'])
                    and row['stage'] in {'REPORT','DELIVERY','DONE',BUSINESS_REVIEW_STAGE}
                    and row['status'] in {'COMPLETED','BLOCKED_CONFIGURATION','RETRY_PENDING','DRAFT_INCOMPLETE'}
                    and row['consent_status']=='AUTHORIZED' and not row['fixture'] and not row['suppressed']
                    and row['review_status']!='APPROVED')
                if row['business_report_action_allowed']:
                    row['next_business_report_version']=next_version
                if row['stage']==BUSINESS_REVIEW_STAGE:
                    row['delivery_status']='NOT_SCHEDULED'
                if row['report_id']:
                    incomplete = (row['renderer_version'] != BUSINESS_RENDERER
                                  or row['status']=='DRAFT_INCOMPLETE' or row['stage'] in {'REPORT',BUSINESS_EDITION_STAGE})
                    row['report_quality'] = 'INCOMPLETE_DRAFT' if incomplete else 'READY_FOR_ADMIN_REVIEW'
                    if incomplete:
                        row['review_status'] = 'INCOMPLETE_DRAFT'
                        row['quality_note'] = LEGACY_ISSUE if row['renderer_version'] != BUSINESS_RENDERER else row['error']
                    row['report_download_allowed'] = not incomplete or request.state.session.get('role')=='ADMIN'
                    row['layout_preview_allowed'] = (
                        not incomplete and request.state.session.get('role')=='ADMIN'
                        and prior_version=='business-v3-experiment-v7' and row['stage']==BUSINESS_REVIEW_STAGE
                        and row['status']=='COMPLETED' and row['review_status']!='APPROVED'
                        and row['consent_status']=='AUTHORIZED' and not row['fixture'] and not row['suppressed'])

                    role=request.state.session.get('role')
                    pair=edition_pair_metadata(c,row['report_id'])
                    if pair and role!='ADMIN':
                        row['report_download_allowed']=False
                        row['layout_preview_allowed']=False
                    if not row['report_download_allowed']:
                        row['report_sha256'] = None
                    if (not incomplete and role in {'ADMIN','APPROVER'} and row['consent_status']=='AUTHORIZED'
                            and not row['fixture'] and not row['suppressed']):
                        if pair:
                            row['report_editions']={k:pair[k] for k in ('business','technical') if k=='business' or role=='ADMIN'}
                            row['report_download_allowed']=role=='ADMIN'
                            row['layout_preview_allowed']=False
                            if (role=='ADMIN' and row['stage']==BUSINESS_REVIEW_STAGE and row['status']=='COMPLETED'
                                    and pair['presentation_version']!=PRESENTATION_VERSION):
                                row['report_editions_create_allowed']=True
                            edition=pair['business']
                            item_review=c.execute(select(report_reviews).where(
                                report_reviews.c.report_id==edition['id'],report_reviews.c.document_sha256==edition['sha256'])
                                .order_by(report_reviews.c.reviewed_at.desc()).limit(1)).mappings().first()
                            edition['review_status']=item_review['decision'] if item_review else 'PENDING_REVIEW'
                            if (item_review and item_review['decision']=='APPROVED' and row['stage']==BUSINESS_REVIEW_STAGE
                                    and report_admission(c,row['id'],row['report_id']).get('admission_mode')=='ordinary'):
                                authorized=matching_report_delivery_authority(c,edition,row,{'recipient':row['recipient']},dict(item_review))
                                row['delivery_status']='AUTHORIZED_NOT_SCHEDULED' if authorized else 'AUTHORIZATION_REQUIRED'
                                edition['delivery_authority_available']=not authorized and role=='ADMIN'
                        elif role=='ADMIN' and row['stage']==BUSINESS_REVIEW_STAGE and row['status']=='COMPLETED':
                            row['report_editions_create_allowed']=True

                    if (not pair and not incomplete and row['review_status']=='APPROVED' and row['stage']==BUSINESS_REVIEW_STAGE
                            and row['consent_status']=='AUTHORIZED' and not row['suppressed']
                            and prior_version in EXPERIMENT_VERSIONS
                            and report_admission(c,row['id'],row['report_id']).get('admission_mode')=='ordinary'):
                        exact={'id':row['report_id'],'sha256':row['report_sha256']}
                        authorized=matching_report_delivery_authority(c,exact,row,{'recipient':row['recipient']},dict(latest))
                        row['delivery_status']='AUTHORIZED_NOT_SCHEDULED' if authorized else 'AUTHORIZATION_REQUIRED'
                        row['delivery_authority_available']=False
                for internal_field in ('consent_status','fixture','suppressed'):
                    row.pop(internal_field,None)
            return {'rows':rows}
    @app.post('/api/admin/research/{job_id}/business-report')
    async def run_business_report(job_id:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        from .worker import CONTROLLED_REPORT_VERSIONS,validated_case_ceiling
        if (not isinstance(body,dict) or set(body)-{'confirm_research','report_version','case_budget_ceiling_usd'}
                or body.get('confirm_research') is not True
                or ('report_version' in body and body['report_version'] not in CONTROLLED_REPORT_VERSIONS)):
            raise ValueError('Explicit confirmation is required to run one versioned research report')
        if 'case_budget_ceiling_usd' in body and body['case_budget_ceiling_usd'] is None:
            raise ValueError('Omit the case budget when not explicitly granting a ceiling')
        ceiling=validated_case_ceiling(body.get('report_version'),body.get('case_budget_ceiling_usd'))
        if not db.postgres:
            return JSONResponse({'error':'This action requires PostgreSQL durable worker locking'},503)
        from .worker import run_exact_business_report
        from .integrations import ConfigurationBlocked, OutcomeUncertain
        with db.worker_lock() as acquired:
            if not acquired:
                return JSONResponse({'error':'Another worker is active. Check the same job before retrying.'},409)
            try:
                result=await run_in_threadpool(run_exact_business_report,db,job_id,version=body.get('report_version'),
                                               case_budget_ceiling_usd=ceiling)
            except (ConfigurationBlocked,OutcomeUncertain) as exc:
                return JSONResponse({'error':str(exc)},409)
        return result

    @app.post('/api/admin/research/{job_id}/report-editions')
    async def create_split_reports(job_id:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from .worker import render_split_pair
        from .integrations import Engine, ConfigurationBlocked
        body=await request.json()
        expected=body.get('source_sha256') if isinstance(body,dict) else None
        if (not isinstance(body,dict) or set(body)!={'source_sha256','confirm_presentation_only'}
                or body.get('confirm_presentation_only') is not True or not isinstance(expected,str)
                or not re.fullmatch(r'[0-9a-f]{64}',expected)):
            raise ValueError('Confirm the exact source DOCX and presentation-only operation')
        with db.transaction() as c:
            ident=c.scalar(select(reports.c.id).where(reports.c.job_id==job_id,reports.c.is_active.is_(True),
                                                      reports.c.sha256==expected))
        if not ident:
            raise HTTPException(status_code=409,detail='The exact source report is no longer current')
        try:
            return await run_in_threadpool(render_split_pair,db,ident,expected_source_sha256=expected,engine=Engine)
        except ConfigurationBlocked as exc:
            raise HTTPException(status_code=409,detail=str(exc)) from exc

    @app.get('/api/report-editions/{ident}')
    def get_report_edition(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','APPROVER')
        from .report_editions import edition_record
        from .integrations import ConfigurationBlocked
        role=request.state.session.get('role')
        with db.transaction() as c:
            try:
                edition=edition_record(c,ident,require_current=role!='ADMIN')
            except ConfigurationBlocked as exc:
                raise HTTPException(status_code=409,detail=str(exc)) from exc
            if not edition or (edition['kind']=='technical' and role!='ADMIN'):
                raise LookupError('Report edition not found')
            report=edition['report']
            name='business-geo-report.docx' if edition['kind']=='business' else 'technical-research-report.docx'
            return Response(report['document'],media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                headers={'Content-Disposition':f'attachment; filename="{name}"','X-Report-SHA256':report['sha256'],
                         'Cache-Control':'private, no-store'})

    @app.post('/api/report-editions/{ident}/review')
    async def review_business_edition(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','APPROVER')
        from .report_editions import edition_record, edition_approval_issues
        from .integrations import ConfigurationBlocked
        body=await request.json()
        decision=body.get('decision') if isinstance(body,dict) else None
        expected=body.get('document_sha256') if isinstance(body,dict) else None
        if (decision not in {'APPROVED','CHANGES_REQUESTED'} or not isinstance(expected,str)
                or not re.fullmatch(r'[0-9a-f]{64}',expected)):
            raise ValueError('Supply a decision and the exact business DOCX hash')
        with db.transaction(serialized=True) as c:
            try:
                edition=edition_record(c,ident)
            except ConfigurationBlocked as exc:
                raise HTTPException(status_code=409,detail=str(exc)) from exc
            if not edition or edition['kind']!='business':
                raise LookupError('Business-facing report edition not found')
            report=edition['report']
            if not hmac.compare_digest(expected,report['sha256']):
                raise ValueError('The reviewed business DOCX does not match this edition')
            if issues:=edition_approval_issues(c,edition):
                raise PermissionError('This business edition cannot be reviewed: '+issues[0])
            review_id='review-'+uuid.uuid4().hex
            actor=request.state.session['email']
            c.execute(report_reviews.insert().values(id=review_id,report_id=ident,document_sha256=expected,
                decision=decision,reviewer_email=actor,reviewed_at=now(),note=str(body.get('note') or '')[:1000] or None))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='REPORT_'+decision,
                detail=dump({'sha256':expected,'reviewer':actor,'review_id':review_id,
                             'source_report_id':edition['source']['id']}),created_at=now()))
        return {'report_id':ident,'document_sha256':expected,'status':decision,'review_id':review_id}

    def report_record_quality(connection, report):
        from .worker import ROUTINE_VERSION, business_approval_issues
        job = dict(connection.execute(select(jobs).where(jobs.c.id==report['job_id'])).mappings().one())
        invitation = dict(connection.execute(select(invitations).where(
            invitations.c.id==job['invitation_id'])).mappings().one())
        if parse(job.get('result')).get('report_version')==ROUTINE_VERSION:
            return ('Only the separate business-facing edition can be approved.',)
        return business_approval_issues(dict(report), job, invitation)

    @app.get('/api/reports/{ident}')
    def report(ident:str, request:Request):
        # Edition bytes are served only via their dedicated permission and
        # source-integrity path, not this historical combined DOCX endpoint.
        if ident.startswith('edition-'):
            raise LookupError('Use the dedicated report edition download')
        from .report_editions import edition_pair_metadata
        with db.transaction() as c:
            if edition_pair_metadata(c,ident):
                auth.require_role(request.state.session,'ADMIN')
            r=c.execute(select(reports).where(reports.c.id==ident)).mappings().first()
            if not r:raise LookupError('Report not found')
            if (not r['is_active'] or report_record_quality(c,r)) and request.state.session.get('role')!='ADMIN':
                raise PermissionError('Incomplete and historical reports are available only to an administrator')
            return Response(r['document'],media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                headers={'Content-Disposition':f'attachment; filename="{ident}.docx"','X-Report-SHA256':r['sha256'] or ''})

    @app.get('/api/reports/{ident}/layout-preview')
    def report_layout_preview(ident:str,request:Request):
        """Render the exact evidence in a temporary file. Never adopt, approve or deliver it."""
        auth.require_role(request.state.session,'ADMIN')
        from tempfile import TemporaryDirectory
        from .worker import BUSINESS_REVIEW_STAGE, EXPERIMENT_LOCKED_VERSION, business_approval_issues
        from outreach_agent.reporting import generate_docx_report
        with db.transaction() as c:
            item=c.execute(select(reports).where(reports.c.id==ident,reports.c.is_active.is_(True))).mappings().first()
            if not item:
                raise HTTPException(status_code=404,detail='The active report was not found')
            job=dict(c.execute(select(jobs).where(jobs.c.id==item['job_id'])).mappings().one())
            invitation=dict(c.execute(select(invitations).where(
                invitations.c.id==job['invitation_id'])).mappings().one())
            candidate=c.execute(select(candidate_table.c.fixture,candidate_table.c.suppressed).where(
                candidate_table.c.id==invitation['candidate_id'])).one()
            result=parse(job.get('result'))
            already_approved=c.scalar(select(report_reviews.c.id).where(
                report_reviews.c.report_id==ident,report_reviews.c.decision=='APPROVED').limit(1))
            delivery=c.scalar(select(deliveries.c.id).where(deliveries.c.report_id==ident).limit(1))
            if (result.get('report_version')!=EXPERIMENT_LOCKED_VERSION or job['stage']!=BUSINESS_REVIEW_STAGE
                    or job['status']!='COMPLETED' or candidate.fixture or candidate.suppressed
                    or already_approved or delivery or business_approval_issues(dict(item), job, invitation)):
                raise HTTPException(status_code=409,detail='Only an active, eligible and unapproved source-locked report can be previewed')
            original_digest=item['sha256']
        template=Path(os.environ.get('OUTREACH_REPORT_TEMPLATE','templates/company_geo_analysis_report_template.docx'))
        if not template.is_file():
            raise HTTPException(status_code=503,detail='Report layout is unavailable')
        with TemporaryDirectory() as folder:
            content=generate_docx_report({**result,'report_review_only':True,'layout_preview_only':True},
                                         Path(folder)/'preview.docx',template).read_bytes()
        return Response(content,media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            headers={'Content-Disposition':'attachment; filename="report-layout-preview.docx"',
                     'Cache-Control':'private, no-store','X-Report-Preview-SHA256':hashlib.sha256(content).hexdigest(),
                     'X-Source-Report-SHA256':original_digest})

    @app.get('/api/reports/{ident}/review')
    def report_review(ident:str):
        if ident.startswith('edition-'):
            raise LookupError('Edition review is shown with the exact edition')
        with db.transaction() as c:
            report=c.execute(select(reports).where(reports.c.id==ident)).mappings().first()
            if not report:raise LookupError('Report not found')
            rows=c.execute(select(report_reviews).where(report_reviews.c.report_id==ident,
                report_reviews.c.document_sha256==report['sha256']).order_by(report_reviews.c.reviewed_at.desc())).mappings().all()
            latest=dict(rows[0]) if rows else None
            issues = report_record_quality(c,report) if report['is_active'] else ()
            status = ('ARCHIVED' if not report['is_active'] else 'INCOMPLETE_DRAFT' if issues
                else latest['decision'] if latest else 'PENDING_REVIEW')
            return {'report_id':ident,'document_sha256':report['sha256'],'status':status,
                'quality_issues':list(issues),'archived':not report['is_active'],'review':latest}

    @app.post('/api/reports/{ident}/review')
    async def review_report(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','APPROVER')
        body=await request.json();decision=body.get('decision');expected=str(body.get('document_sha256') or '')
        if decision not in {'APPROVED','CHANGES_REQUESTED'}:raise ValueError('Decision must be APPROVED or CHANGES_REQUESTED')
        with db.transaction(serialized=True) as c:
            report=c.execute(select(reports).where(reports.c.id==ident)).mappings().first()
            if not report:raise LookupError('Report not found')
            if not report['is_active']:raise PermissionError('Superseded report versions are read-only')
            actual=hashlib.sha256(report['document'] or b'').hexdigest()
            if not expected or not hmac.compare_digest(expected,actual) or not hmac.compare_digest(str(report['sha256'] or ''),actual):
                raise ValueError('The reviewed DOCX version changed; reload the report before reviewing')
            if decision=='APPROVED' and (issues := report_record_quality(c,report)):
                raise PermissionError('Incomplete draft cannot be approved: ' + issues[0])
            review_id='review-'+uuid.uuid4().hex
            c.execute(report_reviews.insert().values(id=review_id,report_id=ident,document_sha256=actual,decision=decision,
                reviewer_email=request.state.session['email'],reviewed_at=now(),note=str(body.get('note') or '')[:1000] or None))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='REPORT_'+decision,
                detail=json.dumps({'sha256':actual,'reviewer':request.state.session['email'],'review_id':review_id}),created_at=now()))
        return {'report_id':ident,'document_sha256':actual,'status':decision,'review_id':review_id}

    @app.post('/api/reports/{ident}/delivery-authorization')
    async def authorize_report_delivery(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        expected=body.get('document_sha256') if isinstance(body,dict) else None
        if (not isinstance(body,dict) or set(body)!={'document_sha256','confirm_delivery_authorization'}
                or body.get('confirm_delivery_authorization') is not True or not isinstance(expected,str)
                or not re.fullmatch(r'[0-9a-f]{64}',expected)):
            raise ValueError('Explicit separate authorization of the exact DOCX hash is required')
        from .worker import (BUSINESS_REVIEW_STAGE,EXPERIMENT_VERSIONS,business_approval_issues,
            report_admission,report_delivery_authority_id,matching_report_delivery_authority,_verified_research_submission)
        from .report_editions import edition_pair_metadata, edition_record, edition_approval_issues
        from .integrations import ConfigurationBlocked
        with db.transaction(serialized=True) as c:
            row=c.execute(select(reports).where(reports.c.id==ident)).mappings().first()
            if not row:raise LookupError('Report not found')
            report=dict(row)
            try:
                edition=edition_record(c,ident)
            except ConfigurationBlocked as exc:
                raise HTTPException(status_code=409,detail=str(exc)) from exc
            if edition:
                if edition['kind']!='business' or edition_approval_issues(c,edition):
                    raise PermissionError('Only an eligible business-facing edition can be authorized')
                source=edition['source']
            else:
                if not report['is_active'] or edition_pair_metadata(c,ident):
                    raise PermissionError('Use the current business-facing edition; technical and historical documents cannot be authorized')
                source=report
            if not hmac.compare_digest(expected,str(report['sha256'] or '')):
                raise PermissionError('Only the current exact DOCX can be authorized')
            job=dict(c.execute(select(jobs).where(jobs.c.id==report['job_id'])).mappings().one())
            invitation=dict(c.execute(select(invitations).where(invitations.c.id==job['invitation_id'])).mappings().one())
            admission=report_admission(c,job['id'],source['id'])
            if not edition and admission.get('report_version') in EXPERIMENT_VERSIONS:
                raise PermissionError('Create and approve the separate business-facing edition before authorizing delivery')
            if (job['stage']!=BUSINESS_REVIEW_STAGE or admission.get('admission_mode')!='ordinary'
                    or admission.get('report_version') not in EXPERIMENT_VERSIONS):
                raise PermissionError('Controlled and historical reports are not eligible for delivery authorization')
            submission=dict(c.execute(select(submissions).where(
                submissions.c.id==job['submission_id'])).mappings().one())
            suppressed=c.scalar(select(candidate_table.c.suppressed).where(candidate_table.c.id==invitation['candidate_id']))
            if (suppressed or submission['invitation_id']!=invitation['id']
                    or not _verified_research_submission(db,invitation,submission)):
                raise PermissionError('The business or current research authorization is not eligible')
            if issues:=business_approval_issues(source,job,invitation):
                raise PermissionError('Incomplete draft cannot be authorized: '+issues[0])
            row=c.execute(select(report_reviews).where(report_reviews.c.report_id==ident,
                report_reviews.c.document_sha256==expected).order_by(report_reviews.c.reviewed_at.desc()).limit(1)).mappings().first()
            if not row or row['decision']!='APPROVED':
                raise PermissionError('First obtain a distinct approval of this exact DOCX')
            review=dict(row)
            event=matching_report_delivery_authority(c,report,job,invitation,review)
            authority_id=report_delivery_authority_id(ident,review['id'])
            if event is None:
                detail={'report_id':ident,'document_sha256':expected,'review_id':review['id'],
                    'submission_id':job['submission_id'],'recipient':invitation['recipient'],
                    'authorized_by':request.state.session['email']}
                c.execute(events.insert().values(id=authority_id,entity_id=ident,event='REPORT_DELIVERY_AUTHORIZED',
                    detail=dump(detail),created_at=now()))
        # Authorization is a durable record only. No dispatch or stage change.
        return {'report_id':ident,'document_sha256':expected,'status':'AUTHORIZED_NOT_SCHEDULED',
                'authorization_id':authority_id}

    @app.get('/api/admin/users')
    def admin_list(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        with db.transaction() as c:
            return {'rows':[dict(r) for r in c.execute(select(admin_users.c.id,admin_users.c.email,admin_users.c.role,
                admin_users.c.status,admin_users.c.created_at).order_by(admin_users.c.email)).mappings()]}

    @app.post('/api/admin/invites')
    async def create_admin_invite(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json();email=str(body.get('email') or '').strip().lower();role=body.get('role')
        if not EMAIL_RE.fullmatch(email):raise ValueError('Enter a valid administrator email')
        if role not in {'ADMIN','APPROVER','OPERATOR'}:raise ValueError('Unsupported administrator role')
        if email==os.environ.get('OUTREACH_ADMIN_EMAIL','chen.yuxuan9@northeastern.edu').lower().strip():
            raise ValueError('The configured bootstrap administrator cannot be re-invited')
        token=secrets.token_urlsafe(32);invite_id='admin-invite-'+uuid.uuid4().hex
        with db.transaction(serialized=True) as c:
            if c.scalar(select(admin_users.c.id).where(admin_users.c.email==email)):raise ValueError('Administrator already exists')
            c.execute(admin_invites.insert().values(id=invite_id,email=email,role=role,token_hash=auth.digest(token),
                expires_at=(datetime.now(timezone.utc)+timedelta(hours=48)).isoformat(),
                invited_by=request.state.session['email'],accepted_at=None))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=invite_id,event='ADMIN_INVITE_CREATED',
                detail=json.dumps({'email':email,'role':role,'invited_by':request.state.session['email']},sort_keys=True),created_at=now()))
        # The bearer token is returned once for the operator to deliver over an
        # approved channel; this API never emails it or exposes it again.
        return {'invite_id':invite_id,'email':email,'role':role,'token':token,'expires_in_hours':48,
            'delivery':'MANUAL_HANDOFF_REQUIRED'}

    @app.post('/api/admin/invites/accept')
    async def accept_admin_invite(request:Request):
        body=await request.json();token=str(body.get('token') or '');password=str(body.get('password') or '')
        if len(password)<12 or len(password)>1024:raise ValueError('Password must contain 12 to 1024 characters')
        with db.transaction(serialized=True) as c:
            invite=c.execute(select(admin_invites).where(admin_invites.c.token_hash==auth.digest(token),
                admin_invites.c.accepted_at.is_(None),admin_invites.c.expires_at>now())).mappings().first()
            if not invite:raise PermissionError('Administrator invite is invalid or expired')
            if c.scalar(select(admin_users.c.id).where(admin_users.c.email==invite['email'])):raise ValueError('Administrator already exists')
            from argon2 import PasswordHasher
            c.execute(admin_users.insert().values(id='admin-'+uuid.uuid4().hex,email=invite['email'],
                password_hash=PasswordHasher().hash(password),role=invite['role'],status='ACTIVE',
                created_by=invite['invited_by'],created_at=now()))
            c.execute(admin_invites.update().where(admin_invites.c.id==invite['id']).values(accepted_at=now()))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=invite['id'],event='ADMIN_INVITE_ACCEPTED',
                detail=json.dumps({'email':invite['email'],'role':invite['role']},sort_keys=True),created_at=now()))
        return {'created':True,'email':invite['email'],'role':invite['role']}

    @app.get('/api/admin/email-templates')
    def list_email_templates(request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR','APPROVER')
        invitation_sender=os.environ.get('OUTREACH_INVITATION_SENDER','').strip()
        report_sender=os.environ.get('OUTREACH_REPORT_SENDER','').strip()
        graph_ready=all(os.environ.get(k) for k in ('OUTREACH_GRAPH_TENANT_ID','OUTREACH_GRAPH_CLIENT_ID','OUTREACH_GRAPH_CLIENT_SECRET'))
        senders=[]
        with db.transaction() as c:
            invitation_choices=_invitation_sender_choices(c)
            rows=[]
            for record in c.execute(select(email_templates).where(email_templates.c.active.is_(True))
                    .order_by(email_templates.c.version.desc())).mappings():
                row=dict(record);row.pop('version',None);row.pop('created_at',None);rows.append(row)
        active_invitation=next((r for r in rows if r['template_kind']=='INVITATION' and r['active']),None)
        effective_sender=(active_invitation or {}).get('sender') or request.state.session['email']
        effective_name=(active_invitation or {}).get('sender_name') or (os.environ.get('OUTREACH_INVITATION_SENDER_NAME','').strip() if effective_sender.casefold()==invitation_sender.casefold() else '') or os.environ.get('OUTREACH_RESEARCHER_NAME','').strip()
        for choice in invitation_choices:
            if choice['email'].casefold()==effective_sender.casefold() and effective_name:choice['display_name']=effective_name
        senders.extend(invitation_choices)
        if report_sender and graph_ready:
            senders.append({'kind':'REPORT','email':report_sender,'display_name':'','authorization':'Configured Microsoft Graph report sender',
                'identity_source':'REPORT_CONFIGURATION','selectable':True,'mailbox_delivery_authorized':True,'delivery_authorized':True,
                'delivery_status':'Configured Microsoft Graph report sender'})
        return {'rows':rows,'authorized_senders':senders,'sender_configuration':{'email':effective_sender,'full_name':effective_name,
            'mailbox_delivery_authorized':effective_sender.casefold() in _verified_invitation_senders(),
            'delivery_authorized':effective_sender.casefold() in _verified_invitation_senders()},
            'defaults':{'INVITATION':{'subject':__import__('outreach_v2.template',fromlist=['DEFAULT_INVITATION_SUBJECT']).DEFAULT_INVITATION_SUBJECT,
                'body':__import__('outreach_v2.template',fromlist=['DEFAULT_INVITATION_BODY']).DEFAULT_INVITATION_BODY,
                'sender':invitation_sender,'sender_name':os.environ.get('OUTREACH_INVITATION_SENDER_NAME',''),
                'reply_to':os.environ.get('OUTREACH_REPLY_TO',''),'researcher_name':os.environ.get('OUTREACH_RESEARCHER_NAME',''),
                'university_affiliation':os.environ.get('OUTREACH_UNIVERSITY_AFFILIATION','')},
                'REPORT':{'subject':'Your GEO website research report','body':'Thank you for participating in the GEO research study. Your evidence-based website optimization report is attached.',
                'sender':report_sender if graph_ready else '', 'sender_name':'','reply_to':'','researcher_name':os.environ.get('OUTREACH_RESEARCHER_NAME',''),
                'university_affiliation':os.environ.get('OUTREACH_UNIVERSITY_AFFILIATION','')}},'report_delivery_configured':bool(report_sender and graph_ready)}

    @app.get('/api/admin/email-templates/preview-samples')
    def list_email_template_preview_samples(request:Request):
        """Expose only existing owner-controlled fixtures with saved invitation snapshots."""
        auth.require_role(request.state.session,'ADMIN','OPERATOR','APPROVER')
        from .owner_test_fixtures import OWNER_TEST_FIXTURES
        samples=[]
        # Keep the owner-controlled preview limited to the GeoAIResume test site.
        preferred=('geoairesume-owner-test-v1',)
        for ident in preferred:
            if ident not in OWNER_TEST_FIXTURES:continue
            try:
                saved=service.saved_owner_fixture_invitation(db,ident)
                candidate=service.detail(db,ident)
            except LookupError:
                continue
            samples.append({'candidate_id':ident,'sample_name':candidate['name'],
                'recipient':saved['recipient'],
                'company_name':saved['company_name'],'website':saved['website'],
                'reference':saved['reference'],'form_url':saved['form_url']})
        return {'samples':samples,'selected_sample_id':samples[0]['candidate_id'] if samples else None}

    @app.post('/api/admin/email-templates')
    async def save_email_template(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json();sender_only=bool(body.get('sender_only'));subject=str(body.get('subject') or '');content=str(body.get('body') or '')
        sender=str(body.get('sender') or '').strip()
        kind=str(body.get('kind') or 'REPORT').strip().upper()
        if kind not in {'REPORT','INVITATION'}:raise ValueError('Template kind must be REPORT or INVITATION')
        if sender_only:
            if kind!='INVITATION':raise ValueError('Sender-only save applies to invitation mail')
            with db.transaction() as c:
                active=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',email_templates.c.active.is_(True))).mappings().first()
                base=dict(active) if active else {}
            if not base:
                from .template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
                base={'subject':DEFAULT_INVITATION_SUBJECT,'body':DEFAULT_INVITATION_BODY,'reply_to':os.environ.get('OUTREACH_REPLY_TO',''),
                    'researcher_name':os.environ.get('OUTREACH_RESEARCHER_NAME',''),'university_affiliation':os.environ.get('OUTREACH_UNIVERSITY_AFFILIATION','')}
            sender_name=str(body.get('sender_name') or '').strip()
            if not sender_name:raise ValueError('Enter the sender’s full name as well as the From email address')
            from .template import validate_invitation_template
            validate_invitation_template(base['subject'],base['body'],sender=sender,sender_name=sender_name,reply_to=base.get('reply_to'),
                researcher_name=base.get('researcher_name'),university_affiliation=base.get('university_affiliation'))
            with db.transaction(serialized=True) as c:
                if not _invitation_sender_allowed(c,sender):raise ValueError('Invitation sender must be the configured sender or an ACTIVE ADMIN identity')
                configured_sender=os.environ.get('OUTREACH_INVITATION_SENDER','').strip()
                configured_name=os.environ.get('OUTREACH_INVITATION_SENDER_NAME','').strip()
                if sender.casefold()==configured_sender.casefold() and configured_name and sender_name.casefold()!=configured_name.casefold():
                    raise ValueError('Sender full name must match the configured researcher identity')
                if active:
                    ident,version=active['id'],active['version']
                    c.execute(email_templates.update().where(email_templates.c.id==ident).values(sender=sender,
                        sender_name=sender_name,created_by=request.state.session['email']))
                else:
                    ident='email-template-'+uuid.uuid4().hex
                    version=(c.scalar(select(func.max(email_templates.c.version)).where(email_templates.c.template_kind=='INVITATION')) or 0)+1
                    c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION').values(active=False))
                    c.execute(email_templates.insert().values(id=ident,version=version,subject=base['subject'],body=base['body'],sender=sender,
                        sender_name=sender_name,active=True,created_by=request.state.session['email'],created_at=now(),template_kind='INVITATION',
                        reply_to=base.get('reply_to'),researcher_name=base.get('researcher_name'),university_affiliation=base.get('university_affiliation')))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='INVITATION_SENDER_CONFIGURATION_SAVED',
                    detail=json.dumps({'sender':sender,'sender_name':sender_name,'created_by':request.state.session['email']},sort_keys=True),created_at=now()))
            return {'id':ident,'kind':'INVITATION','active':True,'sender':sender,'sender_name':sender_name,
                'mailbox_delivery_authorized':sender.casefold() in _verified_invitation_senders(),
                'delivery_authorized':sender.casefold() in _verified_invitation_senders()}
        reply_to=str(body.get('reply_to') or '').strip()
        sender_name=str(body.get('sender_name') or '').strip()
        researcher_name=str(body.get('researcher_name') or '').strip()
        affiliation=str(body.get('university_affiliation') or '').strip()
        if kind=='INVITATION':
            from .template import validate_invitation_template
            validate_invitation_template(subject,content,sender=sender,sender_name=sender_name,reply_to=reply_to,
                researcher_name=researcher_name,university_affiliation=affiliation)
            configured_sender=os.environ.get('OUTREACH_INVITATION_SENDER','').strip()
            with db.transaction() as c:
                if not _invitation_sender_allowed(c,sender):
                    raise ValueError('Invitation sender must be the configured sender or an ACTIVE ADMIN identity')
                delivery_authorized=sender.casefold() in _verified_invitation_senders()
            configured_sender_name=os.environ.get('OUTREACH_INVITATION_SENDER_NAME','').strip()
            if sender.casefold()==configured_sender.casefold() and configured_sender_name and sender_name.casefold()!=configured_sender_name.casefold():
                raise ValueError('Invitation sender display name must match the configured researcher identity')
        else:
            from .template import validate_report_template
            validate_report_template(subject,content,sender=sender,reply_to=reply_to,sender_name=sender_name)
            configured_sender=os.environ.get('OUTREACH_REPORT_SENDER','').strip()
            if not configured_sender or not all(os.environ.get(k) for k in ('OUTREACH_GRAPH_TENANT_ID','OUTREACH_GRAPH_CLIENT_ID','OUTREACH_GRAPH_CLIENT_SECRET')) or sender.lower()!=configured_sender.lower():
                raise ValueError('Template sender must match the authorized report mailbox')
            if sender_name and len(sender_name)>120:raise ValueError('Report sender display name is too long')
        with db.transaction(serialized=True) as c:
            if kind=='INVITATION' and not _invitation_sender_allowed(c,sender):
                raise ValueError('Invitation sender is no longer an ACTIVE authorized template identity')
            active=c.execute(select(email_templates).where(email_templates.c.template_kind==kind,
                email_templates.c.active.is_(True)).order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
            if active:
                ident,version=active['id'],active['version']
                c.execute(email_templates.update().where(email_templates.c.id==ident).values(subject=subject,body=content,
                    sender=sender or None,sender_name=sender_name or None,reply_to=reply_to or None,
                    researcher_name=researcher_name or None,university_affiliation=affiliation or None,
                    created_by=request.state.session['email']))
                c.execute(email_templates.update().where(email_templates.c.template_kind==kind,
                    email_templates.c.id!=ident,email_templates.c.active.is_(True)).values(active=False))
            else:
                version=(c.scalar(select(func.max(email_templates.c.version)).where(email_templates.c.template_kind==kind)) or 0)+1
                ident='email-template-'+uuid.uuid4().hex
                c.execute(email_templates.update().where(email_templates.c.template_kind==kind).values(active=False))
                c.execute(email_templates.insert().values(id=ident,version=version,subject=subject,body=content,sender=sender or None,
                    sender_name=sender_name or None,active=True,created_by=request.state.session['email'],created_at=now(),template_kind=kind,
                    reply_to=reply_to or None,researcher_name=researcher_name or None,university_affiliation=affiliation or None))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='EMAIL_TEMPLATE_SAVED',
                detail=json.dumps({'kind':kind,'actor':request.state.session['email']},sort_keys=True),created_at=now()))
        return {'id':ident,'kind':kind,'active':True,
            'sender_configured':bool(configured_sender and sender.lower()==configured_sender.lower()),
            'mailbox_delivery_authorized':delivery_authorized if kind=='INVITATION' else True,
            'delivery_authorized':delivery_authorized if kind=='INVITATION' else True}

    @app.post('/api/admin/email-templates/{ident}/preview')
    async def preview_email_template(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','APPROVER','OPERATOR')
        body=await request.json()
        with db.transaction() as c:
            template=c.execute(select(email_templates).where(email_templates.c.id==ident)).mappings().first()
            if not template:raise LookupError('Email template version not found')
            questionnaire=c.execute(select(questionnaires).where(questionnaires.c.active.is_(True)).order_by(questionnaires.c.version.desc()).limit(1)).mappings().first()
            invitation_choices=_invitation_sender_choices(c) if template['template_kind']=='INVITATION' else []
        # Preview the current editor draft with the same serializer used by real
        # invitations. These request values are never persisted or turned into
        # invitation records.
        subject_template=str(body.get('subject',template['subject']) or '')
        body_template=str(body.get('body',template['body']) or '')
        from .template import render_template,render_invitation_body
        sample=None
        if body.get('sample_id'):
            from .owner_test_fixtures import OWNER_TEST_FIXTURES
            if template['template_kind']!='INVITATION' or body['sample_id'] not in OWNER_TEST_FIXTURES:
                raise ValueError('Preview samples are limited to existing owner-controlled invitation fixtures')
            saved=service.saved_owner_fixture_invitation(db,str(body['sample_id']))
            candidate=service.detail(db,str(body['sample_id']))
            sample={'candidate_id':str(body['sample_id']),'sample_name':candidate['name'],
                'recipient':saved['recipient'],
                'company_name':saved['company_name'],'website':saved['website'],
                'reference':saved['reference'],'form_url':saved['form_url']}
        if template['template_kind']=='INVITATION':
            company=str((sample or {}).get('company_name') or body.get('company_name') or 'Example business')
            form=questionnaire['form_url'] if questionnaire else (os.environ.get('GEO_RESEARCH_FORM_URL') or FORM_VIEW_URL)
            fields=json.loads(questionnaire['field_map']) if questionnaire else {}
            form_url=((sample or {}).get('form_url') or __import__('outreach_agent.google_forms_integration',fromlist=['prefilled_form_url']).prefilled_form_url(
                'PREVIEW-NOT-SENDABLE',form_url=form,entry_id=fields.get('invitation_reference_entry_id') or INVITATION_REFERENCE_ENTRY))
            sender=str(body.get('sender',template['sender']) or '').strip()
            selected_identity=next((choice for choice in invitation_choices
                if choice['email'].casefold()==sender.casefold()),None)
            # Resolve the display name from the same authorized record as the
            # selected address. A client-supplied or template-default name can
            # belong to a different mailbox, so it is never used for From.
            sender_name=str((selected_identity or {}).get('display_name') or '').strip()
            reply_to=str(body.get('reply_to',template.get('reply_to') or '') or '').strip()
            researcher_name=str(body.get('researcher_name',template.get('researcher_name') or '') or '').strip()
            affiliation=str(body.get('university_affiliation',template.get('university_affiliation') or '') or '').strip()
            with db.transaction() as c:
                if not _invitation_sender_allowed(c,sender):
                    raise ValueError('Preview sender must be the configured sender or an ACTIVE ADMIN identity')
            values={
                'company_name':company,
                'observation':'','form_url':form_url,'reference':(sample or {}).get('reference') or 'PREVIEW-NOT-SENDABLE',
                'researcher_name':researcher_name,'university_affiliation':affiliation,
                'reply_to':reply_to,'sender_name':sender_name}
            from .template import validate_invitation_template
            validate_invitation_template(subject_template,body_template,sender=sender,
                # The validator requires a non-empty identity field even when
                # this fixed professor template does not render sender_name.
                # Use the address only for validation; keep the rendered value
                # empty when the selected identity has no verified name.
                sender_name=values['sender_name'] or sender,
                reply_to=values['reply_to'],researcher_name=values['researcher_name'],university_affiliation=values['university_affiliation'])
        else:
            company=str(body.get('company_name') or 'Example business')
            values={'company_name':company,'recipient':str(body.get('recipient') or 'recipient@example.invalid'),
                'report_name':'GEO research report','researcher_name':template['researcher_name'] or '',
                'university_affiliation':template['university_affiliation'] or '',
                'reply_to':template['reply_to'] or '','sender_name':template.get('sender_name') or ''}
            from .template import validate_report_template
            validate_report_template(subject_template,body_template,sender=template['sender'] or '',
                reply_to=template['reply_to'] or '',sender_name=template.get('sender_name') or '')
        rendered_sample=({'candidate_id':sample['candidate_id'],'sample_name':sample['sample_name'],
            'recipient':sample['recipient'],'company_name':sample['company_name'],'form_url':sample['form_url'],
            'reference':sample['reference']} if sample else None)
        return {'id':ident,'kind':template['template_kind'],'status':'REVIEW_PREVIEW_NOT_SENT',
            'subject':render_template(subject_template,values),'body':(render_invitation_body(body_template,values) if template['template_kind']=='INVITATION'
                else render_template(body_template,values)),
            'sample':rendered_sample,
            'sender':sender if template['template_kind']=='INVITATION' else template['sender'],
            'sender_name':values.get('sender_name') if template['template_kind']=='INVITATION' else template.get('sender_name'),
            'reply_to':values.get('reply_to') if template['template_kind']=='INVITATION' else template['reply_to'],
            'questionnaire_url':values.get('form_url'),'reference':values.get('reference') if template['template_kind']=='INVITATION' else None,
            'mailbox_delivery_authorized':next((choice['mailbox_delivery_authorized'] for choice in invitation_choices
                if choice['email'].casefold()==str(sender if template['template_kind']=='INVITATION' else template['sender'] or '').casefold()),False) if template['template_kind']=='INVITATION' else True,
            'delivery_authorized':next((choice['delivery_authorized'] for choice in invitation_choices
                if choice['email'].casefold()==str(sender if template['template_kind']=='INVITATION' else template['sender'] or '').casefold()),False) if template['template_kind']=='INVITATION' else True,
            'delivery_status':next((choice['delivery_status'] for choice in invitation_choices
                if choice['email'].casefold()==str(sender if template['template_kind']=='INVITATION' else template['sender'] or '').casefold()),'Sender is not currently selectable') if template['template_kind']=='INVITATION' else 'Report delivery configuration is unchanged',
            'sent':False,'persisted_invitation':False}

    @app.get('/api/admin/questionnaires')
    def list_questionnaires(request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR','APPROVER')
        with db.transaction() as c:return {'rows':[dict(r) for r in c.execute(select(questionnaires).order_by(questionnaires.c.version.desc())).mappings()]}

    @app.post('/api/admin/questionnaires')
    async def save_questionnaire(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json();url=str(body.get('form_url') or '').strip();mapping=body.get('field_map')
        if not url.startswith('https://docs.google.com/forms/') or not isinstance(mapping,dict):
            raise ValueError('Use an existing Google Form URL and a field mapping object')
        existing_form=os.environ.get('GEO_RESEARCH_FORM_URL') or FORM_VIEW_URL
        existing_entry=os.environ.get('GEO_RESEARCH_FORM_ENTRY_ID') or INVITATION_REFERENCE_ENTRY
        if url.rstrip('/')!=existing_form.rstrip('/'):
            raise ValueError('Only the currently configured existing Google Form can be versioned')
        if set(mapping)-{'invitation_reference_entry_id'} or mapping.get('invitation_reference_entry_id',existing_entry)!=existing_entry:
            raise ValueError('Questionnaire mapping must preserve the existing invitation reference field')
        with db.transaction(serialized=True) as c:
            version=(c.scalar(select(func.max(questionnaires.c.version))) or 0)+1
            c.execute(questionnaires.update().values(active=False));ident='questionnaire-'+uuid.uuid4().hex
            c.execute(questionnaires.insert().values(id=ident,version=version,form_url=url,field_map=json.dumps(mapping,sort_keys=True),
                active=True,created_by=request.state.session['email'],created_at=now()))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='QUESTIONNAIRE_MAPPING_VERSION_CREATED',
                detail=json.dumps({'version':version,'created_by':request.state.session['email']},sort_keys=True),created_at=now()))
        return {'id':ident,'version':version,'active':True}

    @app.get('/api/settings')
    def settings(request:Request):
        from .worker import BUSINESS_ROUTINE_RESEARCH_STAGE, ROUTINE_VERSION
        with db.transaction() as c:
            run=c.execute(select(worker_runs).order_by(worker_runs.c.started_at.desc()).limit(1)).mappings().first()
            routine_statuses={}
            if request.state.session.get('role')=='ADMIN':
                for stage, status, count in c.execute(select(jobs.c.stage,jobs.c.status,func.count()).where(or_(
                    jobs.c.stage==BUSINESS_ROUTINE_RESEARCH_STAGE,
                    jobs.c.engine_job_id.endswith(':'+ROUTINE_VERSION,autoescape=True),
                )).group_by(jobs.c.stage,jobs.c.status)):
                    routine_statuses[f'{stage} / {status}']=count
        return {'business_queue_runner':getattr(app.state,'business_worker_runner_status','NOT_STARTED'),
            'routine_research_version':ROUTINE_VERSION,
            **({'routine_research_counts':routine_statuses} if request.state.session.get('role')=='ADMIN' else {}),
            'administrator':os.environ.get('OUTREACH_ADMIN_EMAIL','chen.yuxuan9@northeastern.edu'),
            'sheets_configured':bool(os.environ.get('GEO_RESEARCH_SERVICE_ACCOUNT_JSON_B64') or os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')),
            'engine_url':os.environ.get('GEO_ENGINE_API_URL'),
            'engine_configured':bool(os.environ.get('GEO_ENGINE_HANDOFF_TOKEN')),
            'report_sender':os.environ.get('OUTREACH_REPORT_SENDER'),
            'researcher_identity_configured':all(os.environ.get(k) for k in ['OUTREACH_RESEARCHER_NAME','OUTREACH_UNIVERSITY_AFFILIATION','OUTREACH_REPLY_TO']),
            'researcher_name':os.environ.get('OUTREACH_RESEARCHER_NAME'),
            'university_affiliation':os.environ.get('OUTREACH_UNIVERSITY_AFFILIATION'),
            'reply_to':os.environ.get('OUTREACH_REPLY_TO'),
            'report_delivery_configured':all(os.environ.get(k) for k in ['OUTREACH_REPORT_SENDER','OUTREACH_GRAPH_TENANT_ID','OUTREACH_GRAPH_CLIENT_ID','OUTREACH_GRAPH_CLIENT_SECRET']),
            'last_worker_run':dict(run) if run else None}
    @app.post('/api/internal/worker-tick')
    async def scheduled_worker_tick(request:Request):
        expected=os.environ.get('OUTREACH_WORKER_TOKEN','')
        supplied=request.headers.get('authorization','')
        if len(expected)<32 or not hmac.compare_digest(supplied,'Bearer '+expected):
            raise HTTPException(status_code=401,detail='Worker authentication required')
        if not db.postgres:
            raise HTTPException(status_code=503,detail='Scheduled worker requires PostgreSQL durable locking')
        try:
            if int(request.headers.get('content-length','0'))>1024:
                raise HTTPException(status_code=413,detail='Worker request is too large')
            raw=bytearray()
            async for chunk in request.stream():
                if len(raw)+len(chunk)>1024:
                    raise HTTPException(status_code=413,detail='Worker request is too large')
                raw.extend(chunk)
            body=json.loads(raw or b'{}')
        except json.JSONDecodeError:
            raise HTTPException(status_code=400,detail='Invalid worker request')
        if not isinstance(body,dict) or set(body)-{'max_jobs','response_id','response_reference','job_id','idempotency_key','stage','force_report_regeneration','report_version','mode'}:
            raise HTTPException(status_code=400,detail='Invalid worker request')
        max_jobs=body.get('max_jobs',1)
        if type(max_jobs) is not int:
            raise HTTPException(status_code=400,detail='Invalid worker limit')
        response_selector=bool(body.get('response_id') or body.get('response_reference'))
        job_selector=bool(body.get('job_id') or body.get('idempotency_key'))
        force_regeneration=body.get('force_report_regeneration',False)
        if type(force_regeneration) is not bool:
            raise HTTPException(status_code=400,detail='Report regeneration selector must be boolean')
        business_queue=(body.get('mode')=='business_queue' or body=={'max_jobs':1})
        if business_queue and (max_jobs!=1 or set(body)-{'mode','max_jobs'}):
            raise HTTPException(status_code=400,detail='Business queue accepts only one job per invocation')
        if business_queue and os.getenv('OUTREACH_BUSINESS_WORKER_ENABLED','false').lower()!='true':
            return {'status':'DISABLED','invocation_status':'DISABLED','processed_stages':0,
                    'reason':'Business queue is not enabled on this service'}
        if not business_queue and ('mode' in body or response_selector==job_selector):
            raise HTTPException(status_code=400,detail='Select the business queue, one response, or one exact job')
        if response_selector and (max_jobs!=0 or body.get('stage') or body.get('job_id') or body.get('idempotency_key')):
            raise HTTPException(status_code=400,detail='Response ingestion must be isolated with max_jobs=0')
        if job_selector and (max_jobs!=1 or not body.get('job_id') or not body.get('idempotency_key') or body.get('stage') not in {'RESEARCH','REPORT'}):
            raise HTTPException(status_code=400,detail='Exact-job mode requires matching ID/key, stage, and max_jobs=1')
        if force_regeneration and (not job_selector or body.get('stage')!='REPORT' or max_jobs!=1):
            raise HTTPException(status_code=400,detail='Forced regeneration requires exact-job REPORT mode')
        report_version=body.get('report_version')
        from .worker import BUSINESS_REPORT_VERSIONS,EXPERIMENT_FOLLOWUP_PARENTS,ROUTINE_VERSION
        if 'report_version' in body and (report_version not in BUSINESS_REPORT_VERSIONS
                or report_version==ROUTINE_VERSION or report_version in EXPERIMENT_FOLLOWUP_PARENTS or not force_regeneration):
            raise HTTPException(status_code=400,detail='Business report adoption requires exact forced REPORT mode; use administrator review for the experiment follow-up')
        if max_jobs not in {0,1}:
            raise HTTPException(status_code=400,detail='Only one exact response or one exact job is allowed')
        from .worker import tick
        with db.worker_lock() as acquired:
            if not acquired:
                raise HTTPException(status_code=409,detail='A worker invocation is already running')
            # The durable tick performs bounded network and database I/O. Keep
            # it off the ASGI event loop so health checks and other requests can
            # continue while a batch is running.
            result=await run_in_threadpool(tick,db,max_jobs=max_jobs,
                response_id=body.get('response_id'),response_reference=body.get('response_reference'),
                job_id=body.get('job_id'),idempotency_key=body.get('idempotency_key'),stage=body.get('stage'),
                force_report_regeneration=force_regeneration,report_version=report_version,business_queue=business_queue)
        return result
    @app.post('/api/internal/invitation-generation-tick')
    async def invitation_generation_tick(request:Request):
        expected=os.environ.get('OUTREACH_WORKER_TOKEN','')
        supplied=request.headers.get('authorization','')
        if len(expected)<32 or not hmac.compare_digest(supplied,'Bearer '+expected):
            raise HTTPException(status_code=401,detail='Worker authentication required')
        if os.environ.get('OUTREACH_INVITATION_GENERATION_ENABLED','false').strip().casefold() not in {'1','true','yes','on'}:
            return {'status':'DISABLED','processed_chunks':0,'reason':'Durable invitation generation worker is disabled'}
        if not db.postgres:
            raise HTTPException(status_code=503,detail='Invitation generation worker requires PostgreSQL locking')
        try:
            if int(request.headers.get('content-length','0'))>64:
                raise HTTPException(status_code=413,detail='Worker request is too large')
            raw=bytearray()
            async for chunk in request.stream():
                if len(raw)+len(chunk)>64:
                    raise HTTPException(status_code=413,detail='Worker request is too large')
                raw.extend(chunk)
            body=json.loads(raw or b'{}')
        except json.JSONDecodeError:
            raise HTTPException(status_code=400,detail='Invalid worker request')
        if body not in ({},None):
            raise HTTPException(status_code=400,detail='Invitation generation tick accepts no request fields')
        from .invitation_generation import tick as generation_tick
        with db.worker_lock() as acquired:
            if not acquired:
                raise HTTPException(status_code=409,detail='A worker invocation is already running')
            return await run_in_threadpool(generation_tick,db)
    return app
