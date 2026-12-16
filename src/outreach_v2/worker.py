"""One durable scheduler tick. No browser timer or web-process background loop."""
from __future__ import annotations
import hashlib,hmac,json,logging,os,tempfile,uuid
import re,zipfile
from io import BytesIO
from datetime import datetime,timedelta,timezone
from pathlib import Path
from sqlalchemy import select,or_,and_,exists
from .db import jobs,invitations,submissions,candidates,reports,deliveries,worker_runs,events,report_reviews,admin_users,email_templates,now
from .migrate import dump,parse,sha
from .consent import (BUSINESS_RESEARCH_STAGE,BUSINESS_EXPERIMENT_RESEARCH_STAGE,
    BUSINESS_EXPERIMENT_V2_RESEARCH_STAGE,BUSINESS_EXPERIMENT_V3_RESEARCH_STAGE,BUSINESS_ROUTINE_RESEARCH_STAGE,BUSINESS_REPORT_STAGE,
    process,_email_domain_matches_business,_declared_authority)
from .integrations import Sheets,Engine,GraphReports,ConfigurationBlocked,OutcomeUncertain,VerifiedFormResponse,UnverifiedFormResponse
from .template import same_site
from outreach_agent.google_forms_integration import parse_sheet_row
from outreach_agent.report_quality import (
    ROUTINE_VERSION, EXPERIMENT_VERSION, EXPERIMENT_V1, EXPERIMENT_V2, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_SOURCE_VERSION, EXPERIMENT_LOCKED_VERSION, EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION, EXPERIMENT_VERSIONS, LEGACY_ISSUE,
    RENDERER as BUSINESS_RENDERER, assess_report, controlled_evidence, report_evidence, same_business_site,
)

BUSINESS_REPORT_VERSION = EXPERIMENT_VERSION
BUSINESS_REPORT_VERSIONS = ('business-v2','business-v3',*EXPERIMENT_VERSIONS)
CONTROLLED_REPORT_VERSIONS = ('business-v3',*(v for v in EXPERIMENT_VERSIONS if v!=ROUTINE_VERSION))
EXPERIMENT_FOLLOWUP_PARENTS = {EXPERIMENT_V2:EXPERIMENT_V1,EXPERIMENT_VERSION:EXPERIMENT_V2,
                               EXPERIMENT_REFINEMENT_VERSION:EXPERIMENT_VERSION,
                               EXPERIMENT_DEPTH_VERSION:EXPERIMENT_REFINEMENT_VERSION,
                               EXPERIMENT_SOURCE_VERSION:EXPERIMENT_DEPTH_VERSION,
                               EXPERIMENT_LOCKED_VERSION:EXPERIMENT_SOURCE_VERSION,
                               EXPERIMENT_FINAL_VERSION:EXPERIMENT_LOCKED_VERSION,
                               EXPERIMENT_GROUNDED_RETRY_VERSION:EXPERIMENT_FINAL_VERSION}
BUSINESS_RESEARCH_VERSIONS = {BUSINESS_RESEARCH_STAGE:'business-v3',
    BUSINESS_EXPERIMENT_RESEARCH_STAGE:EXPERIMENT_V1,BUSINESS_EXPERIMENT_V2_RESEARCH_STAGE:EXPERIMENT_V2,
    BUSINESS_EXPERIMENT_V3_RESEARCH_STAGE:BUSINESS_REPORT_VERSION,
    BUSINESS_ROUTINE_RESEARCH_STAGE:ROUTINE_VERSION}
BUSINESS_EDITION_STAGE = "BUSINESS_REPORT_EDITIONS"
BUSINESS_STAGES = {*BUSINESS_RESEARCH_VERSIONS,BUSINESS_REPORT_STAGE,BUSINESS_EDITION_STAGE}
BUSINESS_REVIEW_STAGE = 'ADMIN_REVIEW'

def later(seconds):return (datetime.now(timezone.utc)+timedelta(seconds=seconds)).isoformat()
def transition(c,job_id,**values):
    c.execute(jobs.update().where(jobs.c.id==job_id).values(updated_at=now(),**values))
    c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=job_id,event=values.get('status') or values.get('stage') or 'UPDATED',detail=dump({k:v for k,v in values.items() if k not in {'result','lease_token'}}),created_at=now()))

def claim(db,*,job_id=None,idempotency_key=None,stage=None,scheduled=False,controlled=False,force_report_regeneration=False,business_review_only=False,business_queue=False):
    if business_review_only and (not job_id or not idempotency_key or stage!='REPORT'):
        raise ValueError('Versioned research requires the exact existing Outreach job')
    research_only=os.environ.get('GEO_OUTREACH_RESEARCH_ENABLED','').strip().lower()=='true'
    delivery_enabled=os.environ.get('OUTREACH_REPORT_DELIVERY_ENABLED','').strip().lower()=='true'
    if (job_id or idempotency_key) and stage not in {'RESEARCH','REPORT'}:
        raise ValueError('Exact-job worker invocation must select RESEARCH or REPORT stage')
    # A scheduled tick may ingest all fresh Forms responses, but it may only
    # claim the one job explicitly named by the staging allowlist.  The
    # research and delivery switches gate those side-effecting stages before
    # a lease or attempt counter is changed.
    if job_id or idempotency_key:
        if stage=='DELIVERY' and not delivery_enabled:return None
    if job_id and idempotency_key:
        with db.transaction() as c:
            if not c.scalar(select(jobs.c.id).where(jobs.c.id==job_id,jobs.c.idempotency_key==idempotency_key)):
                return None
    with db.transaction(serialized=True) as c:
        eligible=[jobs.c.status.not_in(['BLOCKED_CONSENT','FAILED']),
                  or_(jobs.c.lease_until.is_(None),jobs.c.lease_until<now())]
        if not business_review_only:
            eligible.extend([jobs.c.stage.not_in(['DONE',BUSINESS_REVIEW_STAGE]),
                or_(jobs.c.next_attempt_at.is_(None),jobs.c.next_attempt_at<=now())])
        if not force_report_regeneration:
            eligible.append(jobs.c.status!='DRAFT_INCOMPLETE')
        if scheduled or research_only or business_review_only or business_queue:
            eligible.append(exists(select(submissions.c.id).select_from(
                invitations.join(submissions,submissions.c.invitation_id==invitations.c.id)
                    .join(candidates,candidates.c.id==invitations.c.candidate_id)).where(
                    invitations.c.id==jobs.c.invitation_id,submissions.c.id==jobs.c.submission_id,
                    invitations.c.consent_status=='AUTHORIZED',submissions.c.status=='AUTHORIZED',
                    submissions.c.authorization=='YES',candidates.c.fixture.is_(False),candidates.c.suppressed.is_(False))))
        if scheduled and not business_queue:
            eligible.append(jobs.c.stage.not_in(BUSINESS_STAGES))
        if scheduled and not research_only:
            eligible.append(jobs.c.stage!='RESEARCH')
        if scheduled and not delivery_enabled:
            eligible.append(jobs.c.stage!='DELIVERY')
        if job_id:eligible.append(jobs.c.id==job_id)
        if idempotency_key:eligible.append(jobs.c.idempotency_key==idempotency_key)
        if business_queue:
            eligible.append(jobs.c.stage.in_(BUSINESS_STAGES))
        elif business_review_only:
            eligible.append(jobs.c.stage.in_(['REPORT','DELIVERY','DONE',BUSINESS_REVIEW_STAGE]))
        elif force_report_regeneration:
            eligible.append(jobs.c.stage.in_(['REPORT','DELIVERY']))
        elif stage=='RESEARCH':
            allowed=['RESEARCH'] if research_only or not controlled else []
            if not controlled or os.getenv('OUTREACH_BUSINESS_WORKER_ENABLED','false').lower()=='true':
                allowed.extend(BUSINESS_RESEARCH_VERSIONS)
            eligible.append(jobs.c.stage.in_(allowed))
        elif stage:eligible.append(jobs.c.stage==stage)
        order=(jobs.c.next_attempt_at.asc().nulls_first(),jobs.c.created_at) if business_queue else (jobs.c.created_at,)
        row=c.execute(select(jobs).where(*eligible).order_by(*order).limit(1)).mappings().first()
        if not row:return None
        token=uuid.uuid4().hex
        claimed_stage=row['stage']
        c.execute(jobs.update().where(jobs.c.id==row['id']).values(stage=claimed_stage,lease_until=later(180),lease_token=token,attempts=row['attempts']+1))
        return dict(row)|{'stage':claimed_stage,'lease_token':token,'attempts':row['attempts']+1}

def context(c,job):
    current=c.execute(select(jobs).where(jobs.c.id==job['id'])).mappings().one()
    if current['lease_token']!=job['lease_token']:raise OutcomeUncertain('Worker lease has been superseded')
    inv=c.execute(select(invitations).where(invitations.c.id==job['invitation_id'])).mappings().one()
    candidate=c.execute(select(candidates).where(candidates.c.id==inv['candidate_id'])).mappings().one()
    if inv['consent_status']!='AUTHORIZED' or candidate['suppressed']:
        raise PermissionError('Research or delivery blocked by withdrawn/conflicting consent')
    return dict(inv),dict(candidate)

def validate_result(result,inv,job):
    if result.get('source_profile_id')!=inv['candidate_id'] or result.get('source_profile_version')!=inv['id']:
        raise ValueError('Result identity/version does not match this invitation')
    if str(result.get('property_id'))!=str(job.get('property_id')):raise ValueError('Result property mismatch')
    if not result.get('record_id') or result.get('contract_version')!='geo-research-integration/v1':raise ValueError('Missing real result identifier/contract')
    pages=result.get('observed_pages') or [];baseline=result.get('baseline') or {}
    if not pages or any(not same_site(inv['website'],p.get('url')) for p in pages):raise ValueError('Result evidence is missing or outside consented website scope')
    if not result.get('recommendations') or not baseline.get('results') or str(baseline.get('provider','')).lower() in {'','none','mock','controlled_fixture'} or int(baseline.get('model_calls') or 0)<1:
        raise ValueError('Result is not completed evidence-based model research')
    if not baseline.get('model') or not baseline.get('response_archive'):raise ValueError('Result lacks real model execution provenance')

