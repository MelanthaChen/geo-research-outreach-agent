from __future__ import annotations
import base64,binascii,hashlib,json,secrets,uuid
from collections import Counter
import re
from datetime import datetime,timedelta,timezone
from urllib.parse import urlparse
from sqlalchemy import select,func,and_,or_,exists,case,true,union_all,literal
from .db import candidates,contacts,invitations,batches,jobs,submissions,reports,deliveries,suppressions,events,worker_runs,questionnaires,invitation_corrections,email_templates,now,invitation_generation_batches,invitation_generation_items,contact_eligibility_cache,contact_eligibility_dirty,contact_eligibility_state
from .template import validate,render,VERSION,BULK_SUBJECT,EMAIL,same_site,is_generic_invitation_template
from .migrate import dump,parse,sha,unpack
from .owner_test_fixtures import OWNER_TEST_FIXTURES, SYNTHETIC_CLASSIFICATION, synthetic_fixture_copy
from .contact_purpose import (GENERAL_LABEL, SPECIFIC_LABEL, UNCLASSIFIED_LABEL,
    RESTRICTED_LOCALPARTS,
    PLACEHOLDER_HOSTS, CONTACT_PATH_PATTERN, CONTACT_PATH_RE, GENERAL_CONTEXT_PATTERN, RESTRICTED_CONTEXT_PATTERN,
    SCHEMA_ORG_EMAIL_PREFIX, SCHEMA_ORG_EMAIL_REVERSE_PREFIX, SCHEMA_ORG_EMAIL_REVERSE_SUFFIX,
    classify_public_contact_purpose)
from outreach_agent.google_forms_integration import prefilled_form_url

FILTERS={'kind','industry','location','contact','primary_status','completed_personalization','q'}
CONTACT_VERIFICATION_MAX_AGE=timedelta(days=180)
# Imported historical records preserve their channel type in ``contacts.kind``.
# Accept the canonical legacy general-business type alongside normalized EMAIL;
# other role-specific types remain subject to their own explicit restrictions.
EMAIL_CONTACT_KINDS=frozenset({'EMAIL','GENERAL_BUSINESS_EMAIL'})
GENERAL_RECIPIENT_MAILBOXES=('info','contact','general','office','hello','business','inquiries','inquiry','enquiries','enquiry')
def exact_email_in_evidence(email,evidence):
    email=(email or '').strip().casefold()
    if not EMAIL.fullmatch(email) or not isinstance(evidence,str):return False
    pattern=r'(?<![a-z0-9_.+-])'+re.escape(email)+r'(?![a-z0-9_-])(?!\.[a-z0-9-])'
    return re.search(pattern,evidence,re.I) is not None

def supported_general_business_purpose(purpose,email=None,*,evidence='',source_url=''):
    """Purpose check over the exact address's preserved first-party context.

    Legacy ``purpose`` is often a page excerpt rather than a normalized label.
    The evidence matcher separately requires the full address and the caller
    separately validates the official-site URL, so this classifier never trusts
    a mailbox prefix on its own.
    """
    return classify_public_contact_purpose(email or '',evidence,purpose or '',source_url)==GENERAL_LABEL

def contact_verification_is_fresh(contact,*,at=None):
    if contact.get('verification')!='VERIFIED' or not contact.get('verified_at'):return False
    try:
        stamp=datetime.fromisoformat(str(contact['verified_at']).replace('Z','+00:00'))
        if stamp.tzinfo is None:stamp=stamp.replace(tzinfo=timezone.utc)
    except (TypeError,ValueError):return False
    current=at or datetime.now(timezone.utc)
    if current.tzinfo is None:current=current.replace(tzinfo=timezone.utc)
    return current-stamp<=CONTACT_VERIFICATION_MAX_AGE and stamp<=current+timedelta(minutes=5)

def contact_is_authorized(row,contact,*,suppressed=False):
    """Whether a saved public business address may be prepared as a draft.

    Verification state is informational here: UNKNOWN/PENDING does not erase an
    exact address published in first-party evidence. The contact must still be
    syntactically valid, purpose-appropriate, same-site, and unsuppressed.
    Paid-personalization and invitation selectors share the public-evidence
    eligibility gate; verification state remains a separate informational field.
    """
    email=(contact.get('email') or '').strip().casefold()
    if ((contact.get('kind') or '').strip().upper() not in EMAIL_CONTACT_KINDS
        or not EMAIL.fullmatch(email) or contact.get('suppressed') or suppressed):return False
    verification=(contact.get('verification') or 'UNKNOWN').strip().upper()
    if verification in {'INVALID','REJECTED','SUPPRESSED'}:return False
    if row.get('fixture'):
        return (contact.get('verification') in {'OWNER_AUTHORIZED','VERIFIED'}
            and same_site(row.get('website'),contact.get('source_url')))
    if not same_site(row.get('website'),contact.get('source_url')):return False
    if not exact_email_in_evidence(email,contact.get('evidence')):return False
    if not supported_general_business_purpose(contact.get('purpose'),email,
            evidence=contact.get('evidence'),source_url=contact.get('source_url')):return False
    return True

def contact_assessment(row,contact,*,suppressed=False):
    matched=exact_email_in_evidence(contact.get('email'),contact.get('evidence'))
    fresh=contact_verification_is_fresh(contact)
    if contact.get('verification')=='OWNER_AUTHORIZED' and row.get('fixture'):
        state='VERIFIED'
    elif fresh and matched:state='VERIFIED'
    elif matched:state='EVIDENCE_MATCHED'
    else:state='DISCOVERED'
    authorized=contact_is_authorized(row,contact,suppressed=suppressed)
    return {'contact_state':state,'evidence_matched':matched,'recipient_authorized':authorized,
        'authorization_block_reason':None if authorized else '; '.join(contact_block_reasons_for(contact,row,suppressed=suppressed))}

def contact_block_reasons_for(contact,row,*,suppressed=False):
    reasons=[];email=(contact.get('email') or '').strip().casefold()
    verification=(contact.get('verification') or 'UNKNOWN').strip().upper()
    if verification in {'INVALID','REJECTED','SUPPRESSED'}:reasons.append('Contact has an explicitly blocked verification status')
    if (contact.get('kind') or '').strip().upper() not in EMAIL_CONTACT_KINDS:reasons.append('Saved contact kind is not a supported business email channel')
    if not EMAIL.fullmatch(email):reasons.append('Email address is syntactically invalid')
    if not exact_email_in_evidence(email,contact.get('evidence')):reasons.append('Exact address is absent from preserved first-party evidence')
    if not supported_general_business_purpose(contact.get('purpose'),email,
            evidence=contact.get('evidence'),source_url=contact.get('source_url')):reasons.append('Purpose is not a supported general business channel')
    if contact.get('suppressed') or suppressed:reasons.append('Contact is suppressed')
    if not same_site(row.get('website'),contact.get('source_url')):reasons.append('Source is not the verified business website')
    return reasons

def _sql_email_pattern():
    return func.replace(func.replace(func.lower(contacts.c.email),'.',r'\.'),'+',r'\+')

def _sql_evidence_matches_contact():
    pattern=(r'(^|[^a-z0-9_.+-])' + _sql_email_pattern() + r'($|[^a-z0-9_.-]|[.](?:$|[\s,;:!?)]))')
    return func.lower(func.coalesce(contacts.c.evidence,'')).regexp_match(pattern)

def _sql_email_near_context(source_text,context_pattern):
    """SQL equivalent of classifier's bounded context around the exact email."""
    address=_sql_email_pattern()
    pattern=(r'(?i)('+address+r'.{0,150}'+context_pattern+r'|'+
        context_pattern+r'.{0,150}'+address+r')')
    return func.lower(func.coalesce(source_text,'')).regexp_match(pattern)

def email_contact_evidence():
    """Saved contact evidence that is first-party, exact-match, and general-purpose.

    Verification state and timestamp are deliberately not part of eligibility.
    """
    first_party=or_(*[contacts.c.source_url.like(prefix+candidates.c.domain+'/%') for prefix in ('https://','http://','https://www.','http://www.')],
                    *[contacts.c.source_url==prefix+candidates.c.domain for prefix in ('https://','http://','https://www.','http://www.')])
    purpose=func.lower(func.coalesce(contacts.c.purpose,''))
    evidence=func.lower(func.coalesce(contacts.c.evidence,''))
    context=purpose+' '+evidence
    explicit_general=or_(_sql_email_near_context(contacts.c.evidence,GENERAL_CONTEXT_PATTERN),
        _sql_email_near_context(contacts.c.purpose,GENERAL_CONTEXT_PATTERN))
    restricted_context=or_(_sql_email_near_context(contacts.c.evidence,RESTRICTED_CONTEXT_PATTERN),
        _sql_email_near_context(contacts.c.purpose,RESTRICTED_CONTEXT_PATTERN),
        contacts.c.source_url.regexp_match(r'(?i)(?:^|[/._-])(?:press|media|public[._-]?relations|newsletter|subscribe|careers?|recruit(?:ing|ment)?|employment|jobs?|privacy|legal|reservations?|booking|concierge|events?|catering|wholesale|partnerships?|sales|education|training|orders?|support|helpdesk)(?:[/._?&#=-]|$)'))
    restricted=or_(purpose.in_([SPECIFIC_LABEL.casefold(), 'restricted', 'restricted-purpose']),
        and_(restricted_context,~explicit_general))
    # Legacy rows hold free-form source text in ``purpose``. New ingestion writes
    # GENERAL_BUSINESS while preserving that original text in raw/evidence.
    normalized=purpose==GENERAL_LABEL.casefold()
    contact_route=and_(contacts.c.source_url.regexp_match(r'(?i)'+CONTACT_PATH_PATTERN),
        func.lower(contacts.c.email).regexp_match(r'^(?:info|contact|hello|enquiries|enquiry|office)(?:[._+-][^@]+)?@'),
        ~restricted_context)
    # Mirrors contact_purpose._schema_org_contact_email(): the address must be
    # the exact Organization.email property in one bounded JSON object, and
    # source_url must itself be a contact/about route.
    structured_contact_route=and_(contacts.c.source_url.regexp_match(
        r'(?i)'+CONTACT_PATH_PATTERN),
        or_(func.lower(func.coalesce(contacts.c.evidence,'' )).regexp_match(
                r'(?i)'+SCHEMA_ORG_EMAIL_PREFIX + _sql_email_pattern() + r'"'),
            func.lower(func.coalesce(contacts.c.evidence,'' )).regexp_match(
                r'(?i)'+SCHEMA_ORG_EMAIL_REVERSE_PREFIX + _sql_email_pattern() +
                SCHEMA_ORG_EMAIL_REVERSE_SUFFIX)))
    supported=or_(normalized,explicit_general,contact_route,structured_contact_route)
    # Restricted mailbox names are excluded unless first-party text explicitly
    # identifies that exact saved context as a general inquiry route.
    restricted_local=contacts.c.email.regexp_match(
        r'(?i)^(?:'+ '|'.join(re.escape(term) for term in RESTRICTED_LOCALPARTS) + r')(?:[._+-]|@)')
    blocked_local=and_(restricted_local,~explicit_general)
    placeholder=or_(*[contacts.c.email.ilike('%@'+term) for term in PLACEHOLDER_HOSTS],
        contacts.c.email.ilike('%@example.%'),contacts.c.email.ilike('%@test.%'))
    fresh_after=(datetime.now(timezone.utc)-CONTACT_VERIFICATION_MAX_AGE).isoformat()
    regular_evidence=and_(contacts.c.candidate_id==candidates.c.id,contacts.c.email.like('%@%.%'),
        contacts.c.email.not_like('% %'),contacts.c.suppressed.is_(False),first_party,
        supported,~restricted,~blocked_local,~placeholder,_sql_evidence_matches_contact(),
        ~exists(select(suppressions.c.email).where(func.lower(suppressions.c.email)==func.lower(contacts.c.email))))
    return regular_evidence

def verified_email_contacts():
    """Freshly VERIFIED contacts, used only for verification-coverage metrics."""
    fresh_after=(datetime.now(timezone.utc)-CONTACT_VERIFICATION_MAX_AGE).isoformat()
    fresh_before=(datetime.now(timezone.utc)+timedelta(minutes=5)).isoformat()
    regular=and_(email_contact_evidence(),contacts.c.verification=='VERIFIED',
        contacts.c.verified_at.is_not(None),contacts.c.verified_at>=fresh_after,
        contacts.c.verified_at<=fresh_before)
    fixture_owner=and_(contacts.c.candidate_id==candidates.c.id,
        candidates.c.fixture.is_(True),contacts.c.verification=='OWNER_AUTHORIZED',
        contacts.c.email.like('%@%.%'),contacts.c.email.not_like('% %'),
        contacts.c.suppressed.is_(False),
        ~exists(select(suppressions.c.email).where(func.lower(suppressions.c.email)==func.lower(contacts.c.email))))
    return or_(regular,fixture_owner)

