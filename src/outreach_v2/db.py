from __future__ import annotations
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from sqlalchemy import (MetaData, Table, Column, String, Text, Integer, Boolean, LargeBinary,
                        ForeignKey, UniqueConstraint, Index, create_engine, event, text, inspect, select, func)

SCHEMA = 'outreach_v2'
metadata = MetaData(schema=SCHEMA)

def now():
    return datetime.now(timezone.utc).isoformat()

def table(name, *cols, **kw):
    return Table(name, metadata, *cols, **kw)

def col(name, typ=Text, **kw):
    return Column(name, typ, **kw)

candidates = table('candidates', col('id', String, primary_key=True), col('kind', String, nullable=False),
    col('name', nullable=False), col('website'), col('domain', String, index=True), col('industry'), col('location'),
    col('description'), col('website_status', String, default='UNKNOWN'), col('qualification', String, default='UNKNOWN'),
    col('geography', String, default='UNKNOWN'), col('suppressed', Boolean, nullable=False, default=False),
    col('source', String), col('source_ref', String), col('source_checksum', String),
    col('personalization', default='{}'), col('personalization_status', String, default='INCOMPLETE'),
    col('personalization_quality_status', String, default='UNVERIFIED'), col('personalization_quality_errors', Text, default='[]'),
    col('personalization_at'), col('personalization_error'), col('personalization_outcome'),
    col('personalization_version', Integer, nullable=False, default=0, server_default='0'),
    col('personalization_analysis_version', String), col('personalization_fingerprint', String),
    col('personalization_attempts', Integer, nullable=False, default=0, server_default='0'),
    col('personalization_retry_after'), col('personalization_lease_token'), col('personalization_lease_until'),
    col('fixture', Boolean, default=False, nullable=False),
    col('created_at', nullable=False), col('updated_at', nullable=False))
contacts = table('contacts', col('id', String, primary_key=True),
    Column('candidate_id', String, ForeignKey(f'{SCHEMA}.candidates.id'), nullable=False, index=True),
    col('kind', String), col('email', String, index=True), col('url'), col('source_url'), col('evidence'),
    col('verification', String), col('purpose'), col('suppressed', Boolean, default=False, nullable=False),
    col('verified_at'), col('verification_reason'), col('authorization_reason'),
    col('source_ref', String), col('source_checksum', String), col('raw'))
sources = table('sources', col('id', String, primary_key=True), col('path'), col('relation'), col('fingerprint'),
    col('expected', Integer), col('processed', Integer, default=0), col('status'), col('updated_at'))
source_rows = table('source_rows', col('id', String, primary_key=True),
    Column('source_id', String, ForeignKey(f'{SCHEMA}.sources.id'), nullable=False, index=True),
    col('source_key'), Column('candidate_id', String, ForeignKey(f'{SCHEMA}.candidates.id'), index=True),
    col('disposition'), col('reason'), col('checksum'), col('raw'))
source_memberships = table('source_memberships', col('id', String, primary_key=True),
    Column('source_id', String, ForeignKey(f'{SCHEMA}.sources.id'), nullable=False, index=True),
    col('offset', Integer), col('count', Integer), col('payload', LargeBinary))
suppressions = table('suppressions', col('email', String, primary_key=True), col('reason'), col('recorded_at'))
batches = table('batches', col('id', String, primary_key=True), col('request_key', String, unique=True, nullable=False),
    col('selection_hash', String, nullable=False), col('created_at'), col('exported_at'), col('send_status', default='UNVERIFIED'),
    col('send_evidence'), col('send_recorded_at'), col('excluded', default='[]'), col('package', LargeBinary), col('bulk_subject'),
    col('pilot_review_status', String, default='NOT_REQUIRED'), col('pilot_review_sha256'), col('pilot_reviewed_by'), col('pilot_reviewed_at'),
    col('discarded_at'), col('discarded_by'), col('discard_reason'), col('first_downloaded_at'), col('last_downloaded_at'),col('last_downloaded_by'),
    col('download_count', Integer, nullable=False, default=0, server_default='0'))
invitations = table('invitations', col('id', String, primary_key=True),
    Column('candidate_id', String, ForeignKey(f'{SCHEMA}.candidates.id'), nullable=False, index=True),
    Column('batch_id', String, ForeignKey(f'{SCHEMA}.batches.id'), nullable=False, index=True),
    col('reference', String, unique=True, nullable=False), col('recipient', String, nullable=False),
    col('website', nullable=False), col('company_name', nullable=False), col('subject'), col('body'), col('form_url'),
    col('template_version'), col('questionnaire_id'), col('personalization'), col('generated_at'), col('exported_at'), col('send_status', default='UNVERIFIED'),
    col('consent_status', default='NOT_RECEIVED'), col('authority', default='{}'), col('researcher_name'), col('university_affiliation'), col('reply_to'), col('sender_email'), col('sender_name'),
    col('manual_sent_at'), col('manual_sent_by'), col('manual_send_note'), col('manual_send_corrected_at'),
    col('manual_send_corrected_by'), col('provider_message_id'), col('sending_group', Integer))
submissions = table('submissions', col('id', String, primary_key=True),
    Column('invitation_id', String, ForeignKey(f'{SCHEMA}.invitations.id'), index=True), col('reference'),
    col('interest'), col('authorization'), col('representative_name'), col('representative_role'), col('representative_email'),
    col('submitted_at'), col('received_at'), col('identity_provider'), col('identity_verified_email'),
    col('identity_reference'), col('status'), col('reason'), col('raw'))
jobs = table('jobs', col('id', String, primary_key=True),
    Column('invitation_id', String, ForeignKey(f'{SCHEMA}.invitations.id'), unique=True, nullable=False),
    Column('submission_id', String, ForeignKey(f'{SCHEMA}.submissions.id'), nullable=False),
    col('status', String, index=True), col('stage'), col('idempotency_key', String, unique=True), col('property_id'),
    col('audit_id'), col('opportunity_ids'), col('engine_job_id'), col('result_id'), col('result'),
    col('attempts', Integer, default=0), col('next_attempt_at'), col('lease_until'), col('lease_token'),
    col('error'), col('created_at'), col('started_at'), col('completed_at'), col('updated_at'))
reports = table('reports', col('id', String, primary_key=True),
    Column('job_id', String, ForeignKey(f'{SCHEMA}.jobs.id'), nullable=False),
    col('recipient', String, nullable=False), col('result_id', String), col('document', LargeBinary),
    col('sha256'), col('created_at'), col('is_active', Boolean, nullable=False, default=True, server_default='TRUE'),
    col('superseded_at'), col('superseded_by', String), col('renderer_version'), col('regenerated_from'))
Index('uq_reports_active_job', reports.c.job_id, unique=True,
    postgresql_where=reports.c.is_active.is_(True), sqlite_where=reports.c.is_active.is_(True))