_SIMULATION_MARKERS = (b'TEST-ONLY', b'TEST ONLY', b'NO-ENGINE-RESULT', b'NO ENGINE RESULT',
                       b'SIMULATED PREVIEW', b'SIMULATED RESULT', b'FIXTURE-GENERATED')

def _document_has_simulation_marker(document):
    if not document or not zipfile.is_zipfile(BytesIO(document)):
        return True
    try:
        with zipfile.ZipFile(BytesIO(document)) as archive:
            xml = archive.read('word/document.xml')
    except (KeyError, OSError, zipfile.BadZipFile):
        return True
    normalized = re.sub(rb'\s+', b' ', xml).upper()
    return any(marker in normalized for marker in _SIMULATION_MARKERS)

def _test_only_result(result):
    baseline=result.get('baseline') or {}
    result_id=str(result.get('record_id') or '').upper()
    provider=str(baseline.get('provider') or '').casefold()
    return (any(marker.decode('ascii') in result_id for marker in _SIMULATION_MARKERS)
            or bool(result.get('test_only') or result.get('simulated') or result.get('fixture_generated'))
            or provider in {'mock','controlled_fixture','fixture','simulated','test'})

def _valid_report_artifact(report, expected_result_id):
    document=report.get('document') or b''
    digest=hashlib.sha256(document).hexdigest()
    return (report.get('result_id')==expected_result_id
            and bool(document)
            and bool(report.get('sha256'))
            and hmac.compare_digest(digest,str(report.get('sha256')))
            and not _document_has_simulation_marker(document)
            and 'TEST-ONLY' not in str(report.get('result_id') or '').upper()
            and 'NO-ENGINE-RESULT' not in str(report.get('result_id') or '').upper())

def _genuine_job_result(job, inv):
    status=job.get('status')
    stage=job.get('stage')
    # A report-stage failure may mark the Outreach job BLOCKED_CONFIGURATION
    # after Engine has already completed and its result has been checkpointed.
    # Let an exact report retry reuse that durable checkpoint, but only for a
    # report/delivery stage and only after the complete result/provenance checks
    # below pass. Research and consent stages cannot use this recovery path.
    recoverable_report_checkpoint=(status in {'BLOCKED_CONFIGURATION','RETRY_PENDING'}
                                   and stage in {'REPORT','DELIVERY'})
    if ((status!='COMPLETED' and not recoverable_report_checkpoint)
        or stage not in {'REPORT','DELIVERY'} or not job.get('result_id')):
        raise ConfigurationBlocked('A completed genuine research result is required before report generation')
    result=parse(job.get('result'))
    validate_result(result,inv,job)
    if result.get('record_id')!=job.get('result_id') or _test_only_result(result):
        raise ConfigurationBlocked('Research result identity or provenance is not genuine')
    return result

def _verified_research_submission(db,inv,submission):
    """Require auditable explicit consent and an exact invitation/business match."""
    if submission.get('status')!='AUTHORIZED' or submission.get('authorization')!='YES':return False
    if submission.get('identity_provider')=='INVITATION_AND_FORM_CONSENT_MATCH':
        with db.transaction() as c:
            records=c.execute(select(events.c.detail).where(events.c.entity_id==inv.get('id'),
                events.c.event=='RESPONDENT_CONSENT_AUTO_MATCHED').order_by(events.c.created_at.desc())).scalars().all()
            candidate=c.execute(select(candidates).where(candidates.c.id==inv.get('candidate_id'))).mappings().first()
        raw=parse(submission.get('raw')) or {};answers=raw.get('answers') or {}
        email=str(submission.get('representative_email') or '').strip().casefold()
        if not candidate or not _declared_authority(answers,submission.get('representative_role')):
            return False
        match=_email_domain_matches_business(email,inv,candidate)
        return any((audit:=parse(record) or {}).get('provider')=='INVITATION_AND_FORM_CONSENT_MATCH'
            and audit.get('invitation_reference')==inv.get('reference')
            and audit.get('invitation_recipient')==inv.get('recipient')
            and audit.get('website')==inv.get('website')
            and str(audit.get('business_email') or '').strip().casefold()==email
            and audit.get('email_match')==match
            and audit.get('respondent_name')==submission.get('representative_name')
            and audit.get('respondent_role')==submission.get('representative_role')
            and audit.get('research_authorization')=='YES'
            and audit.get('mailbox_ownership_verified') is False
            and audit.get('google_identity_verified') is False
            and bool(audit.get('recorded_at')) for record in records)
    if submission.get('identity_provider')=='ADMIN_MANUAL_FORM_REVIEW':
        with db.transaction() as c:
            records=c.execute(select(events.c.detail).where(events.c.entity_id==inv.get('id'),
                events.c.event=='ADMIN_MANUAL_FORM_REVIEW_RESOLVED').order_by(events.c.created_at.desc())).scalars().all()
        email=str(submission.get('representative_email') or '').strip().casefold()
        return any((audit:=parse(record) or {}).get('provider')=='ADMIN_MANUAL_FORM_REVIEW'
            and audit.get('invitation_reference')==inv.get('reference')
            and audit.get('invitation_recipient')==inv.get('recipient')
            and audit.get('website')==inv.get('website')
            and str(audit.get('respondent_email') or '').strip().casefold()==email
            and bool(audit.get('operator')) and bool(audit.get('review_note'))
            and bool(audit.get('reviewed_at')) for record in records)
    if submission.get('identity_provider')=='ADMIN_MANUAL_EMAIL_CORRESPONDENCE':
        with db.transaction() as c:
            records=c.execute(select(events.c.detail).where(events.c.entity_id==inv.get('id'),
                events.c.event=='ADMIN_MANUAL_IDENTITY_VERIFIED').order_by(events.c.created_at.desc())).scalars().all()
        email=str(submission.get('representative_email') or '').strip().lower()
        return any((audit:=parse(record) or {}).get('provider')=='ADMIN_MANUAL_EMAIL_CORRESPONDENCE'
            and audit.get('invitation_reference')==inv.get('reference')
            and audit.get('invitation_recipient')==inv.get('recipient')
            and audit.get('website')==inv.get('website')
            and str(audit.get('respondent_email') or '').strip().lower()==email
            and str(audit.get('from_email') or '').strip().lower()==email
            and str(audit.get('message_id') or '')==str(submission.get('identity_reference') or '')
            and bool(audit.get('operator')) and bool(audit.get('reviewed_at')) for record in records)
    if (submission.get('status') != 'AUTHORIZED'
        or submission.get('identity_provider') != 'GOOGLE_FORMS_VERIFIED'
        or not str(submission.get('identity_reference') or '').strip()
        or not str(submission.get('identity_verified_email') or '').strip()):
        return False
    verified_email=str(submission['identity_verified_email']).strip().lower()
    recipient=str(inv.get('recipient') or '').strip().lower()
    representative=str(submission.get('representative_email') or '').strip().lower()
    if verified_email and verified_email == recipient == representative:
        return True
    authority=parse(inv.get('authority'))
    binding=authority.get('owner_identity_binding') or {}
    return bool(
        binding.get('id')
        and binding.get('authorization') == 'EXPLICIT_OWNER_CONTROLLED_STAGING_BINDING'
        and binding.get('identity_source') == 'GOOGLE_FORMS_VERIFIED_RESPONDENT_EMAIL'
        and binding.get('candidate_id') == inv.get('candidate_id')
        and binding.get('invitation_id') == inv.get('id')
        and binding.get('invitation_reference') == inv.get('reference')
        and str(binding.get('website') or '').rstrip('/') == str(inv.get('website') or '').rstrip('/')
        and str(binding.get('invitation_recipient') or '').strip().lower() == recipient
        and str(binding.get('verified_respondent_email') or '').strip().lower() == verified_email
        and bool(binding.get('recorded_at'))
    )

def _research_profile(inv,candidate,job,submission):
    binding=parse(inv.get('authority')).get('owner_identity_binding') or {}
    return {'profile_id':inv['candidate_id'],'profile_version':inv['id'],'invitation_id':inv['id'],
        'invitation_recipient':inv['recipient'],
        'profile_type':'owner_controlled_test' if candidate['fixture'] else ('hotel_property' if candidate['kind']=='hotel' else 'business_company'),
        'identity':{'name':inv['company_name'],'website':inv['website'],'industry':candidate['industry'],'location':candidate['location']},
        'consent':{'status':'VERIFIED','consent_id':job['submission_id'],'version':'outreach-consent-v3' if submission.get('interest')=='NOT_ASKED' else 'outreach-consent-v2','research_scope':'Read-only public website analysis and model-based research; no website modifications or monitoring','submission_id':job['submission_id'],'invitation_reference':inv['reference'],'scope_website':inv['website'],'research_interest':submission.get('interest'),'research_authorization':submission.get('authorization'),'representative_email':submission.get('representative_email'),
            'verified_identity':({'provider':submission.get('identity_provider'),'email':submission.get('identity_verified_email'),'response_id':submission.get('identity_reference')} if submission.get('identity_provider')=='GOOGLE_FORMS_VERIFIED' else None),
            'manual_form_review':({'provider':'ADMIN_MANUAL_FORM_REVIEW','response_id':submission.get('identity_reference')} if submission.get('identity_provider')=='ADMIN_MANUAL_FORM_REVIEW' else None),
            'invitation_form_match':({
                'provider':'INVITATION_AND_FORM_CONSENT_MATCH',
                'invitation_reference':inv['reference'],'invitation_recipient':inv['recipient'],
                'website':inv['website'],'submitted_business_email':submission.get('representative_email'),
                'email_match':((parse(submission.get('raw')) or {}).get('automatic_identity_consent_match') or {}).get('email_match'),
                'respondent_name':submission.get('representative_name'),
                'respondent_role':submission.get('representative_role'),
                'authority_basis':((parse(submission.get('raw')) or {}).get('automatic_identity_consent_match') or {}).get('authority_basis'),
                'research_authorization':'YES',
                'mailbox_ownership_verified':False,'google_identity_verified':False,
                'source_response_id':(parse(submission.get('raw')) or {}).get('source_response_id')}
                if submission.get('identity_provider')=='INVITATION_AND_FORM_CONSENT_MATCH' else None),
            'owner_identity_binding':binding},
        }