def invitation_contacts():
    """Evidence-backed contacts usable to prepare an invitation draft.

    UNKNOWN, PENDING, and stale/legacy VERIFIED states remain informational.
    The address itself must be exact in saved first-party evidence, purpose-
    appropriate, valid, and unsuppressed. INVALID, REJECTED, and SUPPRESSED
    states are never eligible. This is the shared eligibility predicate for
    invitation preparation and paid-personalization screening.
    """
    regular=and_(email_contact_evidence(),contacts.c.kind.in_(sorted(EMAIL_CONTACT_KINDS)),
        contacts.c.email.regexp_match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$'),
        ~func.upper(func.coalesce(contacts.c.verification,'UNKNOWN')).in_(['INVALID','REJECTED','SUPPRESSED']))
    fixture_owner=and_(contacts.c.candidate_id==candidates.c.id,
        candidates.c.fixture.is_(True),contacts.c.verification=='OWNER_AUTHORIZED',
        contacts.c.kind.in_(sorted(EMAIL_CONTACT_KINDS)),contacts.c.email.regexp_match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$'),
        contacts.c.suppressed.is_(False),
        ~exists(select(suppressions.c.email).where(func.lower(suppressions.c.email)==func.lower(contacts.c.email))))
    return or_(regular,fixture_owner)

def email_contacts():
    """Shared public-evidence contact predicate for outreach workflows."""
    return invitation_contacts()

def completed_personalization():
    """The persisted semantic quality result is authoritative; legacy READY is a cache."""
    return and_(candidates.c.personalization_quality_status=='PASS',
        candidates.c.personalization_analysis_version=='semantic-openai-v1',
        candidates.c.personalization_version>0,candidates.c.fixture.is_(False))