deliveries = table('deliveries', col('id', String, primary_key=True),
    Column('report_id', String, ForeignKey(f'{SCHEMA}.reports.id'), unique=True, nullable=False),
    col('recipient', nullable=False), col('provider'), col('idempotency_key', String, unique=True),
    col('status', String), col('provider_message_id'), col('attempted_at'), col('accepted_at'), col('delivered_at'),
    col('error'), col('next_attempt_at'), col('attempts', Integer, default=0))
events = table('events', col('id', String, primary_key=True), col('entity_id', String, index=True),
    col('event'), col('detail'), col('created_at'))
personalization_versions = table('personalization_versions', col('id', String, primary_key=True),
    Column('candidate_id', String, ForeignKey(f'{SCHEMA}.candidates.id'), nullable=False, index=True),
    col('version', Integer, nullable=False), col('analysis_version', String, nullable=False),
    col('evidence_fingerprint', String, nullable=False), col('personalization', Text, nullable=False),
    col('quality_status', String, nullable=False), col('quality_errors', Text, nullable=False),
    col('provider', String), col('model', String), col('request_id', String), col('usage', Text),
    col('estimated_cost_usd', String), col('created_at', nullable=False),
    UniqueConstraint('candidate_id', 'version', name='uq_personalization_version'))
personalization_runs = table('personalization_runs', col('id', String, primary_key=True),
    col('started_at', nullable=False), col('finished_at'), col('status', nullable=False),
    col('candidate_limit', Integer, nullable=False), col('run_budget_usd', String, nullable=False),
    col('cumulative_budget_usd', String, nullable=False), col('reserved_usd', String, nullable=False, default='0'),
    col('actual_cost_usd', String, nullable=False, default='0'), col('detail', Text))
personalization_attempts = table('personalization_attempts', col('id', String, primary_key=True),
    Column('candidate_id', String, ForeignKey(f'{SCHEMA}.candidates.id'), nullable=False, index=True),
    Column('run_id', String, ForeignKey(f'{SCHEMA}.personalization_runs.id'), nullable=False, index=True),
    col('evidence_fingerprint', String, nullable=False), col('operation_id', String, nullable=False), col('model', String, nullable=False),
    col('status', String, nullable=False), col('reserved_usd', String, nullable=False),
    col('actual_cost_usd', String), col('request_id', String), col('usage', Text),
    col('provider_response', Text), col('error_code', String), col('created_at', nullable=False), col('finished_at'),
    UniqueConstraint('candidate_id', 'evidence_fingerprint', 'operation_id', name='uq_personalization_attempt_operation'))
personalization_authorizations = table('personalization_authorizations', col('id', String, primary_key=True),
    col('candidate_ids', Text, nullable=False), col('candidate_ids_sha256', String, nullable=False),
    col('total_budget_usd', String, nullable=False), col('status', String, nullable=False),
    col('created_by', String, nullable=False), col('created_at', nullable=False), col('campaign_id', String),
    col('approved_by'), col('approved_at'))
personalization_campaigns = table('personalization_campaigns', col('id', String, primary_key=True),
    col('source_job_id', String, nullable=False), col('source_run_version', String, nullable=False),
    col('source_manifest_sha256', String, nullable=False, unique=True), col('source_candidate_ids', Text, nullable=False),
    col('execution_candidate_ids', Text, nullable=False), col('execution_candidate_ids_sha256', String, nullable=False),
    col('source_candidate_count', Integer, nullable=False), col('company_count', Integer, nullable=False),
    col('hotel_count', Integer, nullable=False), col('criteria_json', Text, nullable=False),
    col('status', String, nullable=False), col('created_by', String, nullable=False), col('created_at', nullable=False),
    col('approved_by'), col('approved_at'), col('authorization_id', String), col('last_checkpoint_at'), col('completed_at'))
sessions = table('sessions', col('token_hash', String, primary_key=True), col('csrf_hash'), col('email'),
    col('expires_at'), col('created_at'))
auth_attempts = table('auth_attempts', col('id', String, primary_key=True), col('source', String, index=True),
    col('successful', Boolean), col('created_at'))
worker_runs = table('worker_runs', col('id', String, primary_key=True), col('started_at'), col('finished_at'),
    col('status'), col('detail'))
schema_migrations = table('schema_migrations', Column('version', Integer, primary_key=True),
    col('name', String, nullable=False), col('applied_at', nullable=False))
contact_eligibility_cache = table('contact_eligibility_cache',
    Column('candidate_id', String, primary_key=True), Column('email', String, primary_key=True),
    col('updated_at', nullable=False))
contact_eligibility_dirty = table('contact_eligibility_dirty',
    Column('candidate_id', String, primary_key=True), col('queued_at', nullable=False))
contact_eligibility_state = table('contact_eligibility_state',
    Column('id', Integer, primary_key=True), Column('initialized', Boolean, nullable=False, default=False),
    col('updated_at', nullable=False))
admin_users = table('admin_users', col('id', String, primary_key=True), col('email', String, unique=True, nullable=False),
    col('password_hash', String, nullable=False), col('role', String, nullable=False), col('status', String, nullable=False),
    col('created_by', String), col('created_at', nullable=False))
admin_invites = table('admin_invites', col('id', String, primary_key=True), col('email', String, nullable=False),
    col('role', String, nullable=False), col('token_hash', String, unique=True, nullable=False), col('expires_at', nullable=False),
    col('invited_by', String, nullable=False), col('accepted_at'))
email_templates = table('email_templates', col('id', String, primary_key=True), col('version', Integer, nullable=False),
    col('subject', String, nullable=False), col('body', Text, nullable=False), col('sender', String),
    col('active', Boolean, nullable=False, default=False), col('created_by', String), col('created_at', nullable=False),
    col('template_kind', String, nullable=False, default='REPORT', server_default='REPORT'), col('reply_to'), col('sender_name'),
    col('researcher_name'), col('university_affiliation'))
questionnaires = table('questionnaires', col('id', String, primary_key=True), col('version', Integer, nullable=False),
    col('form_url', Text, nullable=False), col('field_map', Text, nullable=False), col('active', Boolean, nullable=False, default=False),
    col('created_by', String), col('created_at', nullable=False))
report_reviews = table('report_reviews', col('id', String, primary_key=True),
    Column('report_id', String, ForeignKey(f'{SCHEMA}.reports.id'), nullable=False, index=True), col('document_sha256', String, nullable=False),
    col('decision', String, nullable=False), col('reviewer_email', String, nullable=False), col('reviewed_at', nullable=False), col('note'))
invitation_corrections = table('invitation_corrections', col('id', String, primary_key=True),
    Column('invitation_id', String, ForeignKey(f'{SCHEMA}.invitations.id'), nullable=False, index=True),
    col('version', Integer, nullable=False), col('source_sha256', String, nullable=False), col('proposed_sha256', String, nullable=False),
    col('subject'), col('body'), col('recipient'), col('evidence'), col('package', LargeBinary), col('status', String, nullable=False),
    col('created_by', String, nullable=False), col('created_at', nullable=False), col('approved_by'), col('approved_at'))