def research_step(db,job,engine_factory):
    with db.transaction() as c:inv,candidate=context(c,job)
    research_enabled=os.environ.get('GEO_OUTREACH_RESEARCH_ENABLED','').lower()=='true'
    with db.transaction() as c:
        submission=dict(c.execute(select(submissions).where(submissions.c.id==job['submission_id'])).mappings().one())
    if submission.get('authorization')!='YES' or not _verified_research_submission(db,inv,submission):
        raise PermissionError('Research requires explicit YES consent and a valid invitation/business match or audited ADMIN resolution')
    engine=engine_factory()
    # Reconciliation is a read-only GET. Always allow it so an Engine result
    # completed under its own authorization can advance to report generation.
    result=engine.reconcile(job['idempotency_key'])
    if result is None:
        if not research_enabled:
            raise ConfigurationBlocked('GEO research execution is disabled; no existing Engine job is available to reconcile')
        payload=_research_profile(inv,candidate,job,submission)
        result=engine.start(job['idempotency_key'],payload)
    if research_enabled and result.get('status') in {'QUEUED','RUNNING','RETRY_PENDING','BLOCKED_CONFIGURATION'}:
        result=engine.advance(job['idempotency_key'])
    status=result.get('status')
    if status not in {'QUEUED','RUNNING','COMPLETED','FAILED','BLOCKED_CONFIGURATION','RETRY_PENDING'}:raise ValueError('Unknown Engine job status')
    values={'status':status,'engine_job_id':str(result.get('job_id') or ''),'property_id':str(result.get('property_id') or '') or None,
            'audit_id':str(result.get('audit_id') or '') or None,'opportunity_ids':dump(result.get('opportunity_ids') or []),
            'error':result.get('error'),'next_attempt_at':later(120),'started_at':job['started_at'] or now()}
    if status=='COMPLETED':
        envelope=result.get('result') or {};validate_result(envelope,inv,job|values)
        values.update(result=dump(envelope),result_id=envelope['record_id'],stage='REPORT',completed_at=now(),next_attempt_at=now())
    with db.transaction(serialized=True) as c:
        context(c,job);transition(c,job['id'],**values)

def report_step(db,job,renderer=None,*,force_regeneration=False,result_loader=None):
    with db.transaction() as c:
        inv,_=context(c,job)
        current=c.execute(select(jobs).where(jobs.c.id==job['id'])).mappings().one()
        if report_evidence(parse(current.get('result'))) is not None:
            raise ConfigurationBlocked('Use the explicit business REPORT version for this checkpoint')
        result=_genuine_job_result(dict(current),inv)
        existing=c.execute(select(reports).where(reports.c.job_id==job['id'],reports.c.is_active.is_(True))).mappings().first()
        version=c.execute(select(reports).where(reports.c.result_id==result['record_id']).order_by(reports.c.created_at.desc())).mappings().first()
        if force_regeneration:
            if version and version.get('renderer_version')=='geo-report-v6':
                if not _valid_report_artifact(dict(version),result['record_id']):
                    raise ConfigurationBlocked('Current renderer version report failed its integrity check')
                document=None
            else:
                document=False
        else:
            if existing and existing['result_id']==result['record_id']:
                if not _valid_report_artifact(dict(existing),result['record_id']):
                    raise ConfigurationBlocked('Matching report has invalid integrity or simulated provenance')
                document=None
            elif version:
                if not _valid_report_artifact(dict(version),result['record_id']):
                    raise ConfigurationBlocked('Existing result version has invalid integrity or simulated provenance')
                document=None
            elif existing and not ('TEST-ONLY' in str(existing['result_id'] or '').upper()
                                   or 'NO-ENGINE-RESULT' in str(existing['result_id'] or '').upper()
                                   or _document_has_simulation_marker(existing['document'] or b'')):
                raise ConfigurationBlocked('An active report for a different genuine result cannot be replaced')
            else:
                document=False
    if document is False:
        if not result.get('research_sources') and renderer is None:
            if result_loader is None:
                result_loader=lambda current: Engine().get_research_result(current['source_profile_id'],current['source_profile_version'])
            enriched=result_loader(result)
            if (not isinstance(enriched,dict) or enriched.get('record_id')!=result.get('record_id')
                    or enriched.get('source_profile_id')!=result.get('source_profile_id')
                    or enriched.get('source_profile_version')!=result.get('source_profile_version')
                    or not isinstance(enriched.get('research_sources'),list) or not enriched['research_sources']):
                raise ConfigurationBlocked('GEO Engine returned a different or invalid research result envelope')
            result=enriched
        if renderer:document=renderer(result)
        else:
            from outreach_agent.reporting import generate_docx_report
            template=Path(os.environ.get('OUTREACH_REPORT_TEMPLATE','templates/company_geo_analysis_report_template.docx'))
            if not template.exists():raise ConfigurationBlocked('Existing report template is unavailable')
            with tempfile.TemporaryDirectory() as temp:
                output=Path(temp)/'report.docx';generate_docx_report(result,output,template);document=output.read_bytes()
    if document is not None and _document_has_simulation_marker(document):
        raise ConfigurationBlocked('Generated DOCX is not a genuine research artifact')
    new_sha=hashlib.sha256(document).hexdigest() if document is not None else None
    # Increment when document layout or QA behavior changes. This gives a
    # corrected renderer an immutable report identity instead of reusing a
    # prior artifact that was produced by the same generator label.
    renderer_version='geo-report-v6'
    new_id='report-'+sha(job['id']+':'+str(result['record_id'])+':'+renderer_version)[:24]
    with db.transaction(serialized=True) as c:
        inv,_=context(c,job)
        current=dict(c.execute(select(jobs).where(jobs.c.id==job['id'])).mappings().one())
        fresh_result=_genuine_job_result(current,inv)
        if fresh_result['record_id']!=result['record_id']:
            raise ConfigurationBlocked('Research result changed while the report was being rendered')
        if result.get('research_sources') and not fresh_result.get('research_sources'):
            c.execute(jobs.update().where(jobs.c.id==job['id']).values(result=dump(result)))
            c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=job['id'],event='RESEARCH_RESULT_ENRICHED_FOR_REPORT',
                detail=dump({'result_id':result['record_id'],'source_count':len(result['research_sources'])}),created_at=now()))
        existing=c.execute(select(reports).where(reports.c.job_id==job['id'],reports.c.is_active.is_(True))).mappings().first()
        version=c.execute(select(reports).where(reports.c.id==new_id)).mappings().first()
        if version:
            version=dict(version)
            if not _valid_report_artifact(version,result['record_id']):
                raise ConfigurationBlocked('Existing result version has invalid integrity or simulated provenance')
            if existing and existing['id']!=version['id']:
                if not ('TEST-ONLY' in str(existing['result_id'] or '').upper()
                        or 'NO-ENGINE-RESULT' in str(existing['result_id'] or '').upper()
                        or _document_has_simulation_marker(existing['document'] or b'')):
                    raise ConfigurationBlocked('An active report for a different genuine result cannot be replaced')
                c.execute(reports.update().where(reports.c.id==existing['id'],reports.c.is_active.is_(True)).values(
                    is_active=False,superseded_at=now(),superseded_by=version['id']))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=job['id'],event='REPORT_VERSION_SUPERSEDED',
                    detail=dump({'old_report_id':existing['id'],'old_result_id':existing['result_id'],'old_sha256':existing['sha256'],
                                 'new_report_id':version['id'],'new_result_id':result['record_id'],'new_sha256':version['sha256']}),created_at=now()))
            if not version['is_active']:
                c.execute(reports.update().where(reports.c.id==version['id']).values(is_active=True,superseded_at=None,superseded_by=None))
        elif document is not None:
            if existing:
                old=dict(existing)
                old_hash=hashlib.sha256(old['document'] or b'').hexdigest()
                if not old['document'] or not old['sha256'] or not hmac.compare_digest(old_hash,str(old['sha256'])):
                    raise ConfigurationBlocked('Existing preview integrity check failed; it cannot be safely superseded')
                if force_regeneration:
                    delivery=c.execute(select(deliveries.c.id).where(deliveries.c.report_id==old['id'])).first()
                    if delivery:
                        raise ConfigurationBlocked('Cannot regenerate a report with an existing delivery record')
                elif not ('TEST-ONLY' in str(old['result_id'] or '').upper()
                        or 'NO-ENGINE-RESULT' in str(old['result_id'] or '').upper()
                        or _document_has_simulation_marker(old['document'] or b'')):
                    raise ConfigurationBlocked('An active report for a different genuine result cannot be replaced')
                c.execute(reports.update().where(reports.c.id==old['id'],reports.c.is_active.is_(True)).values(
                    is_active=False,superseded_at=now(),superseded_by=new_id))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=job['id'],event='REPORT_VERSION_SUPERSEDED',
                    detail=dump({'old_report_id':old['id'],'old_result_id':old['result_id'],'old_sha256':old['sha256'],
                                 'new_report_id':new_id,'new_result_id':result['record_id'],'new_sha256':new_sha}),created_at=now()))
            c.execute(reports.insert().values(id=new_id,job_id=job['id'],recipient=inv['recipient'],result_id=result['record_id'],
                document=document,sha256=new_sha,created_at=now(),is_active=True,renderer_version=renderer_version,
                regenerated_from=existing['id'] if existing else None))
            if existing:
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=job['id'],event='REPORT_REGENERATED',
                    detail=dump({'prior_report_id':existing['id'],'prior_sha256':existing['sha256'],
                                 'new_report_id':new_id,'new_sha256':new_sha,'result_id':result['record_id'],
                                 'renderer_version':renderer_version}),created_at=now()))
        transition(c,job['id'],stage='DELIVERY',status='COMPLETED',error=None,next_attempt_at=now())