def contact_readiness_counts(db):
    """Count actual invitation readiness independently from generic-template AI work."""
    with db.transaction() as c:
        refresh_contact_eligibility_projection(c)
        active_template=c.execute(select(email_templates.c.subject,email_templates.c.body).where(
            email_templates.c.template_kind=='INVITATION',email_templates.c.active.is_(True))
            .order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
        readiness=invitation_readiness_expression(
            require_personalization=not is_generic_invitation_template(active_template))
        scope=and_(candidates.c.kind.in_(['company','hotel']),candidates.c.fixture.is_(False),
            candidates.c.website_status=='VERIFIED',candidates.c.qualification.in_(['ELIGIBLE','QUALIFIED']),
            candidates.c.suppressed.is_(False))
        total=c.scalar(select(func.count()).select_from(candidates).where(scope)) or 0
        eligible=c.scalar(select(func.count()).select_from(candidates).where(scope,readiness)) or 0
    return {'scope':'CURRENT_QUALIFIED_REAL_COMPANIES_AND_HOTELS',
        'scope_count':int(total),
        'eligible_for_invitation_drafting':int(eligible),
        'no_eligible_contact':max(0,int(total-eligible))}

def authorized_email_count():
    return select(func.count(func.distinct(func.lower(contacts.c.email)))).where(invitation_contacts()).correlate(candidates).scalar_subquery()

def eligible_contact_population():
    """Use the projection for reads, with an authoritative fallback before backfill."""
    initialized=func.coalesce(select(contact_eligibility_state.c.initialized).where(
        contact_eligibility_state.c.id==1).scalar_subquery(),False)
    cached=select(contact_eligibility_cache.c.candidate_id.label('candidate_id'),
        contact_eligibility_cache.c.email.label('email')).where(initialized)
    live=select(contacts.c.candidate_id.label('candidate_id'),
        func.lower(contacts.c.email).label('email')).select_from(
            contacts.join(candidates,candidates.c.id==contacts.c.candidate_id)).where(
                ~initialized,invitation_contacts())
    return union_all(cached,live).subquery()

def has_authorized_email():
    contact_rows=eligible_contact_population()
    return exists(select(contact_rows.c.candidate_id).where(
        contact_rows.c.candidate_id==candidates.c.id,
        contact_rows.c.email.not_in(confirmed_sent_recipients())).correlate(candidates))

def refresh_contact_eligibility_projection(connection):
    """Atomically refresh contact eligibility invalidations before UI reads."""
    initialized=connection.execute(select(contact_eligibility_state.c.initialized).where(
        contact_eligibility_state.c.id==1)).scalar_one_or_none()
    if not initialized:return False
    dirty_exists=connection.execute(select(contact_eligibility_dirty.c.candidate_id).limit(1)).first()
    if not dirty_exists:return True
    if connection.dialect.name=='postgresql':
        connection.exec_driver_sql('SELECT pg_advisory_xact_lock(824761936)')
        # A preceding request may have drained the queue while this request
        # waited for the refresh lock. Avoid any follow-up work in that case.
        dirty_exists=connection.execute(select(contact_eligibility_dirty.c.candidate_id).limit(1)).first()
        if not dirty_exists:return True
    while True:
        dirty=connection.execute(select(contact_eligibility_dirty.c.candidate_id).order_by(
            contact_eligibility_dirty.c.candidate_id).limit(500)).scalars().all()
        if not dirty:break
        connection.execute(contact_eligibility_cache.delete().where(
            contact_eligibility_cache.c.candidate_id.in_(dirty)))
        eligible=connection.execute(select(contacts.c.candidate_id,func.lower(contacts.c.email)).select_from(
            contacts.join(candidates,candidates.c.id==contacts.c.candidate_id)).where(
                invitation_contacts(),candidates.c.id.in_(dirty)).distinct()).all()
        if eligible:
            rows=[{'candidate_id':ident,'email':email,'updated_at':now()} for ident,email in eligible]
            if connection.dialect.name=='postgresql':
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert
            connection.execute(insert(contact_eligibility_cache).values(rows).on_conflict_do_nothing())
        connection.execute(contact_eligibility_dirty.delete().where(
            contact_eligibility_dirty.c.candidate_id.in_(dirty)))
    return True

def backfill_contact_eligibility_cache(db):
    """Atomically initialize the projection; used only during startup/recovery."""
    with db.transaction(serialized=True) as c:
        if c.dialect.name=='postgresql':c.exec_driver_sql('SELECT pg_advisory_xact_lock(824761936)')
        initialized=c.execute(select(contact_eligibility_state.c.initialized).where(
            contact_eligibility_state.c.id==1)).scalar_one_or_none()
        if initialized:
            refresh_contact_eligibility_projection(c)
            return int(c.scalar(select(func.count()).select_from(contact_eligibility_cache)) or 0)
        ids=c.execute(select(contacts.c.candidate_id,func.lower(contacts.c.email)).select_from(
            contacts.join(candidates,candidates.c.id==contacts.c.candidate_id)).where(
                invitation_contacts()).distinct()).all()
        c.execute(contact_eligibility_cache.delete())
        for offset in range(0,len(ids),1000):
            rows=[{'candidate_id':ident,'email':email,'updated_at':now()} for ident,email in ids[offset:offset+1000]]
            if c.dialect.name=='postgresql':
                from sqlalchemy.dialects.postgresql import insert
            else:
                from sqlalchemy.dialects.sqlite import insert
            c.execute(insert(contact_eligibility_cache).values(rows).on_conflict_do_nothing())
        c.execute(contact_eligibility_dirty.delete())
        c.execute(contact_eligibility_state.update().where(contact_eligibility_state.c.id==1).values(
            initialized=True,updated_at=now()))
        return len(ids)

def has_invitation():
    return exists(select(invitations.c.id).where(invitations.c.candidate_id==candidates.c.id))

CONFIRMED_SEND_STATES=('INVITATION_MANUALLY_SENT','INVITATION_PROVIDER_SENT')

def has_confirmed_sent_invitation(candidate_id=candidates.c.id):
    """Only exact manual/provider send evidence blocks another invitation draft."""
    sent_invitation=invitations.alias('sent_invitation')
    sent_batch=batches.alias('sent_batch')
    return exists(select(sent_invitation.c.id).select_from(
        sent_invitation.join(sent_batch,sent_invitation.c.batch_id==sent_batch.c.id)).where(
            sent_invitation.c.candidate_id==candidate_id,
            invitation_state_expression(sent_invitation,sent_batch).in_(CONFIRMED_SEND_STATES)))

def confirmed_sent_recipients():
    sent_invitation=invitations.alias('sent_recipient_set_invitation')
    sent_batch=batches.alias('sent_recipient_set_batch')
    return select(func.lower(sent_invitation.c.recipient)).select_from(
        sent_invitation.join(sent_batch,sent_invitation.c.batch_id==sent_batch.c.id)).where(
            sent_invitation.c.recipient.is_not(None),
            invitation_state_expression(sent_invitation,sent_batch).in_(CONFIRMED_SEND_STATES))

def verified_accepted_consent(invitation=invitations):
    """Consent accepted only by the persisted verified YES+YES ingestion path."""
    return exists(select(submissions.c.id).where(
        submissions.c.invitation_id==invitation.c.id,
        submissions.c.status=='AUTHORIZED',
        submissions.c.interest=='YES',submissions.c.authorization=='YES',
        submissions.c.identity_provider=='GOOGLE_FORMS_VERIFIED',
        func.length(func.trim(func.coalesce(submissions.c.identity_verified_email,'')))>0,
        func.length(func.trim(func.coalesce(submissions.c.identity_reference,'')))>0,
        invitation.c.consent_status=='AUTHORIZED'))

def explicit_declined_consent(invitation=invitations):
    """A persisted explicit NO is a refusal; a discarded invitation is not."""
    return exists(select(submissions.c.id).where(
        submissions.c.invitation_id==invitation.c.id,
        submissions.c.status=='DECLINED',
        or_(submissions.c.interest=='NO',submissions.c.authorization=='NO'),
        invitation.c.consent_status=='DECLINED'))

def invitation_readiness_expression(*,require_personalization=True):
    """Existing invitation eligibility, retained independently of participation."""
    blocked=[candidates.c.suppressed.is_(True),candidates.c.fixture.is_(True),
        candidates.c.website_status.is_distinct_from('VERIFIED'),
        candidates.c.qualification.is_(None),~candidates.c.qualification.in_(['ELIGIBLE','QUALIFIED'])]
    if require_personalization:
        blocked.append(candidates.c.personalization_quality_status=='FAIL')
    conditions=[~has_confirmed_sent_invitation(),~or_(*blocked),has_authorized_email()]
    if require_personalization:conditions.append(completed_personalization())
    return and_(*conditions)

INVITATION_STATES={
    'INVITATION_DRAFT':'Draft Generated',
    'INVITATION_PENDING_REVIEW':'Pending Review',
    'INVITATION_EXPORTED':'Exported',
    'INVITATION_MANUALLY_SENT':'Sent (Manually Confirmed)',
    'INVITATION_PROVIDER_SENT':'Sent (Provider Confirmed)',
    'INVITATION_DISCARDED':'Discarded',
}

def invitation_state_expression(invitation=invitations,batch=batches):
    """Normalize persisted invitation facts without trusting record existence or legacy SENT text.

    A manual status is valid only with a new actor/timestamp record or an old
    explicit operator attestation event. Provider status requires an accepted
    provider event/message ID. Legacy READY_TO_SEND/SENT/EXPORTED values alone
    are not evidence that an invitation was sent or downloaded.
    """
    legacy_manual_event=exists(select(events.c.id).where(events.c.entity_id==batch.c.id,
        events.c.event=='OPERATOR_REPORTED_SEND'))
    manual_correction_event=exists(select(events.c.id).where(events.c.entity_id==invitation.c.id,
        events.c.event=='INVITATION_MANUAL_SEND_CONFIRMATION_CORRECTED'))
    provider_event=exists(select(events.c.id).where(events.c.entity_id==invitation.c.id,
        events.c.event.in_(['INVITATION_PROVIDER_SEND_ACCEPTED','INVITATION_PROVIDER_DELIVERED'])))
    manual=or_(and_(invitation.c.send_status=='MANUALLY_CONFIRMED_SENT',
            invitation.c.manual_sent_at.is_not(None),invitation.c.manual_sent_by.is_not(None)),
        and_(batch.c.send_status=='OPERATOR_REPORTED',batch.c.send_recorded_at.is_not(None),
            batch.c.send_evidence.is_not(None),legacy_manual_event,~manual_correction_event))
    provider=or_(and_(invitation.c.send_status=='PROVIDER_CONFIRMED_SENT',
            invitation.c.provider_message_id.is_not(None)),provider_event)
    is_invitation=invitation.c.id.is_not(None)
    return case(
        (and_(is_invitation,manual),'INVITATION_MANUALLY_SENT'),
        (and_(is_invitation,provider),'INVITATION_PROVIDER_SENT'),
        (and_(is_invitation,batch.c.discarded_at.is_not(None)),'INVITATION_DISCARDED'),
        (and_(is_invitation,batch.c.pilot_review_status.in_(['PENDING_REVIEW','BLOCKED_INCOMPLETE'])),'INVITATION_PENDING_REVIEW'),
        (and_(is_invitation,batch.c.first_downloaded_at.is_not(None)),'INVITATION_EXPORTED'),
        (is_invitation,'INVITATION_DRAFT'),
        else_=None)

def invitation_status_payload(invitation,batch,*,state=None):
    """Return a user-facing state while retaining uncertainty about legacy columns."""
    state=state or _invitation_state_from_records(invitation,batch)
    legacy_raw=(invitation.get('send_status') or '').upper()
    legacy_unsubstantiated=legacy_raw in {'SENT','OPERATOR_REPORTED','READY_TO_SEND','EXPORTED'} and state not in {
        'INVITATION_MANUALLY_SENT','INVITATION_PROVIDER_SENT'}
    return {'lifecycle_status':state,'status_label':INVITATION_STATES.get(state,'Draft Generated'),
        'send_status':state,'legacy_send_status_unsubstantiated':legacy_unsubstantiated,
        'downloaded_at':batch.get('first_downloaded_at'),'download_count':int(batch.get('download_count') or 0),
        'discarded_at':batch.get('discarded_at'),'discarded_by':batch.get('discarded_by')}

def _invitation_state_from_records(invitation,batch,*,provider_confirmed=False,manual_legacy=False):
    if not invitation:return None
    if (invitation.get('send_status')=='MANUALLY_CONFIRMED_SENT' and invitation.get('manual_sent_at')
            and invitation.get('manual_sent_by')) or manual_legacy:
        return 'INVITATION_MANUALLY_SENT'
    if (invitation.get('send_status')=='PROVIDER_CONFIRMED_SENT' and invitation.get('provider_message_id')) or provider_confirmed:
        return 'INVITATION_PROVIDER_SENT'
    if batch and batch.get('discarded_at'):return 'INVITATION_DISCARDED'
    if batch and batch.get('pilot_review_status') in {'PENDING_REVIEW','BLOCKED_INCOMPLETE'}:return 'INVITATION_PENDING_REVIEW'
    if batch and batch.get('first_downloaded_at'):return 'INVITATION_EXPORTED'
    return 'INVITATION_DRAFT'

def invitation_state_rows_query(batch_id=None):
    """Return one normalized state per invitation for portable aggregation.

    Keep the bound CASE expression in this inner query. PostgreSQL may reject
    grouping the repeated CASE directly because its SELECT and GROUP BY bind
    parameters are distinct. Aggregate by the selected state column outside.
    """
    query=select(invitation_state_expression().label('state')).select_from(
        invitations.join(batches,invitations.c.batch_id==batches.c.id))
    if batch_id is not None:
        query=query.where(invitations.c.batch_id==batch_id)
    return query

def invitation_state_counts_query(batch_id=None):
    """Count lifecycle states by the inner query's selected state column."""
    states=invitation_state_rows_query(batch_id).subquery()
    return select(states.c.state,func.count().label('count')).where(
        states.c.state.is_not(None)).group_by(states.c.state)

def invitation_state_counts(connection,batch_id=None):
    return Counter(state for state in connection.execute(
        invitation_state_rows_query(batch_id)).scalars().all() if state is not None)

def batch_state_from_counts(counts):
    """Derive a batch status from an already-loaded invitation state counter."""
    total=sum(counts.values())
    if not total:return 'INVITATION_DRAFT'
    sent=counts.get('INVITATION_MANUALLY_SENT',0)+counts.get('INVITATION_PROVIDER_SENT',0)
    if sent and sent<total:return 'PARTIALLY_SENT'
    if counts.get('INVITATION_MANUALLY_SENT',0)==total:return 'INVITATION_MANUALLY_SENT'
    if counts.get('INVITATION_PROVIDER_SENT',0)==total:return 'INVITATION_PROVIDER_SENT'
    if counts.get('INVITATION_DISCARDED',0)==total:return 'INVITATION_DISCARDED'
    if counts.get('INVITATION_EXPORTED',0):return 'INVITATION_EXPORTED'
    if counts.get('INVITATION_PENDING_REVIEW',0):return 'INVITATION_PENDING_REVIEW'
    return 'INVITATION_DRAFT'

def batch_invitation_state_summary(connection,batch_id):
    return batch_state_from_counts(invitation_state_counts(connection,batch_id))

def primary_status_expression():
    """Research participation state only; invitation drafts/batches are separate."""
    accepted=exists(select(invitations.c.id).where(
        invitations.c.candidate_id==candidates.c.id,verified_accepted_consent(invitations)))
    declined=exists(select(invitations.c.id).where(
        invitations.c.candidate_id==candidates.c.id,explicit_declined_consent(invitations)))
    genuinely_sent=exists(select(invitations.c.id).select_from(invitations.join(
        batches,batches.c.id==invitations.c.batch_id)).where(
            invitations.c.candidate_id==candidates.c.id,
            or_(invitation_state_expression()=='INVITATION_MANUALLY_SENT',
                invitation_state_expression()=='INVITATION_PROVIDER_SENT')))
    return case(
        (accepted,'ACCEPTED'),
        (declined,'REJECTED'),
        (genuinely_sent,'INVITED'),
        (~has_authorized_email(),'NO_CONTACT'),
        else_='PENDING')

STATUS_LABELS={
    'PENDING':'Pending',
    'INVITED':'Invited',
    'ACCEPTED':'Accepted',
    'REJECTED':'Rejected',
    'NO_CONTACT':'No Contact',
}

def status_reason(row, status):
    return {
        'PENDING':'No verified participation response is recorded.',
        'INVITED':'A genuine manual send confirmation or provider send record exists.',
        'ACCEPTED':'Verified Google respondent identity and explicit YES+YES authorization are recorded.',
        'REJECTED':'An explicit NO response to participation or authorization is recorded.',
        'NO_CONTACT':'No eligible, unsuppressed, first-party business email is available.',
    }[status]

def owner_test_recipient_authorized(c, row, recipient, *, saved_contacts=None, suppressed_emails=None):
    """Recheck the exact fixture's saved owner binding at every invitation gate."""
    fixture=OWNER_TEST_FIXTURES.get(row.get('id'))
    if (not fixture or row.get('fixture') is not True or row.get('website')!=fixture['website']
        or row.get('website_status')!='VERIFIED' or row.get('qualification') not in {'ELIGIBLE','QUALIFIED'}
        or row.get('suppressed') or (recipient or '').strip().casefold()!=fixture['recipient'].casefold()):
        return False
    saved=(saved_contacts if saved_contacts is not None else
        c.execute(select(contacts).where(contacts.c.candidate_id==row['id'])).mappings().all())
    if len(saved)!=1:
        return False
    contact=saved[0]
    if ((contact['email'] or '').strip().casefold()!=fixture['recipient'].casefold()
        or contact['verification']!='OWNER_AUTHORIZED' or contact['suppressed']
        or not same_site(row['website'],contact['source_url'])):
        return False
    if suppressed_emails is not None:return fixture['recipient'].casefold() not in suppressed_emails
    return not bool(c.scalar(select(suppressions.c.email).where(
        func.lower(suppressions.c.email)==fixture['recipient'].casefold())))

def validate_invitation_personalization(c, row, personalization, recipient=None):
    """Apply the ordinary quality gate except for a verified exact owner fixture."""
    synthetic=synthetic_fixture_copy(row,personalization)
    if synthetic and recipient is not None and not owner_test_recipient_authorized(c,row,recipient):
        raise ValueError('Synthetic test copy requires its exact unsuppressed OWNER_AUTHORIZED fixture recipient')
    validate(personalization,row['website'],record=row)
    if not synthetic and row.get('personalization_quality_status')!='PASS':
        raise ValueError('Personalization quality is '+str(row.get('personalization_quality_status') or 'UNVERIFIED')+
            (': '+str(row.get('personalization_quality_errors') or 'quality audit required')
             if row.get('personalization_quality_errors') else ''))
    return synthetic

def predicates(filters):
    unknown=set(filters)-FILTERS
    if unknown:raise ValueError('Unknown filters: '+','.join(sorted(unknown)))
    clauses=[]
    for key,value in filters.items():
        if value in ('',None):continue
        if key=='q':
            term='%'+str(value).replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
            clauses.append(or_(candidates.c.name.ilike(term,escape='\\'),candidates.c.website.ilike(term,escape='\\')))
        elif key in {'industry','location'}:clauses.append(getattr(candidates.c,key).ilike('%'+str(value).replace('%','\\%').replace('_','\\_')+'%',escape='\\'))
        elif key=='kind':clauses.append(candidates.c.kind==value)
        elif key=='contact':
            condition=exists(select(contacts.c.id).where(contacts.c.candidate_id==candidates.c.id,
                contacts.c.email!='' if value=='email' else contacts.c.url!=''))
            clauses.append(~condition if value=='none' else condition)
        elif key=='primary_status':
            if value not in STATUS_LABELS: raise ValueError('Unknown primary status')
            clauses.append(primary_status_expression()==value)
        elif key=='completed_personalization' and value=='1':clauses.append(completed_personalization())
    return clauses

def candidate_filter_predicates(filters, *, invitation_template=None):
    """Apply the same current invitation gate when users filter to Pending.

    Participation status remains independent from invitation lifecycle, but the
    actionable Pending view is the subset that can currently enter generation.
    This keeps the table total and Select All population aligned with the bulk
    recipient preview while leaving other status views unchanged.
    """
    pending=(filters or {}).get('primary_status')=='PENDING'
    base_filters={key:value for key,value in (filters or {}).items() if not (pending and key=='primary_status')}
    clauses=predicates(base_filters)
    if pending:
        ready=invitation_readiness_expression(
            require_personalization=not is_generic_invitation_template(invitation_template))
        accepted=exists(select(invitations.c.id).where(
            invitations.c.candidate_id==candidates.c.id,verified_accepted_consent(invitations)))
        declined=exists(select(invitations.c.id).where(
            invitations.c.candidate_id==candidates.c.id,explicit_declined_consent(invitations)))
        # READY already excludes confirmed sends and candidates without an
        # authorized email; only explicit participation outcomes remain.
        clauses.extend((~accepted,~declined,ready))
        # Use the same canonical (lowest normalized address) recipient that
        # generation uses, and keep only one candidate per recipient in a
        # bulk Pending selection. The projection has a live SQL fallback until
        # its initial backfill completes.
        def recipient_priority(email):
            return case(*[(func.lower(email).like(alias+'@%'),rank)
                for rank,alias in enumerate(GENERAL_RECIPIENT_MAILBOXES)],
                else_=len(GENERAL_RECIPIENT_MAILBOXES))
        contact_rows=eligible_contact_population()
        contact_ranked=select(contact_rows.c.candidate_id,contact_rows.c.email.label('recipient'),
            func.row_number().over(partition_by=contact_rows.c.candidate_id,
                order_by=(recipient_priority(contact_rows.c.email),contact_rows.c.email)).label('contact_rank')).where(
                    contact_rows.c.email.not_in(confirmed_sent_recipients())).subquery()
        best_recipient=select(contact_ranked.c.candidate_id,contact_ranked.c.recipient).where(
            contact_ranked.c.contact_rank==1).subquery()
        population=select(candidates.c.id.label('candidate_id'),best_recipient.c.recipient).select_from(
            candidates.join(best_recipient,best_recipient.c.candidate_id==candidates.c.id)).where(*clauses).subquery()
        ranked=select(population.c.candidate_id,func.row_number().over(
            partition_by=population.c.recipient,order_by=population.c.candidate_id).label('recipient_rank')).subquery()
        clauses.append(candidates.c.id.in_(select(ranked.c.candidate_id).where(ranked.c.recipient_rank==1)))
    return clauses

def _chunks(values,size=5000):
    for start in range(0,len(values),size):
        yield values[start:start+size]

def list_candidates(db,filters=None,page=1,page_size=50,cursor=None):
    filters=filters or {};page=max(1,page);page_size=max(1,min(page_size,100))
    cursor_name=cursor_id=None
    if cursor:
        try:
            if len(cursor)>4096:raise ValueError
            padding='='*((4-len(cursor)%4)%4)
            decoded=json.loads(base64.urlsafe_b64decode((cursor+padding).encode()).decode())
            if not isinstance(decoded,list) or len(decoded)!=2 or not all(isinstance(x,str) for x in decoded):raise ValueError
            cursor_name,cursor_id=decoded
        except (ValueError,TypeError,UnicodeDecodeError,json.JSONDecodeError,binascii.Error) as exc:
            raise ValueError('Invalid candidate pagination cursor') from exc
    with db.transaction() as c:
        refresh_contact_eligibility_projection(c)
        active_template=c.execute(select(email_templates.c.subject,email_templates.c.body).where(
            email_templates.c.template_kind=='INVITATION',email_templates.c.active.is_(True))
            .order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
        require_personalization=not is_generic_invitation_template(active_template)
        clauses=candidate_filter_predicates(filters,invitation_template=active_template)
        status_counts={key:0 for key in STATUS_LABELS}
        if filters.get('primary_status')=='PENDING':
            total=c.scalar(select(func.count()).select_from(candidates).where(*clauses)) or 0
            status_counts['PENDING']=total
            eligible=total
            status=literal('PENDING')
            ready_expr=true()
        else:
            status=primary_status_expression()
            grouped=c.execute(select(status.label('status'),func.count().label('count'))
                .select_from(candidates).where(*clauses).group_by(status)).all()
            for item in grouped:
                if item.status in status_counts:status_counts[item.status]=item.count
            total=sum(status_counts.values())
            ready_expr=invitation_readiness_expression(require_personalization=require_personalization)
            eligible=c.scalar(select(func.count()).select_from(candidates).where(*clauses,ready_expr)) or 0
        completed_count=c.scalar(select(func.count()).select_from(candidates).where(completed_personalization()))
        projected=[column for column in candidates.c if column.name!='personalization']
        query=select(*projected,status.label('primary_status'),ready_expr.label('invitation_ready')).where(*clauses).order_by(candidates.c.name,candidates.c.id)
        if cursor_name is not None:
            query=query.where(or_(candidates.c.name>cursor_name,
                and_(candidates.c.name==cursor_name,candidates.c.id>cursor_id)))
        else:
            query=query.offset((page-1)*page_size)
        fetched=[dict(r) for r in c.execute(query.limit(page_size+1)).mappings()]
        has_more=len(fetched)>page_size
        rows=fetched[:page_size]
        ids=[row['id'] for row in rows]
        contacts_by_candidate={ident:[] for ident in ids}
        contact_rows=[]
        invitation_by_candidate={};invitation_ids=[]
        if ids:
            for related in c.execute(select(contacts.c.candidate_id,contacts.c.id,contacts.c.kind,contacts.c.email,contacts.c.url,contacts.c.verification,
                    contacts.c.suppressed,contacts.c.source_url,contacts.c.purpose,contacts.c.evidence,contacts.c.source_checksum,
                    contacts.c.verified_at,contacts.c.verification_reason,contacts.c.authorization_reason)
                    .where(contacts.c.candidate_id.in_(ids)).order_by(contacts.c.candidate_id,contacts.c.email)).mappings():
                item=dict(related);contact_rows.append(item)
                contacts_by_candidate[item['candidate_id']].append(item)
            for related in c.execute(select(invitations.c.id,invitations.c.candidate_id,
                    invitations.c.consent_status,invitations.c.recipient,invitations.c.reference,
                    batches.c.id.label('batch_id'),batches.c.pilot_review_status,
                    batches.c.first_downloaded_at,batches.c.download_count,batches.c.discarded_at,
                    batches.c.discarded_by,invitation_state_expression().label('lifecycle_status'))
                    .select_from(invitations.join(batches,invitations.c.batch_id==batches.c.id))
                    .where(invitations.c.candidate_id.in_(ids))).mappings():
                item=dict(related);status=item.pop('lifecycle_status')
                item.update(invitation_status_payload(item, item, state=status))
                invitation_by_candidate.setdefault(item['candidate_id'],item);invitation_ids.append(item['id'])
        email_values=sorted({(item['email'] or '').strip().casefold() for item in contact_rows if item['email']})
        suppressed_emails=set()
        for chunk in _chunks(email_values):
            suppressed_emails.update((value or '').strip().casefold() for value in c.execute(
                select(suppressions.c.email).where(func.lower(suppressions.c.email).in_(chunk))).scalars())
        research_by_invitation={};delivery_by_invitation={}
        if invitation_ids:
            for related in c.execute(select(jobs.c.invitation_id,jobs.c.status,jobs.c.error)
                    .where(jobs.c.invitation_id.in_(invitation_ids))).mappings():
                research_by_invitation[related['invitation_id']]={'status':related['status'],'error':related['error']}
            for related in c.execute(select(jobs.c.invitation_id,deliveries.c.status)
                    .select_from(deliveries).join(reports,deliveries.c.report_id==reports.c.id)
                    .join(jobs,reports.c.job_id==jobs.c.id).where(jobs.c.invitation_id.in_(invitation_ids))).mappings():
                delivery_by_invitation.setdefault(related['invitation_id'],related['status'])
        for row in rows:
            row['status_label']=STATUS_LABELS[row['primary_status']]
            row['status_reason']=status_reason(row,row['primary_status'])
            row.update(contact_readiness(c,row,contact_rows=contacts_by_candidate.get(row['id'],[]),
                suppressed_emails=suppressed_emails))
            row['eligible']=bool(row.pop('invitation_ready'))
            row['invitation_readiness']='READY' if row['eligible'] else 'NOT_READY'
            row['contacts']=[{key:item[key] for key in ('email','url','verification')} for item in contacts_by_candidate.get(row['id'],[])]
            row['invitation_record_exists']=row['id'] in invitation_by_candidate
            if row['invitation_record_exists']:
                inv=invitation_by_candidate[row['id']]
                invitation_id=inv['id']
                row['invitation']={'id':inv['id'],'reference':inv['reference'],
                    'consent_status':inv['consent_status'],'recipient':inv['recipient']}
                row['research']=research_by_invitation.get(invitation_id)
                row['delivery']=delivery_by_invitation.get(invitation_id)
        next_cursor=None
        if has_more and rows:
            payload=json.dumps([rows[-1]['name'],rows[-1]['id']],separators=(',',':')).encode()
            next_cursor=base64.urlsafe_b64encode(payload).decode().rstrip('=')
        return {'rows':rows,'total':total,'eligible_matching':eligible,'completed_personalization_count':completed_count,
            'status_counts':status_counts,'page':page,'page_size':page_size,'next_cursor':next_cursor}

def detail(db,ident):
    with db.transaction() as c:
        refresh_contact_eligibility_projection(c)
        row=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().first()
        if not row:raise LookupError('Candidate not found')
        row=dict(row);row['personalization']=parse(row['personalization'])
        # The exact same derived status expression powers the table, filters, and detail view.
        row['primary_status']=c.scalar(select(primary_status_expression()).where(candidates.c.id==ident))
        row['status_label']=STATUS_LABELS[row['primary_status']]
        row['status_reason']=status_reason(row,row['primary_status'])
        active_template=c.execute(select(email_templates.c.subject,email_templates.c.body).where(
            email_templates.c.template_kind=='INVITATION',email_templates.c.active.is_(True))
            .order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
        row['eligible']=bool(c.scalar(select(invitation_readiness_expression(
            require_personalization=not is_generic_invitation_template(active_template))).where(candidates.c.id==ident)))
        row['invitation_readiness']='READY' if row['eligible'] else 'NOT_READY'
        row.update(contact_readiness(c,row))
        invitation=c.execute(select(invitations.c.id,invitations.c.reference,invitations.c.consent_status)
            .where(invitations.c.candidate_id==ident)).mappings().first()
        row['invitation_record_exists']=bool(invitation)
        row['invitation_reference']=invitation['reference'] if invitation else None
        row['consent_status']=invitation['consent_status'] if invitation else None
        row['contacts']=[dict(r) for r in c.execute(select(contacts).where(contacts.c.candidate_id==ident)).mappings()]
        for saved_contact in row['contacts']:
            address=(saved_contact.get('email') or '').strip().casefold()
            suppressed=bool(c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==address))) if address else False
            saved_contact.update(contact_assessment(row,saved_contact,suppressed=suppressed))
        from .db import source_rows
        row['evidence']=[dict(r) for r in c.execute(select(source_rows.c.source_id,source_rows.c.source_key,source_rows.c.raw).where(source_rows.c.candidate_id==ident).limit(30)).mappings()]
        for evidence in row['evidence']:evidence['raw']=unpack(evidence['raw'])
        if not row['evidence']:
            # Lean cloud imports retain the observed invitation evidence and stable
            # archive references without copying every historical source payload.
            row['evidence']=[{'source_id':row.get('source'),'source_key':'Operational evidence summary',
                'raw':dump({'record_type':'LEAN_OPERATIONAL_EVIDENCE_SUMMARY','candidate_id':ident,
                    'source_path':row.get('source'),'source_archive_row_ref':row.get('source_ref'),
                    'source_row_checksum':row.get('source_checksum'),'website':row.get('website'),
                    'website_status':row.get('website_status'),'qualification':row.get('qualification'),
                    'personalization_sources':row['personalization'].get('source_urls',[]),
                    'contacts':[{'source_ref':x.get('source_ref'),'source_checksum':x.get('source_checksum'),
                        'source_url':x.get('source_url'),'evidence':x.get('evidence'),
                        'verification':x.get('verification')} for x in row['contacts']]})}]
        return row

def saved_owner_fixture_invitation(db,ident):
    """Read the latest snapshot for a known owner-controlled fixture only."""
    fixture=OWNER_TEST_FIXTURES.get(ident)
    if not fixture:
        raise LookupError('Sample preview is limited to owner-controlled test fixtures')
    with db.transaction() as c:
        candidate=c.execute(select(candidates.c.fixture,candidates.c.website)
            .where(candidates.c.id==ident)).mappings().first()
        if not candidate or candidate['fixture'] is not True or candidate['website']!=fixture['website']:
            raise LookupError('The owner-controlled sample fixture is unavailable')
        saved=c.execute(select(invitations.c.id,invitations.c.candidate_id,invitations.c.reference,
            invitations.c.recipient,invitations.c.website,invitations.c.company_name,
            invitations.c.subject,invitations.c.body,invitations.c.form_url,
            invitations.c.template_version,invitations.c.personalization,invitations.c.generated_at
        ).where(invitations.c.candidate_id==ident).order_by(invitations.c.generated_at.desc()).limit(1)).mappings().first()
        if not saved:
            raise LookupError('No saved invitation exists for this owner-controlled sample')
        return dict(saved)

def authorized_contact_emails(c,row,*,contact_rows=None,suppressed_emails=None):
    emails=set()
    source=(contact_rows if contact_rows is not None else
        c.execute(select(contacts).where(contacts.c.candidate_id==row['id'])).mappings())
    for contact in source:
        email=(contact['email'] or '').strip().lower()
        suppressed=(email in suppressed_emails if suppressed_emails is not None else
            bool(c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==email))))
        if contact_is_authorized(row,contact,suppressed=suppressed):emails.add(email)
    return emails

