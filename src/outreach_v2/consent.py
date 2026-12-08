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

def approve_manual_identity_verification(db,submission_id,operator_email,evidence):
    """Admin attests to an unverified respondent using cited first-party email evidence."""
    required={'message_id','from_email','received_at','subject','confirmation_excerpt','review_note'}
    if not isinstance(evidence,dict) or set(evidence)!=required or any(not str(evidence[k] or '').strip() for k in required):
        raise ValueError('Email correspondence reference, sender, date, subject, confirmation excerpt, and review note are required')
    email=str(evidence['from_email']).strip().lower()
    if not EMAIL.fullmatch(email):raise ValueError('Correspondence sender must be a valid email address')
    stamp=now()
    with db.transaction(serialized=True) as c:
        submission=c.execute(select(submissions).where(submissions.c.id==submission_id)).mappings().first()
        if not submission:raise LookupError('Response not found')
        if submission['status']!='BLOCKED_IDENTITY':raise PermissionError('Only an identity-blocked response can be manually verified')
        if submission['authorization']!='YES':raise PermissionError('Explicit YES research authorization is required')
        if not submission['invitation_id']:raise PermissionError('Response has no exact original invitation match')
        inv=c.execute(select(invitations).where(invitations.c.id==submission['invitation_id'])).mappings().one()
        candidate=c.execute(select(candidates).where(candidates.c.id==inv['candidate_id'])).mappings().one()
        raw=parse(submission['raw']) or {};answers=raw.get('answers') or {}
        if str(answers.get('Invitation Reference') or '').strip()!=inv['reference']:
            raise PermissionError('Response reference does not match the original invitation')
        if (not submission['representative_name'] or not submission['representative_role'] or
                not EMAIL.fullmatch(str(submission['representative_email'] or '')) or
                str(submission['representative_email']).strip().lower()!=email):
            raise PermissionError('Correspondence sender must match the respondent business email on the response')
        if not submission['submitted_at'] or candidate['suppressed']:
            raise PermissionError('Submission timestamp or active candidate status is invalid')
        if (answers.get('Do you confirm that you are authorized to provide this permission on behalf of your business?') or '').strip().casefold() not in {'yes','yes, i confirm'} and submission['interest']!='NOT_ASKED':
            raise PermissionError('The response must affirm authority to provide business permission')
        authority=parse(inv['authority']) or {}
        if authority.get('website')!=inv['website'] or host(candidate['website'])!=host(inv['website']):
            raise PermissionError('Original invitation website scope no longer matches the candidate')
        if c.scalar(select(func.count()).select_from(submissions).where(
                submissions.c.invitation_id==inv['id'],submissions.c.status=='AUTHORIZED')):
            raise PermissionError('This invitation already has an authorized response; duplicate research is blocked')
        job=c.execute(select(jobs).where(jobs.c.invitation_id==inv['id'])).mappings().first()
        if job and job['status'] in {'RUNNING','COMPLETED'}:
            raise PermissionError('A research job for this invitation is already running or completed')
        if job and job['engine_job_id']:
            raise PermissionError('An Engine job already exists for this invitation; duplicate execution is blocked')
        message_id=str(evidence['message_id']).strip()
        verification={'id':'admin-manual-'+sha(submission_id+':'+message_id)[:20],
            'provider':'ADMIN_MANUAL_EMAIL_CORRESPONDENCE','operator':str(operator_email or '').strip().lower(),
            'respondent_email':email,'message_id':message_id,'from_email':email,
            'received_at':str(evidence['received_at']).strip(),'subject':str(evidence['subject']).strip(),
            'confirmation_excerpt':str(evidence['confirmation_excerpt']).strip()[:1000],
            'review_note':str(evidence['review_note']).strip()[:1000],
            'invitation_reference':inv['reference'],'invitation_recipient':inv['recipient'],
            'website':inv['website'],'reviewed_at':stamp}
        c.execute(submissions.update().where(submissions.c.id==submission_id).values(
            status='AUTHORIZED',reason='ADMIN manually verified respondent against cited business-owner email correspondence',
            identity_provider='ADMIN_MANUAL_EMAIL_CORRESPONDENCE',identity_verified_email=email,identity_reference=message_id))
        c.execute(invitations.update().where(invitations.c.id==inv['id']).values(consent_status='AUTHORIZED'))
        job_id='job-'+sha(inv['id'])[:24];key='outreach-v2:'+inv['id']
        if job:
            c.execute(jobs.update().where(jobs.c.id==job['id']).values(submission_id=submission_id,status='QUEUED',stage='RESEARCH',
                next_attempt_at=stamp,lease_until=None,lease_token=None,error=None,updated_at=stamp))
        else:
            _upsert_research_job(c,db,inv,submission_id,stamp)
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=inv['id'],event='ADMIN_MANUAL_IDENTITY_VERIFIED',
            detail=dump(verification),created_at=stamp))
        return {'status':'AUTHORIZED','submission_id':submission_id,'invitation_id':inv['id'],
            'invitation_reference':inv['reference'],'job_id':job_id,'idempotency_key':key,
            'identity_source':'ADMIN_MANUAL_EMAIL_CORRESPONDENCE'}

