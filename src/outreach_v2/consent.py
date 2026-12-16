"""Authenticated Sheets responses, independent decisions and immutable scope binding."""
import uuid
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
from sqlalchemy import select,func
from .db import invitations,submissions,jobs,candidates,events,now
from .migrate import dump,parse,sha
from .template import host,EMAIL
from outreach_agent.google_forms_integration import parse_sheet_row

REQUIRED_HEADERS={
 'Invitation Reference','Is your company interested in participating in this research?',
 'Does your company authorize our research team to conduct the research described above?',
 'Full Name of the Authorized Company Representative','Job Title of the Authorized Company Representative',
 'Business Email Address of the Authorized Company Representative','Timestamp',
 'Do you confirm that you are authorized to provide this permission on behalf of your business?'}
CURRENT_FORM_HEADERS={
 'Invitation Reference','Does your company authorize our research team to conduct the research described above?',
 'Your full name','Your job title','Your business email address','Timestamp'}

BUSINESS_RESEARCH_STAGE = 'BUSINESS_RESEARCH'
BUSINESS_EXPERIMENT_RESEARCH_STAGE = 'BUSINESS_EXPERIMENT_RESEARCH'
BUSINESS_EXPERIMENT_V2_RESEARCH_STAGE = 'BUSINESS_EXPERIMENT_V2_RESEARCH'
BUSINESS_EXPERIMENT_V3_RESEARCH_STAGE = 'BUSINESS_EXPERIMENT_V3_RESEARCH'
BUSINESS_ROUTINE_RESEARCH_STAGE = 'BUSINESS_ROUTINE_RESEARCH'
BUSINESS_REPORT_STAGE = 'BUSINESS_REPORT'

def record_owner_identity_binding(db,invitation_id,verified_respondent_email,operator_email):
    """Persist an audited binding between one invitation and a verified account.

    The ADMIN action records the intended respondent account; explicit
    authorization still requires Forms-verified identity and the existing scope checks.
    """
    email=str(verified_respondent_email or '').strip().lower()
    if not EMAIL.fullmatch(email):raise ValueError('A valid Google Forms respondent email is required')
    with db.transaction(serialized=True) as c:
        inv=c.execute(select(invitations).where(invitations.c.id==invitation_id)).mappings().first()
        if not inv:raise LookupError('Invitation not found')
        candidate=c.execute(select(candidates).where(candidates.c.id==inv['candidate_id'])).mappings().one()
        authority=parse(inv['authority']) or {}
        if (authority.get('website')!=inv['website'] or candidate['website']!=inv['website']
                or not inv['reference'] or not inv['recipient']):
            raise PermissionError('Invitation, candidate website, and immutable invitation scope must match before identity binding')
        authority=parse(inv['authority']) or {};binding={
            'id':'owner-binding-'+sha(inv['id']+':'+email)[:20],
            'candidate_id':candidate['id'],'invitation_id':inv['id'],'invitation_reference':inv['reference'],
            'website':inv['website'],'invitation_recipient':inv['recipient'],
            'verified_respondent_email':email,'identity_source':'GOOGLE_FORMS_VERIFIED_RESPONDENT_EMAIL',
            'operator':str(operator_email or '').strip().lower(),
            'authorization':'EXPLICIT_OWNER_CONTROLLED_STAGING_BINDING','recorded_at':now()}
        prior=authority.get('owner_identity_binding')
        if prior:
            if {k:v for k,v in prior.items() if k!='recorded_at'}!={k:v for k,v in binding.items() if k!='recorded_at'}:
                raise PermissionError('A conflicting owner identity binding is already recorded')
            return 'ALREADY_RECORDED'
        authority['owner_identity_binding']=binding
        c.execute(invitations.update().where(invitations.c.id==inv['id']).values(authority=dump(authority)))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=inv['id'],event='OWNER_TEST_IDENTITY_BOUND',
            detail=dump(binding),created_at=now()))
        return 'RECORDED'

