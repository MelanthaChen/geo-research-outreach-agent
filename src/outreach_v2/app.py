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
from sqlalchemy import select,func,exists,bindparam
from starlette.concurrency import run_in_threadpool
from .db import (Database,batches,invitations,jobs,reports,deliveries,worker_runs,events,now,
    admin_users,admin_invites,email_templates,questionnaires,report_reviews,invitation_corrections,
    personalization_authorizations,personalization_attempts,personalization_campaigns,candidates as candidate_table,
    contacts as contact_table,
    invitation_generation_batches,invitation_generation_items)
from . import auth,service
from .consent import record_owner_identity_binding
from .migrate import dump
from outreach_agent.google_forms_integration import FORM_VIEW_URL,INVITATION_REFERENCE_ENTRY

STATIC=Path(__file__).parent/'static'
COOKIE='outreach_v2_session';CSRF='outreach_v2_csrf'
EMAIL_RE=re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
logger=logging.getLogger(__name__)
HISTORICAL_CAMPAIGN_ID='screened-v2-a429c6055896ef7a'
HISTORICAL_AUTHORIZATION_ID='personalization-auth-3deb7a626ac14f67bd7d31a060c6e4e6'
HISTORICAL_EXECUTION_MANIFEST_SHA256='ff3bee5be6fe8370b5484eb4472e8a9d3d88be721b180d2eb2038599dcb7c0c1'
HISTORICAL_SCHEDULER_TRIGGER_NAME='outreach-historical-screening-recovery'

def _existing_100_manifest_ids(connection):
    """Return members of intact persisted 100-ID grants without changing them."""
    members=set()
    for grant in connection.execute(select(personalization_authorizations.c.candidate_ids,
            personalization_authorizations.c.candidate_ids_sha256)).mappings():
        try: ids=json.loads(grant['candidate_ids'])
        except (TypeError,ValueError): continue
        encoded=json.dumps(ids,separators=(',',':'))
        if len(ids)==100 and len(set(ids))==100 and hashlib.sha256(encoded.encode()).hexdigest()==grant['candidate_ids_sha256']:
            members.update(ids)
    return members

def _persisted_replacement_manifest(connection):
    """Load only the separately audited, immutable 50-ID replacement manifest."""
    from .personalization_batch import REPLACEMENT_MANIFEST_EVENT_ID,REPLACEMENT_MANIFEST_SHA256,hashlib_ids
    detail=connection.execute(select(events.c.detail).where(
        events.c.id==REPLACEMENT_MANIFEST_EVENT_ID,
        events.c.event=='PERSONALIZATION_REPLACEMENT_COHORT_MANIFEST_CREATED')).scalar_one_or_none()
    try: payload=json.loads(detail or '{}')
    except (TypeError,ValueError): payload={}
    ids=payload.get('candidate_ids')
    if (payload.get('manifest_sha256')!=REPLACEMENT_MANIFEST_SHA256
            or payload.get('candidate_count')!=50
            or payload.get('kind_breakdown')!={'company':40,'hotel':10}
            or not isinstance(ids,list) or len(ids)!=50 or len(set(ids))!=50
            or hashlib_ids(ids)!=REPLACEMENT_MANIFEST_SHA256):
        raise ValueError('The persisted 50-candidate replacement manifest failed its integrity check')
    return ids

def _normalized_identity(value):
    value=unicodedata.normalize('NFKD',str(value or '')).encode('ascii','ignore').decode().casefold()
    return re.sub(r'[^a-z0-9]+','',value)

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
    identities=[(configured,'CONFIGURED_INVITATION_SENDER'),*((email,'ACTIVE_ADMIN') for email in admins)]
    fallback_admin=os.environ.get('OUTREACH_ADMIN_EMAIL','chen.yuxuan9@northeastern.edu').strip()
    if fallback_admin and fallback_admin.casefold() not in {str(email).casefold() for email in admins}:
        identities.append((fallback_admin,'ACTIVE_ADMIN'))
    for address,source in identities:
        address=str(address or '').strip();key=address.casefold()
        if not address or key in seen:continue
        seen.add(key);delivery_authorized=key in verified
        if delivery_authorized:status='Verified mailbox configured for invitation delivery'
        elif source=='CONFIGURED_INVITATION_SENDER':status='Configured Outlook identity; mailbox sending permission is not verified'
        else:status='ADMIN identity only; not configured for actual delivery'
        choices.append({'kind':'INVITATION','email':address,
            'display_name':configured_name if key==configured.casefold() else '',
            'identity_source':source,'selectable':True,'delivery_authorized':delivery_authorized,
            'delivery_status':status,'authorization':status})
    return choices

def _invitation_sender_allowed(connection,sender):
    target=str(sender or '').strip().casefold()
    return any(choice['email'].casefold()==target for choice in _invitation_sender_choices(connection))

def _persisted_final_fill_manifest(connection):
    from .personalization_batch import FINAL_FILL_CANDIDATE_IDS,hashlib_ids
    ids=list(FINAL_FILL_CANDIDATE_IDS)
    digest=hashlib_ids(ids)
    event_id=f'final-fill-{digest}:manifest'
    detail=connection.execute(select(events.c.detail).where(
        events.c.id==event_id,events.c.event=='PERSONALIZATION_FINAL_FILL_COHORT_MANIFEST_CREATED'
    )).scalar_one_or_none()
    if not detail:
        return None
    try: payload=json.loads(detail)
    except (TypeError,ValueError): payload={}
    if (payload.get('scope')!='FINAL_FILL_10' or payload.get('candidate_ids')!=ids
        or payload.get('manifest_sha256')!=digest or payload.get('candidate_count')!=10
        or payload.get('kind_breakdown')!={'company':5,'hotel':5}
        or len(payload.get('qualifications',[]))!=10):
        raise ValueError('The final-fill manifest failed its immutable integrity check')
    return payload

def _historical_screening_campaign_state(db):
    from .personalization_batch import _manifest,progress
    from .screening_campaign import (OPEN_ENDED_BUDGET,execution_scope,load_original_screen,
        terminal_summary)
    with db.transaction() as c:
        source=load_original_screen(c)
        scope=execution_scope(c,source['candidate_ids'])
        campaign=c.execute(select(personalization_campaigns).where(
            personalization_campaigns.c.source_manifest_sha256==source['manifest_sha256'])).mappings().first()
        grant=None
        if campaign and campaign['authorization_id']:
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==campaign['authorization_id'])).mappings().first()
        if campaign and not grant:
            raise ValueError('The frozen historical campaign is missing its linked authorization record')
        if campaign:
            ids=json.loads(campaign['execution_candidate_ids'])
            if ids!=scope['candidate_ids']:
                # Once frozen, eligibility/exclusions are immutable. A later
                # suppression or invitation is enforced by the live selector
                # and reported separately; it must not rewrite this manifest.
                ids=json.loads(campaign['execution_candidate_ids'])
        else:
            ids=scope['candidate_ids']
    summary=terminal_summary(db,source['candidate_ids'],ids)
    if campaign and grant:
        current=progress(db,grant,ids)
        state={**current,**summary}
        state['authorization_status']=grant['status']
        state['authorization_id']=grant['id']
        state['approved_by']=grant['approved_by']
        state['approved_at']=grant['approved_at']
        state['campaign_id']=campaign['id']
        with db.transaction() as c:
            paid=c.execute(select(personalization_attempts.c.status,
                personalization_attempts.c.actual_cost_usd,personalization_attempts.c.reserved_usd).where(
                    personalization_attempts.c.candidate_id.in_(source['candidate_ids']),
                    personalization_attempts.c.created_at>=campaign['created_at'])).all()
        incremental_cost=Decimal('0');incremental_reserved=Decimal('0')
        for item in paid:
            incremental_cost+=Decimal(str(item.actual_cost_usd or 0))
            if item.status in {'UNKNOWN_SPEND','RESERVED'}:
                incremental_reserved+=max(Decimal(str(item.actual_cost_usd or 0)),Decimal(str(item.reserved_usd or 0)))
        state['campaign_provider_attempts']=len(paid)
        state['campaign_actual_cost_usd']=str(incremental_cost)
        state['campaign_unresolved_reserved_usd']=str(incremental_reserved)
    else:
        state={**summary,'status':'NOT_STARTED','authorization_status':'NOT_AUTHORIZED',
            'authorization_id':None,'campaign_id':None,'processed':summary['semantic_pass']+summary['semantic_fail'],
            'provider_attempts':0,'campaign_provider_attempts':0,'campaign_actual_cost_usd':'0',
            'campaign_unresolved_reserved_usd':'0','runner_active':False,'execution_state':'NOT_STARTED',
            'last_checkpoint_at':None,'last_checkpoint':None,'heartbeat_at':None,'heartbeat':None,
            'next_retry_at':None,'approved_by':None,'approved_at':None}
    state.update({'source_job_id':source['job_id'],'source_run_version':source['run_version'],
        'source_status':source['status'],'source_candidate_count':source['candidate_count'],
        'source_kind_breakdown':source['kind_breakdown'],'kind_breakdown':source['kind_breakdown'],
        'source_manifest_sha256':source['manifest_sha256'],
        'execution_candidate_count':len(ids),'execution_manifest_sha256':scope['candidate_ids_sha256'] if not campaign else campaign['execution_candidate_ids_sha256'],
        'excluded_reason_counts':scope['excluded_reason_counts'] if not campaign else json.loads(campaign['criteria_json']).get('excluded_reason_counts',scope['excluded_reason_counts']),
        'criteria':source['criteria'],'budget_mode':'OPEN_ENDED','total_budget_cap_usd':'OPEN_ENDED',
        'per_candidate_cap_usd':'0.05','per_run_cap_usd':'0.25','max_candidates_per_run':5,
        'invitations_created':0,'emails_sent':0})
    return state