def _business_report_id(job_id, result):
    evidence_hash = sha(dump(report_evidence(result)))
    return 'report-' + sha(f"{job_id}:{result['record_id']}:{BUSINESS_RENDERER}:{evidence_hash}")[:24]


def _business_result_binding(result, inv, job, *, expected_version=None):
    consent = result.get('consent_evidence')
    version=result.get('report_version')
    if (report_evidence(result) is None or version not in BUSINESS_REPORT_VERSIONS
            or (expected_version is not None and version!=expected_version)
            or result.get('contract_version') not in {'geo-research-integration/v1', 'geo-research-integration/v2'}
            or _test_only_result(result) or not result.get('record_id')
            or result.get('source_profile_id') != inv['candidate_id']
            or result.get('source_profile_version') != inv['id'] + ':' + version
            or not job.get('property_id') or str(result.get('property_id')) != str(job['property_id'])
            or not isinstance(consent, dict)
            or consent.get('invitation_id') != inv['id']
            or consent.get('submission_id') != job['submission_id']
            or consent.get('scope_website') != inv['website']
            or not same_business_site(inv['website'], result.get('site'))):
        raise ConfigurationBlocked('Business result does not match the existing property, invitation and consent version')


def business_approval_issues(report, job, inv):
    """Validate the saved evidence and its immutable DOCX edition, not a flag on an upstream response."""
    if report.get('renderer_version') != BUSINESS_RENDERER:
        return (LEGACY_ISSUE,)
    result = parse(job.get('result'))
    try:
        _business_result_binding(result, inv, job)
    except ConfigurationBlocked:
        return ('The saved report no longer matches the invitation, consent and source evidence.',)
    if (job.get('result_id') != result['record_id']
            or report.get('id') != _business_report_id(job['id'], result)
            or report.get('recipient') != inv['recipient']
            or not _valid_report_artifact(report, result['record_id'])):
        return ('The saved business report or evidence fingerprint changed.',)
    if inv.get('consent_status') != 'AUTHORIZED':
        return ('Consent does not authorize report release.',)
    return assess_report(result, expected_website=inv['website'], expected_business=inv['company_name'],
                         require_grounded=job['stage']==BUSINESS_REVIEW_STAGE)


def _require_research_binding(db, job, *, include_submission=False):
    with db.transaction() as c:
        inv, candidate = context(c,job)
        current = dict(c.execute(select(jobs).where(jobs.c.id==job['id'])).mappings().one())
        submission = dict(c.execute(select(submissions).where(
            submissions.c.id==current['submission_id'])).mappings().one())
    if submission['invitation_id']!=inv['id'] or not _verified_research_submission(db,inv,submission):
        raise PermissionError('An exact, currently authorized invitation and consent record is required')
    return (inv,candidate,current,submission) if include_submission else (inv,candidate,current)


def _prior_report_replaceable(c, report, *, review_only, preserve_approved=False):
    if not report:
        return
    if preserve_approved:
        latest=c.execute(select(report_reviews.c.decision).where(report_reviews.c.report_id==report['id'],
            report_reviews.c.document_sha256==report['sha256']).order_by(report_reviews.c.reviewed_at.desc()).limit(1)).scalar()
        if latest=='APPROVED':
            raise ConfigurationBlocked('An approved report must not be superseded by this research action')
    delivery=c.execute(select(deliveries.c.status).where(deliveries.c.report_id==report['id'])).first()
    # A controlled review copy can supersede a historical, provider-accepted
    # version without altering that version's document, approval or ledger.
    # Never move the active pointer away from an unresolved external send.
    if delivery and (not review_only or delivery.status!='ACCEPTED'):
        raise ConfigurationBlocked('Cannot supersede a report with an unresolved or ineligible delivery record')
    if not report['sha256'] or not hmac.compare_digest(
            hashlib.sha256(report['document'] or b'').hexdigest(),report['sha256']):
        raise ConfigurationBlocked('Cannot supersede an existing report with invalid integrity')


def business_research_step(db,job,engine_factory):
    """Checkpoint one provider-bounded Engine advance for a new eligible invitation."""
    inv,candidate,current,submission=_require_research_binding(db,job,include_submission=True)
    version=BUSINESS_RESEARCH_VERSIONS.get(current['stage'])
    if not version or candidate['fixture'] or current.get('result_id'):
        raise ConfigurationBlocked('Only a new authorized business job may use normal business research')
    key=current['idempotency_key']+':'+version
    if current.get('engine_job_id') not in {None,'',key}:
        raise ConfigurationBlocked('The original Engine job differs from this business job')
    engine=engine_factory()
    state=engine.reconcile(key)
    if state is None:
        if current.get('engine_job_id'):
            raise ConfigurationBlocked('The saved Engine job could not be found; no replacement was submitted')
        _require_research_binding(db,job)
        state=engine.start_business(key,{**_research_profile(inv,candidate,current,submission),
                                        'report_version':version})
    _exact_engine_state(state,key)
    if (state['status'] in {'QUEUED','RETRY_PENDING','BLOCKED_CONFIGURATION'}
            or (state['status']=='RUNNING' and _engine_run_stale(state))):
        # If submit settled before the worker stopped, the next turn resumes
        # the exact Engine key and never creates a replacement.
        _require_research_binding(db,job)
        state=engine.advance(key)
        _exact_engine_state(state,key)
    status=state['status']
    property_id=str(state.get('property_id') or current.get('property_id') or '') or None
    if current.get('property_id') and str(current['property_id'])!=property_id:
        raise ConfigurationBlocked('The versioned Engine property changed')
    values={'status':status,'engine_job_id':key,'property_id':property_id,
        'audit_id':str(state.get('audit_id') or '') or None,
        'started_at':current.get('started_at') or now(),
        'error':('Versioned Engine job needs attention; open its saved diagnostics.' if status in {'FAILED','BLOCKED_CONFIGURATION'} else None),
        'next_attempt_at':later(300 if status in {'RUNNING','BLOCKED_CONFIGURATION'} else 120)}
    if status=='COMPLETED':
        result=state.get('result')
        if not isinstance(result,dict):
            raise ConfigurationBlocked('The completed Engine job omitted its persisted business result')
        _business_result_binding(result,inv,current|values,expected_version=version)
        values.update(result=dump(result),result_id=result['record_id'],stage=BUSINESS_REPORT_STAGE,
                      completed_at=now(),next_attempt_at=now())
    with db.transaction(serialized=True) as c:
        exact,_=context(c,job)
        binding=dict(c.execute(select(jobs).where(jobs.c.id==job['id'])).mappings().one())
        if binding['submission_id']!=submission['id'] or exact['website']!=inv['website']:
            raise PermissionError('The authorized research binding changed before the checkpoint')
        transition(c,job['id'],**values)
    return status


def _engine_run_stale(state):
    try:
        stamp=datetime.fromisoformat(str(state.get('updated_at') or '').replace('Z','+00:00'))
        return stamp.tzinfo is not None and datetime.now(timezone.utc)-stamp>timedelta(minutes=5)
    except ValueError:
        return False


def _exact_engine_state(state,key):
    if not isinstance(state,dict) or state.get('job_id')!=key:
        raise ConfigurationBlocked('Engine did not return the exact versioned job')
    if state.get('status') not in {'QUEUED','RUNNING','RETRY_PENDING','COMPLETED','BLOCKED_CONFIGURATION','FAILED'}:
        raise ConfigurationBlocked('Engine returned an unknown versioned job state')


FINAL_STUDY_PARENTS=(EXPERIMENT_DEPTH_VERSION,EXPERIMENT_SOURCE_VERSION,EXPERIMENT_LOCKED_VERSION)


def next_controlled_report_version(prior_version, prior_status):
    if prior_version==ROUTINE_VERSION:
        return None
    if prior_version==EXPERIMENT_GROUNDED_RETRY_VERSION:
        return None
    if prior_status=='COMPLETED':
        if prior_version==EXPERIMENT_FINAL_VERSION:
            return EXPERIMENT_GROUNDED_RETRY_VERSION
        if prior_version in FINAL_STUDY_PARENTS:
            return EXPERIMENT_FINAL_VERSION
        if prior_version in (EXPERIMENT_VERSION,EXPERIMENT_REFINEMENT_VERSION):
            return EXPERIMENT_DEPTH_VERSION
    for followup,parent in EXPERIMENT_FOLLOWUP_PARENTS.items():
        if prior_version==parent:
            if followup in (EXPERIMENT_DEPTH_VERSION,EXPERIMENT_SOURCE_VERSION,EXPERIMENT_LOCKED_VERSION,EXPERIMENT_FINAL_VERSION,EXPERIMENT_GROUNDED_RETRY_VERSION):
                return None
            return followup if prior_status=='DRAFT_INCOMPLETE' else None
    return EXPERIMENT_V1 if prior_version=='business-v3' else 'business-v3'