def authorized_contact_options(c,row,*,contact_rows=None,suppressed_emails=None):
    saved=(contact_rows if contact_rows is not None else
        c.execute(select(contacts).where(contacts.c.candidate_id==row['id'])).mappings())
    result=[]
    for contact in saved:
        email=(contact.get('email') or '').strip().casefold()
        suppressed=(email in suppressed_emails if suppressed_emails is not None else
            bool(c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==email))))
        if contact_is_authorized(row,contact,suppressed=suppressed):
            result.append({'email':email,'purpose':contact.get('purpose'),'source_url':contact.get('source_url'),
                'source_checksum':contact.get('source_checksum'),
                'authorization_reason':contact.get('authorization_reason')})
    return sorted(result,key=lambda item:item['email'])

def contact_block_reasons(c,row,*,saved_contacts=None,suppressed_emails=None):
    saved=(saved_contacts if saved_contacts is not None else
        c.execute(select(contacts).where(contacts.c.candidate_id==row['id'])).mappings().all())
    if not any((x['email'] or '').strip() for x in saved):return ['No business email is saved for this candidate']
    reasons=[]
    for contact in saved:
        email=(contact['email'] or '').strip().lower()
        if not email:continue
        if (contact.get('kind') or '').strip().upper() not in EMAIL_CONTACT_KINDS:
            reasons.append('Saved contact kind is not a supported business email channel')
        if not EMAIL.fullmatch(email):reasons.append('Saved email address has an invalid format')
        if contact.get('verification') in {'INVALID','REJECTED','SUPPRESSED'}:
            reasons.append('Contact is marked '+contact['verification'].lower())
        if not exact_email_in_evidence(email,contact.get('evidence')):
            reasons.append('Exact email address is not present in preserved first-party evidence')
        if not supported_general_business_purpose(contact.get('purpose'),email,
                evidence=contact.get('evidence'),source_url=contact.get('source_url')):
            reasons.append('Contact purpose is not a supported general business channel')
        if contact['suppressed'] or contact['verification']=='SUPPRESSED':reasons.append('Saved contact is suppressed')
        if contact['verification']=='REJECTED':reasons.append('Saved contact verification was rejected')
        if contact['verification']=='INVALID':reasons.append('Saved contact is marked invalid')
        is_suppressed=(email in suppressed_emails if suppressed_emails is not None else
            bool(c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==email))))
        if is_suppressed:
            reasons.append('Email address appears on the global suppression list')
        if not same_site(row['website'],contact['source_url']) and not (row.get('fixture') and contact['verification']=='OWNER_AUTHORIZED'):
            reasons.append('Contact source is not on the verified business website')
        if (contact.get('purpose') or '').strip().upper() in {SPECIFIC_LABEL,'RESTRICTED','RESTRICTED_PURPOSE'}:
            reasons.append('Contact is for a restricted purpose and cannot be used for invitations')
    return list(dict.fromkeys(reasons)) or ['No saved email passed all contact authorization checks']