def _capture_final_fill_manifest(db):
    """Re-check exact identities, deduplication, first-party evidence and persist one immutable manifest."""
    from .personalization_batch import FINAL_FILL_CANDIDATE_IDS,hashlib_ids
    from .personalization import _sample,fetch_page
    from .template import same_site
    ids=list(FINAL_FILL_CANDIDATE_IDS);digest=hashlib_ids(ids)
    event_id=f'final-fill-{digest}:manifest'
    with db.transaction() as c:
        existing=_persisted_final_fill_manifest(c)
        if existing:return existing
        rows=c.execute(select(candidate_table).where(candidate_table.c.id.in_(ids))).mappings().all()
        by_id={row['id']:dict(row) for row in rows}
        if set(by_id)!=set(ids):raise ValueError('The exact final-fill selection contains a missing Neon candidate')
        if _existing_100_manifest_ids(c).intersection(ids):raise ValueError('A final-fill candidate overlaps the immutable original 100-ID cohort')
        replacement=_persisted_replacement_manifest(c)
        if set(replacement).intersection(ids):raise ValueError('A final-fill candidate overlaps the immutable 50-ID replacement cohort')
        authorized_ids=set()
        for raw in c.execute(select(personalization_authorizations.c.candidate_ids)).scalars():
            try: authorized_ids.update(json.loads(raw))
            except (TypeError,ValueError):continue
        if authorized_ids.intersection(ids):raise ValueError('A final-fill candidate already belongs to a prior personalization authorization')
        passes=c.execute(select(candidate_table.c.name,candidate_table.c.domain,candidate_table.c.website).where(
            candidate_table.c.personalization_analysis_version=='semantic-openai-v1',
            candidate_table.c.personalization_quality_status=='PASS')).mappings().all()
        passed_names={_normalized_identity(row['name']) for row in passes}
        passed_domains={_normalized_identity(row['domain'] or urlparse(row['website'] or '').hostname) for row in passes}
        names=[];domains=[]
        for ident in ids:
            row=by_id[ident]
            if (row['kind'] not in {'company','hotel'} or row['fixture'] or row['suppressed']
                or row['website_status']!='VERIFIED' or row['qualification'] not in {'ELIGIBLE','QUALIFIED'}
                or not row['website'] or not row['domain']):
                raise ValueError(f'Candidate {ident} no longer meets verified, eligible, unsuppressed company/hotel criteria')
            n=_normalized_identity(row['name']);d=_normalized_identity(row['domain'] or urlparse(row['website']).hostname)
            if not n or not d or n in names or d in domains or n in passed_names or d in passed_domains:
                raise ValueError(f'Candidate {ident} duplicates a normalized name or domain in the saved PASS records or final-fill set')
            names.append(n);domains.append(d)
            if c.scalar(select(func.count()).select_from(invitations).where(invitations.c.candidate_id==ident)):
                raise ValueError(f'Candidate {ident} has existing invitation/contact history')
            if c.scalar(select(func.count()).select_from(personalization_attempts).where(personalization_attempts.c.candidate_id==ident)):
                raise ValueError(f'Candidate {ident} has a prior provider attempt; it cannot enter the final-fill manifest')
            if c.scalar(select(func.count()).select_from(candidate_table).where(
                candidate_table.c.id==ident,candidate_table.c.personalization_analysis_version=='semantic-openai-v1',
                candidate_table.c.personalization_quality_status=='PASS')):
                raise ValueError(f'Candidate {ident} already has a semantic PASS')
            stamp=now()
            if ((row['personalization_retry_after'] and row['personalization_retry_after']>stamp)
                or (row['personalization_lease_until'] and row['personalization_lease_until']>stamp)):
                raise ValueError(f'Candidate {ident} has a future retry restriction or active lease')
    qualifications=[]
    offering=re.compile(r'\b(product|service|offer|shop|store|restaurant|coffee|bakery|repair|refurbish|bike|theatre|theater|concert|show|ticket|playhouse|room|guest|hotel|inn|lodging|dining|menu|accommodation|spa|massage|fitness|event|wedding|yurt|breakfast|art|jewelry|clothing|gift|experience|tour|manufacturer|platform|transport|video|system|solution|catering|retreat|stay)\b',re.I)
    for ident in ids:
        row=by_id[ident]
        try:
            sample=_sample(fetch_page,row['website'],now(),name=row['name'])
        except Exception as exc:
            raise ValueError(f'First-party website acquisition failed for {row["name"]} ({ident}): {type(exc).__name__}') from exc
        profile=sample.get('evidence_profile') or {}
        pages=profile.get('pages') or []
        facts=profile.get('facts') or []
        source_urls=list(dict.fromkeys(str(x) for x in (sample.get('evidence') or {}).get('sampled_urls',[]) if x))
        if not pages or not source_urls or any(not same_site(row['website'],url) for url in source_urls):
            raise ValueError(f'First-party site identity or same-domain verification failed for {row["name"]} ({ident})')
        host_parts=(urlparse(row['website']).hostname or '').lower().removeprefix('www.').split('.')
        domain_brand=_normalized_identity(host_parts[0] if host_parts else '')
        stopwords={'the','and','inc','llc','ltd','corp','corporation','company','co','hotel','inn','resort','restaurant','systems','services'}
        name_tokens=[_normalized_identity(token) for token in re.findall(r'[A-Za-z0-9]+',row['name'])]
        name_tokens=[token for token in name_tokens if len(token)>=3 and token not in stopwords]
        page_text=' '.join([*(p.get('title','') for p in pages),*(f.get('statement','') for f in facts)])
        page_key=_normalized_identity(page_text)
        if not ((domain_brand and domain_brand in page_key) or any(token in page_key for token in name_tokens)):
            raise ValueError(f'Fresh first-party content no longer identifies {row["name"]} on its verified domain')
        cited=[]
        for fact in facts:
            statement=' '.join(str(fact.get('statement') or '').split())
            urls=[str(u) for u in fact.get('source_urls',[]) if same_site(row['website'],str(u))]
            if len(statement)>=40 and urls:
                cited.append({'evidence_id':fact.get('id'),'statement':statement[:900],
                    'source_url':urls[0],'source_title':str(fact.get('source_title') or '')[:300]})
        usable=[fact for fact in cited if offering.search(fact['statement'])]
        if len(cited)<2 or not usable:
            raise ValueError(f'Insufficient first-party offering evidence for {row["name"]} ({ident})')
        qualifications.append({'candidate_id':ident,'name':row['name'],'kind':row['kind'],
            'normalized_name':_normalized_identity(row['name']),'official_domain':row['domain'],
            'normalized_domain':_normalized_identity(row['domain']),'official_website':row['website'],
            'website_identity_status_before_crawl':row['website_status'],'qualification':row['qualification'],
            'dedup_checks':{'prior_100_or_50_manifest':False,'prior_authorization':False,
                'semantic_pass_name_or_domain':False,'existing_invitation':False,'existing_provider_attempt':False,
                'suppressed':False,'fixture':False},
            'source_urls':source_urls,'page_titles':[str(p.get('title') or '')[:300] for p in pages],
            'evidence_ids':[fact['evidence_id'] for fact in cited],
            'evidence_facts':cited[:12],'supported_offering_fact_ids':[fact['evidence_id'] for fact in usable[:8]],
            'selection_provenance':'Existing Neon candidate pool; verified website, eligible qualification, no suppression, prior invitation, prior provider attempt, existing authorization, PASS name/domain duplicate, fixture, retry restriction, or active lease; selected from pre-crawled bounded first-party evidence.'})
    kinds={'company':sum(1 for row in by_id.values() if row['kind']=='company'),
           'hotel':sum(1 for row in by_id.values() if row['kind']=='hotel')}
    if kinds!={'company':5,'hotel':5}:raise ValueError('Final-fill selection must remain exactly five companies and five hotels')
    payload={'scope':'FINAL_FILL_10','candidate_ids':ids,'candidate_count':10,
        'manifest_sha256':digest,'kind_breakdown':kinds,'acquisition_source':'EXISTING_NEON_POOL',
        'analysis_version':'semantic-openai-v1','created_at':now(),'qualifications':qualifications}
    with db.transaction(serialized=True) as c:
        existing=_persisted_final_fill_manifest(c)
        if existing:return existing
        c.execute(events.insert().values(id=event_id,entity_id=event_id,
            event='PERSONALIZATION_FINAL_FILL_COHORT_MANIFEST_CREATED',
            detail=json.dumps(payload,sort_keys=True,separators=(',',':')),created_at=payload['created_at']))
    return payload