def approve_manual_respondent_review(db,submission_id,operator_email,review_note):
    """Resolve one ambiguous Forms response using its saved form/invitation evidence."""
    note=str(review_note or '').strip()
    if not note:raise ValueError('A short ADMIN review note is required')
    stamp=now()
    with db.transaction(serialized=True) as c:
        sub=c.execute(select(submissions).where(submissions.c.id==submission_id)).mappings().first()
        if not sub:raise LookupError('Response not found')
        if sub['status'] not in {'BLOCKED_IDENTITY','BLOCKED_REFERENCE','BLOCKED_SCOPE','BLOCKED_CONFLICT','BLOCKED_CONSENT'}:
            raise PermissionError('Only an ambiguous response in manual review can be resolved')
        if sub['authorization']!='YES' or sub['interest']=='NO':raise PermissionError('Explicit YES research authorization and no negative participation response are required')
        if not sub['invitation_id']:raise PermissionError('Response has no exact original invitation match')
        inv=c.execute(select(invitations).where(invitations.c.id==sub['invitation_id'])).mappings().one()
        candidate=c.execute(select(candidates).where(candidates.c.id==inv['candidate_id'])).mappings().one()
        raw=parse(sub['raw']) or {};answers=raw.get('answers') or {}
        if str(answers.get('Invitation Reference') or '').strip()!=inv['reference']:
            raise PermissionError('Response reference does not match the original invitation')
        if (not sub['representative_name'] or not sub['representative_role'] or
                not EMAIL.fullmatch(str(sub['representative_email'] or '')) or not sub['submitted_at']):
            raise PermissionError('Required respondent information is incomplete')
        if not _declared_authority(answers,sub['representative_role']):
            raise PermissionError('Respondent must declare authority to authorize research')
        if candidate['suppressed'] or host(candidate['website'])!=host(inv['website']):
            raise PermissionError('The invited business is suppressed or its website scope changed')
        if c.scalar(select(func.count()).select_from(submissions).where(
                submissions.c.invitation_id==inv['id'],submissions.c.status=='AUTHORIZED')):
            raise PermissionError('This invitation already has an authorized response; duplicate research is blocked')
        job=c.execute(select(jobs).where(jobs.c.invitation_id==inv['id'])).mappings().first()
        if job and (job['status'] in {'RUNNING','COMPLETED'} or job['engine_job_id']):
            raise PermissionError('A GEO Engine job already exists for this invitation; duplicate execution is blocked')
        audit={'provider':'ADMIN_MANUAL_FORM_REVIEW','operator':str(operator_email or '').strip().lower(),
            'review_note':note[:1000],'invitation_reference':inv['reference'],'invitation_recipient':inv['recipient'],
            'website':inv['website'],'respondent_email':str(sub['representative_email']).strip().lower(),
            'respondent_name':sub['representative_name'],'respondent_role':sub['representative_role'],
            'source_response_id':raw.get('source_response_id'),'reviewed_at':stamp}
        c.execute(submissions.update().where(submissions.c.id==submission_id).values(
            status='AUTHORIZED',reason='ADMIN resolved ambiguous questionnaire response using saved form and invitation evidence',
            identity_provider='ADMIN_MANUAL_FORM_REVIEW',identity_verified_email=None,
            identity_reference=raw.get('source_response_id') or inv['reference']))
        c.execute(invitations.update().where(invitations.c.id==inv['id']).values(consent_status='AUTHORIZED'))
        job_id='job-'+sha(inv['id'])[:24];key='outreach-v2:'+inv['id']
        if job:
            c.execute(jobs.update().where(jobs.c.id==job['id']).values(submission_id=submission_id,status='QUEUED',stage=job['stage'],
                next_attempt_at=stamp,lease_until=None,lease_token=None,error=None,updated_at=stamp))
        else:_upsert_research_job(c,db,inv,submission_id,stamp,fixture=candidate['fixture'])
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=inv['id'],event='ADMIN_MANUAL_FORM_REVIEW_RESOLVED',
            detail=dump(audit),created_at=stamp))
        return {'status':'AUTHORIZED','submission_id':submission_id,'invitation_id':inv['id'],
            'invitation_reference':inv['reference'],'job_id':job_id,'idempotency_key':key,
            'identity_source':'ADMIN_MANUAL_FORM_REVIEW'}