def _inspect_first_party_contact_page(email,website,source_url,fetcher=None):
    """Verify one saved address against a bounded live official-site page."""
    import html as html_lib
    from bs4 import BeautifulSoup
    from .personalization import fetch_page
    fetcher=fetcher or fetch_page
    normalized=(email or '').strip().casefold()
    if not EMAIL.fullmatch(normalized):raise ValueError('A valid email address is required')
    if not same_site(website,source_url):raise ValueError('Contact evidence must come from the verified business website')
    final_url,raw_html,truncated=fetcher(source_url)
    if truncated or not same_site(website,final_url):raise ValueError('Contact page was truncated or redirected outside the verified business website')
    soup=BeautifulSoup(raw_html,'html.parser')
    mailto={html_lib.unescape(a.get('href','')[7:].split('?',1)[0]).strip().casefold()
        for a in soup.select('a[href^="mailto:"]')}
    for tag in soup(['script','style','template','noscript','svg','iframe','object','embed']):tag.decompose()
    for tag in list(soup.find_all(True)):
        attrs=tag.attrs or {};style=(attrs.get('style') or '').replace(' ','').lower()
        if 'hidden' in attrs or attrs.get('aria-hidden')=='true' or 'display:none' in style or 'visibility:hidden' in style:tag.decompose()
    visible=' '.join(soup.stripped_strings)
    if normalized not in mailto and not re.search(r'(?<![\w.+-])'+re.escape(normalized)+r'(?![\w-])',visible,re.I):
        raise ValueError('The exact email address is not visible on the official page')
    parsed=urlparse(final_url);path=parsed.path.casefold()
    match=re.search(re.escape(normalized),visible,re.I)
    nearby=visible[max(0,match.start()-180):match.end()+180].casefold() if match else ''
    classification=classify_public_contact_purpose(normalized,nearby,'',final_url)
    if classification!=GENERAL_LABEL:
        if classification==SPECIFIC_LABEL:
            raise ValueError('The published address is associated with a restricted contact purpose')
        raise ValueError('The page does not establish this address as a general business contact')
    host_value=normalized.rsplit('@',1)[-1].rstrip('.')
    if host_value in PLACEHOLDER_HOSTS or host_value.endswith(('.example','.test','.invalid','.localhost')):
        raise ValueError('Placeholder email domains cannot be authorized')
    evidence=(visible[max(0,match.start()-140):match.end()+140] if match else 'mailto:'+normalized).strip()
    checksum=hashlib.sha256(raw_html.encode('utf-8')).hexdigest();verified_at=now()
    original_purpose_text=nearby[:500]
    verification_reason='Live bounded same-site page fetch; exact address visible; robots and redirect checks passed.'
    authorization_reason='Exact address matched visible official-site evidence; context classified as a general business contact; no suppression matched.'
    return {'email':normalized,'source_url':final_url,'evidence':evidence,'source_checksum':checksum,
        'source_ref':'first-party-contact-page:'+parsed.netloc+parsed.path,'verified_at':verified_at,
        'verification_reason':verification_reason,'authorization_reason':authorization_reason,
        'purpose_classification':classification,'original_purpose_text':original_purpose_text}

def add_contact_from_first_party_page(db,ident,email,source_url,fetcher=None):
    """Persist only an email visibly published on a verified same-site contact page."""
    normalized=(email or '').strip().casefold()
    if not EMAIL.fullmatch(normalized):raise ValueError('A valid email address is required')
    with db.transaction() as c:
        row=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().first()
        if not row:raise LookupError('Candidate not found')
        row=dict(row)
        if row.get('fixture') or row.get('suppressed') or row.get('website_status')!='VERIFIED':
            raise ValueError('Contact discovery requires a real, unsuppressed candidate with verified website identity')
        if not same_site(row['website'],source_url):raise ValueError('Contact evidence must come from the verified business website')
        if c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==normalized)):
            raise ValueError('Email is on the global suppression list')
    verified=_inspect_first_party_contact_page(normalized,row['website'],source_url,fetcher)
    contact_id='contact-'+uuid.uuid4().hex
    with db.transaction(serialized=True) as c:
        row=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().first()
        if not row or row['fixture'] or row['suppressed'] or row['website_status']!='VERIFIED' or not same_site(row['website'],verified['source_url']):
            raise ValueError('Candidate safety status changed during contact discovery')
        if c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==normalized)):
            raise ValueError('Email was suppressed during contact discovery')
        existing=c.execute(select(contacts).where(contacts.c.candidate_id==ident,func.lower(contacts.c.email)==normalized)).mappings().first()
        if existing:
            raise ValueError('This candidate already has this contact; existing provenance was preserved')
        c.execute(contacts.insert().values(id=contact_id,candidate_id=ident,kind='EMAIL',email=normalized,
            source_url=verified['source_url'],evidence=verified['evidence'],verification='VERIFIED',purpose=verified['purpose_classification'],suppressed=False,
            source_ref=verified['source_ref'],source_checksum=verified['source_checksum'],
            verified_at=verified['verified_at'],verification_reason=verified['verification_reason'],authorization_reason=verified['authorization_reason'],
            raw=dump({'discovery':'BOUNDED_FIRST_PARTY_CONTACT_PAGE','source_url':verified['source_url'],'source_checksum':verified['source_checksum'],
                'verified_at':verified['verified_at'],'verification_reason':verified['verification_reason'],
                'authorization_reason':verified['authorization_reason'],'email_visible_on_page':True,'robots_respected':True,
                'purpose_classification':verified['purpose_classification'],'classification_version':'first-party-contact-purpose-v1',
                'original_purpose_text':verified['original_purpose_text']})))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='FIRST_PARTY_CONTACT_DISCOVERED',
            detail=dump({'contact_id':contact_id,'source_url':verified['source_url'],'source_checksum':verified['source_checksum'],
                'email_sha256':hashlib.sha256(normalized.encode()).hexdigest(),
                'purpose_classification':verified['purpose_classification']}),created_at=now()))
    return {'contact_id':contact_id,'candidate_id':ident,'email':normalized,
        'verification':'VERIFIED','purpose':verified['purpose_classification'],**verified}

def recover_saved_first_party_contacts(db,limit=25,fetcher=None):
    """Recheck saved, provenance-backed emails for a bounded personalized scope.

    No address is guessed or discovered from scratch. The exact saved address
    and source URL must first match preserved evidence and checksums, then the
    current official page is fetched with the existing robots/redirect/SSRF
    policy before VERIFIED is written.
    """
    if not isinstance(limit,int) or not 1<=limit<=25:
        raise ValueError('Contact recovery is bounded to 1–25 candidates per invocation')
    scope=and_(candidates.c.kind.in_(['company','hotel']),candidates.c.fixture.is_(False),
        candidates.c.website_status=='VERIFIED',candidates.c.qualification.in_(['ELIGIBLE','QUALIFIED']),
        candidates.c.suppressed.is_(False),candidates.c.personalization_quality_status=='PASS',
        candidates.c.personalization_analysis_version=='semantic-openai-v1',candidates.c.personalization_version>0,
        ~exists(select(invitations.c.id).where(invitations.c.candidate_id==candidates.c.id)))
    # Verification recheck is optional coverage enrichment, not eligibility.
    # Keep already-current contacts out of the refresh queue while allowing
    # unverified evidence-backed contacts to be used for draft preparation.
    # This endpoint intentionally enriches verification coverage; it is not an eligibility gate.
    has_ready=exists(select(contacts.c.id).where(verified_email_contacts()))
    # Existing page checksum and source reference are mandatory before a live
    # refresh; imported addresses without those provenance fields stay pending.
    provenance=and_(email_contact_evidence(),contacts.c.source_ref.is_not(None),
        contacts.c.source_checksum.regexp_match(r'^[0-9a-fA-F]{64}$'))
    recoverable_contact=exists(select(contacts.c.id).where(provenance))
    with db.transaction() as c:
        candidate_ids=c.execute(select(candidates.c.id).where(
            scope,~has_ready,recoverable_contact).order_by(candidates.c.id).limit(limit)).scalars().all()
        rows=c.execute(select(candidates.c.id.label('candidate_id'),candidates.c.website,
            contacts.c.id.label('contact_id'),contacts.c.email,contacts.c.source_url,
            contacts.c.source_ref,contacts.c.source_checksum,contacts.c.evidence,
            contacts.c.verification,contacts.c.verified_at)
            .select_from(candidates.join(contacts,contacts.c.candidate_id==candidates.c.id))
            .where(candidates.c.id.in_(candidate_ids),provenance)
            .order_by(candidates.c.id,contacts.c.id)).mappings().all()
    selected=[];seen=set()
    for row in rows:
        if row['candidate_id'] in seen:continue
        seen.add(row['candidate_id']);selected.append(dict(row))
        if len(selected)>=limit:break
    outcomes=[]
    for saved in selected:
        try:
            verified=_inspect_first_party_contact_page(saved['email'],saved['website'],saved['source_url'],fetcher)
            email=saved['email'].strip().casefold()
            with db.transaction(serialized=True) as c:
                candidate_row=c.execute(select(candidates).where(candidates.c.id==saved['candidate_id']).with_for_update()).mappings().first()
                contact_row=c.execute(select(contacts).where(contacts.c.id==saved['contact_id'],
                    contacts.c.candidate_id==saved['candidate_id']).with_for_update()).mappings().first()
                if (not candidate_row or not contact_row or candidate_row['fixture'] or candidate_row['suppressed']
                    or candidate_row['website_status']!='VERIFIED'
                    or candidate_row['qualification'] not in {'ELIGIBLE','QUALIFIED'}
                    or candidate_row['personalization_quality_status']!='PASS'
                    or candidate_row['personalization_analysis_version']!='semantic-openai-v1'
                    or c.scalar(select(func.count()).select_from(invitations).where(
                        invitations.c.candidate_id==saved['candidate_id']))):
                    raise ValueError('Candidate left the bounded contact-recovery scope during verification')
                if c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==email)):
                    raise ValueError('Saved email became globally suppressed during verification')
                if (contact_row['email'].strip().casefold()!=email
                    or contact_row['source_ref']!=saved['source_ref']
                    or contact_row['source_checksum']!=saved['source_checksum']
                    or not exact_email_in_evidence(email,contact_row['evidence'])
                    or not same_site(candidate_row['website'],verified['source_url'])):
                    raise ValueError('Saved source identity or evidence changed during verification')
                old_raw=parse(contact_row.get('raw')) if contact_row.get('raw') else {}
                if not isinstance(old_raw,dict):old_raw={'prior_raw':old_raw}
                history=list(old_raw.get('contact_reverification_history') or [])
                history.append({'at':verified['verified_at'],'prior_verification':contact_row['verification'],
                    'prior_verified_at':contact_row['verified_at'],'prior_source_url':contact_row['source_url'],
                    'prior_source_ref':contact_row['source_ref'],'prior_source_checksum':contact_row['source_checksum'],
                    'prior_evidence':contact_row['evidence'],
                    'prior_evidence_sha256':hashlib.sha256((contact_row['evidence'] or '').encode()).hexdigest(),
                    'new_source_url':verified['source_url'],'new_source_ref':verified['source_ref'],
                    'new_source_checksum':verified['source_checksum']})
                old_raw['contact_reverification_history']=history
                old_raw.update({'discovery':'BOUNDED_FIRST_PARTY_CONTACT_REVERIFICATION',
                    'source_url':verified['source_url'],'source_checksum':verified['source_checksum'],
                    'verified_at':verified['verified_at'],'verification_reason':verified['verification_reason'],
                    'authorization_reason':verified['authorization_reason'],'email_visible_on_page':True,
                    'robots_respected':True})
                c.execute(contacts.update().where(contacts.c.id==saved['contact_id']).values(
                    source_url=verified['source_url'],evidence=verified['evidence'],verification='VERIFIED',
                purpose=verified['purpose_classification'],suppressed=False,source_ref=verified['source_ref'],
                    source_checksum=verified['source_checksum'],verified_at=verified['verified_at'],
                    verification_reason=verified['verification_reason'],authorization_reason=verified['authorization_reason'],
                    raw=dump(old_raw)))
                c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=saved['candidate_id'],
                    event='FIRST_PARTY_CONTACT_RECOVERED',detail=dump({'contact_id':saved['contact_id'],
                        'source_url':verified['source_url'],'source_ref':verified['source_ref'],
                        'prior_source_checksum':saved['source_checksum'],'source_checksum':verified['source_checksum'],
                        'email_sha256':hashlib.sha256(email.encode()).hexdigest(),
                        'verification':'VERIFIED','method':'SAVED_EVIDENCE_THEN_LIVE_FIRST_PARTY_RECHECK'}),
                    created_at=verified['verified_at']))
            outcomes.append({'candidate_id':saved['candidate_id'],'contact_id':saved['contact_id'],
                'status':'RECOVERED','source_checksum':verified['source_checksum']})
        except Exception as exc:
            outcomes.append({'candidate_id':saved['candidate_id'],'contact_id':saved['contact_id'],
                'status':'PENDING_VERIFICATION','reason':str(exc)[:240]})
    return {'status':'COMPLETED','scope_limit':limit,'examined':len(outcomes),
        'recovered':sum(item['status']=='RECOVERED' for item in outcomes),
        'pending':sum(item['status']=='PENDING_VERIFICATION' for item in outcomes),'outcomes':outcomes}