def create_app(database=None):
    db=database or Database()
    @asynccontextmanager
    async def lifespan(app):
        app.state.invitation_generation_runner_status='DISABLED'
        app.state.invitation_generation_runner_task=None
        app.state.contact_discovery_runner_status='DISABLED'
        app.state.contact_discovery_runner_task=None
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
            for prefix in ('invitation_generation_runner','contact_discovery_runner'):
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
            if path.startswith('/api/') and path not in {'/api/auth/login','/api/auth/session','/api/internal/worker-tick','/api/internal/invitation-generation-tick','/api/internal/personalization-batch-tick','/api/internal/historical-screening-recovery-tick','/api/admin/invites/accept'}:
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
        sender_identity={'email':request.state.session['email'],
            'full_name':(os.environ.get('OUTREACH_INVITATION_SENDER_NAME','').strip()
                if request.state.session['email'].casefold()==os.environ.get('OUTREACH_INVITATION_SENDER','').strip().casefold()
                else '') or os.environ.get('OUTREACH_RESEARCHER_NAME','').strip()}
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
                        if row.state in {'INVITATION_DRAFT','INVITATION_PENDING_REVIEW','INVITATION_EXPORTED'} and (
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
                    ('INVITATION_DRAFT','INVITATION_PENDING_REVIEW','INVITATION_EXPORTED'))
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
        stamp=now();actor=request.state.session['email'];downloaded_sha=hashlib.sha256(payload).hexdigest()
        with db.transaction(serialized=True) as c:
            current=c.execute(select(batches).where(batches.c.id==ident)).mappings().first()
            if (not current or current['discarded_at'] or current['pilot_review_status']!='APPROVED'
                    or current['pilot_review_sha256']!=approved_sha
                    or hashlib.sha256(current['package'] or b'').hexdigest()!=approved_sha):
                raise PermissionError('Approved invitation package changed while preparing the download; refresh and try again')
            c.execute(batches.update().where(batches.c.id==ident).values(
                first_downloaded_at=current['first_downloaded_at'] or stamp,last_downloaded_at=stamp,
                last_downloaded_by=actor,download_count=(current['download_count'] or 0)+1))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='INVITATION_PACKAGE_DOWNLOADED',
                detail=dump({'actor':actor,'package_sha256':approved_sha,'downloaded_package_sha256':downloaded_sha,
                    'compatibility_split':compatibility_split,'downloaded_at':stamp}),created_at=stamp))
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
                invitations.c.personalization,invitations.c.generated_at,invitations.c.template_version,
                invitations.c.form_url,invitations.c.sender_email,invitations.c.send_status,invitations.c.manual_sent_at,
                invitations.c.manual_sent_by,invitations.c.manual_send_note,invitations.c.provider_message_id,
                invitations.c.exported_at,candidate_table.c.personalization_quality_status,
                candidate_table.c.personalization_quality_errors,batches.c.first_downloaded_at,
                batches.c.download_count,batches.c.discarded_at,batches.c.discarded_by,
                service.invitation_state_expression().label('lifecycle_status')).select_from(invitations.join(candidate_table,
                candidate_table.c.id==invitations.c.candidate_id).join(batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.batch_id==ident)
                .order_by(invitations.c.company_name,invitations.c.id).limit(page_size).offset((page-1)*page_size)).mappings().all()
            items=[]
            for row in rows:
                item=dict(row);state=item.pop('lifecycle_status');item.update(service.invitation_status_payload(item,item,state=state));item['personalization']=json.loads(item.get('personalization') or '{}')
                item['personalization_quality_errors']=json.loads(item.get('personalization_quality_errors') or '[]')
                items.append(item)
            excluded=json.loads(batch['excluded'] or '[]')
            return {'batch_id':ident,'status':batch['pilot_review_status'],'package_sha256':hashlib.sha256(batch['package'] or b'').hexdigest(),
                'excluded':excluded,'excluded_count':service.recipient_exclusion_count(excluded),'invitations':items,
                'page':page,'page_size':page_size,'invitation_total':int(invitation_total),
                'has_more':page*page_size<invitation_total,
                'download_available':batch['pilot_review_status']=='APPROVED' and not batch['discarded_at'],
                'first_downloaded_at':batch['first_downloaded_at'],'last_downloaded_at':batch['last_downloaded_at'],
                'last_downloaded_by':batch['last_downloaded_by'],
                'download_count':batch['download_count'],'discarded_at':batch['discarded_at'],
                'discarded_by':batch['discarded_by'],'discard_reason':batch['discard_reason'],
                'send_status':service.batch_invitation_state_summary(c,ident)}
    @app.get('/api/batches/{ident}/invitations')
    def batch_invitations(ident:str,request:Request,page:int=1,page_size:int=50):
        """Paginated batch rows omit subject and body; previews load those fields on demand."""
        auth.require_role(request.state.session,'ADMIN','APPROVER','OPERATOR')
        if page<1 or page_size<1 or page_size>100:raise ValueError('Invitation pagination must use page >= 1 and page_size from 1 to 100')
        with db.transaction() as c:
            batch=c.execute(select(batches.c.id,batches.c.pilot_review_status,batches.c.discarded_at,
                batches.c.first_downloaded_at,batches.c.download_count).where(batches.c.id==ident)).mappings().first()
            if not batch:raise LookupError('Batch not found')
            total=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==ident)) or 0
            rows=c.execute(select(invitations.c.id,invitations.c.candidate_id,invitations.c.company_name,
                invitations.c.recipient,invitations.c.website,invitations.c.reference,invitations.c.personalization,
                invitations.c.form_url,invitations.c.sender_email,invitations.c.send_status,invitations.c.manual_sent_at,
                invitations.c.manual_sent_by,invitations.c.manual_send_note,invitations.c.provider_message_id,
                invitations.c.exported_at,candidate_table.c.personalization_quality_status,
                candidate_table.c.personalization_quality_errors,
                service.invitation_state_expression().label('lifecycle_status')).select_from(invitations.join(
                candidate_table,candidate_table.c.id==invitations.c.candidate_id).join(
                batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.batch_id==ident)
                .order_by(invitations.c.company_name,invitations.c.id).limit(page_size).offset((page-1)*page_size)).mappings().all()
            items=[]
            for row in rows:
                item=dict(row);state=item.pop('lifecycle_status')
                item['personalization']=json.loads(item.get('personalization') or '{}')
                item['personalization_quality_errors']=json.loads(item.get('personalization_quality_errors') or '[]')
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
        from .template import VERSION as DEFAULT_TEMPLATE_VERSION, is_generic_invitation_template, render
        with db.transaction(serialized=True) as c:
            batch=c.execute(select(batches).where(batches.c.id==ident)).mappings().first()
            if not batch:raise LookupError('Batch not found')
            if batch['pilot_review_status'] not in {'PENDING_REVIEW','BLOCKED_INCOMPLETE','NOT_REQUIRED'}:raise ValueError('Batch is not awaiting review')
            digest=hashlib.sha256(batch['package'] or b'').hexdigest()
            if not provided or not hmac.compare_digest(provided,digest):raise ValueError('Approval must match the current complete package SHA-256')
            rows=c.execute(select(invitations.c.id,invitations.c.candidate_id,invitations.c.recipient,
                invitations.c.website,invitations.c.personalization,invitations.c.company_name,
                invitations.c.subject,invitations.c.body,invitations.c.form_url,invitations.c.reference,
                invitations.c.template_version,invitations.c.sender_name,invitations.c.sender_email,
                invitations.c.reply_to,invitations.c.researcher_name,invitations.c.university_affiliation,
                *[column.label('candidate__'+column.name) for column in candidate_table.c]).select_from(invitations.join(candidate_table,
                candidate_table.c.id==invitations.c.candidate_id)).where(invitations.c.batch_id==ident)).all()
            if not rows:raise ValueError('Empty invitation batch cannot be approved')
            templates={}
            for row in rows:
                candidate={column.name:getattr(row,'candidate__'+column.name) for column in candidate_table.c}
                personalization=json.loads(row.personalization or '{}')
                template_version=row.template_version or DEFAULT_TEMPLATE_VERSION
                if template_version not in templates:
                    if template_version==DEFAULT_TEMPLATE_VERSION:
                        from .template import DEFAULT_INVITATION_BODY, DEFAULT_INVITATION_SUBJECT
                        template={'subject':DEFAULT_INVITATION_SUBJECT,'body':DEFAULT_INVITATION_BODY}
                    else:
                        match=re.fullmatch(r'invitation-template-v(\d+)',template_version)
                        saved=(c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
                            email_templates.c.version==int(match.group(1)))).mappings().first() if match else None)
                        if not saved:
                            raise ValueError(f'Invitation template version {template_version} is unavailable; approval is blocked until its historical template is restored')
                        template=dict(saved)
                    templates[template_version]=template
                template=templates[template_version]
                generic=is_generic_invitation_template(template)
                if not generic:
                    synthetic=service.validate_invitation_personalization(c,candidate,personalization,row.recipient)
                    if candidate.get('personalization_quality_status')!='PASS' and not synthetic:
                        raise ValueError('Every invitation must pass the current personalization quality gate')
                expected_subject,expected_body=render(row.company_name,row.website,personalization,row.form_url,
                    row.reference,record=candidate,template_config=template,identity={
                        'sender':row.sender_email,'sender_name':row.sender_name,'reply_to':row.reply_to,
                        'researcher_name':row.researcher_name,'university_affiliation':row.university_affiliation})
                if row.subject!=expected_subject or row.body!=expected_body:
                    raise ValueError('An invitation no longer matches its saved template and substitutions; refresh the reviewed package before approval')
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
                eligible_states=('INVITATION_DRAFT','INVITATION_PENDING_REVIEW','INVITATION_EXPORTED')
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
            active_states={'INVITATION_DRAFT','INVITATION_PENDING_REVIEW','INVITATION_EXPORTED'}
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
            query=select(invitations,batches.c.first_downloaded_at,batches.c.download_count,batches.c.discarded_at,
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
    @app.get('/api/research')
    def research(page:int=1):
        with db.transaction() as c:
            query=select(*[x for x in jobs.c if x.name!='result'],invitations.c.company_name,invitations.c.recipient,
                reports.c.id.label('report_id'),reports.c.sha256.label('report_sha256'),deliveries.c.status.label('delivery_status'),
                deliveries.c.provider_message_id).join(invitations).outerjoin(reports,
                    (reports.c.job_id==jobs.c.id)&reports.c.is_active.is_(True)).outerjoin(deliveries,deliveries.c.report_id==reports.c.id)
            rows=[dict(r) for r in c.execute(query.order_by(jobs.c.created_at.desc()).limit(50).offset((max(page,1)-1)*50)).mappings()]
            for row in rows:
                latest=c.execute(select(report_reviews.c.decision,report_reviews.c.reviewer_email,report_reviews.c.reviewed_at)
                    .where(report_reviews.c.report_id==row['report_id'],report_reviews.c.document_sha256==row['report_sha256'])
                    .order_by(report_reviews.c.reviewed_at.desc()).limit(1)).mappings().first() if row['report_id'] else None
                row['review_status']=latest['decision'] if latest else ('PENDING_REVIEW' if row['report_id'] else None)
                row['reviewer_email']=latest['reviewer_email'] if latest else None
            return {'rows':rows}
    @app.get('/api/reports/{ident}')
    def report(ident:str):
        with db.transaction() as c:r=c.execute(select(reports).where(reports.c.id==ident)).mappings().first()
        if not r:raise LookupError('Report not found')
        return Response(r['document'],media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',headers={'Content-Disposition':f'attachment; filename="{ident}.docx"','X-Report-SHA256':r['sha256'] or ''})

    @app.get('/api/reports/{ident}/review')
    def report_review(ident:str):
        with db.transaction() as c:
            report=c.execute(select(reports.c.id,reports.c.sha256,reports.c.is_active).where(reports.c.id==ident)).mappings().first()
            if not report:raise LookupError('Report not found')
            rows=c.execute(select(report_reviews).where(report_reviews.c.report_id==ident,
                report_reviews.c.document_sha256==report['sha256']).order_by(report_reviews.c.reviewed_at.desc())).mappings().all()
            latest=dict(rows[0]) if rows else None
            return {'report_id':ident,'document_sha256':report['sha256'],
                'status':latest['decision'] if latest else ('PENDING_REVIEW' if report['is_active'] else 'ARCHIVED'),
                'archived':not report['is_active'],'review':latest}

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
            review_id='review-'+uuid.uuid4().hex
            c.execute(report_reviews.insert().values(id=review_id,report_id=ident,document_sha256=actual,decision=decision,
                reviewer_email=request.state.session['email'],reviewed_at=now(),note=str(body.get('note') or '')[:1000] or None))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='REPORT_'+decision,
                detail=json.dumps({'sha256':actual,'reviewer':request.state.session['email'],'review_id':review_id}),created_at=now()))
        return {'report_id':ident,'document_sha256':actual,'status':decision,'review_id':review_id}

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
            rows=[dict(r) for r in c.execute(select(email_templates).order_by(email_templates.c.version.desc())).mappings()]
        active_invitation=next((r for r in rows if r['template_kind']=='INVITATION' and r['active']),None)
        effective_sender=(active_invitation or {}).get('sender') or request.state.session['email']
        effective_name=(active_invitation or {}).get('sender_name') or (os.environ.get('OUTREACH_INVITATION_SENDER_NAME','').strip() if effective_sender.casefold()==invitation_sender.casefold() else '') or os.environ.get('OUTREACH_RESEARCHER_NAME','').strip()
        for choice in invitation_choices:
            if choice['email'].casefold()==effective_sender.casefold() and effective_name:choice['display_name']=effective_name
        senders.extend(invitation_choices)
        if report_sender and graph_ready:
            senders.append({'kind':'REPORT','email':report_sender,'display_name':'','authorization':'Configured Microsoft Graph report sender',
                'identity_source':'REPORT_CONFIGURATION','selectable':True,'delivery_authorized':True,
                'delivery_status':'Configured Microsoft Graph report sender'})
        return {'rows':rows,'authorized_senders':senders,'sender_configuration':{'email':effective_sender,'full_name':effective_name,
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
            personalization=candidate.get('personalization') or {}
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
                version=(c.scalar(select(func.max(email_templates.c.version)).where(email_templates.c.template_kind=='INVITATION')) or 0)+1
                ident='email-template-'+uuid.uuid4().hex
                c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION').values(active=False))
                c.execute(email_templates.insert().values(id=ident,version=version,subject=base['subject'],body=base['body'],sender=sender,
                    sender_name=sender_name or None,active=True,created_by=request.state.session['email'],created_at=now(),template_kind='INVITATION',
                    reply_to=base.get('reply_to'),researcher_name=base.get('researcher_name'),university_affiliation=base.get('university_affiliation')))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='INVITATION_SENDER_CONFIGURATION_SAVED',
                    detail=json.dumps({'sender':sender,'sender_name':sender_name,'created_by':request.state.session['email']},sort_keys=True),created_at=now()))
            return {'id':ident,'version':version,'kind':'INVITATION','active':True,'sender':sender,'sender_name':sender_name,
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
            version=(c.scalar(select(func.max(email_templates.c.version)).where(email_templates.c.template_kind==kind)) or 0)+1
            ident='email-template-'+uuid.uuid4().hex
            c.execute(email_templates.update().where(email_templates.c.template_kind==kind).values(active=False))
            c.execute(email_templates.insert().values(id=ident,version=version,subject=subject,body=content,sender=sender or None,sender_name=sender_name or None,
                active=True,created_by=request.state.session['email'],created_at=now(),template_kind=kind,
                reply_to=reply_to or None,researcher_name=researcher_name or None,university_affiliation=affiliation or None))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='EMAIL_TEMPLATE_VERSION_ACTIVATED',
                detail=json.dumps({'kind':kind,'version':version,'created_by':request.state.session['email']},sort_keys=True),created_at=now()))
        return {'id':ident,'version':version,'kind':kind,'active':True,
            'sender_configured':bool(configured_sender and sender.lower()==configured_sender.lower()),
            'delivery_authorized':delivery_authorized if kind=='INVITATION' else True}

    @app.post('/api/admin/email-templates/{ident}/activate')
    async def activate_email_template(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        with db.transaction(serialized=True) as c:
            row=c.execute(select(email_templates).where(email_templates.c.id==ident)).mappings().first()
            if not row:raise LookupError('Email template version not found')
            if row['template_kind']=='INVITATION':
                if not _invitation_sender_allowed(c,row['sender']):
                    raise ValueError('This sender is no longer the configured sender or an ACTIVE ADMIN identity')
                from .template import validate_invitation_template
                validate_invitation_template(row['subject'],row['body'],sender=row['sender'],sender_name=row.get('sender_name'),
                    reply_to=row['reply_to'],researcher_name=row['researcher_name'],university_affiliation=row['university_affiliation'])
            else:
                from .template import validate_report_template
                validate_report_template(row['subject'],row['body'],sender=row['sender'] or '',
                    reply_to=row['reply_to'] or '',sender_name=row.get('sender_name') or '')
            c.execute(email_templates.update().where(email_templates.c.template_kind==row['template_kind']).values(active=False))
            c.execute(email_templates.update().where(email_templates.c.id==ident).values(active=True))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='EMAIL_TEMPLATE_ACTIVATED',
                detail=json.dumps({'kind':row['template_kind'],'version':row['version'],'actor':request.state.session['email']},sort_keys=True),created_at=now()))
        return {'id':ident,'kind':row['template_kind'],'version':row['version'],'active':True}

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
        from .template import render_template
        sample=None
        if body.get('sample_id'):
            from .owner_test_fixtures import OWNER_TEST_FIXTURES
            if template['template_kind']!='INVITATION' or body['sample_id'] not in OWNER_TEST_FIXTURES:
                raise ValueError('Preview samples are limited to existing owner-controlled invitation fixtures')
            saved=service.saved_owner_fixture_invitation(db,str(body['sample_id']))
            candidate=service.detail(db,str(body['sample_id']))
            personalization=candidate.get('personalization') or {}
            recipient_copy=personalization.get('recipient_copy') or {}
            sample={'candidate_id':str(body['sample_id']),'sample_name':candidate['name'],
                'recipient':saved['recipient'],
                'company_name':saved['company_name'],'website':saved['website'],
                'reference':saved['reference'],'form_url':saved['form_url'],
                'personalization':personalization,'recipient_copy':recipient_copy}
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
            recipient_name=(sample or {}).get('recipient_name') if sample else body.get('recipient_name')
            personalization=(sample or {}).get('personalization') or {}
            recipient_copy=(sample or {}).get('recipient_copy') or {}
            values={'label':'',
                'company_name':company,'website':str((sample or {}).get('website') or body.get('website') or 'https://example.invalid'),
                'business_summary':str(recipient_copy.get('business_summary') or body.get('business_summary') or '[Not available in sample record]' if sample else body.get('business_summary') or '[Business summary placeholder]'),
                'distinctive_detail':str(recipient_copy.get('distinctive_detail') or body.get('distinctive_detail') or '[Not available in sample record]' if sample else body.get('distinctive_detail') or '[Distinctive detail placeholder]'),
                'research_relevance':str(recipient_copy.get('research_relevance') or body.get('research_relevance') or '[Not available in sample record]' if sample else body.get('research_relevance') or '[Research relevance placeholder]'),
                'observation':'','form_url':form_url,'reference':(sample or {}).get('reference') or 'PREVIEW-NOT-SENDABLE',
                'researcher_name':researcher_name,'university_affiliation':affiliation,
                'reply_to':reply_to,'sender_name':sender_name}
            if 'recipient_name' in re.findall(r'\{\{([a-z][a-z0-9_]*)\}\}',subject_template+'\n'+body_template):
                values['recipient_name']=str((personalization.get('recipient_name') if sample else None)
                    or recipient_name or ('Business representative' if sample else 'Alex Morgan'))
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
        if sample and 'recipient_name' in re.findall(r'\{\{([a-z][a-z0-9_]*)\}\}',subject_template+'\n'+body_template):
            rendered_sample['recipient_name']=personalization.get('recipient_name')
        return {'id':ident,'version':template['version'],'kind':template['template_kind'],'status':'REVIEW_PREVIEW_NOT_SENT',
            'subject':render_template(subject_template,values),'body':render_template(body_template,values),
            'sample':rendered_sample,
            'sender':sender if template['template_kind']=='INVITATION' else template['sender'],
            'sender_name':values.get('sender_name') if template['template_kind']=='INVITATION' else template.get('sender_name'),
            'reply_to':values.get('reply_to') if template['template_kind']=='INVITATION' else template['reply_to'],
            'questionnaire_url':values.get('form_url'),'reference':values.get('reference') if template['template_kind']=='INVITATION' else None,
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

    @app.post('/api/admin/invitations/{ident}/corrections')
    async def correct_invitation(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN','OPERATOR')
        body=await request.json()
        result=service.create_invitation_correction(db,ident,request.state.session['email'],
            attest_not_sent=body.get('attest_not_sent'))
        return result

    @app.post('/api/admin/invitation-corrections/{ident}/approve')
    async def approve_invitation_correction(ident:str,request:Request):
        auth.require_role(request.state.session,'APPROVER')
        body=await request.json()
        result=service.approve_invitation_correction(db,ident,request.state.session['email'],body.get('sha256'))
        return Response(result['package'],media_type='application/zip',headers={
            'Content-Disposition':f'attachment; filename="invitation-correction-v{result["version"]}.zip"',
            'X-Correction-Id':result['id'],'X-Correction-SHA256':result['sha256']})
    @app.get('/api/settings')
    def settings():
        with db.transaction() as c:run=c.execute(select(worker_runs).order_by(worker_runs.c.started_at.desc()).limit(1)).mappings().first()
        return {'administrator':os.environ.get('OUTREACH_ADMIN_EMAIL','chen.yuxuan9@northeastern.edu'),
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
    @app.post('/api/admin/personalization/run')
    async def admin_personalization_run(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        raise ValueError('Direct personalization execution is disabled; an approved persisted budget authorization is required')
    @app.post('/api/admin/personalization/authorizations')
    async def create_personalization_authorization(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        try: body=await request.json()
        except Exception: raise ValueError('Invalid personalization authorization')
        if not isinstance(body,dict) or set(body)!={'candidate_ids','total_budget_usd'} or not isinstance(body['candidate_ids'],list):
            raise ValueError('Provide exact candidate_ids and total_budget_usd')
        ids=list(dict.fromkeys(str(x).strip() for x in body['candidate_ids'] if str(x).strip()))
        if len(ids)!=len(body['candidate_ids']): raise ValueError('Candidate authorization IDs must be non-empty and unique')
        if len(ids) not in {1,10,50,100}: raise ValueError('Authorization must name one pilot candidate, the exact 10-candidate final-fill manifest, the exact 50-candidate replacement manifest, or the existing 100-candidate cohort')
        from decimal import Decimal,InvalidOperation
        try: amount=Decimal(str(body['total_budget_usd']))
        except (InvalidOperation,TypeError): raise ValueError('Budget must be a decimal USD amount')
        one_candidate=len(ids)==1
        final_fill_cohort=len(ids)==10
        replacement_cohort=len(ids)==50
        if not amount.is_finite() or (one_candidate and not Decimal('0')<amount<=Decimal('0.05')) or (final_fill_cohort and amount!=Decimal('0.50')) or (replacement_cohort and amount!=Decimal('2.50')) or (len(ids)==100 and not Decimal('0.25')<amount<=Decimal('5.00')):
            raise ValueError('One-candidate authorization is limited to $0.05, the exact 10-candidate final-fill cohort to $0.50, the exact 50-candidate replacement cohort to $2.50, and the existing 100-candidate cohort to $5.00')
        with db.transaction() as c:
            if final_fill_cohort:
                manifest=_persisted_final_fill_manifest(c)
                if not manifest or ids!=manifest['candidate_ids']:
                    raise ValueError('A 10-candidate authorization must match the exact persisted final-fill manifest and order')
            if replacement_cohort and ids!=_persisted_replacement_manifest(c):
                raise ValueError('A 50-candidate authorization must match the exact persisted replacement manifest and order')
            rows=c.execute(select(candidate_table.c.id).where(candidate_table.c.id.in_(ids),
                candidate_table.c.fixture.is_(False),candidate_table.c.suppressed.is_(False),
                candidate_table.c.website_status=='VERIFIED',candidate_table.c.qualification.in_(['ELIGIBLE','QUALIFIED']),
                candidate_table.c.kind.in_(['company','hotel']))).scalars().all()
            if set(rows)!=set(ids): raise ValueError('Every authorized ID must be an existing, unsuppressed, verified eligible company or hotel')
            if c.scalar(select(func.count()).select_from(invitations).where(invitations.c.candidate_id.in_(ids))):
                raise ValueError('Candidates with existing invitations cannot enter a personalization grant')
            if replacement_cohort:
                attempts=c.execute(select(personalization_attempts.c.status).where(
                    personalization_attempts.c.candidate_id.in_(ids))).scalars().all()
                if any(status in {'UNKNOWN_SPEND','RESERVED'} for status in attempts):
                    raise ValueError('Replacement candidates with unresolved provider spend or open reservations cannot be authorized')
                pass_count=c.scalar(select(func.count()).select_from(candidate_table).where(
                    candidate_table.c.id.in_(ids),candidate_table.c.personalization_analysis_version=='semantic-openai-v1',
                    candidate_table.c.personalization_quality_status=='PASS')) or 0
                if pass_count:
                    raise ValueError('The replacement manifest contains an existing semantic PASS; refresh the exact cohort before authorizing paid analysis')
                ledger=c.execute(select(personalization_attempts.c.status,personalization_attempts.c.reserved_usd,
                    personalization_attempts.c.actual_cost_usd)).all()
                total=Decimal('0')
                for item in ledger:
                    row_cost=Decimal(str(item.actual_cost_usd or 0))
                    if item.status in {'UNKNOWN_SPEND','RESERVED'}:
                        row_cost=max(row_cost,Decimal(str(item.reserved_usd or 0)))
                    total+=row_cost
                if total+amount>Decimal('5.00'):
                    raise ValueError('The new replacement authorization would exceed the existing $5.00 global cumulative provider-spend ceiling')
            if final_fill_cohort:
                from .personalization_batch import eligibility
                if c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids))) != 10:
                    raise ValueError('All ten final-fill candidates must remain eligible before authorizing the exact manifest')
                if c.scalar(select(func.count()).select_from(personalization_attempts).where(personalization_attempts.c.candidate_id.in_(ids))):
                    raise ValueError('Final-fill candidates with any prior provider attempt cannot receive a new authorization')
                existing_members=set()
                for raw in c.execute(select(personalization_authorizations.c.candidate_ids)).scalars():
                    try: existing_members.update(json.loads(raw))
                    except (TypeError,ValueError): continue
                if existing_members.intersection(ids):
                    raise ValueError('Final-fill candidates overlap a previous personalization authorization')
                ledger=c.execute(select(personalization_attempts.c.status,personalization_attempts.c.reserved_usd,
                    personalization_attempts.c.actual_cost_usd)).all()
                total=Decimal('0')
                for item in ledger:
                    cost=Decimal(str(item.actual_cost_usd or 0))
                    if item.status in {'UNKNOWN_SPEND','RESERVED'}:cost=max(cost,Decimal(str(item.reserved_usd or 0)))
                    total+=cost
                if total+amount>Decimal('5.00'):
                    raise ValueError('The final-fill authorization would exceed the existing $5.00 global cumulative provider-spend ceiling')
            if one_candidate:
                from .service import email_contacts
                if not c.scalar(select(func.count()).select_from(candidate_table).where(
                    candidate_table.c.id==ids[0],exists(select(contact_table.c.id).where(email_contacts())))):
                    raise ValueError('A new single-candidate paid personalization grant requires an eligible, exact-address-matched general-purpose first-party business email')
                candidate=c.execute(select(candidate_table).where(candidate_table.c.id==ids[0])).mappings().one()
                if candidate['name'].strip().casefold()=='semolina kitchen + bar' or ids[0]=='osm:0049f46cc4ea2f170b9628b0':
                    raise ValueError('Semolina Kitchen + Bar is excluded from new provider attempts')
                if candidate['personalization_status']=='READY' or candidate['personalization_analysis_version']=='semantic-openai-v1':
                    raise ValueError('Candidate already has successful semantic personalization')
                if candidate['personalization_retry_after'] and candidate['personalization_retry_after']>now():
                    raise ValueError('Candidate has a future retry restriction')
                if candidate['personalization_lease_until'] and candidate['personalization_lease_until']>now():
                    raise ValueError('Candidate has an active personalization lease')
                attempts=c.execute(select(personalization_attempts.c.status).where(personalization_attempts.c.candidate_id==ids[0])).scalars().all()
                if any(status in {'UNKNOWN_SPEND','RESERVED'} for status in attempts):
                    raise ValueError('Candidate has unresolved provider spend or an open reservation')
                if ids[0] not in _existing_100_manifest_ids(c):
                    raise ValueError('Candidate is not a member of an intact saved 100-candidate authorization manifest')
        ident='personalization-auth-'+uuid.uuid4().hex
        encoded=json.dumps(ids,separators=(',',':'))
        digest=hashlib.sha256(encoded.encode()).hexdigest()
        with db.transaction(serialized=True) as c:
            c.execute(personalization_authorizations.insert().values(id=ident,candidate_ids=encoded,
                candidate_ids_sha256=digest,total_budget_usd=str(amount),status='PENDING',
                created_by=request.state.session['email'],created_at=now()))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='PERSONALIZATION_BUDGET_AUTHORIZATION_REQUESTED',
                detail=json.dumps({'candidate_count':len(ids),'scope':'ONE_CANDIDATE' if one_candidate else 'FINAL_FILL_10' if final_fill_cohort else 'REPLACEMENT_COHORT_50' if replacement_cohort else 'COHORT_100',
                    'candidate_ids_sha256':digest,'total_budget_usd':str(amount),
                    'created_by':request.state.session['email']},sort_keys=True),created_at=now()))
        return {'id':ident,'candidate_count':len(ids),'candidate_ids_sha256':digest,'total_budget_usd':str(amount),'status':'PENDING'}
    @app.get('/api/admin/personalization/eligible-pilot-candidates')
    def eligible_personalization_pilot_candidates(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from .service import email_contacts
        with db.transaction() as c:
            rows=c.execute(select(candidate_table.c.id,candidate_table.c.name,candidate_table.c.website,
                candidate_table.c.kind).where(candidate_table.c.fixture.is_(False),
                    candidate_table.c.suppressed.is_(False),candidate_table.c.website_status=='VERIFIED',
                    candidate_table.c.qualification.in_(['ELIGIBLE','QUALIFIED']),candidate_table.c.kind.in_(['company','hotel']),
                    candidate_table.c.personalization_status!='READY',candidate_table.c.personalization_analysis_version.is_(None),
                    candidate_table.c.name!='Semolina Kitchen + Bar',candidate_table.c.id!='osm:0049f46cc4ea2f170b9628b0',
                    (candidate_table.c.personalization_retry_after.is_(None)| (candidate_table.c.personalization_retry_after<=now())),
                    (candidate_table.c.personalization_lease_until.is_(None)| (candidate_table.c.personalization_lease_until<now())),
                    exists(select(contact_table.c.id).where(email_contacts())),
                    ~select(invitations.c.id).where(invitations.c.candidate_id==candidate_table.c.id).exists(),
                    ~select(personalization_attempts.c.id).where(personalization_attempts.c.candidate_id==candidate_table.c.id,
                        personalization_attempts.c.status.in_(['UNKNOWN_SPEND','RESERVED'])).exists())
                .order_by(candidate_table.c.id)).mappings().all()
            saved_members=_existing_100_manifest_ids(c)
        return {'rows':[dict(row) for row in rows if row['id'] in saved_members]}

    @app.get('/api/admin/personalization/final-fill')
    def final_fill_personalization_status(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from .personalization_batch import (FINAL_FILL_CANDIDATE_IDS,MAX_FINAL_FILL_BUDGET_USD,
            MAX_PER_CANDIDATE_USD,eligibility,hashlib_ids,progress,_manifest)
        digest=hashlib_ids(list(FINAL_FILL_CANDIDATE_IDS))
        with db.transaction() as c:
            manifest=_persisted_final_fill_manifest(c)
            preview=c.execute(select(candidate_table.c.id,candidate_table.c.name,candidate_table.c.kind,
                candidate_table.c.domain,candidate_table.c.website,candidate_table.c.website_status,
                candidate_table.c.qualification).where(candidate_table.c.id.in_(FINAL_FILL_CANDIDATE_IDS))).mappings().all()
            if manifest:
                grants=c.execute(select(personalization_authorizations).where(
                    personalization_authorizations.c.candidate_ids_sha256==digest,
                    personalization_authorizations.c.status.in_(['PENDING','APPROVED','RUNNING','PAUSED','COMPLETED','ATTENTION_REQUIRED'])
                ).order_by(personalization_authorizations.c.created_at.desc())).mappings().all()
                if len(grants)>1:raise ValueError('Multiple final-fill authorizations exist; administrator reconciliation is required')
                eligible_count=c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(list(FINAL_FILL_CANDIDATE_IDS)))) or 0
                ledger=c.execute(select(personalization_attempts.c.status,personalization_attempts.c.reserved_usd,
                    personalization_attempts.c.actual_cost_usd)).all()
                global_spend=Decimal('0')
                for item in ledger:
                    cost=Decimal(str(item.actual_cost_usd or 0))
                    if item.status in {'UNKNOWN_SPEND','RESERVED'}:cost=max(cost,Decimal(str(item.reserved_usd or 0)))
                    global_spend+=cost
            else:
                grants=[];eligible_count=0;global_spend=Decimal('0')
        grant=grants[0] if grants else None
        if grant:
            with db.transaction() as c: ids=_manifest(grant,c)
            result=progress(db,grant,ids);budget=Decimal(grant['total_budget_usd'])
            auth_status=grant['status']
        else:
            result={'authorization_id':None,'status':'MANIFEST_NOT_AUTHORIZED' if manifest else 'MANIFEST_NOT_CREATED',
                'candidate_count':10,'processed':0,'eligible_remaining':int(eligible_count),
                'quality_pass':0,'quality_fail':0,'provider_attempts':0,'actual_cost_usd':'0',
                'unresolved_reserved_usd':'0','runner_active':False,'execution_state':'NOT_AUTHORIZED',
                'last_checkpoint_at':None,'last_checkpoint':None,'heartbeat_at':None,'heartbeat':None,'next_retry_at':None}
            budget=MAX_FINAL_FILL_BUDGET_USD;auth_status='NOT_AUTHORIZED'
        global_headroom=max(Decimal('0'),Decimal('5.00')-global_spend)
        estimate=min(MAX_PER_CANDIDATE_USD*int(eligible_count),MAX_FINAL_FILL_BUDGET_USD,
            max(Decimal('0'),budget-Decimal(result.get('actual_cost_usd','0'))-Decimal(result.get('unresolved_reserved_usd','0'))),
            global_headroom)
        result.update({'candidate_count':10,'manifest_sha256':digest,
            'kind_breakdown':{'company':5,'hotel':5},'manifest':manifest,
            'candidate_preview':[dict(row) for row in preview],
            'eligible_count':int(eligible_count),'estimated_max_cost_usd':str(estimate),
            'total_budget_cap_usd':'0.50','global_cumulative_cap_usd':'5.00',
            'global_spend_including_reservations_usd':str(global_spend),
            'authorization_status':auth_status,'authorization_created_by':grant['created_by'] if grant else None,
            'approved_by':grant['approved_by'] if grant else None,'approved_at':grant['approved_at'] if grant else None})
        return result

    @app.post('/api/admin/personalization/final-fill/manifest')
    async def create_final_fill_manifest(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or body!={'confirm_manifest':True}:
            raise ValueError('Confirm creation of the exact preselected 10-candidate final-fill manifest')
        manifest=await run_in_threadpool(_capture_final_fill_manifest,db)
        return {'status':'MANIFEST_CREATED','candidate_count':manifest['candidate_count'],
            'candidate_ids':manifest['candidate_ids'],'manifest_sha256':manifest['manifest_sha256'],
            'kind_breakdown':manifest['kind_breakdown'],'qualifications':manifest['qualifications'],
            'paid_requests_made':0}

    @app.post('/api/admin/personalization/final-fill/start')
    async def start_final_fill_batch(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if (not isinstance(body,dict) or set(body)!={'candidate_ids_sha256','eligible_count','confirm_budget'}
            or body.get('confirm_budget') is not True):
            raise ValueError('Confirm the exact 10-candidate manifest and $0.50 maximum final-fill authorization')
        from .personalization_batch import (FINAL_FILL_CANDIDATE_IDS,MAX_FINAL_FILL_BUDGET_USD,
            MAX_PER_CANDIDATE_USD,eligibility,hashlib_ids,launch,progress,_manifest)
        ids=list(FINAL_FILL_CANDIDATE_IDS);digest=hashlib_ids(ids)
        if body['candidate_ids_sha256']!=digest:
            raise ValueError('The requested final-fill manifest hash does not match the immutable saved cohort')
        ident=None;stamp=None
        with db.transaction(serialized=True) as c:
            manifest=_persisted_final_fill_manifest(c)
            if not manifest or ids!=manifest['candidate_ids']:
                raise ValueError('Create and verify the immutable final-fill manifest before starting its batch')
            eligible_count=int(c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids))) or 0)
            if eligible_count!=body['eligible_count'] or eligible_count<=0:
                raise ValueError('Final-fill eligibility changed since preview; refresh before starting')
            estimated=MAX_PER_CANDIDATE_USD*eligible_count
            if estimated>MAX_FINAL_FILL_BUDGET_USD:
                raise ValueError('Worst-case reservations exceed the authorized $0.50 final-fill cohort budget')
            ledger=c.execute(select(personalization_attempts.c.status,personalization_attempts.c.reserved_usd,
                personalization_attempts.c.actual_cost_usd)).all()
            global_spend=Decimal('0')
            for item in ledger:
                cost=Decimal(str(item.actual_cost_usd or 0))
                if item.status in {'UNKNOWN_SPEND','RESERVED'}:cost=max(cost,Decimal(str(item.reserved_usd or 0)))
                global_spend+=cost
            if global_spend+estimated>Decimal('5.00'):
                raise ValueError('Worst-case final-fill reservations would exceed the existing $5.00 global cumulative provider-spend ceiling')
            matches=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.candidate_ids_sha256==digest,
                personalization_authorizations.c.total_budget_usd=='0.50').order_by(
                personalization_authorizations.c.created_at.desc()).with_for_update()).mappings().all()
            if len(matches)!=1:
                raise ValueError('Exactly one persisted $0.50 final-fill authorization is required; create and approve it through the authenticated ADMIN workflow')
            grant=matches[0];ids=_manifest(grant,c);ident=grant['id']
            if grant['status'] not in {'APPROVED','RUNNING'} or not grant['approved_by'] or not grant['approved_at']:
                raise ValueError('The final-fill authorization must be explicitly approved by an authenticated ADMIN before execution')
            if grant['status']=='APPROVED':
                stamp=now()
                c.execute(personalization_authorizations.update().where(
                    personalization_authorizations.c.id==ident,personalization_authorizations.c.status=='APPROVED'
                ).values(status='RUNNING'))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                    event='PERSONALIZATION_BATCH_STARTED',detail=json.dumps({
                        'candidate_count':10,'scope':'FINAL_FILL_10','candidate_ids_sha256':digest,
                        'total_budget_usd':'0.50','global_cumulative_cap_usd':'5.00',
                        'approved_by':grant['approved_by'],'approved_at':grant['approved_at'],
                        'started_by':request.state.session['email'],'eligible_count':eligible_count,
                        'estimated_max_cost_usd':str(estimated)},sort_keys=True),created_at=stamp))
        launched=launch(db,ident)
        with db.transaction() as c:
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident)).mappings().one()
            ids=_manifest(grant,c)
        result=progress(db,grant,ids)
        result.update({'authorization_status':grant['status'],'approved_by':grant['approved_by'],
            'approved_at':grant['approved_at'],'estimated_max_cost_usd':str(estimated),
            'total_budget_cap_usd':'0.50','global_cumulative_cap_usd':'5.00',
            'runner_started':launched,'invitations_created':0})
        return result

    @app.post('/api/admin/personalization/authorizations/{ident}/approve')
    async def approve_personalization_authorization(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or body.get('confirm_budget') is not True:
            raise ValueError('Explicit budget confirmation is required')
        with db.transaction(serialized=True) as c:
            row=c.execute(select(personalization_authorizations).where(personalization_authorizations.c.id==ident).with_for_update()).mappings().first()
            if not row: raise LookupError('Personalization authorization not found')
            if row['status']!='PENDING': raise ValueError('Authorization is no longer pending')
            ids=json.loads(row['candidate_ids'])
            if len(ids) not in {1,10,50,100} or len(set(ids))!=len(ids) or hashlib.sha256(json.dumps(ids,separators=(',',':')).encode()).hexdigest()!=row['candidate_ids_sha256']:
                raise ValueError('Authorization candidate manifest is invalid')
            budget=Decimal(row['total_budget_usd'])
            if not budget.is_finite() or (len(ids)==1 and not Decimal('0')<budget<=Decimal('0.05')) or (len(ids)==10 and budget!=Decimal('0.50')) or (len(ids)==50 and budget!=Decimal('2.50')) or (len(ids)==100 and not Decimal('0.25')<budget<=Decimal('5.00')):
                raise ValueError('Authorization spending limit is invalid for its candidate scope')
            if len(ids)==10:
                from .personalization_batch import eligibility
                manifest=_persisted_final_fill_manifest(c)
                if not manifest or ids!=manifest['candidate_ids']:
                    raise ValueError('The final-fill authorization no longer matches its immutable 10-ID manifest')
                if c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids)))!=10:
                    raise ValueError('All ten final-fill candidates must remain eligible before approval')
                if c.scalar(select(func.count()).select_from(personalization_attempts).where(personalization_attempts.c.candidate_id.in_(ids))):
                    raise ValueError('A final-fill candidate has a prior provider attempt; approval is blocked')
                if c.scalar(select(func.count()).select_from(invitations).where(invitations.c.candidate_id.in_(ids))):
                    raise ValueError('A final-fill candidate now has existing invitation/contact history')
                ledger=c.execute(select(personalization_attempts.c.status,personalization_attempts.c.reserved_usd,
                    personalization_attempts.c.actual_cost_usd)).all()
                total=Decimal('0')
                for item in ledger:
                    cost=Decimal(str(item.actual_cost_usd or 0))
                    if item.status in {'UNKNOWN_SPEND','RESERVED'}:cost=max(cost,Decimal(str(item.reserved_usd or 0)))
                    total+=cost
                if total+budget>Decimal('5.00'):
                    raise ValueError('Approval would exceed the existing $5.00 global cumulative provider-spend ceiling')
            if len(ids)==50:
                from .personalization_batch import eligibility
                if ids!=_persisted_replacement_manifest(c):
                    raise ValueError('The replacement authorization no longer matches the immutable 50-ID manifest')
                if c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids)))<=0:
                    raise ValueError('The replacement cohort has no currently eligible candidates')
                attempts=c.execute(select(personalization_attempts.c.status).where(
                    personalization_attempts.c.candidate_id.in_(ids))).scalars().all()
                if any(status in {'UNKNOWN_SPEND','RESERVED'} for status in attempts):
                    raise ValueError('A replacement candidate has unresolved provider spend or an open reservation')
                ledger=c.execute(select(personalization_attempts.c.status,personalization_attempts.c.reserved_usd,
                    personalization_attempts.c.actual_cost_usd)).all()
                total=Decimal('0')
                for item in ledger:
                    row_cost=Decimal(str(item.actual_cost_usd or 0))
                    if item.status in {'UNKNOWN_SPEND','RESERVED'}:
                        row_cost=max(row_cost,Decimal(str(item.reserved_usd or 0)))
                    total+=row_cost
                if total+budget>Decimal('5.00'):
                    raise ValueError('The replacement grant would exceed the existing $5.00 global cumulative provider-spend ceiling')
            elif len(ids)==1:
                candidate=c.execute(select(candidate_table).where(candidate_table.c.id==ids[0]).with_for_update()).mappings().first()
                from .service import email_contacts
                attempts=c.execute(select(personalization_attempts.c.status).where(personalization_attempts.c.candidate_id==ids[0])).scalars().all()
                if (not candidate or candidate['name'].strip().casefold()=='semolina kitchen + bar' or ids[0]=='osm:0049f46cc4ea2f170b9628b0'
                    or candidate['fixture'] or candidate['suppressed'] or candidate['website_status']!='VERIFIED'
                    or candidate['qualification'] not in {'ELIGIBLE','QUALIFIED'} or candidate['kind'] not in {'company','hotel'}
                    or candidate['personalization_status']=='READY' or candidate['personalization_analysis_version']=='semantic-openai-v1'
                    or (candidate['personalization_retry_after'] and candidate['personalization_retry_after']>now())
                    or (candidate['personalization_lease_until'] and candidate['personalization_lease_until']>now())
                    or not c.scalar(select(func.count()).select_from(candidate_table).where(
                        candidate_table.c.id==ids[0],exists(select(contact_table.c.id).where(email_contacts()))))
                    or any(status in {'UNKNOWN_SPEND','RESERVED'} for status in attempts)
                    or c.scalar(select(func.count()).select_from(invitations).where(invitations.c.candidate_id==ids[0]))
                    or ids[0] not in _existing_100_manifest_ids(c)):
                    raise ValueError('One-candidate pilot eligibility changed; authorization cannot be approved')
            c.execute(personalization_authorizations.update().where(personalization_authorizations.c.id==ident).values(
                status='APPROVED',approved_by=request.state.session['email'],approved_at=now()))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='PERSONALIZATION_BUDGET_AUTHORIZATION_APPROVED',
                detail=json.dumps({'candidate_ids_sha256':row['candidate_ids_sha256'],'total_budget_usd':row['total_budget_usd'],
                    'approved_by':request.state.session['email']},sort_keys=True),created_at=now()))
        return {'id':ident,'status':'APPROVED','total_budget_usd':row['total_budget_usd'],'candidate_ids_sha256':row['candidate_ids_sha256']}
    @app.post('/api/admin/personalization/authorizations/{ident}/run')
    async def run_personalization_authorization(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if not isinstance(body,dict) or set(body): raise ValueError('No request fields are accepted')
        with db.transaction() as c:
            grant=c.execute(select(personalization_authorizations).where(personalization_authorizations.c.id==ident,
                personalization_authorizations.c.status=='APPROVED')).mappings().first()
            if not grant: raise LookupError('Approved personalization budget authorization not found')
        ids=json.loads(grant['candidate_ids'])
        if len(ids) in {10,50}: raise ValueError('Replacement and final-fill cohorts must run through their resumable batch endpoint')
        if len(ids) not in {1,100}: raise ValueError('Persisted authorization has an invalid candidate scope')
        if hashlib.sha256(json.dumps(ids,separators=(',',':')).encode()).hexdigest()!=grant['candidate_ids_sha256']:
            raise ValueError('Approved candidate manifest integrity check failed')
        single_pilot=len(ids)==1
        from .personalization_batch import eligibility
        grant_budget=Decimal(grant['total_budget_usd'])
        if not grant_budget.is_finite() or (single_pilot and not Decimal('0')<grant_budget<=Decimal('0.05')) or (not single_pilot and not Decimal('0.25')<grant_budget<=Decimal('5.00')):
            raise ValueError('Persisted authorization has an invalid spending limit for its candidate scope')
        with db.transaction() as c:
            pending=c.execute(select(candidate_table.c.id).where(eligibility(ids))
                .order_by(candidate_table.c.id).limit(1 if single_pilot else 5)).scalars().all()
            if single_pilot and ids[0] not in _existing_100_manifest_ids(c):
                raise ValueError('Authorized candidate is no longer part of an intact saved 100-ID manifest')
        if not pending:return {'status':'COMPLETED','attempted':0,'completed':0,'remaining':0,'invitations_created':0}
        from .personalization import backfill
        result=await run_in_threadpool(backfill,db,limit=len(pending),concurrency=1,time_budget_seconds=300,
            authorized_candidate_ids=pending,
            approved_candidate_budget_usd=grant['total_budget_usd'] if single_pilot else None,
            approved_cumulative_budget_usd=None if single_pilot else grant['total_budget_usd'])
        result['invitations_created']=0
        with db.transaction() as c:
            ready=c.scalar(select(func.count()).select_from(candidate_table).where(candidate_table.c.id.in_(ids),candidate_table.c.personalization_status=='READY'))
            result['remaining']=len(ids)-ready if single_pilot else 100-ready
            result['eligible_remaining']=c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids)))
        return result

    @app.get('/api/admin/personalization/replacement-cohort')
    def replacement_personalization_status(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from .personalization_batch import (MAX_PER_CANDIDATE_USD,MAX_REPLACEMENT_BUDGET_USD,
            REPLACEMENT_MANIFEST_SHA256,eligibility,progress,_manifest)
        with db.transaction() as c:
            ids=_persisted_replacement_manifest(c)
            grants=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.candidate_ids_sha256==REPLACEMENT_MANIFEST_SHA256,
                personalization_authorizations.c.status.in_(['PENDING','APPROVED','RUNNING','PAUSED','COMPLETED','ATTENTION_REQUIRED'])
            ).order_by(personalization_authorizations.c.created_at.desc())).mappings().all()
            if len(grants)>1:
                raise ValueError('Multiple replacement-cohort authorizations exist; administrator reconciliation is required')
            eligible_count=c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids))) or 0
            ledger=c.execute(select(personalization_attempts.c.status,personalization_attempts.c.reserved_usd,
                personalization_attempts.c.actual_cost_usd)).all()
            global_spend=Decimal('0')
            for item in ledger:
                row_cost=Decimal(str(item.actual_cost_usd or 0))
                if item.status in {'UNKNOWN_SPEND','RESERVED'}:
                    row_cost=max(row_cost,Decimal(str(item.reserved_usd or 0)))
                global_spend+=row_cost
        grant=grants[0] if grants else None
        if grant:
            with db.transaction() as c: ids=_manifest(grant,c)
            result=progress(db,grant,ids)
            auth_status=grant['status']
            budget=Decimal(grant['total_budget_usd'])
        else:
            result={'authorization_id':None,'status':'NOT_AUTHORIZED','candidate_count':50,
                'processed':0,'eligible_remaining':int(eligible_count),'quality_pass':0,'quality_fail':0,
                'provider_attempts':0,'actual_cost_usd':'0','unresolved_reserved_usd':'0',
                'candidate_ids_sha256':REPLACEMENT_MANIFEST_SHA256,'runner_active':False,
                'execution_state':'NOT_AUTHORIZED','last_checkpoint_at':None,'last_checkpoint':None,
                'heartbeat_at':None,'heartbeat':None,'next_retry_at':None}
            auth_status='NOT_AUTHORIZED';budget=MAX_REPLACEMENT_BUDGET_USD
        global_headroom=max(Decimal('0'),Decimal('5.00')-global_spend)
        estimated=min(MAX_PER_CANDIDATE_USD*int(eligible_count),MAX_REPLACEMENT_BUDGET_USD,
            max(Decimal('0'),budget-Decimal(result.get('actual_cost_usd','0'))-Decimal(result.get('unresolved_reserved_usd','0'))),
            global_headroom)
        result.update({'candidate_count':50,'eligible_count':int(eligible_count),
            'estimated_max_cost_usd':str(estimated),'total_budget_cap_usd':'2.50',
            'authorization_status':auth_status,'manifest_sha256':REPLACEMENT_MANIFEST_SHA256,
            'global_spend_including_reservations_usd':str(global_spend),
            'global_cumulative_cap_usd':'5.00','authorization_created_by':grant['created_by'] if grant else None})
        return result

    @app.post('/api/admin/personalization/replacement-batch/start')
    async def start_replacement_personalization_batch(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        required={'candidate_ids_sha256','eligible_count','confirm_budget'}
        if not isinstance(body,dict) or set(body)!=required or body.get('confirm_budget') is not True:
            raise ValueError('Confirm the exact 50-candidate replacement manifest and $2.50 maximum budget')
        from .personalization_batch import (MAX_PER_CANDIDATE_USD,MAX_REPLACEMENT_BUDGET_USD,
            REPLACEMENT_MANIFEST_SHA256,eligibility,launch,progress,_manifest)
        if body['candidate_ids_sha256']!=REPLACEMENT_MANIFEST_SHA256:
            raise ValueError('The requested replacement manifest hash does not match the immutable saved cohort')
        ident=None;stamp=None;email=request.state.session['email'];ids=None
        with db.transaction(serialized=True) as c:
            ids=_persisted_replacement_manifest(c)
            eligible_count=int(c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids))) or 0)
            if eligible_count!=body['eligible_count'] or eligible_count<=0:
                raise ValueError('Replacement eligibility changed since preview; refresh before confirming')
            estimated=MAX_PER_CANDIDATE_USD*eligible_count
            if estimated>MAX_REPLACEMENT_BUDGET_USD:
                raise ValueError('Worst-case candidate reservations exceed the authorized $2.50 replacement budget')
            ledger=c.execute(select(personalization_attempts.c.status,personalization_attempts.c.reserved_usd,
                personalization_attempts.c.actual_cost_usd)).all()
            global_spend=Decimal('0')
            for item in ledger:
                row_cost=Decimal(str(item.actual_cost_usd or 0))
                if item.status in {'UNKNOWN_SPEND','RESERVED'}:
                    row_cost=max(row_cost,Decimal(str(item.reserved_usd or 0)))
                global_spend+=row_cost
            if global_spend+estimated>Decimal('5.00'):
                raise ValueError('Worst-case replacement reservations would exceed the existing $5.00 global cumulative provider-spend ceiling')
            matches=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.candidate_ids_sha256==REPLACEMENT_MANIFEST_SHA256,
                personalization_authorizations.c.total_budget_usd=='2.50').order_by(
                personalization_authorizations.c.created_at.desc()).with_for_update()).mappings().all()
            if len(matches)>1:
                raise ValueError('Multiple grants exist for this replacement manifest; administrator reconciliation is required')
            if matches:
                grant=matches[0];ids=_manifest(grant,c);ident=grant['id']
                if grant['status']=='PENDING':
                    stamp=now()
                    c.execute(personalization_authorizations.update().where(
                        personalization_authorizations.c.id==ident,
                        personalization_authorizations.c.status=='PENDING').values(
                            status='RUNNING',approved_by=email,approved_at=stamp))
                    c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                        event='PERSONALIZATION_BUDGET_AUTHORIZATION_APPROVED',
                        detail=json.dumps({'candidate_ids_sha256':REPLACEMENT_MANIFEST_SHA256,
                            'total_budget_usd':'2.50','candidate_count':50,
                            'approved_by':email,'approved_at':stamp,
                            'eligible_count':eligible_count,'estimated_max_cost_usd':str(estimated)},sort_keys=True),created_at=stamp))
                    c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                        event='PERSONALIZATION_BATCH_STARTED',
                        detail=json.dumps({'candidate_ids_sha256':REPLACEMENT_MANIFEST_SHA256,
                            'candidate_count':50,'scope':'REPLACEMENT_COHORT_50',
                            'total_budget_usd':'2.50','global_cumulative_cap_usd':'5.00',
                            'approved_by':email,'eligible_count':eligible_count,
                            'estimated_max_cost_usd':str(estimated)},sort_keys=True),created_at=stamp))
                elif grant['status'] in {'APPROVED','RUNNING'}:
                    if grant['status']=='APPROVED':
                        stamp=now()
                        c.execute(personalization_authorizations.update().where(
                            personalization_authorizations.c.id==ident,
                            personalization_authorizations.c.status=='APPROVED').values(status='RUNNING'))
                        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                            event='PERSONALIZATION_BATCH_STARTED',detail=json.dumps({
                                'candidate_ids_sha256':REPLACEMENT_MANIFEST_SHA256,'candidate_count':50,
                                'scope':'REPLACEMENT_COHORT_50','total_budget_usd':'2.50',
                                'global_cumulative_cap_usd':'5.00','approved_by':grant['approved_by'],
                                'eligible_count':eligible_count,'estimated_max_cost_usd':str(estimated)},sort_keys=True),created_at=stamp))
                else:
                    raise ValueError('The existing replacement authorization is not startable; protected spend and terminal states require reconciliation')
            else:
                ident='personalization-auth-'+uuid.uuid4().hex;stamp=now()
                encoded=json.dumps(ids,separators=(',',':'))
                c.execute(personalization_authorizations.insert().values(id=ident,candidate_ids=encoded,
                    candidate_ids_sha256=REPLACEMENT_MANIFEST_SHA256,total_budget_usd='2.50',status='RUNNING',
                    created_by=email,created_at=stamp,approved_by=email,approved_at=stamp))
                requested={'candidate_count':50,'scope':'REPLACEMENT_COHORT_50',
                    'candidate_ids_sha256':REPLACEMENT_MANIFEST_SHA256,'total_budget_usd':'2.50',
                    'created_by':email,'approved_by':email,'approved_at':stamp,
                    'eligible_count':eligible_count,'estimated_max_cost_usd':str(estimated)}
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                    event='PERSONALIZATION_BUDGET_AUTHORIZATION_REQUESTED',
                    detail=json.dumps(requested,sort_keys=True),created_at=stamp))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                    event='PERSONALIZATION_BUDGET_AUTHORIZATION_APPROVED',
                    detail=json.dumps(requested,sort_keys=True),created_at=stamp))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                    event='PERSONALIZATION_BATCH_STARTED',
                    detail=json.dumps({**requested,'global_cumulative_cap_usd':'5.00'},sort_keys=True),created_at=stamp))
        launched=launch(db,ident)
        with db.transaction() as c:
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident)).mappings().one()
            ids=_manifest(grant,c)
        result=progress(db,grant,ids)
        result.update({'authorization_status':grant['status'],'approved_by':grant['approved_by'],
            'approved_at':grant['approved_at'],'estimated_max_cost_usd':str(estimated),
            'total_budget_cap_usd':'2.50','global_cumulative_cap_usd':'5.00',
            'runner_started':launched,'invitations_created':0})
        return result

    @app.get('/api/admin/personalization/historical-screening')
    def historical_screening_personalization_status(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        return _historical_screening_campaign_state(db)

    @app.post('/api/admin/personalization/historical-screening/start')
    async def start_historical_screening_personalization(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        required={'source_manifest_sha256','execution_manifest_sha256','eligible_count','confirm_open_ended'}
        if (not isinstance(body,dict) or set(body)!=required
                or body.get('confirm_open_ended') is not True
                or type(body.get('eligible_count')) is not int):
            raise ValueError('Confirm the exact original-screen manifest and explicitly open-ended campaign authorization')
        if os.environ.get('OUTREACH_AI_PERSONALIZATION_ENABLED','').casefold()!='true':
            raise ValueError('The deployed GPT personalization feature is disabled; no campaign grant was recorded')
        if not os.environ.get('OPENAI_API_KEY','').strip():
            raise ValueError('The deployed runtime has no OpenAI credential; no campaign grant was recorded')
        from .personalization_batch import eligibility,hashlib_ids,launch
        from .screening_campaign import (OPEN_ENDED_BUDGET,execution_scope,load_original_screen,
            terminal_summary)
        ident=None;campaign_id=None;stamp=None;email=request.state.session['email']
        with db.transaction(serialized=True) as c:
            source=load_original_screen(c)
            if body['source_manifest_sha256']!=source['manifest_sha256']:
                raise ValueError('The historical source membership hash changed; refusing to authorize a different cohort')
            scope=execution_scope(c,source['candidate_ids'])
            if body['execution_manifest_sha256']!=scope['candidate_ids_sha256']:
                raise ValueError('The currently permitted execution membership changed; refresh the campaign preview')
            eligible_count=int(c.scalar(select(func.count()).select_from(candidate_table).where(
                eligibility(scope['candidate_ids']))) or 0)
            if eligible_count!=body['eligible_count']:
                raise ValueError('Current eligible count changed since the campaign preview; refresh before approval')
            if not scope['candidate_ids']:
                raise ValueError('No candidates remain in the permitted original-screen campaign scope')
            existing=c.execute(select(personalization_campaigns).where(
                personalization_campaigns.c.source_manifest_sha256==source['manifest_sha256']).with_for_update()).mappings().first()
            if existing:
                raise ValueError('The exact original-screen campaign already exists; its manifest or authorization will not be replaced')
            campaign_id='screened-v2-'+source['manifest_sha256'][:16]
            ident='personalization-auth-'+uuid.uuid4().hex
            stamp=now();encoded_source=json.dumps(source['candidate_ids'],separators=(',',':'))
            encoded_execution=json.dumps(scope['candidate_ids'],separators=(',',':'))
            criteria={**source['criteria'],'excluded_reason_counts':scope['excluded_reason_counts'],
                'excluded_candidate_ids':scope['excluded'],'execution_scope':'source membership minus current suppression, fixture, prior invitation, NO_AUTOMATIC_RETRY, and UNKNOWN_SPEND/RESERVED records',
                'spending_safeguards':{'total_budget':'OPEN_ENDED','per_candidate_cap_usd':'0.05',
                    'per_run_cap_usd':'0.25','max_candidates_per_run':5,'provider_concurrency':1,
                    'unknown_spend_auto_retry':False,'invitations_created':False,'emails_sent':False}}
            c.execute(personalization_campaigns.insert().values(id=campaign_id,
                source_job_id=source['job_id'],source_run_version=source['run_version'],
                source_manifest_sha256=source['manifest_sha256'],source_candidate_ids=encoded_source,
                execution_candidate_ids=encoded_execution,execution_candidate_ids_sha256=scope['candidate_ids_sha256'],
                source_candidate_count=source['candidate_count'],company_count=source['kind_breakdown']['company'],
                hotel_count=source['kind_breakdown']['hotel'],criteria_json=json.dumps(criteria,sort_keys=True,separators=(',',':')),
                status='RUNNING',created_by=email,created_at=stamp,approved_by=email,approved_at=stamp,
                authorization_id=ident))
            c.execute(personalization_authorizations.insert().values(id=ident,candidate_ids=encoded_execution,
                candidate_ids_sha256=scope['candidate_ids_sha256'],total_budget_usd=OPEN_ENDED_BUDGET,
                status='RUNNING',created_by=email,created_at=stamp,campaign_id=campaign_id,
                approved_by=email,approved_at=stamp))
            requested={'campaign_id':campaign_id,'source_job_id':source['job_id'],
                'source_run_version':source['run_version'],'source_candidate_count':source['candidate_count'],
                'source_manifest_sha256':source['manifest_sha256'],'candidate_count':len(scope['candidate_ids']),
                'candidate_ids_sha256':scope['candidate_ids_sha256'],'total_budget_usd':'OPEN_ENDED',
                'per_candidate_cap_usd':'0.05','per_run_cap_usd':'0.25','max_candidates_per_run':5,
                'approved_by':email,'approved_at':stamp,'eligible_count':eligible_count,
                'excluded_reason_counts':scope['excluded_reason_counts']}
            for event_name in ('PERSONALIZATION_BUDGET_AUTHORIZATION_REQUESTED',
                'PERSONALIZATION_BUDGET_AUTHORIZATION_APPROVED','PERSONALIZATION_BATCH_STARTED'):
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event=event_name,
                    detail=json.dumps(requested,sort_keys=True,separators=(',',':')),created_at=stamp))
            c.execute(events.insert().values(id=campaign_id+':manifest',entity_id=campaign_id,
                event='PERSONALIZATION_HISTORICAL_SCREENING_MANIFEST_CREATED',
                detail=json.dumps({'campaign_id':campaign_id,'source_job_id':source['job_id'],
                    'source_run_version':source['run_version'],'candidate_count':source['candidate_count'],
                    'source_manifest_sha256':source['manifest_sha256'],'execution_candidate_count':len(scope['candidate_ids']),
                    'execution_manifest_sha256':scope['candidate_ids_sha256'],
                    'kind_breakdown':source['kind_breakdown'],'criteria':source['criteria']},
                    sort_keys=True,separators=(',',':')),created_at=stamp))
        launched=launch(db,ident)
        result=_historical_screening_campaign_state(db)
        result.update({'authorization_status':'RUNNING','approved_by':email,'approved_at':stamp,
            'runner_started':launched,'campaign_id':campaign_id,'authorization_id':ident,
            'invitations_created':0,'emails_sent':0})
        return result

    @app.get('/api/admin/personalization/batch')
    def personalization_batch_preview(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from .personalization_batch import (MAX_PER_CANDIDATE_USD,MAX_TOTAL_BUDGET_USD,
            eligibility,progress,_manifest)
        with db.transaction() as c:
            grants=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.total_budget_usd=='5.00',
                personalization_authorizations.c.status.in_(['PENDING','APPROVED','RUNNING','PAUSED','COMPLETED','ATTENTION_REQUIRED'])
            ).order_by(personalization_authorizations.c.created_at.desc())).mappings().all()
            grant=next((row for row in grants if len(json.loads(row['candidate_ids']))==100),None)
            if not grant:
                raise LookupError('The existing exact 100-candidate $5.00 authorization was not found')
            ids=_manifest(grant,c)
            saved=_existing_100_manifest_ids(c)
            if not set(ids).issubset(saved):
                raise ValueError('The saved authorization does not match an intact 100-candidate manifest')
            eligible_count=c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids))) or 0
        current=progress(db,grant,ids)
        estimated=min(MAX_PER_CANDIDATE_USD*eligible_count,MAX_TOTAL_BUDGET_USD)
        current.update({'candidate_count':100,'eligible_count':int(eligible_count),
            'estimated_max_cost_usd':str(estimated),'total_budget_cap_usd':'5.00',
            'authorization_status':grant['status'],'created_at':grant['created_at'],
            'approved_by':grant.get('approved_by'),'approved_at':grant.get('approved_at')})
        return current

    @app.get('/api/admin/personalization/batch/{ident}')
    def personalization_batch_status(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        from .personalization_batch import MAX_PER_CANDIDATE_USD,progress,_manifest
        with db.transaction() as c:
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident)).mappings().first()
            if not grant: raise LookupError('Personalization batch authorization not found')
            ids=_manifest(grant,c)
            if len(ids)!=100 or not set(ids).issubset(_existing_100_manifest_ids(c)):
                raise ValueError('The saved authorization does not match an intact 100-candidate manifest')
        current=progress(db,grant,ids)
        current['eligible_count']=current['eligible_remaining']
        current['estimated_max_cost_usd']=str(min(MAX_PER_CANDIDATE_USD*current['eligible_remaining'],Decimal('5.00')))
        return current

    @app.post('/api/admin/personalization/batch/start')
    async def start_personalization_batch(request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        required={'authorization_id','candidate_ids_sha256','eligible_count','confirm_budget'}
        if not isinstance(body,dict) or set(body)!=required or body.get('confirm_budget') is not True:
            raise ValueError('Confirm the displayed manifest and $5.00 total budget to start the batch')
        from .personalization_batch import (MAX_PER_CANDIDATE_USD,MAX_TOTAL_BUDGET_USD,
            eligibility,_manifest,launch,progress)
        ident=str(body['authorization_id'])
        with db.transaction(serialized=True) as c:
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident,
                personalization_authorizations.c.status=='PENDING').with_for_update()).mappings().first()
            if not grant: raise ValueError('Only the existing pending batch authorization can be started')
            ids=_manifest(grant,c)
            if (len(ids)!=100 or grant['total_budget_usd']!='5.00'
                    or grant['candidate_ids_sha256']!=body['candidate_ids_sha256']
                    or not set(ids).issubset(_existing_100_manifest_ids(c))):
                raise ValueError('The displayed authorization is no longer the exact saved 100-candidate $5.00 batch')
            eligible_count=c.scalar(select(func.count()).select_from(candidate_table).where(eligibility(ids))) or 0
            if eligible_count!=body['eligible_count'] or eligible_count<=0:
                raise ValueError('Batch eligibility changed since preview; refresh before confirming')
            estimated=MAX_PER_CANDIDATE_USD*eligible_count
            if estimated>MAX_TOTAL_BUDGET_USD or estimated>Decimal(grant['total_budget_usd']):
                raise ValueError('The estimated maximum exceeds the approved total budget cap')
            stamp=now();email=request.state.session['email']
            c.execute(personalization_authorizations.update().where(
                personalization_authorizations.c.id==ident).values(status='RUNNING',approved_by=email,approved_at=stamp))
            approval_detail=json.dumps({'candidate_ids_sha256':grant['candidate_ids_sha256'],
                'total_budget_usd':grant['total_budget_usd'],'approved_by':email,
                'eligible_count':int(eligible_count),'estimated_max_cost_usd':str(estimated)},sort_keys=True,separators=(',',':'))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                event='PERSONALIZATION_BUDGET_AUTHORIZATION_APPROVED',detail=approval_detail,created_at=stamp))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                event='PERSONALIZATION_BATCH_STARTED',detail=approval_detail,created_at=stamp))
        launched=launch(db,ident)
        with db.transaction() as c:
            fresh=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident)).mappings().one()
        result=progress(db,fresh,ids)
        result.update({'authorization_status':'RUNNING','approved_by':email,'approved_at':stamp,
            'estimated_max_cost_usd':str(estimated),'runner_started':launched})
        return result

    @app.post('/api/admin/personalization/batch/{ident}/pause')
    async def pause_personalization_batch(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if body not in ({},None): raise ValueError('Pause accepts no request fields')
        from .personalization_batch import pause,progress,_manifest
        with db.transaction() as c:
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident).with_for_update()).mappings().first()
            if not grant: raise LookupError('Personalization batch authorization not found')
            ids=_manifest(grant,c)
        pause(db,ident)
        with db.transaction() as c:
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident)).mappings().one()
        return progress(db,grant,ids)

    @app.post('/api/admin/personalization/batch/{ident}/resume')
    async def resume_personalization_batch(ident:str,request:Request):
        auth.require_role(request.state.session,'ADMIN')
        body=await request.json()
        if body not in ({},None): raise ValueError('Resume accepts no request fields')
        from .personalization_batch import progress,_manifest,launch
        with db.transaction(serialized=True) as c:
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident).with_for_update()).mappings().first()
            if not grant: raise LookupError('Personalization batch authorization not found')
            ids=_manifest(grant,c)
            no_progress=False
            if grant['status']=='ATTENTION_REQUIRED':
                last=c.execute(select(events.c.detail).where(events.c.entity_id==ident,
                    events.c.event=='PERSONALIZATION_BATCH_NO_PROGRESS').order_by(
                    events.c.created_at.desc()).limit(1)).scalar_one_or_none()
                try: detail=json.loads(last or '{}')
                except (TypeError,ValueError): detail={}
                batch_detail=detail.get('last_batch') or {}
                no_progress=(detail.get('blocker') ==
                    'The selected candidates produced no attempt or completion; inspect the durable checkpoint before resuming.'
                    and batch_detail.get('candidate_ids_sha256')==grant['candidate_ids_sha256']
                    and batch_detail.get('attempted')==0 and batch_detail.get('completed')==0
                    and batch_detail.get('budget_stopped') is False)
                if not no_progress:
                    raise ValueError('Only a verified zero-attempt selector mismatch can recover from administrator review')
            elif grant['status'] not in {'PAUSED','RUNNING'}:
                raise ValueError('Only a paused or interrupted running batch can resume')
            if no_progress:
                stamp=now()
                c.execute(personalization_authorizations.update().where(
                    personalization_authorizations.c.id==ident).values(status='RUNNING'))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                    event='PERSONALIZATION_BATCH_RECOVERED_AFTER_SELECTOR_FIX',
                    detail=json.dumps({'candidate_ids_sha256':grant['candidate_ids_sha256'],
                        'recovered_by':request.state.session['email'],
                        'prior_checkpoint_run_id':batch_detail.get('run_id')},sort_keys=True,separators=(',',':')),
                    created_at=stamp))
            if grant['status']=='PAUSED':
                c.execute(personalization_authorizations.update().where(
                    personalization_authorizations.c.id==ident).values(status='RUNNING'))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                    event='PERSONALIZATION_BATCH_RESUMED',detail=json.dumps({'candidate_ids_sha256':grant['candidate_ids_sha256']}),created_at=now()))
        launched=launch(db,ident)
        with db.transaction() as c:
            fresh=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==ident)).mappings().one()
        result=progress(db,fresh,ids);result['runner_started']=launched
        return result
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
        if not isinstance(body,dict) or set(body)-{'max_jobs','response_id','response_reference','job_id','idempotency_key','stage','force_report_regeneration'}:
            raise HTTPException(status_code=400,detail='Invalid worker request')
        max_jobs=body.get('max_jobs',1)
        if type(max_jobs) is not int:
            raise HTTPException(status_code=400,detail='Invalid worker limit')
        response_selector=bool(body.get('response_id') or body.get('response_reference'))
        job_selector=bool(body.get('job_id') or body.get('idempotency_key'))
        force_regeneration=body.get('force_report_regeneration',False)
        if type(force_regeneration) is not bool:
            raise HTTPException(status_code=400,detail='Report regeneration selector must be boolean')
        if response_selector==job_selector:
            raise HTTPException(status_code=400,detail='Select exactly one response-ingestion or exact-job mode')
        if response_selector and (max_jobs!=0 or body.get('stage') or body.get('job_id') or body.get('idempotency_key')):
            raise HTTPException(status_code=400,detail='Response ingestion must be isolated with max_jobs=0')
        if job_selector and (max_jobs!=1 or not body.get('job_id') or not body.get('idempotency_key') or body.get('stage') not in {'RESEARCH','REPORT'}):
            raise HTTPException(status_code=400,detail='Exact-job mode requires matching ID/key, stage, and max_jobs=1')
        if force_regeneration and (not job_selector or body.get('stage')!='REPORT' or max_jobs!=1):
            raise HTTPException(status_code=400,detail='Forced regeneration requires exact-job REPORT mode')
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
                force_report_regeneration=force_regeneration)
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
    @app.post('/api/internal/personalization-batch-tick')
    async def scheduled_personalization_batch_tick(request:Request):
        expected=os.environ.get('OUTREACH_WORKER_TOKEN','')
        supplied=request.headers.get('authorization','')
        if len(expected)<32 or not hmac.compare_digest(supplied,'Bearer '+expected):
            raise HTTPException(status_code=401,detail='Worker authentication required')
        if not db.postgres:
            raise HTTPException(status_code=503,detail='Personalization recovery requires PostgreSQL locking')
        try:
            raw=bytearray()
            async for chunk in request.stream():
                if len(raw)+len(chunk)>1024:
                    raise HTTPException(status_code=413,detail='Worker request is too large')
                raw.extend(chunk)
            body=json.loads(raw or b'{}')
        except json.JSONDecodeError:
            raise HTTPException(status_code=400,detail='Invalid worker request')
        if body not in ({},None):
            raise HTTPException(status_code=400,detail='Personalization tick accepts no request fields')
        from .personalization_batch import _manifest,launch
        with db.transaction() as c:
            rows=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.status=='RUNNING',
                personalization_authorizations.c.total_budget_usd.in_(['0.50','2.50','5.00','OPEN_ENDED']),
                personalization_authorizations.c.approved_by.is_not(None),
                personalization_authorizations.c.approved_at.is_not(None))).mappings().all()
            grants=[]
            for row in rows:
                try:
                    ids=_manifest(row,c)
                except (TypeError,ValueError):
                    continue
                if ((len(ids)==10 and row['total_budget_usd']=='0.50')
                    or (len(ids)==50 and row['total_budget_usd']=='2.50')
                    or (len(ids)==100 and row['total_budget_usd']=='5.00')
                    or (len(ids)>100 and row['total_budget_usd']=='OPEN_ENDED' and row.get('campaign_id'))):
                    grants.append((row,ids))
        if not grants:
            return {'status':'IDLE','runner_active':db.personalization_batch_active()}
        if len(grants)!=1:
            raise HTTPException(status_code=409,detail='Multiple approved RUNNING personalization batches require administrator review')
        grant,ids=grants[0]
        active=db.personalization_batch_active()
        launched=False if active else launch(db,grant['id'])
        return {'status':'RUNNER_ACTIVE' if active else ('RECOVERY_LAUNCHED' if launched else 'RECOVERY_ALREADY_LOCAL'),
            'authorization_id':grant['id'],'candidate_ids_sha256':grant['candidate_ids_sha256'],
            'candidate_count':len(ids),'runner_active':active or launched}

    @app.post('/api/internal/historical-screening-recovery-tick')
    async def historical_screening_recovery_tick(request:Request):
        """Recover only the frozen historical-screen campaign from Neon triggers."""
        expected=os.environ.get('OUTREACH_HISTORICAL_CAMPAIGN_SCHEDULER_TOKEN','')
        supplied=request.headers.get('authorization','')
        if len(expected)<32 or not hmac.compare_digest(supplied,'Bearer '+expected):
            raise HTTPException(status_code=401,detail='Scheduler authentication required')
        if not db.postgres:
            raise HTTPException(status_code=503,detail='Campaign recovery requires PostgreSQL locking')
        invocation_header=request.headers.get('x-neon-trigger-invocation-id','')
        try:
            raw=bytearray()
            async for chunk in request.stream():
                if len(raw)+len(chunk)>2048:
                    raise HTTPException(status_code=413,detail='Scheduler request is too large')
                raw.extend(chunk)
            body=json.loads(raw or b'{}')
        except json.JSONDecodeError:
            raise HTTPException(status_code=400,detail='Invalid scheduler request')
        required={'trigger_name','invocation_id','scheduled_at','campaign_id',
            'authorization_id','manifest_sha256'}
        if (not isinstance(body,dict) or set(body)!=required
                or body.get('trigger_name')!=HISTORICAL_SCHEDULER_TRIGGER_NAME
                or body.get('campaign_id')!=HISTORICAL_CAMPAIGN_ID
                or body.get('authorization_id')!=HISTORICAL_AUTHORIZATION_ID
                or body.get('manifest_sha256')!=HISTORICAL_EXECUTION_MANIFEST_SHA256
                or not isinstance(body.get('invocation_id'),str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{12,128}',body['invocation_id'])
                or not hmac.compare_digest(invocation_header,body['invocation_id'])):
            raise HTTPException(status_code=400,detail='Invalid or unverified Neon trigger invocation')
        try:
            scheduled_at=datetime.fromisoformat(str(body['scheduled_at']).replace('Z','+00:00'))
            if scheduled_at.tzinfo is None:
                raise ValueError
        except (TypeError,ValueError):
            raise HTTPException(status_code=400,detail='Invalid scheduled time')

        campaign_id=HISTORICAL_CAMPAIGN_ID
        authorization_id=HISTORICAL_AUTHORIZATION_ID
        manifest_sha256=HISTORICAL_EXECUTION_MANIFEST_SHA256
        from .personalization_batch import _manifest,launch
        with db.transaction() as c:
            campaign=c.execute(select(personalization_campaigns).where(
                personalization_campaigns.c.id==campaign_id,
                personalization_campaigns.c.authorization_id==authorization_id)).mappings().first()
            grant=c.execute(select(personalization_authorizations).where(
                personalization_authorizations.c.id==authorization_id,
                personalization_authorizations.c.campaign_id==campaign_id,
                personalization_authorizations.c.status=='RUNNING')).mappings().first()
            if not campaign or not grant:
                return {'status':'IDLE','campaign_id':campaign_id,'runner_active':db.personalization_batch_active()}
            try:
                ids=_manifest(grant,c)
            except (TypeError,ValueError):
                raise HTTPException(status_code=409,detail='Persisted campaign authorization failed exact-manifest validation')
            if (grant['candidate_ids_sha256']!=manifest_sha256
                    or campaign['execution_candidate_ids_sha256']!=manifest_sha256
                    or hashlib.sha256(json.dumps(ids,separators=(',',':')).encode()).hexdigest()!=manifest_sha256):
                raise HTTPException(status_code=409,detail='Persisted campaign manifest no longer matches its frozen authorization')
            event_id='neon-personalization-tick-'+hashlib.sha256(body['invocation_id'].encode()).hexdigest()
            existing=c.execute(select(events.c.id).where(events.c.id==event_id)).scalar_one_or_none()
            if existing:
                return {'status':'DUPLICATE_TICK','campaign_id':campaign_id,
                    'authorization_id':authorization_id,'candidate_ids_sha256':manifest_sha256,
                    'runner_active':db.personalization_batch_active()}
            c.execute(events.insert().values(id=event_id,entity_id=campaign_id,
                event='PERSONALIZATION_BATCH_SCHEDULER_TICK',
                detail=json.dumps({'scheduler':'NEON_FUNCTION_TRIGGER','trigger_name':body['trigger_name'],
                    'invocation_id':body['invocation_id'],'scheduled_at':scheduled_at.isoformat(),
                    'authorization_id':authorization_id,'candidate_ids_sha256':manifest_sha256,
                    'status':'TICK_ACCEPTED'},sort_keys=True,separators=(',',':')),created_at=now()))
        active=db.personalization_batch_active()
        launched=False if active else launch(db,authorization_id)
        result_status='RUNNER_ACTIVE' if active else ('RECOVERY_LAUNCHED' if launched else 'RECOVERY_ALREADY_LOCAL')
        with db.transaction() as c:
            prior=c.execute(select(events.c.detail).where(events.c.id==event_id)).scalar_one_or_none()
            detail=json.loads(prior or '{}');detail['status']=result_status
            c.execute(events.update().where(events.c.id==event_id).values(
                detail=json.dumps(detail,sort_keys=True,separators=(',',':'))))
        return {'status':result_status,
            'campaign_id':campaign_id,'authorization_id':authorization_id,
            'candidate_count':len(ids),'candidate_ids_sha256':manifest_sha256,'runner_active':active or launched}
    return app