invitation_generation_batches = table('invitation_generation_batches',
    Column('batch_id', String, ForeignKey(f'{SCHEMA}.batches.id'), primary_key=True),
    col('status', String, nullable=False), col('selection_snapshot', Text, nullable=False),
    col('excluded_snapshot', Text, nullable=False, default='[]'), col('total_items', Integer, nullable=False),
    col('completed_items', Integer, nullable=False, default=0), col('attempts', Integer, nullable=False, default=0),
    col('recovery_attempts', Integer, nullable=False, default=0),
    col('next_attempt_at'), col('lease_token'), col('lease_until'), col('last_heartbeat_at'), col('error'),
    col('created_at', nullable=False), col('updated_at', nullable=False))
invitation_generation_items = table('invitation_generation_items', col('id', String, primary_key=True),
    Column('batch_id', String, ForeignKey(f'{SCHEMA}.invitation_generation_batches.batch_id'), nullable=False, index=True),
    col('ordinal', Integer, nullable=False), col('candidate_id', String, nullable=False),
    col('candidate_snapshot', Text, nullable=False), col('recipient', String, nullable=False),
    col('status', String, nullable=False), col('invitation_id'), col('error'), col('created_at', nullable=False),
    UniqueConstraint('batch_id', 'ordinal', name='uq_invitation_generation_ordinal'),
    UniqueConstraint('batch_id', 'candidate_id', name='uq_invitation_generation_candidate'))
contact_discovery_campaigns = table('contact_discovery_campaigns', col('id', String, primary_key=True),
    col('scope', String, nullable=False), col('status', String, nullable=False),
    col('candidate_limit', Integer, nullable=False), col('concurrency', Integer, nullable=False),
    col('domain_delay_seconds', Integer, nullable=False), col('retry_limit', Integer, nullable=False, default=3),
    col('created_by', String, nullable=False), col('created_at', nullable=False), col('started_at'),
    col('updated_at', nullable=False), col('last_checkpoint_at'), col('completed_at'), col('error'))
contact_discovery_items = table('contact_discovery_items', col('id', String, primary_key=True),
    Column('campaign_id', String, ForeignKey(f'{SCHEMA}.contact_discovery_campaigns.id'), nullable=False, index=True),
    Column('candidate_id', String, ForeignKey(f'{SCHEMA}.candidates.id'), nullable=False, index=True),
    col('ordinal', Integer, nullable=False), col('status', String, nullable=False),
    col('attempts', Integer, nullable=False, default=0), col('next_attempt_at'), col('lease_token'), col('lease_until'),
    col('last_attempt_at'), col('updated_at', nullable=False), col('error_code'), col('error_detail'), col('request_count', Integer, nullable=False, default=0),
    UniqueConstraint('campaign_id', 'candidate_id', name='uq_contact_discovery_campaign_candidate'),
    UniqueConstraint('campaign_id', 'ordinal', name='uq_contact_discovery_campaign_ordinal'))
contact_discovery_findings = table('contact_discovery_findings', col('id', String, primary_key=True),
    Column('campaign_id', String, ForeignKey(f'{SCHEMA}.contact_discovery_campaigns.id'), nullable=False, index=True),
    Column('item_id', String, ForeignKey(f'{SCHEMA}.contact_discovery_items.id'), nullable=False, index=True),
    Column('candidate_id', String, ForeignKey(f'{SCHEMA}.candidates.id'), nullable=False, index=True),
    col('email', String, nullable=False), col('source_url', Text, nullable=False), col('source_domain', String, nullable=False),
    col('evidence', Text, nullable=False), col('context', Text), col('extraction_method', String, nullable=False),
    col('source_checksum', String),
    col('purpose_classification', String, nullable=False), col('contact_kind', String, nullable=False),
    col('discovered_at', nullable=False), col('verification_result', String, nullable=False), col('rejection_reason'),
    col('review_status', String, nullable=False), col('contact_id', String),
    UniqueConstraint('campaign_id', 'candidate_id', 'email', 'source_url', name='uq_contact_discovery_finding_source'))
contact_discovery_domains = table('contact_discovery_domains', col('domain', String, primary_key=True),
    col('last_request_at'), col('cooldown_until'), col('updated_at', nullable=False))
Index('candidate_filter', candidates.c.kind, candidates.c.website_status, candidates.c.qualification)

MIGRATIONS = [(1, 'verified-respondent-consent-evidence', {
    'submissions': {'identity_provider': 'TEXT', 'identity_verified_email': 'TEXT', 'identity_reference': 'TEXT'}
}), (2, 'lean-operational-evidence-references', {
    'candidates': {'source_ref': 'TEXT', 'source_checksum': 'TEXT'},
    'contacts': {'source_ref': 'TEXT', 'source_checksum': 'TEXT'}
}), (3, 'bounded-personalization-claims-and-outcomes', {
    'candidates': {
        'personalization_outcome': 'TEXT',
        'personalization_attempts': 'INTEGER NOT NULL DEFAULT 0',
        'personalization_retry_after': 'TEXT',
        'personalization_lease_token': 'TEXT',
        'personalization_lease_until': 'TEXT'
    }
}), (4, 'multi-admin-pilot-and-versioned-report-review', {
    'reports': {'approval_required': 'BOOLEAN NOT NULL DEFAULT TRUE'},
    'invitations': {'questionnaire_id': 'TEXT'}
}), (5, 'evidence-quality-gate-and-versioned-pilot-review', {
    'candidates': {'personalization_quality_status': "TEXT NOT NULL DEFAULT 'UNVERIFIED'", 'personalization_quality_errors': "TEXT NOT NULL DEFAULT '[]'"},
    'batches': {'pilot_review_status': "TEXT NOT NULL DEFAULT 'NOT_REQUIRED'", 'pilot_review_sha256': 'TEXT', 'pilot_reviewed_by': 'TEXT', 'pilot_reviewed_at': 'TEXT'},
    'invitations': {'researcher_name': 'TEXT', 'university_affiliation': 'TEXT', 'reply_to': 'TEXT'}
}), (6, 'audited-semantic-personalization-ledger', {
    'candidates': {'personalization_version': "INTEGER NOT NULL DEFAULT 0", 'personalization_analysis_version': 'TEXT', 'personalization_fingerprint': 'TEXT'}
}), (7, 'versioned-invitation-template-and-sender-identity', {
    'email_templates': {'template_kind': "TEXT NOT NULL DEFAULT 'REPORT'", 'reply_to': 'TEXT',
        'researcher_name': 'TEXT', 'university_affiliation': 'TEXT'},
    'invitations': {'sender_email': 'TEXT'}
}), (8, 'invitation-sender-display-name', {
    'email_templates': {'sender_name': 'TEXT'},
    'invitations': {'sender_name': 'TEXT'}
}), (9, 'versioned-report-artifacts', {
    'reports': {
        'is_active': 'BOOLEAN NOT NULL DEFAULT TRUE',
        'superseded_at': 'TEXT',
        'superseded_by': 'TEXT'
    }
}), (10, 'immutable-report-regeneration-versions', {
    'reports': {'renderer_version': 'TEXT', 'regenerated_from': 'TEXT'}
}), (11, 'historical-screening-personalization-campaign', {
    'personalization_authorizations': {'campaign_id': 'TEXT'}
}), (12, 'candidate-name-id-pagination-index', {}), (13, 'dated-evidence-backed-recipient-authorization', {
    'contacts': {'verified_at': 'TEXT', 'verification_reason': 'TEXT', 'authorization_reason': 'TEXT'}
}), (14, 'durable-chunked-invitation-generation', {}), (15, 'audited-manual-invitation-lifecycle', {
    'batches': {'discarded_at': 'TEXT', 'discarded_by': 'TEXT', 'discard_reason': 'TEXT',
        'first_downloaded_at': 'TEXT', 'last_downloaded_at': 'TEXT', 'last_downloaded_by':'TEXT',
        'download_count': "INTEGER NOT NULL DEFAULT 0"},
    'invitations': {'manual_sent_at': 'TEXT', 'manual_sent_by': 'TEXT', 'manual_send_note': 'TEXT',
        'manual_send_corrected_at':'TEXT','manual_send_corrected_by':'TEXT',
        'provider_message_id': 'TEXT'}
}), (16, 'allow-versioned-unsent-invitation-drafts', {}), (17, 'invitation-generation-heartbeat', {
    'invitation_generation_batches': {'last_heartbeat_at': 'TEXT'}
}), (18, 'professor-research-invitation-template', {}),
    (19, 'activate-professor-template-over-known-legacy-copy', {}),
    (20, 'remove-label-from-active-professor-template', {}),
    (21, 'generic-company-greeting-invitation-template', {}),
    (22, 'durable-contact-discovery-campaigns-and-findings', {}),
    (23, 'incremental-contact-eligibility-projection', {}),
    (24, 'case-insensitive-contact-email-invalidation-index', {}),
    (25, 'case-insensitive-suppression-email-lookup-index', {}),
    (26, 'simplified-public-business-invitation-eligibility', {}),
    (27, 'invitation-sending-groups', {'invitations': {'sending_group': 'INTEGER'}}),
    (28, 'universal-invitation-greeting', {})]