def contact_readiness(c,row,*,contact_rows=None,suppressed_emails=None):
    """An invitation-contact check independent from semantic personalization."""
    emails=authorized_contact_emails(c,row,contact_rows=contact_rows,suppressed_emails=suppressed_emails)
    if not emails:return {'contact_readiness':'MISSING_OR_UNAUTHORIZED','contact_readiness_reason':'No usable first-party business email; review contact evidence, purpose, and suppression.'}
    return {'contact_readiness':'READY','contact_readiness_reason':'An exact, valid, purpose-appropriate address is supported by the official website; the invitation uses a deterministic authorized recipient.'}

def recipient_selection_key(email):
    normalized=(email or '').strip().casefold()
    local=normalized.partition('@')[0]
    try:priority=GENERAL_RECIPIENT_MAILBOXES.index(local)
    except ValueError:priority=len(GENERAL_RECIPIENT_MAILBOXES)
    return priority,normalized

def eligible_recipient(c,row,recipient_choice=None,*,lookup=None,invitation_template=None):
    reasons=[]
    personalization=parse(row['personalization'])
    synthetic_fixture=synthetic_fixture_copy(row,personalization)
    generic_template=is_generic_invitation_template(invitation_template)
    if not generic_template:
        if not synthetic_fixture and (row.get('personalization_analysis_version')!='semantic-openai-v1' or int(row.get('personalization_version') or 0)<1):
            reasons.append('Personalization is legacy, missing, or outdated; current semantic version required')
    if row['suppressed']:reasons.append('Candidate suppressed or withdrawn')
    if row['website_status']!='VERIFIED':reasons.append('Official website not verified')
    if row['qualification'] not in {'ELIGIBLE','QUALIFIED'}:reasons.append('Candidate not qualified')
    has_prior=(row['id'] in lookup['confirmed_sent_candidate_ids'] if lookup is not None else
        bool(c.scalar(select(has_confirmed_sent_invitation(row['id'])))))
    if has_prior:reasons.append('A confirmed invitation was already sent to this company')
    if not generic_template:
        try:validate(personalization,row['website'],record=row)
        except ValueError as e:reasons.append(str(e))
        if not synthetic_fixture and row.get('personalization_quality_status')!='PASS':
            reasons.append('Personalization quality is '+str(row.get('personalization_quality_status') or 'UNVERIFIED')+
                           (': '+str(row.get('personalization_quality_errors') or 'quality audit required') if row.get('personalization_quality_errors') else ''))
    saved_contacts=(lookup['contacts_by_candidate'].get(row['id'],[]) if lookup is not None else None)
    emails=authorized_contact_emails(c,row,contact_rows=saved_contacts,
        suppressed_emails=lookup['suppressed_emails'] if lookup is not None else None)
    chosen=(recipient_choice or '').strip().casefold()
    if chosen and chosen not in emails:reasons.append('Selected recipient is not a currently authorized first-party business contact')
    # Multiple addresses have already passed the same exact-evidence, purpose,
    # official-site, contact-kind, and suppression checks. Honor an explicit
    # valid choice; otherwise choose the same canonical address every time.
    recipient=chosen if chosen in emails else (min(emails,key=recipient_selection_key) if emails else None)
    if not emails:
        reasons.append('No single valid first-party business email')
        reasons.extend(contact_block_reasons(c,row,saved_contacts=saved_contacts,
            suppressed_emails=lookup['suppressed_emails'] if lookup is not None else None))
    if synthetic_fixture:
        expected=OWNER_TEST_FIXTURES[row['id']]['recipient']
        if len(emails)==1 and next(iter(emails))!=expected:
            reasons.append('Synthetic test copy is restricted to its exact owner-authorized recipient')
        elif len(emails)==1 and not owner_test_recipient_authorized(c,row,next(iter(emails)),
                saved_contacts=saved_contacts,
                suppressed_emails=lookup['suppressed_emails'] if lookup is not None else None):
            reasons.append('Synthetic test copy requires its exact unsuppressed OWNER_AUTHORIZED fixture recipient')
    return recipient,reasons

def select_pilot_cohort(c, limit=100):
    """Select an invitation-oriented cohort before paid personalization.

    Require at least one exact, valid, purpose-appropriate business email
    supported by official-site evidence. Multiple valid contacts are
    allowed; no invitation recipient is selected until explicit batch review.
    """
    if limit != 100: raise ValueError('The professor pilot cohort is fixed at 100 companies')
    rows=c.execute(select(candidates).where(candidates.c.kind=='company',candidates.c.fixture.is_(False),
        candidates.c.website_status=='VERIFIED',candidates.c.qualification.in_(['ELIGIBLE','QUALIFIED']),
        candidates.c.suppressed.is_(False),candidates.c.name.is_not(None),candidates.c.website.is_not(None),
        exists(select(contacts.c.id).where(invitation_contacts())),
        ~has_confirmed_sent_invitation())
        .order_by(candidates.c.industry,candidates.c.id)).mappings().all()
    by_industry={}
    from .template import host
    prior_invitations=c.execute(select(invitations.c.website,invitations.c.recipient).select_from(
        invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
            invitation_state_expression().in_(CONFIRMED_SEND_STATES))).all()
    seen_domains={host(row.website) for row in prior_invitations if host(row.website)}
    seen_recipients={(row.recipient or '').strip().casefold() for row in prior_invitations if row.recipient}
    for item in rows:
        row=dict(item);matching=[]
        for contact in c.execute(select(contacts).where(contacts.c.candidate_id==row['id'])).mappings():
            email=(contact['email'] or '').strip().lower()
            suppressed=bool(c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==email)))
            if contact_is_authorized(row,contact,suppressed=suppressed):
                matching.append(dict(contact))
        options=sorted({contact['email'].strip().lower() for contact in matching})
        available=[email for email in options if email not in seen_recipients]
        domain=host(row.get('website'))
        if (not available or not domain or domain in seen_domains):
            continue
        key=(row.get('industry') or 'Unclassified').strip() or 'Unclassified'
        row['_cohort_contact_options']=matching
        by_industry.setdefault(key,[]).append((row,available[0],domain))
    # Round-robin industries so a long single-industry run cannot monopolize the cohort.
    selected=[]
    industries=sorted(by_industry)
    while industries and len(selected)<limit:
        remaining=[]
        for industry in industries:
            queue=by_industry[industry]
            while queue:
                row,recipient,domain=queue.pop(0)
                if domain in seen_domains or recipient.casefold() in seen_recipients:
                    continue
                selected.append(row);seen_domains.add(domain);seen_recipients.add(recipient.casefold())
                break
            if queue:remaining.append(industry)
            if len(selected)>=limit:break
        industries=remaining
    return selected

def cohort_member_snapshot(row):
    """Stable, reviewable cohort evidence snapshot; does not mutate candidate."""
    contacts_for_candidate=row.get('_cohort_contact_options') or []
    options=sorted({(contact.get('email') or '').strip().casefold() for contact in contacts_for_candidate})
    contact=contacts_for_candidate[0] if len(contacts_for_candidate)==1 else None
    return {
        'criteria_version':'official-site-contact-evidence-v3',
        'candidate_id':row['id'],'company_name':row['name'],'business_description':row.get('description'),'industry':row.get('industry'),
        'location':row.get('location'),'website':row['website'],'website_status':row['website_status'],
        'qualification_status':row['qualification'],'suppressed':bool(row['suppressed']),
        'outreach_eligibility':'COHORT_ELIGIBLE_NOT_INVITATION_READY',
        'business_email':contact['email'] if contact else None,
        'business_email_options':options,'recipient_selection_required':len(options)>1,
        'contact_kind':contact.get('kind') if contact else None,'contact_purpose':contact.get('purpose') if contact else None,
        'contact_verification':contact['verification'] if contact else 'MULTIPLE_VERIFIED_OPTIONS' if options else None,
        'contact_source_url':contact.get('source_url') if contact else None,
        'contact_evidence':contact.get('evidence') if contact else None,
        'contact_source_ref':contact.get('source_ref') if contact else None,
        'contact_source_checksum':contact.get('source_checksum') if contact else None,
        'candidate_source':row.get('source'),'candidate_source_ref':row.get('source_ref'),
        'candidate_source_checksum':row.get('source_checksum'),
        'personalization_status':('READY' if row.get('personalization_status')=='READY' and
            row.get('personalization_analysis_version')=='semantic-openai-v1' and int(row.get('personalization_version') or 0)>0 else 'PENDING'),
        'source_personalization_status':row.get('personalization_status') or 'INCOMPLETE',
        'review_status':'PENDING','smb_size_evidence_status':'NOT_ESTABLISHED_IN_STORED_RECORD'
    }

OWNER_BINDINGS={
 'geo-ai-resume.vercel.app':{'recipient':'yuxuan.chen.1031@outlook.com','representative':'yuxuan.chen.1031@outlook.com'},
 'whisker-haven-demo.vercel.app':{'recipient':'yuxaun.chen.1031@outlook.com','representative':'yuxaun.chen.1031@outlook.com'}}

def _recipient_review_rows(c,selection,invitation_template):
    if selection.get('all_matching'):
        clauses=candidate_filter_predicates(selection.get('filters') or {},invitation_template=invitation_template)
        ready=invitation_readiness_expression(
            require_personalization=not is_generic_invitation_template(invitation_template))
        # Count the whole selection and fetch only candidates passing the
        # existing bulk eligibility gate, from the same database snapshot.
        population=select(func.count().label('matching_total')).select_from(candidates).where(*clauses).subquery()
        reviewable_clauses=clauses if (selection.get('filters') or {}).get('primary_status')=='PENDING' else [*clauses,ready]
        reviewable=select(candidates).where(*reviewable_clauses).subquery()
        result=c.execute(select(population.c.matching_total,*reviewable.c).select_from(
            population.outerjoin(reviewable,true())).order_by(reviewable.c.id)).mappings()
        selected_total=0
        rows=[]
        for record in result:
            row=dict(record)
            selected_total=row.pop('matching_total')
            if row['id'] is not None:
                rows.append(row)
        return rows,selected_total

    ids=list(dict.fromkeys(selection.get('ids') or []))
    if not ids:raise ValueError('Select at least one company')
    if len(ids)>100000:raise ValueError('Selection too large')
    rows=c.execute(select(candidates).where(candidates.c.id.in_(ids)).order_by(candidates.c.id)).mappings()
    return [dict(row) for row in rows],len(ids)


def recipient_exclusion_count(excluded):
    return sum(item.get('count',1) for item in excluded)


def _exclusion_summary(count,reason):
    return {'count':count,'reasons':[reason]}