def source_only_parent_eligible(result):
    from outreach_agent.report_quality import depth_discovery
    evidence=report_evidence(result) or {}
    depth=evidence.get("deep_study") or {}
    expanded=depth.get("expanded_discovery") or {}
    budget=evidence.get("provider_budget") or {}
    site=(evidence.get("identity") or {}).get("website")
    queries,observed=depth_discovery(evidence,site)
    return (expanded.get("status")=="COMPLETE" and bool(queries) and len(queries)==len(observed)
            and depth.get("new_candidate_ids")==[] and depth.get("evaluations")==[]
            and not budget.get("unresolved_provider_usage"))


def source_locked_parent_eligible(result):
    if not source_only_parent_eligible(result):
        return False
    study=report_evidence(result)["deep_study"]
    from outreach_agent.report_quality import rows
    return study.get("status")=="PARTIAL" and any(
        item.get("code")=="NUMBERS_OR_POLICIES_REQUIRE_VERBATIM_SOURCE"
        for item in rows((study.get("editorial") or {}).get("diagnostics")))


def final_parent_eligible(result):
    from outreach_agent.report_quality import depth_discovery
    evidence=report_evidence(result) or {}
    site=(evidence.get("identity") or {}).get("website")
    queries,observations=depth_discovery(evidence,site)
    return (bool(queries) and len(queries)==len(observations)
            and (evidence.get("deep_study") or {}).get("expanded_discovery",{}).get("status")=="COMPLETE"
            and not (evidence.get("provider_budget") or {}).get("unresolved_provider_usage"))


def grounded_retry_parent_eligible(result):
    from outreach_agent.report_quality import single_settled_grounded_failure
    evidence=report_evidence(result) or {}
    site=(evidence.get("identity") or {}).get("website")
    return bool(single_settled_grounded_failure(evidence,site))


def validated_case_ceiling(version, offered):
    """A ceiling is an explicit string on the single final version, never a site or account setting."""
    if offered is None:
        return None
    from decimal import Decimal
    import re
    if (version!=EXPERIMENT_FINAL_VERSION or not isinstance(offered,str)
            or not re.fullmatch(r'[0-5](?:\.\d{1,2})?',offered)
            or not Decimal('0') < Decimal(offered) <= Decimal('5')):
        raise ValueError('Enter an explicit case budget in USD, up to 5.00, for the final research version only')
    return f"{Decimal(offered):.2f}"


def _require_experiment_followup_parent(c, report, previous, inv, job, version):
    # Version 5 expands an intact, ready but not approved v4 review copy.
    # Earlier recovery versions are still limited to incomplete drafts.
    prior_version=previous.get("report_version")
    expected_parent=EXPERIMENT_FOLLOWUP_PARENTS[version]
    if ((version==EXPERIMENT_DEPTH_VERSION and prior_version==EXPERIMENT_VERSION)
            or (version==EXPERIMENT_FINAL_VERSION and prior_version in FINAL_STUDY_PARENTS)):
        expected_parent=prior_version
    _business_result_binding(previous,inv,job,expected_version=expected_parent)
    ready_parent=version in (EXPERIMENT_DEPTH_VERSION, EXPERIMENT_SOURCE_VERSION, EXPERIMENT_LOCKED_VERSION, EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION)
    expected_status='COMPLETED' if ready_parent else 'DRAFT_INCOMPLETE'
    parent_issues=assess_report(previous,expected_website=inv['website'],expected_business=inv['company_name'],
                                require_grounded=True)
    if (job['stage']!=BUSINESS_REVIEW_STAGE or job['status']!=expected_status
            or job['result_id']!=previous['record_id'] or not report
            or report['id']!=_business_report_id(job['id'],previous)
            or not _valid_report_artifact(dict(report),previous['record_id'])
            or bool(parent_issues)==ready_parent):
        raise ConfigurationBlocked('The follow-up requires the intact exact preceding '
                                   + ('ready-for-review report' if ready_parent else 'incomplete draft'))
    if version in (EXPERIMENT_VERSION,EXPERIMENT_REFINEMENT_VERSION,EXPERIMENT_DEPTH_VERSION,EXPERIMENT_SOURCE_VERSION,EXPERIMENT_LOCKED_VERSION,EXPERIMENT_FINAL_VERSION,EXPERIMENT_GROUNDED_RETRY_VERSION) and controlled_evidence(
            report_evidence(previous),inv['website']) is None:
        raise ConfigurationBlocked('The research follow-up requires a valid saved paired intervention')
    if version==EXPERIMENT_SOURCE_VERSION and not source_only_parent_eligible(previous):
        raise ConfigurationBlocked('Source-only follow-up requires completed expanded search and no new eligible or tested edit')
    if version==EXPERIMENT_LOCKED_VERSION and not source_locked_parent_eligible(previous):
        raise ConfigurationBlocked('Source-locked follow-up requires the exact untested policy-copy rejection')
    if version==EXPERIMENT_FINAL_VERSION and not final_parent_eligible(previous):
        raise ConfigurationBlocked('The final study requires the saved complete expanded search')
    if version==EXPERIMENT_GROUNDED_RETRY_VERSION and not grounded_retry_parent_eligible(previous):
        raise ConfigurationBlocked('The retry requires one exact saved failed capture and preserved usable answers')
    approval=c.scalar(select(report_reviews.c.id).where(report_reviews.c.report_id==report['id'],
                      report_reviews.c.decision=='APPROVED').limit(1))
    delivery=c.scalar(select(deliveries.c.id).where(deliveries.c.report_id==report['id']).limit(1))
    if approval or delivery:
        raise ConfigurationBlocked('A previously approved or sent report cannot start the experiment follow-up')


def _exact_versioned_execution(db, job, inv, current, engine, version, *, case_budget_ceiling_usd=None):
    source=parse(current["result"]).get("report_version")
    identify_source=version==EXPERIMENT_FINAL_VERSION or (version==EXPERIMENT_DEPTH_VERSION and source==EXPERIMENT_VERSION)
    key = 'outreach-v2:' + inv['id'] + ':' + version
    state = engine.reconcile(key)
    existing_checkpoint = state is not None
    if state is None:
        _require_research_binding(db,job)
        state = engine.start_versioned(key, {
            'report_version':version,'invitation_id':inv['id'],
            'submission_id':current['submission_id'],'profile_id':inv['candidate_id'],'website':inv['website'],
            **({'source_report_version':source} if identify_source else {}),
            **({'case_budget_ceiling_usd':case_budget_ceiling_usd} if case_budget_ceiling_usd is not None else {})})
    _exact_engine_state(state,key)
    # An explicit administrator action may resume a previously blocked v3
    # checkpoint after its configuration is repaired. Engine's persisted
    # request ledger governs any recovery; this never starts a replacement.
    recoverable_block = (existing_checkpoint and version in CONTROLLED_REPORT_VERSIONS
                         and state['status']=='BLOCKED_CONFIGURATION')
    if (recoverable_block or state['status'] in {'QUEUED','RETRY_PENDING'}
            or (version in CONTROLLED_REPORT_VERSIONS and state['status']=='RUNNING' and _engine_run_stale(state))):
        _require_research_binding(db,job)
        state=engine.advance(key)
        _exact_engine_state(state,key)
    return state


def run_exact_business_report(db, job_id, engine_factory=Engine, *, version=None, case_budget_ceiling_usd=None):
    """Run at most one advance of one already-authorized job for admin review only."""
    with db.transaction() as c:
        saved=c.execute(select(jobs.c.idempotency_key,jobs.c.result,jobs.c.status).where(jobs.c.id==job_id)).first()
    if not saved or not saved.idempotency_key:
        raise LookupError('Existing Outreach job not found')
    key=saved.idempotency_key
    prior_version=parse(saved.result).get('report_version')
    expected=next_controlled_report_version(prior_version,saved.status)
    if version is None:
        if expected in EXPERIMENT_FOLLOWUP_PARENTS:
            raise ConfigurationBlocked('Explicitly confirm the exact experiment follow-up version')
        version=expected or prior_version
    historical_explicit=(saved.status=='COMPLETED'
        and (version,prior_version) in ((EXPERIMENT_SOURCE_VERSION,EXPERIMENT_DEPTH_VERSION),
                                       (EXPERIMENT_LOCKED_VERSION,EXPERIMENT_SOURCE_VERSION)))
    if (version not in CONTROLLED_REPORT_VERSIONS
            or (version!=prior_version and version!=expected and not historical_explicit)):
        raise ConfigurationBlocked('This action is not bound to the saved eligible checkpoint version')
    case_budget_ceiling_usd=validated_case_ceiling(version,case_budget_ceiling_usd)
    job=claim(db,job_id=job_id,idempotency_key=key,stage='REPORT',
              force_report_regeneration=True,business_review_only=True)
    if not job:
        raise ConfigurationBlocked('This job is not eligible for review-only versioned research or is already being processed')
    try:
        return business_report_step(db,job,engine_factory,review_only=True,version=version,
                                    case_budget_ceiling_usd=case_budget_ceiling_usd)
    finally:
        with db.transaction() as c:
            c.execute(jobs.update().where(jobs.c.id==job_id,jobs.c.lease_token==job['lease_token']).values(
                lease_until=None,lease_token=None))