def _upsert_research_job(c,db,inv,submission_id,stamp,*,fixture=False):
    db.upsert(c,jobs,[dict(id='job-'+sha(inv['id'])[:24],invitation_id=inv['id'],submission_id=submission_id,
        status='QUEUED',stage='RESEARCH' if fixture else BUSINESS_ROUTINE_RESEARCH_STAGE,idempotency_key='outreach-v2:'+inv['id'],property_id=None,audit_id=None,
        opportunity_ids=None,engine_job_id=None,result_id=None,result=None,attempts=0,next_attempt_at=stamp,
        lease_until=None,lease_token=None,error=None,created_at=stamp,started_at=None,completed_at=None,updated_at=stamp)],update=False)

def _email_domain_matches_business(email,inv,candidate):
    """Match exact invitation recipient or the invited site's exact company domain.

    A domain match is only one factor: callers also require the exact invitation,
    respondent name and role, declared authority, and explicit YES consent. It
    never asserts mailbox ownership.
    """
    email=str(email or '').strip().casefold()
    recipient=str(inv.get('recipient') or '').strip().casefold()
    if email and email==recipient:return 'EXACT_INVITATION_RECIPIENT'
    domain=email.rsplit('@',1)[-1] if '@' in email else ''
    website_domain=host(candidate.get('website') or inv.get('website'))
    candidate_domain=str(candidate.get('domain') or '').strip().casefold().removeprefix('www.')
    if '://' in candidate_domain: candidate_domain=host(candidate_domain)
    company_domains={d for d in (website_domain,candidate_domain) if d}
    if any(domain==d or domain.endswith('.'+d) for d in company_domains):
        return 'SAME_COMPANY_DOMAIN'
    return None

_AUTHORITY_ROLES=('owner','co-owner','proprietor','founder','president','chief executive','ceo',
    'managing partner','partner','principal','authorized representative','authorised representative')
_AUTHORITY_FIELDS=(
    'Do you confirm that you are authorized to provide this permission on behalf of your business?',
    'Are you authorized to provide this permission on behalf of your business?',
    'I confirm that I am authorized to provide permission on behalf of my business')

def _declared_authority(row,role):
    for field in _AUTHORITY_FIELDS:
        if field in row:
            return str(row.get(field) or '').strip().casefold() in {'yes','yes, i confirm','i confirm','true'}
    normalized=' '.join(str(role or '').casefold().replace('&',' and ').split())
    return any(term in normalized for term in _AUTHORITY_ROLES)

def _submission_time_key(value):
    try:
        raw=str(value or '').strip()
        try:parsed=datetime.fromisoformat(raw.replace('Z','+00:00'))
        except ValueError:
            parsed=None
            for pattern in ('%m/%d/%Y %H:%M:%S','%m/%d/%Y %H:%M','%m/%d/%Y %I:%M:%S %p','%m/%d/%Y %I:%M %p'):
                try:
                    parsed=datetime.strptime(raw,pattern).replace(tzinfo=ZoneInfo('America/New_York'));break
                except ValueError:continue
            if parsed is None:return None
        if parsed.tzinfo is None:parsed=parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).replace(microsecond=0)
    except ValueError:return None