def _generation_lookup(c,rows):
    """Load all invitation eligibility dependencies in bounded set queries."""
    ids=[row['id'] for row in rows]
    contacts_by_candidate={ident:[] for ident in ids}
    confirmed_sent_candidate_ids=set();emails=set();confirmed_sent_recipients=set()
    for chunk in _chunks(ids):
        for item in c.execute(select(contacts).where(contacts.c.candidate_id.in_(chunk))).mappings():
            item=dict(item);contacts_by_candidate[item['candidate_id']].append(item)
            address=(item.get('email') or '').strip().casefold()
            if address:emails.add(address)
        for item in c.execute(select(invitations.c.candidate_id,invitations.c.recipient).select_from(
                invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
                    invitations.c.candidate_id.in_(chunk),
                    invitation_state_expression().in_(CONFIRMED_SEND_STATES))).mappings():
            confirmed_sent_candidate_ids.add(item['candidate_id'])
            if item['recipient']:confirmed_sent_recipients.add(item['recipient'].strip().casefold())
    for chunk in _chunks(sorted(emails)):
        for value in c.execute(select(invitations.c.recipient).select_from(
                invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(
                    func.lower(invitations.c.recipient).in_(chunk),
                    invitation_state_expression().in_(CONFIRMED_SEND_STATES)).distinct()).scalars():
            if value:confirmed_sent_recipients.add(value.strip().casefold())
    suppressed_emails=set()
    for chunk in _chunks(sorted(emails)):
        suppressed_emails.update((value or '').strip().casefold() for value in c.execute(
            select(suppressions.c.email).where(func.lower(suppressions.c.email).in_(chunk))).scalars())
    return {'contacts_by_candidate':contacts_by_candidate,
        'confirmed_sent_candidate_ids':confirmed_sent_candidate_ids,
        'confirmed_sent_recipients':confirmed_sent_recipients,
        'suppressed_emails':suppressed_emails}

def _preview_in_transaction(c,selection,context=None):
    refresh_contact_eligibility_projection(c)
    questionnaire=c.execute(select(questionnaires).where(questionnaires.c.active.is_(True)).order_by(
        questionnaires.c.version.desc()).limit(1)).mappings().first()
    invitation_template=c.execute(select(email_templates).where(email_templates.c.active.is_(True),
        email_templates.c.template_kind=='INVITATION').order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
    rows,selected_total=_recipient_review_rows(c,selection,invitation_template)
    lookup=_generation_lookup(c,rows)
    requested=list(selection.get('ids') or []) if not selection.get('all_matching') else []
    found={r['id'] for r in rows};excluded=[];eligible_ids=[];seen=set()
    if context is not None:
        # Reuse the exact config rows read for this reviewed preview rather
        # than issuing duplicate active-template/questionnaire lookups.
        context.update(questionnaire=dict(questionnaire) if questionnaire else None,
            invitation_template=dict(invitation_template) if invitation_template else None)
    questionnaire_fields=parse(questionnaire['field_map']) if questionnaire else {}
    configured_form=questionnaire['form_url'] if questionnaire else None
    reference_entry=questionnaire_fields.get('invitation_reference_entry_id') if questionnaire else None
    from .template import host
    for row in rows:
        choice=(selection.get('recipient_choices') or {}).get(row['id'])
        recipient,reasons=eligible_recipient(c,row,choice,lookup=lookup,invitation_template=invitation_template)
        if recipient in seen:reasons.append('Duplicate recipient within batch')
        if recipient and recipient.casefold() in lookup['confirmed_sent_recipients']:
            reasons.append('This recipient already has a confirmed sent invitation')
        if reasons:
            item={'candidate_id':row['id'],'company':row['name'],'reasons':reasons}
            options=authorized_contact_emails(c,row,contact_rows=lookup['contacts_by_candidate'].get(row['id'],[]),
                suppressed_emails=lookup['suppressed_emails'])
            if len(options)>1:
                item['recipient_options']=sorted(options)
                item['recipient_option_details']=authorized_contact_options(c,row,
                    contact_rows=lookup['contacts_by_candidate'].get(row['id'],[]),
                    suppressed_emails=lookup['suppressed_emails'])
            excluded.append(item);continue
        p=parse(row['personalization']);reference='GEO-PREVIEW'
        url=prefilled_form_url(reference,form_url=configured_form,entry_id=reference_entry)
        try:
            render(row['name'],row['website'],p,url,reference,record=row,template_config=invitation_template)
        except ValueError as exc:
            excluded.append({'candidate_id':row['id'],'company':row['name'],
                'reasons':['Invalid invitation personalization: '+str(exc)]});continue
        if row['fixture']:
            binding=OWNER_BINDINGS.get(host(row['website']))
            if not binding or binding['recipient']!=recipient:
                excluded.append({'candidate_id':row['id'],'company':row['name'],'reasons':['Owner recipient binding mismatch']});continue
        eligible_ids.append(row['id']);seen.add(recipient)
        if context is not None:context.setdefault('eligible',[]).append((row,recipient))
    for ident in requested:
        if ident not in found:excluded.append({'candidate_id':ident,'company':ident,'reasons':['Candidate not found']})
    if selection.get('all_matching') and selected_total>len(rows):
        excluded.append(_exclusion_summary(selected_total-len(rows),'Did not pass bulk invitation eligibility checks'))
    selection_core={k:v for k,v in selection.items() if k!='preview_sha256'}
    digest=sha(dump({'selection':selection_core,'eligible_candidate_ids':eligible_ids,'excluded':excluded}))
    excluded_count=recipient_exclusion_count(excluded)
    if selection.get('all_matching'):
        summaries=[item for item in excluded if 'count' in item]
        details=[item for item in excluded if 'count' not in item]
        # Prioritize exclusions the operator can resolve with a recipient choice.
        details.sort(key=lambda item:not item.get('recipient_options'))
        detail_limit=150
        excluded=details[:detail_limit]+summaries
        if len(details)>detail_limit:
            excluded.append(_exclusion_summary(len(details)-detail_limit,'Additional recipient review exclusions'))
    if context is not None:context.update(rows=rows,lookup=lookup)
    return {'selected_total':selected_total,'valid_recipient_count':len(eligible_ids),
        'excluded_count':excluded_count,'excluded':excluded,'preview_sha256':digest}


def preview_generation(db,selection):
    if not isinstance(selection,dict) or set(selection)-{'ids','filters','all_matching','recipient_choices'}:raise ValueError('Invalid selection')
    with db.transaction(serialized=True) as c:return _preview_in_transaction(c,selection)

def generate(db,selection,key):
    if not isinstance(key,str) or not 16<=len(key)<=128:raise ValueError('A stable request key is required')
    if set(selection)-{'ids','filters','all_matching','recipient_choices','preview_sha256'}:raise ValueError('Invalid selection')
    if not selection.get('preview_sha256'):raise ValueError('Review the current recipient preview before generating a batch')
    selection_core={k:v for k,v in selection.items() if k!='preview_sha256'}
    selection_hash=sha(dump(selection_core));stamp=now()
    from .package import build_package
    from .template import host
    batch_id='batch-'+uuid.uuid4().hex
    with db.transaction(serialized=True) as c:
        prior=c.execute(select(batches).where(batches.c.request_key==key)).mappings().first()
        if prior:
            if prior['selection_hash']!=selection_hash:raise ValueError('Request key belongs to a different selection')
            result=dict(prior);result['_idempotent_replay']=True;return result
        context={};review=_preview_in_transaction(c,selection,context=context)
        if review['preview_sha256']!=selection['preview_sha256']:
            raise ValueError('Recipient eligibility changed after review; refresh the preview before generating')
        if review['valid_recipient_count']==0:
            raise ValueError('No eligible invitations: '+dump(review['excluded'])+'; no invitations were created')
        questionnaire=context.get('questionnaire')
        invitation_template=context.get('invitation_template')
        config_fingerprint=sha(dump({'questionnaire':questionnaire,'invitation_template':invitation_template}))
    # Render and package outside the database transaction. The following short
    # commit rechecks the preview and active configuration before inserting.
    questionnaire_fields=parse(questionnaire['field_map']) if questionnaire else {}
    configured_form=questionnaire['form_url'] if questionnaire else None
    reference_entry=questionnaire_fields.get('invitation_reference_entry_id') if questionnaire else None
    generated=[];excluded=list(review['excluded'])
    for row,recipient in context.get('eligible',[]):
        p=parse(row['personalization']);invitation_id='inv-'+uuid.uuid4().hex
        reference='GEO-'+secrets.token_hex(16).upper()
        url=prefilled_form_url(reference,form_url=configured_form,entry_id=reference_entry)
        try:subject,body=render(row['name'],row['website'],p,url,reference,record=row,template_config=invitation_template)
        except ValueError as exc:
            excluded.append({'candidate_id':row['id'],'company':row['name'],'reasons':['Invalid invitation personalization: '+str(exc)]});continue
        saved_contact=next((item for item in context['lookup']['contacts_by_candidate'].get(row['id'],[])
            if (item.get('email') or '').strip().casefold()==recipient),None)
        if not saved_contact:
            raise ValueError('Selected recipient contact disappeared while preparing the draft')
        authority={'method':'PUBLIC_FIRST_PARTY_EVIDENCE','website':row['website'],
            'contact_verification':saved_contact.get('verification') or 'UNKNOWN',
            'contact_verification_current':contact_verification_is_fresh(saved_contact),
            'contact_source_url':saved_contact.get('source_url'),
            'contact_source_checksum':saved_contact.get('source_checksum')}
        if row['fixture']:
            binding=OWNER_BINDINGS.get(host(row['website']))
            if not binding or binding['recipient']!=recipient:
                excluded.append({'candidate_id':row['id'],'company':row['name'],'reasons':['Owner recipient binding mismatch']});continue
            authority.update({'method':'OWNER_BINDING',**binding})
        generated.append(dict(id=invitation_id,candidate_id=row['id'],batch_id=batch_id,reference=reference,recipient=recipient,
            website=row['website'],company_name=row['name'],subject=subject,body=body,form_url=url,
            template_version=(f"invitation-template-v{invitation_template['version']}" if invitation_template else VERSION),
            questionnaire_id=questionnaire['id'] if questionnaire else None,
            researcher_name=(invitation_template['researcher_name'] if invitation_template else __import__('os').getenv('OUTREACH_RESEARCHER_NAME')),
            university_affiliation=(invitation_template['university_affiliation'] if invitation_template else __import__('os').getenv('OUTREACH_UNIVERSITY_AFFILIATION')),
            reply_to=(invitation_template['reply_to'] if invitation_template else __import__('os').getenv('OUTREACH_REPLY_TO')),
            sender_name=(invitation_template.get('sender_name') if invitation_template else (__import__('os').getenv('OUTREACH_INVITATION_SENDER_NAME') or __import__('os').getenv('OUTREACH_RESEARCHER_NAME'))),
            sender_email=(invitation_template['sender'] if invitation_template else (__import__('os').getenv('OUTREACH_INVITATION_SENDER') or __import__('os').getenv('OUTREACH_REPLY_TO'))),
            personalization=dump(p),generated_at=stamp,exported_at=None,send_status='DRAFT_GENERATED',
            consent_status='NOT_RECEIVED',authority=dump(authority)))
    if not generated:raise ValueError('No eligible invitations: '+dump(excluded))
    package=build_package(generated,excluded,BULK_SUBJECT)
    with db.transaction(serialized=True) as c:
        prior=c.execute(select(batches).where(batches.c.request_key==key)).mappings().first()
        if prior:
            if prior['selection_hash']!=selection_hash:raise ValueError('Request key belongs to a different selection')
            result=dict(prior);result['_idempotent_replay']=True;return result
        current=_preview_in_transaction(c,selection)
        if current['preview_sha256']!=selection['preview_sha256']:
            raise ValueError('Recipient eligibility changed while invitations were prepared; refresh the preview before generating')
        latest_questionnaire=c.execute(select(questionnaires).where(questionnaires.c.active.is_(True)).order_by(questionnaires.c.version.desc()).limit(1)).mappings().first()
        latest_template=c.execute(select(email_templates).where(email_templates.c.active.is_(True),
            email_templates.c.template_kind=='INVITATION').order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
        latest_fingerprint=sha(dump({'questionnaire':dict(latest_questionnaire) if latest_questionnaire else None,
            'invitation_template':dict(latest_template) if latest_template else None}))
        if latest_fingerprint!=config_fingerprint:
            raise ValueError('The active invitation template or questionnaire changed while preparing; review again')
        c.execute(batches.insert().values(id=batch_id,request_key=key,selection_hash=selection_hash,created_at=stamp,
            bulk_subject=BULK_SUBJECT,pilot_review_status='PENDING_REVIEW'))
        c.execute(invitations.insert(),generated)
        c.execute(batches.update().where(batches.c.id==batch_id).values(package=package,excluded=dump(excluded)))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=batch_id,event='INVITATION_RECIPIENT_REVIEW_CONFIRMED',
            detail=dump({'selected_total':review['selected_total'],'valid_recipient_count':len(generated),
                'generated_count':len(generated),'skipped_count':recipient_exclusion_count(excluded),'failed_count':0,
                'preview_sha256':review['preview_sha256']}),created_at=stamp))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=batch_id,event='INVITATION_BATCH_GENERATED',detail=dump({'count':len(generated),'excluded':recipient_exclusion_count(excluded)}),created_at=stamp))
        return dict(c.execute(select(batches).where(batches.c.id==batch_id)).mappings().one())