def _upsert_research_job(c,db,inv,submission_id,stamp):
    db.upsert(c,jobs,[dict(id='job-'+sha(inv['id'])[:24],invitation_id=inv['id'],submission_id=submission_id,
        status='QUEUED',stage='RESEARCH',idempotency_key='outreach-v2:'+inv['id'],property_id=None,audit_id=None,
        opportunity_ids=None,engine_job_id=None,result_id=None,result=None,attempts=0,next_attempt_at=stamp,
        lease_until=None,lease_token=None,error=None,created_at=stamp,started_at=None,completed_at=None,updated_at=stamp)],update=False)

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
    parsed=parse_sheet_row(row)
    # Identity is the immutable content fingerprint, not a spreadsheet row number.
    verification=verified_identity or {}
    ident='submission-'+sha(dump({'answers':row,'verified_identity':verification,'source_response_id':source_response_id}));stamp=now()
    with db.transaction(serialized=True) as c:
        prior=c.execute(select(submissions.c.status).where(submissions.c.id==ident)).first()
        if prior:
            return 'DUPLICATE'
        # A historic sheet-only ingestion may have persisted this same response
        # before Forms exposed its response ID. Match its immutable business
        # fields and normalized timestamp so the richer API row cannot duplicate it.
        if parsed.invitation_reference and parsed.submitted_at:
            candidates=c.execute(select(submissions.c.id,submissions.c.submitted_at).where(
                submissions.c.reference==parsed.invitation_reference,
                func.lower(submissions.c.representative_email)==parsed.contact_email.lower())).all()
            if any(_submission_time_key(item.submitted_at)==_submission_time_key(parsed.submitted_at)
                   for item in candidates if _submission_time_key(item.submitted_at)):
                return 'DUPLICATE'
        inv=c.execute(select(invitations).where(invitations.c.reference==parsed.invitation_reference)).mappings().first() if parsed.invitation_reference else None
        status=('DECLINED_UNMATCHED' if parsed.research_interest=='NO' and not parsed.invitation_reference
                else 'BLOCKED_REFERENCE');reason=('No invitation reference is present on this No-branch submission; decline recorded without linking it to an invitation'
                if parsed.research_interest=='NO' and not parsed.invitation_reference else 'Unknown exact invitation reference')
        if inv:
            candidate=c.execute(select(candidates).where(candidates.c.id==inv['candidate_id'])).mappings().one()
            authority=parse(inv['authority']);email=parsed.contact_email.lower()
            known=c.execute(select(submissions).where(submissions.c.invitation_id==inv['id'])).mappings().all()
            current_design=parsed.research_interest=='NOT_ASKED'
            conflicting=any(
                (r['authorization'] in {'YES','NO'} and parsed.research_authorization in {'YES','NO'}
                 and r['authorization']!=parsed.research_authorization)
                or (r['interest']=='NO' and current_design)
                or (not current_design and r['interest'] in {'YES','NO'}
                    and r['interest']!=parsed.research_interest and r['interest']!='NOT_ASKED')
                for r in known)
            if inv['consent_status'] in {'BLOCKED_CONFLICT','WITHDRAWN'}:
                status=inv['consent_status'];reason='Prior conflicting or withdrawn authorization remains blocked'
            elif conflicting:
                status='BLOCKED_CONFLICT';reason='Conflicting interest/authorization submissions'
            elif not current_design and parsed.research_interest not in {'YES','NO'}:
                status='BLOCKED_CONSENT';reason='A valid historical participation decision is required'
            elif not current_design and parsed.research_interest=='NO':
                status='DECLINED';reason='Respondent declined participation'
            elif parsed.research_authorization=='NO':
                status='DECLINED';reason='Respondent declined research authorization'
            elif parsed.research_authorization!='YES':
                status='BLOCKED_CONSENT';reason='An explicit YES or NO research authorization answer is required'
            elif candidate['suppressed']:
                status='WITHDRAWN';reason='Candidate suppressed or authorization withdrawn'
            elif not parsed.representative_name or not parsed.representative_role or not EMAIL.fullmatch(email):
                status='BLOCKED_IDENTITY';reason='Representative identity is incomplete'
            elif not parsed.submitted_at:
                status='BLOCKED_IDENTITY';reason='Submission timestamp is missing'
            # Resolve company name and exact site from the immutable invitation reference.
            # Removed respondent fields were self-reported and are not part of the contract.
            elif not current_design and str(row.get('Do you confirm that you are authorized to provide this permission on behalf of your business?') or '').strip().casefold() not in {'yes','yes, i confirm'}:
                status='BLOCKED_IDENTITY';reason='Representative has not affirmed authority to provide permission'
            elif authority.get('website')!=inv['website'] or host(candidate['website'])!=host(inv['website']):
                status='BLOCKED_SCOPE';reason='Current company website does not match the invited scope'
            elif (binding:=authority.get('owner_identity_binding') or {}) and \
                    binding.get('candidate_id')==candidate['id'] and binding.get('invitation_id')==inv['id'] and \
                    binding.get('invitation_reference')==inv['reference'] and binding.get('website')==inv['website'] and \
                    binding.get('invitation_recipient','').lower()==inv['recipient'].lower() and \
                    binding.get('verified_respondent_email','').lower()==str(verification.get('email') or '').lower() and \
                    binding.get('identity_source')=='GOOGLE_FORMS_VERIFIED_RESPONDENT_EMAIL' and \
                    binding.get('authorization')=='EXPLICIT_OWNER_CONTROLLED_STAGING_BINDING' and \
                    bool(binding.get('recorded_at')) and \
                    verification.get('provider')=='GOOGLE_FORMS_VERIFIED' and \
                    verification.get('email_collection_type')=='VERIFIED' and bool(verification.get('response_id')):
                status='AUTHORIZED';reason='Exact audited owner-test binding to Google Forms verified respondent identity'
            elif verification.get('provider')=='GOOGLE_FORMS_VERIFIED' and verification.get('email_collection_type')=='VERIFIED':
                verified_email=str(verification.get('email') or '').strip().lower()
                if (verified_email and verification.get('response_id') and verified_email==email==inv['recipient'].lower()):
                    status='AUTHORIZED';reason='Google Forms verified the respondent account; it matches the original first-party invitation recipient and exact website scope'
                else:
                    status='BLOCKED_IDENTITY';reason='Verified Google respondent account does not match the representative email and original invitation recipient'
            else:
                # The form's business-email question is self-reported. A match to
                # that field alone or possession of a public reference is not proof.
                status='BLOCKED_IDENTITY';reason='Form email is self-reported; Google Forms has not independently verified the respondent account'
            if known and parsed.research_authorization=='YES' and (current_design or parsed.research_interest=='YES') and any(r['status']=='AUTHORIZED' for r in known) and status=='AUTHORIZED':
                status='DUPLICATE_CONSENT';reason='Authorization already bound; no additional research job'
        c.execute(submissions.insert().values(id=ident,invitation_id=inv['id'] if inv else None,reference=parsed.invitation_reference,
            interest=parsed.research_interest,authorization=parsed.research_authorization,
            representative_name=parsed.representative_name,representative_role=parsed.representative_role,
            representative_email=parsed.contact_email,submitted_at=parsed.submitted_at,received_at=stamp,
            identity_provider=verification.get('provider'),identity_verified_email=verification.get('email'),
            identity_reference=verification.get('response_id'),status=status,reason=reason,
            raw=dump({'answers':row,'verified_identity':verification,'source_response_id':source_response_id})))
        if inv and status!='DUPLICATE_CONSENT':
            c.execute(invitations.update().where(invitations.c.id==inv['id']).values(consent_status=status))
            if status=='AUTHORIZED':
                _upsert_research_job(c,db,inv,ident,stamp)
            else:
                c.execute(jobs.update().where(jobs.c.invitation_id==inv['id']).values(status='BLOCKED_CONSENT',error=reason,updated_at=stamp))
            detail={'reason':reason}
            if status=='AUTHORIZED' and verification.get('provider')=='GOOGLE_FORMS_VERIFIED':
                detail.update({'response_id':verification.get('response_id'),'verified_respondent_email':verification.get('email'),
                    'invitation_recipient':inv['recipient'],'website':inv['website'],'identity_binding_id':(authority.get('owner_identity_binding') or {}).get('id')})
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=inv['id'],event=status,detail=dump(detail),created_at=stamp))
        return status