def business_report_step(db, job, engine_factory, *, review_only=False, version=BUSINESS_REPORT_VERSION, automatic=False, case_budget_ceiling_usd=None):
    """Read-adopt an existing result, or explicitly start/advance its exact review-only version."""
    inv, candidate, current = _require_research_binding(db, job)
    if version not in BUSINESS_REPORT_VERSIONS or (version==ROUTINE_VERSION and not automatic):
        raise ValueError('Unknown or ineligible business report version')
    if version in EXPERIMENT_FOLLOWUP_PARENTS and not (review_only or automatic):
        raise ConfigurationBlocked('The experimental follow-up can be adopted only in administrator review')
    stages = ({BUSINESS_REPORT_STAGE} if automatic else
        {'REPORT','DELIVERY','DONE',BUSINESS_REVIEW_STAGE} if review_only else {'REPORT','DELIVERY'})
    if (current['stage'] not in stages
            or current['status'] not in {'COMPLETED','BLOCKED_CONFIGURATION','RETRY_PENDING','DRAFT_INCOMPLETE'}
            or not current['result_id'] or not current['result'] or (review_only and candidate['fixture'])):
        raise ConfigurationBlocked('An existing completed, eligible business checkpoint is required')
    existing_result = parse(current['result'])
    if report_evidence(existing_result) is not None and existing_result.get('report_version')==version:
        if review_only and not automatic and current['stage']!=BUSINESS_REVIEW_STAGE:
            raise ConfigurationBlocked('This exact business version already exists outside review-only mode; view the saved copy')
        _business_result_binding(existing_result, inv, current)
        result = existing_result
    else:
        if automatic:
            raise ConfigurationBlocked('Automatic report rendering requires the exact saved business research checkpoint')
        key = 'outreach-v2:' + inv['id'] + ':' + version
        if review_only:
            # Block before any paid request when the existing document cannot
            # safely be superseded. Recheck in the adoption transaction too.
            with db.transaction() as c:
                active=c.execute(select(reports).where(reports.c.job_id==job['id'],reports.c.is_active.is_(True))).mappings().first()
                _prior_report_replaceable(c,active,review_only=True,preserve_approved=True)
                if version in EXPERIMENT_FOLLOWUP_PARENTS:
                    _require_experiment_followup_parent(c,active,existing_result,inv,current,version)
            completed = _exact_versioned_execution(db,job,inv,current,engine_factory(),version,
                                                   case_budget_ceiling_usd=case_budget_ceiling_usd)
            if completed['status'] != 'COMPLETED':
                return {'execution_status':completed['status'],'report_id':None,'review_only':True}
        else:
            completed = engine_factory().reconcile(key)
            if not isinstance(completed,dict) or completed.get('status')!='COMPLETED':
                raise ConfigurationBlocked('The exact versioned Engine research result is not completed')
        result = completed.get('result')
        if not isinstance(result, dict):
            raise ConfigurationBlocked('The Engine did not return the completed business evidence')
        _business_result_binding(result, inv, current, expected_version=version)
        if version in (EXPERIMENT_DEPTH_VERSION,EXPERIMENT_SOURCE_VERSION,EXPERIMENT_LOCKED_VERSION,EXPERIMENT_FINAL_VERSION,EXPERIMENT_GROUNDED_RETRY_VERSION):
            before,after=report_evidence(existing_result),report_evidence(result)
            if any(dump(before.get(field))!=dump(after.get(field)) for field in ("queries","visibility")):
                raise ConfigurationBlocked('The deeper research must preserve the captured baseline separately')
            if version in (EXPERIMENT_FINAL_VERSION,EXPERIMENT_GROUNDED_RETRY_VERSION):
                if any(dump(before.get(field))!=dump(after.get(field))
                       for field in ("deep_study","recommendations","findings")):
                    raise ConfigurationBlocked('The final study must preserve all preceding tested and untested work')
            if version==EXPERIMENT_GROUNDED_RETRY_VERSION:
                from outreach_agent.report_quality import exact_grounded_recovery
                if not exact_grounded_recovery(before,after,inv["website"]):
                    raise ConfigurationBlocked('The single retry did not produce a new validated answer; the existing report was kept')

            if version in (EXPERIMENT_SOURCE_VERSION,EXPERIMENT_LOCKED_VERSION,EXPERIMENT_FINAL_VERSION,EXPERIMENT_GROUNDED_RETRY_VERSION):
                prior_depth=before.get("deep_study") or {}
                depth=after.get("deep_study") or {}
                if (dump(prior_depth.get("expanded_discovery"))!=dump(depth.get("expanded_discovery"))
                        or any(dump(row) not in {dump(item) for item in depth.get("evaluations") or []}
                               for row in prior_depth.get("evaluations") or [])):
                    raise ConfigurationBlocked('The source-only follow-up must preserve the captured follow-up search and tests')

        if version in (EXPERIMENT_VERSION,EXPERIMENT_REFINEMENT_VERSION,EXPERIMENT_DEPTH_VERSION,EXPERIMENT_SOURCE_VERSION,EXPERIMENT_LOCKED_VERSION,EXPERIMENT_FINAL_VERSION,EXPERIMENT_GROUNDED_RETRY_VERSION):
            saved_control=controlled_evidence(report_evidence(existing_result),inv['website'])
            returned_control=controlled_evidence(report_evidence(result),inv['website'])
            if not saved_control or not returned_control or dump(saved_control)!=dump(returned_control):
                raise ConfigurationBlocked('The analysis follow-up must preserve the saved intervention and its exact tested copy')

    issues = assess_report(result, expected_website=inv['website'], expected_business=inv['company_name'],
                           require_grounded=review_only)
    if public_site := report_evidence(result).get('identity'):
        # Reject a mismatched named site rather than publishing its analysis in
        # the draft. Missing details can be described in an incomplete draft.
        if isinstance(public_site, dict) and public_site.get('website') and not same_business_site(
                inv['website'], public_site['website']):
            raise ConfigurationBlocked('Business evidence refers to a different website')
    report_id = _business_report_id(job['id'], result)
    with db.transaction() as c:
        previous = c.execute(select(reports).where(reports.c.id==report_id)).mappings().first()
        active = c.execute(select(reports).where(reports.c.job_id==job['id'],reports.c.is_active.is_(True))).mappings().first()
        if active and active['id']!=report_id:
            _prior_report_replaceable(c,active,review_only=review_only,preserve_approved=True)
    if previous:
        if not previous['is_active'] or not _valid_report_artifact(dict(previous), result['record_id']):
            raise ConfigurationBlocked('The existing versioned artifact is not the active, intact DOCX')
        return {'report_id':report_id,'quality_status':'INCOMPLETE_DRAFT' if issues else 'READY_FOR_ADMIN_REVIEW',
                **({'execution_status':'COMPLETED','review_only':current['stage']==BUSINESS_REVIEW_STAGE} if review_only else {})}

    from outreach_agent.reporting import generate_docx_report
    template = Path(os.environ.get('OUTREACH_REPORT_TEMPLATE', 'templates/company_geo_analysis_report_template.docx'))
    if not template.is_file():
        raise ConfigurationBlocked('Existing report template is unavailable')
    with tempfile.TemporaryDirectory() as temp:
        output = Path(temp)/'report.docx'
        document = generate_docx_report({**result,'report_review_only':review_only}, output, template).read_bytes()
    if _document_has_simulation_marker(document):
        raise ConfigurationBlocked('Generated DOCX is not a genuine research artifact')
    document_sha = hashlib.sha256(document).hexdigest()
    if review_only:
        _require_research_binding(db,job)
    with db.transaction(serialized=True) as c:
        invitation, _ = context(c, job)
        fresh = dict(c.execute(select(jobs).where(jobs.c.id==job['id'])).mappings().one())
        _business_result_binding(result, invitation, fresh, expected_version=version)
        if fresh['result'] != current['result'] or fresh['result_id'] != current['result_id']:
            raise ConfigurationBlocked('Research checkpoint changed while the report was rendered')
        old = c.execute(select(reports).where(reports.c.job_id==job['id'],reports.c.is_active.is_(True))).mappings().first()
        if version in EXPERIMENT_FOLLOWUP_PARENTS and not automatic:
            _require_experiment_followup_parent(c,old,existing_result,invitation,fresh,version)
        if old:
            _prior_report_replaceable(c,old,review_only=review_only,preserve_approved=True)
            c.execute(reports.update().where(reports.c.id==old['id']).values(
                is_active=False,superseded_at=now(),superseded_by=report_id))
        # Preserve the original Outreach research checkpoint, as well as its
        # original immutable Engine run, DOCX and approval history.
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=job['id'],
            event='BUSINESS_REPORT_VERSION_ADOPTED',created_at=now(),detail=dump({
                'prior_result':None if automatic else existing_result,
                'prior_result_id':None if automatic else current['result_id'],
                'new_result_id':result['record_id'],'prior_report_id':old['id'] if old else None,
                'new_report_id':report_id,'review_issues':list(issues),'review_only':review_only,
                'admission_mode':'ordinary' if automatic else 'controlled', 'report_version':version})))
        c.execute(reports.insert().values(id=report_id,job_id=job['id'],recipient=invitation['recipient'],
            result_id=result['record_id'],document=document,sha256=document_sha,is_active=True,
            renderer_version=BUSINESS_RENDERER,regenerated_from=old['id'] if old else None,created_at=now()))
        durable_pair = automatic and version==ROUTINE_VERSION and not issues
        transition(c,job['id'],result=dump(result),result_id=result['record_id'],
            stage=BUSINESS_EDITION_STAGE if durable_pair else BUSINESS_REVIEW_STAGE if review_only else ('REPORT' if issues else 'DELIVERY'),
            status='QUEUED' if durable_pair else 'DRAFT_INCOMPLETE' if issues else 'COMPLETED',
            error=' '.join(issues) if issues else None,next_attempt_at=now() if durable_pair or not(issues or review_only) else None)
    if automatic and not issues and version!=ROUTINE_VERSION:
        try:
            render_split_pair(db, report_id, expected_source_sha256=document_sha)
        except Exception:
            # Do not undo the persisted scientific checkpoint or restart the
            # worker/provider after a presentation-only error. An administrator
            # can regenerate the pair from this exact source without research.
            logging.getLogger(__name__).exception('Automatic presentation pair could not be rendered')
    return {'report_id':report_id,'quality_status':'INCOMPLETE_DRAFT' if issues else 'RENDERING_EDITIONS' if durable_pair else 'READY_FOR_ADMIN_REVIEW',
            **({'execution_status':'COMPLETED','review_only':True} if review_only else {})}