def process(db,row,verified_identity=None,source_response_id=None):
    parsed=parse_sheet_row(row);verification=verified_identity or {};stamp=now()
    ident='submission-'+sha(dump({'answers':row,'verified_identity':verification,'source_response_id':source_response_id}))
    reusable_statuses={'BLOCKED_IDENTITY','BLOCKED_REFERENCE','BLOCKED_SCOPE','BLOCKED_CONFLICT','BLOCKED_CONSENT'}
    with db.transaction(serialized=True) as c:
        reusable_id=None
        prior=c.execute(select(submissions.c.id,submissions.c.status).where(submissions.c.id==ident)).first()
        if prior:
            if prior.status not in reusable_statuses:return 'DUPLICATE'
            reusable_id=prior.id
        if parsed.invitation_reference and parsed.submitted_at:
            existing=c.execute(select(submissions.c.id,submissions.c.submitted_at,submissions.c.status).where(
                submissions.c.reference==parsed.invitation_reference,
                func.lower(submissions.c.representative_email)==parsed.contact_email.lower())).all()
            match=next((item for item in existing if _submission_time_key(item.submitted_at)==_submission_time_key(parsed.submitted_at)),None)
            if match:
                if match.status not in reusable_statuses:return 'DUPLICATE'
                reusable_id=match.id
        ident=reusable_id or ident
        inv=c.execute(select(invitations).where(invitations.c.reference==parsed.invitation_reference)).mappings().first() if parsed.invitation_reference else None
        authority=parse(inv['authority']) or {} if inv else {}
        candidate=c.execute(select(candidates).where(candidates.c.id==inv['candidate_id'])).mappings().first() if inv else None
        status=('DECLINED_UNMATCHED' if parsed.research_authorization=='NO' and not inv
                else 'BLOCKED_REFERENCE')
        reason=('Explicit NO consent received without a matching invitation; response retained as rejected'
                if parsed.research_authorization=='NO' and not inv else 'No exact matching invitation reference')
        audit={}
        if inv:
            email=str(parsed.contact_email or '').strip().casefold()
            known=c.execute(select(submissions).where(submissions.c.invitation_id==inv['id'])).mappings().all()
            current_design=parsed.research_interest=='NOT_ASKED'
            conflicting=any(
                (r['authorization'] in {'YES','NO'} and parsed.research_authorization in {'YES','NO'} and r['authorization']!=parsed.research_authorization)
                or (r['interest']=='NO' and current_design)
                or (not current_design and r['interest'] in {'YES','NO'} and r['interest']!=parsed.research_interest and r['interest']!='NOT_ASKED')
                for r in known)
            authority_field_present=any(field in row for field in _AUTHORITY_FIELDS)
            declared_authority=_declared_authority(row,parsed.representative_role)
            email_match=_email_domain_matches_business(email,inv,candidate or {})
            if inv['consent_status'] in {'BLOCKED_CONFLICT','WITHDRAWN'}:
                status=inv['consent_status'];reason='Prior conflicting or withdrawn authorization remains blocked'
            elif conflicting:
                status='BLOCKED_CONFLICT';reason='Conflicting interest or authorization responses require manual review'
            elif parsed.research_authorization=='NO' or (not current_design and parsed.research_interest=='NO'):
                status='DECLINED';reason='Respondent explicitly declined research participation'
            elif parsed.research_authorization!='YES':
                status='BLOCKED_CONSENT';reason='Explicit YES research authorization is required'
            elif candidate and candidate['suppressed']:
                status='WITHDRAWN';reason='Business is suppressed or consent has been withdrawn'
            elif not parsed.representative_name or not parsed.representative_role or not EMAIL.fullmatch(email):
                status='BLOCKED_IDENTITY';reason='Required respondent name, role, or valid business email is missing'
            elif not parsed.submitted_at:
                status='BLOCKED_IDENTITY';reason='Questionnaire submission timestamp is missing'
            elif not declared_authority:
                status='BLOCKED_IDENTITY';reason='Respondent did not declare authority to authorize research'
            elif authority.get('website')!=inv['website'] or not candidate or host(candidate['website'])!=host(inv['website']):
                status='BLOCKED_SCOPE';reason='Invitation and current business website scope do not match'
            elif not email_match:
                status='BLOCKED_IDENTITY';reason='Submitted business email does not match the invitation recipient or invited business domain'
            else:
                prior_authorized=any(r['status']=='AUTHORIZED' and r['id']!=ident for r in known)
                existing_job=c.execute(select(jobs).where(jobs.c.invitation_id==inv['id'])).mappings().first()
                if prior_authorized or (existing_job and (existing_job['status'] in {'RUNNING','COMPLETED'} or existing_job['engine_job_id'])):
                    status='BLOCKED_CONFLICT';reason='An authorized response or GEO Engine job already exists for this invitation'
                else:
                    status='AUTHORIZED'
                    reason=('Exact invitation recipient matches the submitted form email' if email_match=='EXACT_INVITATION_RECIPIENT'
                            else 'Submitted form email uses the invited business website domain')
                    audit={'provider':'INVITATION_AND_FORM_CONSENT_MATCH','invitation_reference':inv['reference'],
                        'invitation_recipient':inv['recipient'],'website':inv['website'],'business_email':email,
                        'email_match':email_match,'respondent_name':parsed.representative_name,
                        'respondent_role':parsed.representative_role,
                        'authority_basis':'explicit_form_declaration' if authority_field_present else 'self_declared_owner_role',
                        'research_authorization':'YES','source_response_id':source_response_id,
                        'submitted_at':parsed.submitted_at,'recorded_at':stamp,
                        'mailbox_ownership_verified':False,'google_identity_verified':False}
        values=dict(invitation_id=inv['id'] if inv else None,reference=parsed.invitation_reference,
            interest=parsed.research_interest,authorization=parsed.research_authorization,
            representative_name=parsed.representative_name,representative_role=parsed.representative_role,
            representative_email=parsed.contact_email,submitted_at=parsed.submitted_at,received_at=stamp,
            identity_provider=('INVITATION_AND_FORM_CONSENT_MATCH' if status=='AUTHORIZED' else verification.get('provider')),
            identity_verified_email=(verification.get('email') if verification.get('provider')=='GOOGLE_FORMS_VERIFIED' else None),
            identity_reference=(source_response_id or verification.get('response_id') or (f"form-match:{inv['reference']}" if status=='AUTHORIZED' and inv else None)),
            status=status,reason=reason,
            raw=dump({'answers':row,'verified_identity':verification,'source_response_id':source_response_id,
                'automatic_identity_consent_match':audit or None}))
        if reusable_id:
            c.execute(submissions.update().where(submissions.c.id==ident).values(**values))
        else:
            c.execute(submissions.insert().values(id=ident,**values))
        if inv and status!='DUPLICATE_CONSENT':
            c.execute(invitations.update().where(invitations.c.id==inv['id']).values(consent_status=status))
            if status=='AUTHORIZED':
                job=c.execute(select(jobs).where(jobs.c.invitation_id==inv['id'])).mappings().first()
                if job:
                    c.execute(jobs.update().where(jobs.c.id==job['id']).values(submission_id=ident,status='QUEUED',stage=job['stage'],
                        next_attempt_at=stamp,lease_until=None,lease_token=None,error=None,updated_at=stamp))
                else:_upsert_research_job(c,db,inv,ident,stamp,fixture=candidate['fixture'])
                event='RESPONDENT_CONSENT_AUTO_MATCHED' if audit else status
                detail=audit or {'reason':reason}
            else:
                c.execute(jobs.update().where(jobs.c.invitation_id==inv['id']).values(status='BLOCKED_CONSENT',error=reason,updated_at=stamp))
                event=status;detail={'reason':reason,'source_response_id':source_response_id}
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=inv['id'],event=event,detail=dump(detail),created_at=stamp))
        elif not inv:
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event=status,
                detail=dump({'reason':reason,'source_response_id':source_response_id,'reference':parsed.invitation_reference}),created_at=stamp))
        return status