class Database:
    def __init__(self, url=None):
        url = url or os.environ.get('OUTREACH_V2_DATABASE_URL') or os.environ.get('OUTREACH_DATABASE_URL')
        if not url:
            raise RuntimeError('OUTREACH_V2_DATABASE_URL is required; no implicit local fallback')
        url = url.replace('postgres://','postgresql+psycopg://',1).replace('postgresql://','postgresql+psycopg://',1)
        self.postgres = url.startswith('postgresql')
        options = {'connect_timeout': 10} if self.postgres else {'check_same_thread': False, 'timeout': 30}
        self.engine = create_engine(url, connect_args=options, pool_pre_ping=True,
                                    execution_options={'schema_translate_map': {SCHEMA: SCHEMA if self.postgres else None}})
        if not self.postgres:
            @event.listens_for(self.engine, 'connect')
            def configure(dbapi, _):
                dbapi.execute('PRAGMA foreign_keys=ON')
                dbapi.execute('PRAGMA journal_mode=WAL')
    def initialize(self):
        with self._initialization_connection() as c:
            if self.postgres:
                c.execute(text(f'CREATE SCHEMA IF NOT EXISTS {SCHEMA}'))
            metadata.create_all(c)
            if self.postgres:
                c.execute(text(f'LOCK TABLE {SCHEMA}.schema_migrations IN EXCLUSIVE MODE'))
            for version, name, changes in MIGRATIONS:
                if c.execute(select(schema_migrations.c.version).where(schema_migrations.c.version == version)).first():
                    continue
                for table_name, columns in changes.items():
                    existing = {column['name'] for column in inspect(c).get_columns(table_name, schema=SCHEMA if self.postgres else None)}
                    for column_name, sql_type in columns.items():
                        if column_name not in existing:
                            schema = f'{SCHEMA}.' if self.postgres else ''
                            c.execute(text(f'ALTER TABLE {schema}{table_name} ADD COLUMN {column_name} {sql_type}'))
                if version == 9:
                    if self.postgres:
                        constraints = inspect(c).get_unique_constraints('reports', schema=SCHEMA)
                        for constraint in constraints:
                            if constraint.get('column_names') == ['job_id']:
                                quote = self.engine.dialect.identifier_preparer.quote
                                c.execute(text(f'ALTER TABLE {SCHEMA}.reports DROP CONSTRAINT {quote(constraint["name"])}'))
                        c.execute(text(f'CREATE UNIQUE INDEX IF NOT EXISTS uq_reports_active_job '
                                       f'ON {SCHEMA}.reports (job_id) WHERE is_active IS TRUE'))
                    else:
                        unique = inspect(c).get_unique_constraints('reports')
                        if any(item.get('column_names') == ['job_id'] for item in unique):
                            c.execute(text('''CREATE TABLE reports_v9_new (
                                id VARCHAR NOT NULL PRIMARY KEY,
                                job_id VARCHAR NOT NULL REFERENCES jobs(id),
                                recipient VARCHAR NOT NULL,
                                result_id VARCHAR UNIQUE,
                                document BLOB,
                                sha256 TEXT,
                                created_at TEXT,
                                approval_required BOOLEAN NOT NULL DEFAULT 1,
                                is_active BOOLEAN NOT NULL DEFAULT 1,
                                superseded_at TEXT,
                                superseded_by VARCHAR
                            )'''))
                            c.execute(text('''INSERT INTO reports_v9_new
                                (id,job_id,recipient,result_id,document,sha256,created_at,approval_required,is_active,superseded_at,superseded_by)
                                SELECT id,job_id,recipient,result_id,document,sha256,created_at,approval_required,is_active,superseded_at,superseded_by
                                FROM reports'''))
                            c.execute(text('DROP TABLE reports'))
                            c.execute(text('ALTER TABLE reports_v9_new RENAME TO reports'))
                        c.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_reports_active_job '
                                       'ON reports (job_id) WHERE is_active = 1'))
                if version == 5:
                    # The release migration assesses existing READY records
                    # without changing their personalization or invitation history.
                    from .quality import quality_reasons
                    import json
                    rows=c.execute(select(candidates.c.id,candidates.c.personalization,candidates.c.website)
                        .where(candidates.c.personalization_status=='READY')).mappings().all()
                    for row in rows:
                        p={}
                        try:
                            p=json.loads(row['personalization'] or '{}') if isinstance(row['personalization'],str) else (row['personalization'] or {})
                            from .template import validate
                            validate(p,row['website'])
                            failures=[]
                        except (ValueError,TypeError):
                            failures=quality_reasons(p)
                            if not failures: failures=['INSUFFICIENT_EVIDENCE']
                        c.execute(candidates.update().where(candidates.c.id==row['id']).values(
                            personalization_quality_status='PASS' if not failures else 'FAIL',
                            personalization_quality_errors=json.dumps(failures,separators=(',',':'))))
                if version == 10:
                    if self.postgres:
                        constraints = inspect(c).get_unique_constraints('reports', schema=SCHEMA)
                        quote = self.engine.dialect.identifier_preparer.quote
                        for constraint in constraints:
                            if constraint.get('column_names') == ['result_id']:
                                c.execute(text(f'ALTER TABLE {SCHEMA}.reports DROP CONSTRAINT {quote(constraint["name"])}'))
                    else:
                        unique = inspect(c).get_unique_constraints('reports')
                        if any(item.get('column_names') == ['result_id'] for item in unique):
                            c.execute(text('''CREATE TABLE reports_v10_new (
                                id VARCHAR NOT NULL PRIMARY KEY, job_id VARCHAR NOT NULL REFERENCES jobs(id),
                                recipient VARCHAR NOT NULL, result_id VARCHAR, document BLOB, sha256 TEXT, created_at TEXT,
                                approval_required BOOLEAN NOT NULL DEFAULT 1, is_active BOOLEAN NOT NULL DEFAULT 1,
                                superseded_at TEXT, superseded_by VARCHAR, renderer_version TEXT, regenerated_from VARCHAR
                            )'''))
                            c.execute(text('''INSERT INTO reports_v10_new
                                (id,job_id,recipient,result_id,document,sha256,created_at,approval_required,is_active,
                                 superseded_at,superseded_by,renderer_version,regenerated_from)
                                SELECT id,job_id,recipient,result_id,document,sha256,created_at,approval_required,is_active,
                                       superseded_at,superseded_by,NULL,NULL FROM reports'''))
                            c.execute(text('DROP TABLE reports'))
                            c.execute(text('ALTER TABLE reports_v10_new RENAME TO reports'))
                        c.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_reports_active_job '
                                       'ON reports (job_id) WHERE is_active = 1'))
                if version == 12 and not self.postgres:
                    c.execute(text('CREATE INDEX IF NOT EXISTS ix_candidates_name_id '
                                   'ON candidates (name, id)'))
                # The PostgreSQL online index migration runs after this
                # transaction because CREATE INDEX CONCURRENTLY is forbidden
                # inside a transaction. Leave its version marker to that step.
                if version == 12 and self.postgres:
                    continue
                if version in (24,25) and self.postgres:
                    continue
                if version == 16:
                    self._remove_unique_invitation_candidate(c)
                if version == 26:
                    # Eligibility semantics changed; rebuild the existing projection
                    # once before serving reads under the new predicate.
                    c.execute(contact_eligibility_state.update().where(
                        contact_eligibility_state.c.id==1).values(initialized=False,updated_at=now()))
                if version in (18, 19, 20, 21):
                    # Preserve the versioned template history. Replace only the
                    # exact built-in legacy default; custom/admin-edited copy is
                    # left for an administrator to review and activate manually.
                    from .template import (DEFAULT_INVITATION_BODY, DEFAULT_INVITATION_SUBJECT,
                        PREVIOUS_PROFESSOR_INVITATION_BODY, LEGACY_DEFAULT_INVITATION_BODY,
                        LEGACY_DEFAULT_INVITATION_SUBJECT)
                    import re, uuid
                    migration_body=(DEFAULT_INVITATION_BODY if version==21
                        else PREVIOUS_PROFESSOR_INVITATION_BODY)
                    active=c.execute(select(email_templates).where(
                        email_templates.c.template_kind=='INVITATION',email_templates.c.active.is_(True))).mappings().first()
                    normalize_copy=lambda value: re.sub(r'\s+',' ',value or '').strip()
                    legacy_variants=(LEGACY_DEFAULT_INVITATION_BODY,
                        LEGACY_DEFAULT_INVITATION_BODY.replace('\nBest regards\n','\nBest regards,\n'))
                    known_legacy_copy=(active and active['subject']==LEGACY_DEFAULT_INVITATION_SUBJECT
                        and normalize_copy(active['body']) in {normalize_copy(value) for value in legacy_variants})
                    should_activate=(active and active['body']==LEGACY_DEFAULT_INVITATION_BODY) if version==18 else known_legacy_copy
                    if version==20:
                        # Promote only the exact built-in legacy text or the known
                        # labeled professor copy. Keep historical rows and drafts.
                        normalized_legacy_copy=(active and active['subject']==LEGACY_DEFAULT_INVITATION_SUBJECT
                            and re.sub(r'[^a-z0-9{} ]','',normalize_copy(active['body']).casefold()) in {
                                re.sub(r'[^a-z0-9{} ]','',normalize_copy(value).casefold())
                                for value in legacy_variants})
                        labeled_professor_copy=('{{label}}'+migration_body)
                        known_labeled_professor=(active and active['subject']==DEFAULT_INVITATION_SUBJECT
                            and active['body']==labeled_professor_copy)
                        should_activate=bool(normalized_legacy_copy or known_labeled_professor)
                    if version==21:
                        # Only replace the exact prior professor-approved V20
                        # template. Preserve customized templates, all history,
                        # candidate personalization records, and invitations.
                        already_current=bool(active and active['subject']==DEFAULT_INVITATION_SUBJECT
                            and active['body']==DEFAULT_INVITATION_BODY)
                        should_activate=bool(not already_current and active
                            and active['subject']==DEFAULT_INVITATION_SUBJECT
                            and active['body']==PREVIOUS_PROFESSOR_INVITATION_BODY)
                    if should_activate:
                        next_version=(c.scalar(select(func.max(email_templates.c.version)).where(
                            email_templates.c.template_kind=='INVITATION')) or 0)+1
                        ident='email-template-'+uuid.uuid4().hex
                        c.execute(email_templates.update().where(email_templates.c.id==active['id']).values(active=False))
                        c.execute(email_templates.insert().values(id=ident,version=next_version,
                            subject=DEFAULT_INVITATION_SUBJECT,body=migration_body,
                            sender=active['sender'],sender_name=active['sender_name'],active=True,
                            created_by=f'system:migration-v{version}',created_at=now(),template_kind='INVITATION',
                            reply_to=active['reply_to'],researcher_name=active['researcher_name'],
                            university_affiliation=active['university_affiliation']))
                        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,
                            event='EMAIL_TEMPLATE_VERSION_ACTIVATED',
                            detail='{"kind":"INVITATION","version":%d,"created_by":"system:migration-v%d"}'%(next_version,version),
                            created_at=now()))
                if version==28:
                    from .template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
                    import uuid
                    prior_body=DEFAULT_INVITATION_BODY.replace('Hi there,','Hello {{company_name}} Team,',1)
                    active=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
                        email_templates.c.active.is_(True))).mappings().first()
                    if active and active['subject']==DEFAULT_INVITATION_SUBJECT and active['body']==prior_body:
                        next_version=(c.scalar(select(func.max(email_templates.c.version)).where(
                            email_templates.c.template_kind=='INVITATION')) or 0)+1
                        ident='email-template-'+uuid.uuid4().hex
                        c.execute(email_templates.update().where(email_templates.c.id==active['id']).values(active=False))
                        c.execute(email_templates.insert().values(id=ident,version=next_version,subject=active['subject'],body=DEFAULT_INVITATION_BODY,
                            sender=active['sender'],sender_name=active['sender_name'],active=True,created_by='system:migration-v28',created_at=now(),
                            template_kind='INVITATION',reply_to=active['reply_to'],researcher_name=active['researcher_name'],
                            university_affiliation=active['university_affiliation']))
                        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='EMAIL_TEMPLATE_VERSION_ACTIVATED',
                            detail='{"kind":"INVITATION","created_by":"system:migration-v28","reason":"universal-greeting"}',created_at=now()))
                c.execute(schema_migrations.insert().values(version=version, name=name, applied_at=now()))
        if self.postgres:
            self._apply_online_candidate_index_migration()
            self._apply_online_contact_email_index_migration()
            self._apply_online_suppression_email_index_migration()
        else:
            with self.engine.begin() as c:
                c.execute(text('CREATE INDEX IF NOT EXISTS ix_contacts_email_lower ON contacts (lower(email))'))
                c.execute(text('CREATE INDEX IF NOT EXISTS ix_suppressions_email_lower ON suppressions (lower(email))'))
        self._install_contact_eligibility_triggers()
        with self.engine.begin() as c:
            self.upsert(c, contact_eligibility_state, [dict(id=1, initialized=False, updated_at=now())],
                keys=('id',), update=False)
            projection_initialized=bool(c.scalar(select(contact_eligibility_state.c.initialized).where(
                contact_eligibility_state.c.id==1)))
        if not projection_initialized:
            # A new projection must be complete before this process starts
            # serving UI eligibility reads. If startup is interrupted, the
            # state remains false and the next process safely retries.
            from .service import backfill_contact_eligibility_cache
            backfill_contact_eligibility_cache(self)

    def _remove_unique_invitation_candidate(self, connection):
        """Allow immutable draft versions while retaining candidate lookup indexes."""
        column_names={column['name'] for column in inspect(connection).get_columns(
            'invitations',schema=SCHEMA if self.postgres else None)}
        # Some very old/import-only SQLite fixtures did not model invitation
        # ownership. Leave those partial schemas untouched until their owner
        # migration provides candidate_id.
        if 'candidate_id' not in column_names:
            return
        if self.postgres:
            quote = self.engine.dialect.identifier_preparer.quote
            for constraint in inspect(connection).get_unique_constraints('invitations', schema=SCHEMA):
                if constraint.get('column_names') == ['candidate_id']:
                    connection.execute(text(
                        f'ALTER TABLE {SCHEMA}.invitations DROP CONSTRAINT {quote(constraint["name"])}'))
            # Older schemas may have implemented uniqueness as a standalone index.
            for index in inspect(connection).get_indexes('invitations', schema=SCHEMA):
                if index.get('unique') and index.get('column_names') == ['candidate_id']:
                    connection.execute(text(f'DROP INDEX IF EXISTS {SCHEMA}.{quote(index["name"])}'))
            indexes = inspect(connection).get_indexes('invitations', schema=SCHEMA)
            if not any(index.get('column_names') == ['candidate_id'] for index in indexes):
                connection.execute(text(f'CREATE INDEX ix_invitations_candidate_id ON {SCHEMA}.invitations (candidate_id)'))
            return

        inspector = inspect(connection)
        unique = inspector.get_unique_constraints('invitations')
        candidate_unique_constraint = any(item.get('column_names') == ['candidate_id'] for item in unique)
        candidate_unique_indexes = [item for item in inspector.get_indexes('invitations')
            if item.get('unique') and item.get('column_names') == ['candidate_id']]
        if candidate_unique_indexes and not candidate_unique_constraint:
            for index in candidate_unique_indexes:
                connection.execute(text(f'DROP INDEX IF EXISTS "{index["name"]}"'))
            candidate_unique_indexes=[]
        if not candidate_unique_constraint:
            connection.execute(text('CREATE INDEX IF NOT EXISTS ix_invitations_candidate_id ON invitations (candidate_id)'))
            return
        # SQLite cannot drop a table constraint in place. Rebuild only this table,
        # with foreign-key enforcement disabled by _initialization_connection,
        # copying every historical field before swapping it back into place.
        connection.execute(text('''CREATE TABLE invitations_v16_new (
            id VARCHAR NOT NULL PRIMARY KEY,
            candidate_id VARCHAR NOT NULL REFERENCES candidates(id),
            batch_id VARCHAR NOT NULL REFERENCES batches(id),
            reference VARCHAR NOT NULL UNIQUE,
            recipient VARCHAR NOT NULL,
            website TEXT NOT NULL,
            company_name TEXT NOT NULL,
            subject TEXT,
            body TEXT,
            form_url TEXT,
            template_version TEXT,
            questionnaire_id TEXT,
            personalization TEXT,
            generated_at TEXT,
            exported_at TEXT,
            send_status TEXT,
            consent_status TEXT,
            authority TEXT,
            researcher_name TEXT,
            university_affiliation TEXT,
            reply_to TEXT,
            sender_email TEXT,
            sender_name TEXT,
            manual_sent_at TEXT,
            manual_sent_by TEXT,
            manual_send_note TEXT,
            manual_send_corrected_at TEXT,
            manual_send_corrected_by TEXT,
            provider_message_id TEXT
        )'''))
        columns = [column['name'] for column in inspect(connection).get_columns('invitations')]
        names = ', '.join(f'"{name}"' for name in columns)
        connection.execute(text(f'INSERT INTO invitations_v16_new ({names}) SELECT {names} FROM invitations'))
        connection.execute(text('DROP TABLE invitations'))
        connection.execute(text('ALTER TABLE invitations_v16_new RENAME TO invitations'))
        connection.execute(text('CREATE INDEX ix_invitations_batch_id ON invitations (batch_id)'))
        connection.execute(text('CREATE INDEX ix_invitations_candidate_id ON invitations (candidate_id)'))

    def _apply_online_candidate_index_migration(self):
        """Create the candidate ordering index without blocking campaign writes."""
        lock_id=824761935
        with self.engine.connect() as connection:
            connection=connection.execution_options(isolation_level='AUTOCOMMIT')
            connection.execute(text('SELECT pg_advisory_lock(:lock_id)'),{'lock_id':lock_id})
            try:
                migration_record=connection.execute(select(schema_migrations.c.version).where(
                    schema_migrations.c.version==12)).first()
                index_state=connection.execute(text("""SELECT i.indisvalid, i.indisready
                    FROM pg_class index_name
                    JOIN pg_namespace n ON n.oid=index_name.relnamespace
                    JOIN pg_index i ON i.indexrelid=index_name.oid
                    WHERE n.nspname=:schema AND index_name.relname='ix_candidates_name_id'"""),
                    {'schema':SCHEMA}).first()
                if index_state and index_state.indisvalid and index_state.indisready:
                    if not migration_record:
                        connection.execute(schema_migrations.insert().values(version=12,
                            name='candidate-name-id-pagination-index',applied_at=now()))
                    return
                if index_state:
                    connection.execute(text(f'DROP INDEX CONCURRENTLY IF EXISTS {SCHEMA}.ix_candidates_name_id'))
                # PostgreSQL derives the index namespace from the target table;
                # its CREATE INDEX grammar does not accept a schema-qualified
                # index name here. Qualify the table so the index lands in the
                # intended schema.
                connection.execute(text(f'CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_candidates_name_id '
                                        f'ON {SCHEMA}.candidates (name, id)'))
                if not migration_record:
                    connection.execute(schema_migrations.insert().values(version=12,
                        name='candidate-name-id-pagination-index',applied_at=now()))
            finally:
                connection.execute(text('SELECT pg_advisory_unlock(:lock_id)'),{'lock_id':lock_id})

    def _apply_online_contact_email_index_migration(self):
        self._apply_online_expression_index(24, 'ix_contacts_email_lower', 'contacts', 'lower(email)')

    def _apply_online_suppression_email_index_migration(self):
        self._apply_online_expression_index(25, 'ix_suppressions_email_lower', 'suppressions', 'lower(email)')

    def _apply_online_expression_index(self, version, index_name, table_name, expression):
        """Build invalidation lookup indexes concurrently without blocking writes."""
        lock_id=824761940+version
        with self.engine.connect() as connection:
            connection=connection.execution_options(isolation_level='AUTOCOMMIT')
            connection.execute(text('SELECT pg_advisory_lock(:lock_id)'), {'lock_id':lock_id})
            try:
                state=connection.execute(text('''SELECT i.indisvalid,i.indisready FROM pg_class x
                    JOIN pg_namespace n ON n.oid=x.relnamespace JOIN pg_index i ON i.indexrelid=x.oid
                    WHERE n.nspname=:schema AND x.relname=:index_name'''),
                    {'schema':SCHEMA,'index_name':index_name}).first()
                migration=connection.execute(select(schema_migrations.c.version).where(
                    schema_migrations.c.version==version)).first()
                if state and state.indisvalid and state.indisready:
                    if not migration:connection.execute(schema_migrations.insert().values(version=version,
                        name=next(name for found,name,_ in MIGRATIONS if found==version),applied_at=now()))
                    return
                if state:
                    connection.execute(text(f'DROP INDEX CONCURRENTLY IF EXISTS {SCHEMA}.{index_name}'))
                connection.execute(text(f'CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} '
                    f'ON {SCHEMA}.{table_name} ({expression})'))
                if not migration:connection.execute(schema_migrations.insert().values(version=version,
                    name=next(name for found,name,_ in MIGRATIONS if found==version),applied_at=now()))
            finally:
                connection.execute(text('SELECT pg_advisory_unlock(:lock_id)'), {'lock_id':lock_id})

    def _install_contact_eligibility_triggers(self):
        """Keep the UI contact-eligibility projection atomically invalidated."""
        if self.postgres:
            with self.engine.begin() as c:
                installed=c.scalar(text('''SELECT count(*) FROM pg_trigger t
                    JOIN pg_class r ON r.oid=t.tgrelid JOIN pg_namespace n ON n.oid=r.relnamespace
                    WHERE n.nspname=:schema AND t.tgname LIKE 'outreach_contact_eligibility_dirty%'
                      AND NOT t.tgisinternal'''), {'schema':SCHEMA})
                c.execute(text(f'''CREATE OR REPLACE FUNCTION {SCHEMA}.mark_contact_eligibility_dirty()
                    RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN
                      PERFORM pg_advisory_xact_lock(824761936);
                      IF TG_TABLE_NAME='contacts' THEN
                        IF TG_OP <> 'INSERT' THEN
                          INSERT INTO {SCHEMA}.contact_eligibility_dirty(candidate_id,queued_at)
                          VALUES (OLD.candidate_id,now()::text) ON CONFLICT (candidate_id) DO UPDATE SET queued_at=EXCLUDED.queued_at;
                        END IF;
                        IF TG_OP <> 'DELETE' THEN
                          INSERT INTO {SCHEMA}.contact_eligibility_dirty(candidate_id,queued_at)
                          VALUES (NEW.candidate_id,now()::text) ON CONFLICT (candidate_id) DO UPDATE SET queued_at=EXCLUDED.queued_at;
                        END IF;
                      ELSIF TG_TABLE_NAME='candidates' THEN
                        IF TG_OP='DELETE' THEN
                          DELETE FROM {SCHEMA}.contact_eligibility_cache WHERE candidate_id=OLD.id;
                          DELETE FROM {SCHEMA}.contact_eligibility_dirty WHERE candidate_id=OLD.id;
                        ELSE
                          INSERT INTO {SCHEMA}.contact_eligibility_dirty(candidate_id,queued_at)
                          VALUES (NEW.id,now()::text) ON CONFLICT (candidate_id) DO UPDATE SET queued_at=EXCLUDED.queued_at;
                        END IF;
                      ELSE
                        IF TG_OP <> 'INSERT' THEN
                          INSERT INTO {SCHEMA}.contact_eligibility_dirty(candidate_id,queued_at)
                          SELECT DISTINCT candidate_id,now()::text FROM {SCHEMA}.contacts WHERE lower(email)=lower(OLD.email)
                          ON CONFLICT (candidate_id) DO UPDATE SET queued_at=EXCLUDED.queued_at;
                        END IF;
                        IF TG_OP <> 'DELETE' THEN
                          INSERT INTO {SCHEMA}.contact_eligibility_dirty(candidate_id,queued_at)
                          SELECT DISTINCT candidate_id,now()::text FROM {SCHEMA}.contacts WHERE lower(email)=lower(NEW.email)
                          ON CONFLICT (candidate_id) DO UPDATE SET queued_at=EXCLUDED.queued_at;
                        END IF;
                      END IF;
                      IF TG_OP='DELETE' THEN RETURN OLD; ELSE RETURN NEW; END IF;
                    END $$'''))
                if installed==4:return
                c.execute(text(f'UPDATE {SCHEMA}.contact_eligibility_state SET initialized=FALSE,updated_at=now()::text WHERE id=1'))
                for table_name in ('contacts','candidates','suppressions'):
                    c.execute(text(f'DROP TRIGGER IF EXISTS outreach_contact_eligibility_dirty ON {SCHEMA}.{table_name}'))
                c.execute(text(f'DROP TRIGGER IF EXISTS outreach_contact_eligibility_dirty_update ON {SCHEMA}.candidates'))
                c.execute(text(f'''CREATE TRIGGER outreach_contact_eligibility_dirty
                    AFTER INSERT OR UPDATE OR DELETE ON {SCHEMA}.contacts FOR EACH ROW
                    EXECUTE FUNCTION {SCHEMA}.mark_contact_eligibility_dirty()'''))
                c.execute(text(f'''CREATE TRIGGER outreach_contact_eligibility_dirty
                    AFTER INSERT OR DELETE ON {SCHEMA}.candidates FOR EACH ROW
                    EXECUTE FUNCTION {SCHEMA}.mark_contact_eligibility_dirty()'''))
                c.execute(text(f'''CREATE TRIGGER outreach_contact_eligibility_dirty_update
                    AFTER UPDATE OF website,domain,fixture ON {SCHEMA}.candidates FOR EACH ROW
                    EXECUTE FUNCTION {SCHEMA}.mark_contact_eligibility_dirty()'''))
                c.execute(text(f'''CREATE TRIGGER outreach_contact_eligibility_dirty
                    AFTER INSERT OR UPDATE OR DELETE ON {SCHEMA}.suppressions FOR EACH ROW
                    EXECUTE FUNCTION {SCHEMA}.mark_contact_eligibility_dirty()'''))
            return
        with self.engine.begin() as c:
            installed=c.scalar(text("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'outreach_%eligibility_dirty_%'"))
            if installed==9:return
            c.execute(text("UPDATE contact_eligibility_state SET initialized=0,updated_at=datetime('now') WHERE id=1"))
            for name in ('outreach_contact_eligibility_dirty_insert','outreach_contact_eligibility_dirty_update',
                'outreach_contact_eligibility_dirty_delete','outreach_candidate_eligibility_dirty_insert',
                'outreach_candidate_eligibility_dirty_update','outreach_candidate_eligibility_dirty_delete',
                'outreach_suppression_eligibility_dirty_insert','outreach_suppression_eligibility_dirty_update',
                'outreach_suppression_eligibility_dirty_delete'):
                c.exec_driver_sql(f'DROP TRIGGER IF EXISTS {name}')
            c.exec_driver_sql('''CREATE TRIGGER outreach_contact_eligibility_dirty_insert AFTER INSERT ON contacts BEGIN
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at) VALUES(NEW.candidate_id,datetime('now'))
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at; END''')
            c.exec_driver_sql('''CREATE TRIGGER outreach_contact_eligibility_dirty_update AFTER UPDATE ON contacts BEGIN
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at) VALUES(OLD.candidate_id,datetime('now'))
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at;
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at) VALUES(NEW.candidate_id,datetime('now'))
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at; END''')
            c.exec_driver_sql('''CREATE TRIGGER outreach_contact_eligibility_dirty_delete AFTER DELETE ON contacts BEGIN
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at) VALUES(OLD.candidate_id,datetime('now'))
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at; END''')
            c.exec_driver_sql('''CREATE TRIGGER outreach_candidate_eligibility_dirty_insert AFTER INSERT ON candidates BEGIN
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at) VALUES(NEW.id,datetime('now'))
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at; END''')
            c.exec_driver_sql('''CREATE TRIGGER outreach_candidate_eligibility_dirty_update AFTER UPDATE OF website,domain,fixture ON candidates BEGIN
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at) VALUES(NEW.id,datetime('now'))
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at; END''')
            c.exec_driver_sql('''CREATE TRIGGER outreach_candidate_eligibility_dirty_delete AFTER DELETE ON candidates BEGIN
                DELETE FROM contact_eligibility_cache WHERE candidate_id=OLD.id;
                DELETE FROM contact_eligibility_dirty WHERE candidate_id=OLD.id; END''')
            c.exec_driver_sql('''CREATE TRIGGER outreach_suppression_eligibility_dirty_insert AFTER INSERT ON suppressions BEGIN
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at)
                SELECT DISTINCT candidate_id,datetime('now') FROM contacts WHERE lower(email)=lower(NEW.email)
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at; END''')
            c.exec_driver_sql('''CREATE TRIGGER outreach_suppression_eligibility_dirty_update AFTER UPDATE ON suppressions BEGIN
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at)
                SELECT DISTINCT candidate_id,datetime('now') FROM contacts WHERE lower(email)=lower(OLD.email)
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at;
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at)
                SELECT DISTINCT candidate_id,datetime('now') FROM contacts WHERE lower(email)=lower(NEW.email)
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at; END''')
            c.exec_driver_sql('''CREATE TRIGGER outreach_suppression_eligibility_dirty_delete AFTER DELETE ON suppressions BEGIN
                INSERT INTO contact_eligibility_dirty(candidate_id,queued_at)
                SELECT DISTINCT candidate_id,datetime('now') FROM contacts WHERE lower(email)=lower(OLD.email)
                ON CONFLICT(candidate_id) DO UPDATE SET queued_at=excluded.queued_at; END''')

    @contextmanager
    def _initialization_connection(self):
        if self.postgres:
            with self.engine.begin() as connection:
                yield connection
            return
        with self.engine.connect() as connection:
            connection.exec_driver_sql('PRAGMA foreign_keys=OFF')
            connection.commit()
            try:
                with connection.begin():
                    yield connection
            finally:
                connection.exec_driver_sql('PRAGMA foreign_keys=ON')
                connection.commit()
    @contextmanager
    def transaction(self, *, serialized=False):
        with self.engine.connect() as c:
            try:
                if serialized:
                    if self.postgres:
                        c.execute(text('SELECT pg_advisory_xact_lock(824761932)'))
                    else:
                        c.exec_driver_sql('BEGIN IMMEDIATE')
                yield c
                c.commit()
            except BaseException:
                c.rollback()
                raise
    @contextmanager
    def worker_lock(self):
        """Hold a PostgreSQL session lock for the full scheduler invocation."""
        if not self.postgres:
            yield False
            return
        with self.engine.connect() as c:
            acquired = bool(c.scalar(text('SELECT pg_try_advisory_lock(824761933)')))
            try:
                yield acquired
            finally:
                if acquired:
                    c.execute(text('SELECT pg_advisory_unlock(824761933)'))
                    c.commit()
    @contextmanager
    def contact_discovery_lock(self):
        """Serialize campaign polling across Web Service instances."""
        if not self.postgres:
            yield False
            return
        with self.engine.connect() as c:
            acquired=bool(c.scalar(text('SELECT pg_try_advisory_lock(824761934)')))
            try:yield acquired
            finally:
                if acquired:
                    c.execute(text('SELECT pg_advisory_unlock(824761934)'))
                    c.commit()
    @contextmanager
    def personalization_batch_lock(self):
        """One PostgreSQL session owns personalization work across restarts."""
        if not self.postgres:
            yield True
            return
        with self.engine.connect() as c:
            acquired = bool(c.scalar(text('SELECT pg_try_advisory_lock(824761934)')))
            try:
                yield acquired
            finally:
                if acquired:
                    c.execute(text('SELECT pg_advisory_unlock(824761934)'))
                    c.commit()
    def personalization_batch_active(self):
        """Check global activity without relying on this web process's memory."""
        if not self.postgres:
            return False
        with self.engine.connect() as c:
            acquired = bool(c.scalar(text('SELECT pg_try_advisory_lock(824761934)')))
            if acquired:
                c.execute(text('SELECT pg_advisory_unlock(824761934)'))
                c.commit()
                return False
            return True
    def upsert(self, c, relation, rows, keys=('id',), update=True):
        if not rows: return
        if self.postgres:
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        statement = insert(relation)
        if update:
            statement = statement.on_conflict_do_update(index_elements=list(keys),
                set_={x.name: getattr(statement.excluded,x.name) for x in relation.columns if x.name not in keys})
        else:
            statement = statement.on_conflict_do_nothing(index_elements=list(keys))
        c.execute(statement, rows)