def render_split_pair(db, source_report_id, *, expected_source_sha256=None, engine=None):
    """Produce presentation-only siblings; never start/advance Engine research."""
    from functools import partial
    from outreach_agent.business_brief import generate_business_brief
    from outreach_agent.technical_brief import build_technical_docx
    from .report_editions import create_report_editions

    template = Path(os.environ.get('OUTREACH_REPORT_TEMPLATE', 'templates/company_geo_analysis_report_template.docx'))
    if not template.is_file():
        raise ConfigurationBlocked('Technical report template is unavailable')
    return create_report_editions(db, source_report_id, business_renderer=generate_business_brief,
        technical_renderer=partial(build_technical_docx, template=template),
        expected_source_sha256=expected_source_sha256, engine=engine)


def business_editions_step(db, job):
    """Finish the exact saved report pair without contacting any research provider."""
    inv, _, current = _require_research_binding(db, job)
    result = parse(current.get('result'))
    _business_result_binding(result, inv, current, expected_version=ROUTINE_VERSION)
    if current['stage'] != BUSINESS_EDITION_STAGE or current['result_id'] != result['record_id']:
        raise ConfigurationBlocked('The queued presentation source is no longer current')
    from .report_editions import edition_pair_metadata
    source_id = _business_report_id(job['id'], result)
    pair = render_split_pair(db, source_id)
    _require_research_binding(db, job)
    with db.transaction(serialized=True) as c:
        context(c, job)
        fresh = c.execute(select(jobs.c.submission_id, jobs.c.result, jobs.c.stage)
                          .where(jobs.c.id==job['id'])).one()
        if (fresh.submission_id != current['submission_id'] or fresh.result != current['result']
                or fresh.stage != BUSINESS_EDITION_STAGE
                or edition_pair_metadata(c, source_id, current_only=True) != pair):
            raise ConfigurationBlocked('The report pair no longer matches the authorized research checkpoint')
        transition(c, job['id'], stage=BUSINESS_REVIEW_STAGE, status='COMPLETED', error=None,
                   next_attempt_at=None, completed_at=now())
    return {'report_id':source_id,'quality_status':'READY_FOR_ADMIN_REVIEW','review_only':True}


def report_admission(c,job_id,report_id):
    records=c.execute(select(events.c.detail).where(events.c.entity_id==job_id,
        events.c.event=='BUSINESS_REPORT_VERSION_ADOPTED')).scalars()
    return next((record for raw in records if (record:=parse(raw)).get('new_report_id')==report_id),{})


def report_delivery_authority_id(report_id,review_id):
    return 'report-delivery-authority-'+sha(report_id+':'+review_id)[:24]


def matching_report_delivery_authority(c,report,job,inv,review):
    if not review or review.get('decision')!='APPROVED':
        return None
    raw=c.scalar(select(events.c.detail).where(events.c.id==report_delivery_authority_id(report['id'],review['id']),
       events.c.event=='REPORT_DELIVERY_AUTHORIZED'))
    event=parse(raw)
    if (event.get('report_id')==report['id'] and event.get('document_sha256')==report['sha256']
            and event.get('review_id')==review['id'] and event.get('submission_id')==job['submission_id']
            and event.get('recipient')==inv['recipient']):
        return event
    return None


def report_delivery_enabled():
    return os.environ.get('OUTREACH_REPORT_DELIVERY_ENABLED','false').strip().lower()=='true'