def batch_by_request_key(db,key):
    if not isinstance(key,str) or not 16<=len(key)<=128:raise ValueError('Invalid request key')
    with db.transaction() as c:
        row=c.execute(select(batches).where(batches.c.request_key==key)).mappings().first()
        if not row:raise LookupError('No saved invitation batch exists for this request key')
        return dict(row)

def dashboard(db):
    with db.transaction() as c:
        refresh_contact_eligibility_projection(c)
        run=c.execute(select(worker_runs).order_by(worker_runs.c.started_at.desc()).limit(1)).mappings().first()
        active_template=c.execute(select(email_templates.c.subject,email_templates.c.body).where(
            email_templates.c.template_kind=='INVITATION',email_templates.c.active.is_(True))
            .order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
        require_personalization=not is_generic_invitation_template(active_template)
        invitation_counts={key:0 for key in INVITATION_STATES}
        for row in c.execute(invitation_state_counts_query()).all():
            if row.state in invitation_counts:invitation_counts[row.state]=row.count
        failed_batches=c.scalar(select(func.count()).select_from(invitation_generation_batches)
            .where(invitation_generation_batches.c.status.in_(['FAILED','BLOCKED']))) or 0
        return {'companies':c.scalar(select(func.count()).select_from(candidates).where(candidates.c.kind=='company')),
                'hotels':c.scalar(select(func.count()).select_from(candidates).where(candidates.c.kind=='hotel')),
                'ready_to_invite':c.scalar(select(func.count()).select_from(candidates).where(
                    invitation_readiness_expression(require_personalization=require_personalization))),
                'completed_personalization':c.scalar(select(func.count()).select_from(candidates).where(completed_personalization())),
                'invitations_draft_generated':invitation_counts['INVITATION_DRAFT'],
                'invitations_pending_review':invitation_counts['INVITATION_PENDING_REVIEW'],
                'invitations_exported_unconfirmed':invitation_counts['INVITATION_EXPORTED'],
                'invitations_sent_manually_confirmed':invitation_counts['INVITATION_MANUALLY_SENT'],
                'invitations_sent_provider_confirmed':invitation_counts['INVITATION_PROVIDER_SENT'],
                'invitations_discarded':invitation_counts['INVITATION_DISCARDED'],
                'invitation_generation_failures':failed_batches,
                'invitation_packages_downloaded':c.scalar(select(func.coalesce(func.sum(batches.c.download_count),0))),
                'form_responses':c.scalar(select(func.count()).select_from(submissions)),
                'authorized_jobs':c.scalar(select(func.count()).select_from(jobs)),
                'research_completed':c.scalar(select(func.count()).select_from(jobs).where(jobs.c.completed_at.is_not(None))),
                'reports_accepted':c.scalar(select(func.count()).select_from(deliveries).where(deliveries.c.status=='ACCEPTED')),
                'failures':c.scalar(select(func.count()).select_from(jobs).where(jobs.c.error.is_not(None))),
                'latest_worker_run':({'id':run['id'],'status':run['status'],'started_at':run['started_at'],
                    'detail':parse(run['detail'])} if run else None)}

def invitation_history_reconciliation(db):
    """Read-only mutually exclusive invitation and batch lifecycle counts.

    Legacy exported_at/EXPORTED and SENT/READY_TO_SEND column values are not
    treated as proof. Only new download records, explicit operator attestation,
    or provider acceptance evidence qualify.
    """
    with db.transaction() as c:
        invitations_by_state={key:0 for key in INVITATION_STATES}
        counts=invitation_state_counts(c)
        for state,count in counts.items():
            if state in invitations_by_state:invitations_by_state[state]=count
        batch_rows=c.execute(select(batches.c.id,batches.c.send_status,batches.c.send_evidence,
            batches.c.send_recorded_at,batches.c.pilot_review_status,batches.c.discarded_at,
            batches.c.first_downloaded_at,invitation_generation_batches.c.status.label('generation_status'))
            .select_from(batches.outerjoin(invitation_generation_batches,
                invitation_generation_batches.c.batch_id==batches.c.id))).mappings().all()
        batch_status={'INVITATION_DRAFT':0,'INVITATION_PENDING_REVIEW':0,'INVITATION_EXPORTED':0,
            'INVITATION_MANUALLY_SENT':0,'INVITATION_PROVIDER_SENT':0,'INVITATION_DISCARDED':0,'FAILED':0,'PARTIALLY_SENT':0}
        for batch in batch_rows:
            if batch['generation_status'] in {'FAILED','BLOCKED'}:
                batch_status['FAILED']+=1;continue
            children=c.execute(select(invitation_state_expression().label('state')).select_from(
                invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.batch_id==batch['id'])).scalars().all()
            if not children:
                batch_status['INVITATION_DRAFT']+=1;continue
            unique=set(children)
            if len(unique)>1 and unique.intersection({'INVITATION_MANUALLY_SENT','INVITATION_PROVIDER_SENT'}):
                batch_status['PARTIALLY_SENT']+=1
            elif len(unique)==1:
                batch_status[next(iter(unique))]+=1
            else:
                batch_status['INVITATION_DRAFT']+=1
        failed_items=c.scalar(select(func.count()).select_from(invitation_generation_items)
            .where(invitation_generation_items.c.status=='FAILED')) or 0
        return {'invitation_records':invitations_by_state,'batches':batch_status,
            'failed_generation_items':int(failed_items),
            'interpretation':'Legacy stored SENT/EXPORTED labels without a matching manual/provider event or package-download record are normalized to draft/review state; original fields and audit rows are preserved.'}

def create_invitation_correction(db, invitation_id, actor, *, attest_not_sent):
    """Save a new immutable correction version; original exported invitation stays unchanged."""
    if attest_not_sent is not True: raise ValueError('Explicit not-sent attestation is required')
    stamp=now()
    with db.transaction(serialized=True) as c:
        inv=c.execute(select(invitations).where(invitations.c.id==invitation_id)).mappings().first()
        if not inv: raise LookupError('Invitation not found')
        batch=c.execute(select(batches).where(batches.c.id==inv['batch_id'])).mappings().one()
        lifecycle=c.scalar(select(invitation_state_expression()).select_from(
            invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.id==invitation_id))
        if lifecycle in {'INVITATION_MANUALLY_SENT','INVITATION_PROVIDER_SENT','INVITATION_DISCARDED'}:
            raise ValueError('Sent or discarded invitations cannot be corrected as an active draft')
        if inv['consent_status']!='NOT_RECEIVED' or c.scalar(select(submissions.c.id).where(submissions.c.invitation_id==invitation_id)) or c.scalar(select(jobs.c.id).where(jobs.c.invitation_id==invitation_id)):
            raise ValueError('Invitation has consent or research activity and cannot be corrected as unsent')
        candidate=c.execute(select(candidates).where(candidates.c.id==inv['candidate_id'])).mappings().one()
        p=parse(candidate['personalization'])
        try: validate_invitation_personalization(c,candidate,p,inv['recipient'])
        except ValueError as exc: raise ValueError('Current personalization does not pass quality validation: '+str(exc)) from exc
        invitation_template=c.execute(select(email_templates).where(email_templates.c.active.is_(True),
            email_templates.c.template_kind=='INVITATION').order_by(email_templates.c.version.desc()).limit(1)).mappings().first()
        subject,body=render(inv['company_name'],inv['website'],p,inv['form_url'],inv['reference'],record=candidate,
            template_config=invitation_template)
        current_version=c.scalar(select(func.max(invitation_corrections.c.version)).where(invitation_corrections.c.invitation_id==invitation_id)) or 1
        source_hash=hashlib.sha256((str(inv['subject'])+'\0'+str(inv['body'])).encode()).hexdigest()
        proposed_hash=hashlib.sha256((subject+'\0'+body).encode()).hexdigest()
        ident='inv-correction-'+uuid.uuid4().hex
        evidence=dump({'personalization':p,'source_urls':p.get('source_urls',[]),'quality_status':candidate['personalization_quality_status'],
            'quality_errors':parse(candidate['personalization_quality_errors'],[]),'source_invitation_id':invitation_id,
            'source_invitation_reference':inv['reference'],'source_invitation_version':inv['template_version']})
        c.execute(invitation_corrections.insert().values(id=ident,invitation_id=invitation_id,version=current_version+1,
            source_sha256=source_hash,proposed_sha256=proposed_hash,subject=subject,body=body,recipient=inv['recipient'],
            evidence=evidence,status='PENDING_REVIEW',created_by=actor,created_at=stamp))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=invitation_id,event='CORRECTION_VERSION_PROPOSED',
            detail=dump({'correction_id':ident,'version':current_version+1,'source_sha256':source_hash,'proposed_sha256':proposed_hash}),created_at=stamp))
        return {'id':ident,'invitation_id':invitation_id,'version':current_version+1,'status':'PENDING_REVIEW',
            'subject':subject,'body':body,'recipient':inv['recipient'],'evidence':evidence,'sha256':proposed_hash}

def approve_invitation_correction(db, correction_id, actor, expected_sha256):
    """Approve and package one exact corrected draft without replacing its source invitation."""
    import io, zipfile
    from .package import build_package
    with db.transaction(serialized=True) as c:
        correction=c.execute(select(invitation_corrections).where(invitation_corrections.c.id==correction_id)).mappings().first()
        if not correction: raise LookupError('Invitation correction not found')
        if correction['status']!='PENDING_REVIEW' or correction['proposed_sha256']!=expected_sha256:
            raise ValueError('Correction is not pending review or its exact content hash does not match')
        inv=c.execute(select(invitations).where(invitations.c.id==correction['invitation_id'])).mappings().one()
        batch=c.execute(select(batches).where(batches.c.id==inv['batch_id'])).mappings().one()
        lifecycle=c.scalar(select(invitation_state_expression()).select_from(
            invitations.join(batches,invitations.c.batch_id==batches.c.id)).where(invitations.c.id==inv['id']))
        if lifecycle in {'INVITATION_MANUALLY_SENT','INVITATION_PROVIDER_SENT','INVITATION_DISCARDED'} or inv['consent_status']!='NOT_RECEIVED':
            raise ValueError('Source invitation is no longer an active, unconsented draft')
        if c.scalar(select(submissions.c.id).where(submissions.c.invitation_id==inv['id'])) or c.scalar(select(jobs.c.id).where(jobs.c.invitation_id==inv['id'])):
            raise ValueError('Source invitation has consent or research activity')
        source_hash=hashlib.sha256((str(inv['subject'])+'\0'+str(inv['body'])).encode()).hexdigest()
        if source_hash!=correction['source_sha256']:
            raise ValueError('Source invitation changed since this correction was prepared')
        corrected_hash=hashlib.sha256((str(correction['subject'])+'\0'+str(correction['body'])).encode()).hexdigest()
        if corrected_hash!=correction['proposed_sha256'] or corrected_hash!=expected_sha256:
            raise ValueError('Correction contents changed since this version was reviewed')
        evidence=parse(correction['evidence']);p=evidence.get('personalization') or {}
        candidate=c.execute(select(candidates).where(candidates.c.id==inv['candidate_id'])).mappings().one()
        validate_invitation_personalization(c,candidate,p,inv['recipient'])
        item={**dict(inv),'subject':correction['subject'],'body':correction['body'],'personalization':dump(p),
            'template_version':(inv['template_version'] or VERSION)+'+quality-correction-v1'}
        package=build_package([item],[],BULK_SUBJECT)
        package_buffer=io.BytesIO(package)
        with zipfile.ZipFile(package_buffer,'a',zipfile.ZIP_DEFLATED) as z:
            z.writestr('correction-version.json',dump({'correction_id':correction_id,'invitation_id':inv['id'],
                'invitation_reference':inv['reference'],'version':correction['version'],'source_sha256':source_hash,
                'corrected_sha256':correction['proposed_sha256'],'status':'APPROVED_VERSIONED_COPY'}))
        package=package_buffer.getvalue()
        c.execute(invitation_corrections.update().where(invitation_corrections.c.id==correction_id).values(
            status='APPROVED',approved_by=actor,approved_at=now(),package=package))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=inv['id'],event='CORRECTION_VERSION_APPROVED',
            detail=dump({'correction_id':correction_id,'version':correction['version'],'sha256':correction['proposed_sha256'],'reviewer':actor}),created_at=now()))
        return {'id':correction_id,'version':correction['version'],'package':package,'sha256':correction['proposed_sha256']}