def delivery_step(db,job,mail_factory):
    from .report_editions import edition_pair_metadata, edition_record, edition_approval_issues
    with db.transaction() as c:
        inv,_=context(c,job)
        if c.scalar(select(jobs.c.stage).where(jobs.c.id==job['id']))==BUSINESS_REVIEW_STAGE:
            raise ConfigurationBlocked('Controlled business report is for administrator review only; delivery is not scheduled')
        source=dict(c.execute(select(reports).where(reports.c.job_id==job['id'],reports.c.is_active.is_(True))).mappings().one())
        pair=edition_pair_metadata(c,source['id'])
        report=source
        if pair:
            edition=edition_record(c,pair['business']['id'])
            if not edition or edition_approval_issues(c,edition):
                raise ConfigurationBlocked('The current business-edition binding is invalid')
            if report_admission(c,job['id'],source['id']).get('admission_mode')!='ordinary':
                raise ConfigurationBlocked('Controlled research remains review-only')
            if c.scalar(select(deliveries.c.id).where(deliveries.c.report_id==source['id'])):
                raise ConfigurationBlocked('The earlier report has a delivery record; do not create a second send')
            report=edition['report']
        template=c.execute(select(email_templates).where(email_templates.c.active.is_(True),
            email_templates.c.template_kind=='REPORT').order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
        if report['recipient']!=inv['recipient']:raise ValueError('Report recipient does not match original invitation')
        document_hash=hashlib.sha256(report['document'] or b'').hexdigest()
        if not report['document'] or not report['sha256'] or not hmac.compare_digest(document_hash,report['sha256']):
            raise ConfigurationBlocked('Stored DOCX integrity check failed; delivery is blocked')
        review=c.execute(select(report_reviews).where(report_reviews.c.report_id==report['id'],
            report_reviews.c.document_sha256==document_hash).order_by(report_reviews.c.reviewed_at.desc())).mappings().first()
        if not review or review['decision']!='APPROVED':
            raise ConfigurationBlocked('Exact DOCX version awaits approval from an authorized administrator')
        reviewer=review['reviewer_email'].lower()
        admin=c.execute(select(admin_users.c.role,admin_users.c.status).where(admin_users.c.email==reviewer)).mappings().first()
        env_admin=os.environ.get('OUTREACH_ADMIN_EMAIL','chen.yuxuan9@northeastern.edu').lower()
        authorized=bool(admin and admin['status']=='ACTIVE' and admin['role'] in {'ADMIN','APPROVER'}) or reviewer==env_admin
        if not authorized:
            raise ConfigurationBlocked('DOCX approval is no longer attributable to an active administrator')
        if not report_delivery_enabled():
            raise ConfigurationBlocked('Automatic report delivery is disabled for this controlled research run')
        current = dict(c.execute(select(jobs).where(jobs.c.id==job['id'])).mappings().one())
        if not pair and parse(current.get('result')).get('report_version') in EXPERIMENT_VERSIONS:
            raise ConfigurationBlocked('Create and approve a separate business-facing edition before delivery')
        if issues := business_approval_issues(source, current, inv):
            raise ConfigurationBlocked('Business report quality gate: ' + issues[0])
        if (parse(current.get('result')).get('report_version') in EXPERIMENT_VERSIONS
                and not matching_report_delivery_authority(c,report,current,inv,dict(review))):
            raise ConfigurationBlocked('The exact approved report also needs separate delivery authorization')
    mail=mail_factory()  # Authorization is required before any provider action.
    if template and hasattr(mail,'configure_message'):
        from .template import render_template
        with db.transaction() as c:
            context(c,job)
        values={'company_name':inv['company_name'],'recipient':inv['recipient'],'report_name':'GEO research report',
            'researcher_name':template['researcher_name'] or os.environ.get('OUTREACH_RESEARCHER_NAME',''),
            'university_affiliation':template['university_affiliation'] or os.environ.get('OUTREACH_UNIVERSITY_AFFILIATION',''),
            'reply_to':template['reply_to'] or os.environ.get('OUTREACH_REPLY_TO',''),
            'sender_name':template.get('sender_name') or os.environ.get('OUTREACH_RESEARCHER_NAME','')}
        mail.configure_message(render_template(template['subject'],values),render_template(template['body'],values),
            template['sender'],reply_to=template['reply_to'],sender_name=template.get('sender_name'))
    key='outreach-report:'+report['id']
    with db.transaction(serialized=True) as c:
        context(c,job)
        current_pair=edition_pair_metadata(c,source['id'])
        if ((current_pair or {}).get('business') or {}).get('id',source['id'])!=report['id']:
            raise ConfigurationBlocked('The current business edition changed; no delivery was started')
        db.upsert(c,deliveries,[dict(id='delivery-'+sha(key)[:24],report_id=report['id'],recipient=inv['recipient'],provider='MICROSOFT_GRAPH',idempotency_key=key,status='NOT_STARTED',provider_message_id=None,attempted_at=None,accepted_at=None,delivered_at=None,error=None,next_attempt_at=None,attempts=0)],update=False)
        delivery=dict(c.execute(select(deliveries).where(deliveries.c.report_id==report['id'])).mappings().one())
        if delivery['status']=='ACCEPTED':
            transition(c,job['id'],stage='DONE',status='COMPLETED',error=None);return
    provider=mail.reconcile(key)
    if provider:
        recipients=[r.get('emailAddress',{}).get('address','').lower() for r in provider.get('toRecipients',[])]
        if recipients!=[inv['recipient'].lower()]:raise ValueError('Provider message recipient differs from invitation')
        if not provider.get('isDraft',True):
            with db.transaction(serialized=True) as c:
                context(c,job)
                c.execute(deliveries.update().where(deliveries.c.id==delivery['id']).values(status='ACCEPTED',provider_message_id=provider['id'],accepted_at=provider.get('sentDateTime') or now(),error=None))
                transition(c,job['id'],stage='DONE',status='COMPLETED',error=None)
            return
    if delivery['status'] in {'CREATING','SENDING','UNCERTAIN'}:
        # A provider timeout is not proof that nothing was sent. Reconcile until an actual outcome is visible.
        if not provider or delivery['status'] in {'SENDING','UNCERTAIN'}:raise OutcomeUncertain('Provider outcome unresolved; automatic duplicate send prevented')
    if not provider:
        with db.transaction(serialized=True) as c:
            context(c,job);c.execute(deliveries.update().where(deliveries.c.id==delivery['id']).values(status='CREATING',attempted_at=now(),attempts=delivery['attempts']+1))
        provider=mail.create(key,inv['recipient'],report['document'])
    with db.transaction(serialized=True) as c:
        context(c,job);c.execute(deliveries.update().where(deliveries.c.id==delivery['id']).values(status='SENDING',provider_message_id=provider['id']))
    outcome=mail.send(provider['id'])
    if outcome.get('status')!='ACCEPTED':raise OutcomeUncertain('Provider did not acknowledge report acceptance')
    with db.transaction(serialized=True) as c:
        # Record true provider acceptance even if consent changed while the request was in flight.
        c.execute(deliveries.update().where(deliveries.c.id==delivery['id']).values(status='ACCEPTED',provider_message_id=provider['id'],accepted_at=now(),error=None))
        transition(c,job['id'],stage='DONE',status='COMPLETED',error=None)

def business_intake_floor(db):
    """Do not replay Google Forms responses submitted before v3 intake was enabled."""
    marker='business-v3-forms-intake-floor'
    with db.transaction(serialized=True) as c:
        saved=c.scalar(select(events.c.detail).where(events.c.id==marker))
        if not saved:
            saved=dump({'activated_at':now()})
            db.upsert(c,events,[{'id':marker,'entity_id':marker,'event':'BUSINESS_FORMS_INTAKE_ENABLED',
                                 'detail':saved,'created_at':now()}],update=False)
            saved=c.scalar(select(events.c.detail).where(events.c.id==marker))
    return datetime.fromisoformat(parse(saved)['activated_at'])


def tick(db,*,sheets=None,engine_factory=Engine,mail_factory=GraphReports,renderer=None,max_jobs=20,
         response_id=None,response_reference=None,job_id=None,idempotency_key=None,stage=None,force_report_regeneration=False,report_version=None,
         business_queue=False,ingest_forms=True):
    response_selector=bool(response_id or response_reference)
    job_selector=bool(job_id or idempotency_key)
    if business_queue and (job_selector or response_selector or stage is not None or max_jobs!=1):
        raise ValueError('The normal business queue processes at most one existing authorized job')
    if response_id and response_reference:raise ValueError('Select a Forms response by ID or invitation reference, not both')
    if response_selector and not job_selector and (stage is not None or max_jobs!=0):
        raise ValueError('Exact-response ingestion-only tick requires max_jobs=0 and no job stage')
    if job_selector and (not job_id or not idempotency_key or stage not in {'RESEARCH','REPORT'} or max_jobs!=1):
        raise ValueError('Controlled job tick requires matching job ID/key, RESEARCH or REPORT stage, and max_jobs=1')
    if force_report_regeneration and (stage!='REPORT' or not job_selector or max_jobs!=1):
        raise ValueError('Forced report regeneration requires an exact job-only REPORT tick')
    if response_selector and job_selector:
        raise ValueError('Ingest the selected response separately before the exact-job invocation')
    if report_version is not None and (report_version not in BUSINESS_REPORT_VERSIONS
            or report_version==ROUTINE_VERSION or report_version in EXPERIMENT_FOLLOWUP_PARENTS or not force_report_regeneration):
        raise ValueError('Business report adoption requires the exact forced REPORT mode; use administrator review for the experiment follow-up')
    if stage=='REPORT' and not job_id:raise ValueError('Report-only tick requires an exact job ID')
    if response_selector and job_selector:raise ValueError('A tick cannot ingest and execute at once')
    run_id=uuid.uuid4().hex;errors=[];processed=0;adopted_report=None
    subsystem_errors={'consent':[],'research':[],'report':[],'delivery':[]}
    with db.transaction() as c:c.execute(worker_runs.insert().values(id=run_id,started_at=now(),status='RUNNING'))
    try:
        if response_id or response_reference:
            rows=(sheets or Sheets()).read(response_id=response_id,response_reference=response_reference)
        elif business_queue and ingest_forms:
            rows=(sheets or Sheets()).read(submitted_after=business_intake_floor(db))
        elif not job_selector and ingest_forms:
            rows=(sheets or Sheets()).read()
        else:
            rows=[]
        if getattr(rows,'identity_status','VERIFIED')=='UNAVAILABLE':
            warning='Google Forms ingestion: '+str(getattr(rows,'identity_error',None) or 'Response data is unavailable')
            errors.append(warning);subsystem_errors['consent'].append(warning)
        for row in rows:
            form_answers=row.answers if isinstance(row,(VerifiedFormResponse,UnverifiedFormResponse)) else row
            if response_reference and parse_sheet_row(form_answers).invitation_reference!=response_reference:
                continue
            if response_id and not ((isinstance(row,VerifiedFormResponse) and row.identity.get('response_id')==response_id)
                    or (isinstance(row,UnverifiedFormResponse) and row.response_id==response_id)):
                continue
            if isinstance(row,VerifiedFormResponse):process(db,row.answers,verified_identity=row.identity)
            elif isinstance(row,UnverifiedFormResponse):process(db,row.answers,verified_identity={},source_response_id=row.response_id)
            else:process(db,row,verified_identity={})
    except Exception as e:
        warning='Sheets: '+safe_error(e);errors.append(warning);subsystem_errors['consent'].append(warning)
    for _ in range(max_jobs):
        job=claim(db,job_id=job_id if job_selector else None,idempotency_key=idempotency_key if job_selector else None,
                  stage=stage,scheduled=not job_selector,controlled=job_selector,
                  force_report_regeneration=force_report_regeneration,business_queue=business_queue)
        if not job:break
        try:
            stage=job['stage']
            if report_version in BUSINESS_REPORT_VERSIONS:
                adopted_report=business_report_step(db,job,engine_factory,version=report_version)
            elif stage in BUSINESS_RESEARCH_VERSIONS:
                version=BUSINESS_RESEARCH_VERSIONS[stage]
                state=business_research_step(db,job,engine_factory)
                if state=='COMPLETED':
                    stage=BUSINESS_REPORT_STAGE
                    adopted_report=business_report_step(db,job,engine_factory,review_only=True,automatic=True,version=version)
            elif stage==BUSINESS_REPORT_STAGE:
                version=parse(job.get('result')).get('report_version')
                adopted_report=business_report_step(db,job,engine_factory,review_only=True,automatic=True,version=version)
            elif stage==BUSINESS_EDITION_STAGE:
                adopted_report=business_editions_step(db,job)
            elif stage=='RESEARCH':research_step(db,job,engine_factory)
            elif stage=='REPORT' or (force_report_regeneration and stage=='DELIVERY'):
                report_step(db,job,renderer,force_regeneration=force_report_regeneration,
                result_loader=(lambda result: engine_factory().get_research_result(result['source_profile_id'],result['source_profile_version']))
                if force_report_regeneration else None)
            elif stage=='DELIVERY':delivery_step(db,job,mail_factory)
            else:raise ValueError('Unknown durable job stage')
            processed+=1
        except Exception as e:
            status=('BLOCKED_CONSENT' if isinstance(e,PermissionError) else 'BLOCKED_CONFIGURATION'
                    if isinstance(e,ConfigurationBlocked) else 'FAILED'
                    if isinstance(e,ValueError) and stage!=BUSINESS_EDITION_STAGE else 'RETRY_PENDING')
            error=safe_error(e);message=job['id']+': '+error;errors.append(message)
            subsystem_errors[{'RESEARCH':'research','REPORT':'report','DELIVERY':'delivery',BUSINESS_REPORT_STAGE:'report',BUSINESS_EDITION_STAGE:'report'}.get(stage,'research')].append(message)
            with db.transaction(serialized=True) as c:
                row=c.execute(select(jobs.c.lease_token).where(jobs.c.id==job['id'])).first()
                if (report_version is None and (stage in BUSINESS_STAGES or report_evidence(parse(job.get('result'))) is None)
                        and row and row.lease_token==job['lease_token']):
                    transition(c,job['id'],status=status,error=error,next_attempt_at=later(min(3600,60*2**min(job['attempts'],6))))
        finally:
            with db.transaction() as c:c.execute(jobs.update().where(jobs.c.id==job['id'],jobs.c.lease_token==job['lease_token']).values(lease_until=None,lease_token=None))
    if report_version in BUSINESS_REPORT_VERSIONS and not adopted_report and not errors:
        message = 'No eligible existing job was claimed for exact business report adoption'
        errors.append(message)
        subsystem_errors['report'].append(message)
    consent_status='ATTENTION_REQUIRED' if subsystem_errors['consent'] else 'COMPLETED'
    result={'worker_run_id':run_id,'invocation_status':'COMPLETED' if not errors else 'ATTENTION_REQUIRED',
            'status':'COMPLETED' if not errors else 'ATTENTION_REQUIRED','processed_stages':processed,'errors':errors,
            'subsystems':{
                'consent':{'status':consent_status,'errors':subsystem_errors['consent']},
                'research':{'status':'ATTENTION_REQUIRED' if subsystem_errors['research'] else 'COMPLETED','errors':subsystem_errors['research']},
                'report':{'status':'ATTENTION_REQUIRED' if subsystem_errors['report'] else 'COMPLETED','errors':subsystem_errors['report']},
                'delivery':{'status':'ATTENTION_REQUIRED' if subsystem_errors['delivery'] else 'COMPLETED','errors':subsystem_errors['delivery']},
            },
            }
    if adopted_report:
        result['business_report'] = adopted_report
    with db.transaction() as c:c.execute(worker_runs.update().where(worker_runs.c.id==run_id).values(finished_at=now(),status=result['status'],detail=dump(result)))
    return result

def safe_error(exc):
    # Only locally authored validation errors are safe to persist. HTTP and DB exceptions can contain secrets.
    if isinstance(exc,(ConfigurationBlocked,OutcomeUncertain,PermissionError,ValueError)):
        return str(exc)[:500]
    return type(exc).__name__+'; operation failed and remains recoverable'
