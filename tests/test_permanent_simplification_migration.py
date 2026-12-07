from sqlalchemy import select, text
import pytest

from outreach_v2.db import (Database, batches, candidates, contacts, deliveries, events, invitation_generation_batches,
    invitation_generation_items, invitations, jobs, now, report_reviews, reports, submissions)


def test_v29_cleanup_requires_archive_and_preserves_active_records_and_recovery(tmp_path, monkeypatch):
    db=Database('sqlite:///'+str(tmp_path/'cleanup.sqlite'));db.initialize()
    with db.engine.begin() as c:
        c.execute(text('ALTER TABLE candidates ADD COLUMN personalization TEXT'))
        c.execute(text('ALTER TABLE batches ADD COLUMN download_count INTEGER'))
        c.execute(text('ALTER TABLE invitations ADD COLUMN exported_at TEXT'))
        c.execute(text('CREATE TABLE personalization_attempts(id TEXT PRIMARY KEY)'))
        c.execute(text("DELETE FROM schema_migrations WHERE version=29"))
        stamp=now()
        c.execute(candidates.insert().values(id='kept',kind='company',name='Kept',website='https://kept.org',
            domain='kept.org',created_at=stamp,updated_at=stamp))
        c.execute(batches.insert().values(id='kept-batch',request_key='kept-key',selection_hash='hash',created_at=stamp,
            package=b'approved-package',pilot_review_status='APPROVED',pilot_review_sha256='approval-hash'))
        c.execute(invitations.insert().values(id='kept-invitation',candidate_id='kept',batch_id='kept-batch',
            reference='GEO-KEEP-1',recipient='owner@kept.org',website='https://kept.org',company_name='Kept',
            form_url='https://forms.example/?ref=GEO-KEEP-1',subject='Approved',body='Hi there,',
            consent_status='AUTHORIZED',send_status='SENT',manual_sent_at=stamp,manual_sent_by='admin@example.org'))
        c.execute(contacts.insert().values(id='kept-contact',candidate_id='kept',kind='EMAIL',
            email='owner@kept.org',source_url='https://kept.org/contact',evidence='Contact owner@kept.org',
            verification='VERIFIED',suppressed=False))
        c.execute(submissions.insert().values(id='kept-submission',invitation_id='kept-invitation',
            reference='GEO-KEEP-1',authorization='YES',status='ACCEPTED',received_at=stamp))
        c.execute(jobs.insert().values(id='kept-job',invitation_id='kept-invitation',
            submission_id='kept-submission',status='COMPLETED',stage='REPORT',idempotency_key='kept-job-key'))
        c.execute(reports.insert().values(id='kept-report',job_id='kept-job',recipient='owner@kept.org',
            result_id='kept-result',document=b'approved report',sha256='report-sha',created_at=stamp))
        c.execute(report_reviews.insert().values(id='kept-review',report_id='kept-report',
            document_sha256='report-sha',decision='APPROVED',reviewer_email='reviewer@example.org',reviewed_at=stamp))
        c.execute(deliveries.insert().values(id='kept-delivery',report_id='kept-report',
            recipient='owner@kept.org',status='DELIVERED',idempotency_key='kept-delivery-key'))
        c.execute(events.insert().values(id='send-event',entity_id='kept-invitation',
            event='INVITATION_MANUALLY_SENT',detail='{}',created_at=stamp))
        c.execute(invitation_generation_batches.insert().values(batch_id='kept-batch',status='COMPLETED',
            selection_snapshot='{"candidate":"duplicated"}',excluded_snapshot='[]',total_items=1,
            completed_items=1,created_at=stamp,updated_at=stamp))
        c.execute(invitation_generation_items.insert().values(id='generation-item',batch_id='kept-batch',ordinal=0,
            candidate_id='kept',candidate_snapshot='{}',recipient='owner@kept.org',status='GENERATED',created_at=stamp))
        c.execute(batches.insert().values(id='unfinished-batch',request_key='unfinished-key',
            selection_hash='unfinished-hash',created_at=stamp,pilot_review_status='GENERATING'))
        c.execute(invitation_generation_batches.insert().values(batch_id='unfinished-batch',status='PROCESSING',
            selection_snapshot='{"recover":"this"}',excluded_snapshot='[]',total_items=1,completed_items=0,
            created_at=stamp,updated_at=stamp))
        c.execute(invitation_generation_items.insert().values(id='unfinished-item',batch_id='unfinished-batch',
            ordinal=0,candidate_id='kept',candidate_snapshot='{"fingerprint":"saved"}',recipient='owner@kept.org',
            status='PENDING',created_at=stamp))
        c.execute(events.insert().values(id='download-event',entity_id='kept-batch',event='INVITATION_PACKAGE_DOWNLOADED',
            detail='{}',created_at=stamp))
    monkeypatch.delenv('OUTREACH_LEGACY_ARCHIVE_VERIFIED',raising=False)
    with pytest.raises(RuntimeError,match='external legacy archive'):
        db.initialize()
    monkeypatch.setenv('OUTREACH_LEGACY_ARCHIVE_VERIFIED','true')
    db.initialize()
    inspector=__import__('sqlalchemy').inspect(db.engine)
    assert 'personalization_attempts' not in inspector.get_table_names()
    assert 'personalization' not in {col['name'] for col in inspector.get_columns('candidates')}
    assert 'download_count' not in {col['name'] for col in inspector.get_columns('batches')}
    assert 'exported_at' not in {col['name'] for col in inspector.get_columns('invitations')}
    with db.engine.connect() as c:
        assert c.scalar(select(candidates.c.id).where(candidates.c.id=='kept'))=='kept'
        batch=c.execute(select(batches).where(batches.c.id=='kept-batch')).mappings().one()
        assert batch['package']==b'approved-package' and batch['pilot_review_sha256']=='approval-hash'
        saved=c.execute(select(invitations).where(invitations.c.id=='kept-invitation')).mappings().one()
        assert saved['reference']=='GEO-KEEP-1' and saved['form_url']=='https://forms.example/?ref=GEO-KEEP-1'
        assert c.scalar(select(invitation_generation_batches.c.selection_snapshot).where(
            invitation_generation_batches.c.batch_id=='kept-batch'))=='{}'
        assert c.scalar(select(invitation_generation_items.c.id).where(
            invitation_generation_items.c.batch_id=='kept-batch')) is None
        assert c.scalar(select(events.c.id).where(events.c.id=='download-event')) is None
        saved_invitation=c.execute(select(invitations).where(invitations.c.id=='kept-invitation')).mappings().one()
        assert saved_invitation['consent_status']=='AUTHORIZED' and saved_invitation['manual_sent_by']=='admin@example.org'
        assert c.scalar(select(contacts.c.id).where(contacts.c.id=='kept-contact'))=='kept-contact'
        assert c.scalar(select(submissions.c.authorization).where(submissions.c.id=='kept-submission'))=='YES'
        assert c.scalar(select(jobs.c.id).where(jobs.c.id=='kept-job'))=='kept-job'
        assert c.scalar(select(report_reviews.c.decision).where(report_reviews.c.id=='kept-review'))=='APPROVED'
        assert c.scalar(select(deliveries.c.status).where(deliveries.c.id=='kept-delivery'))=='DELIVERED'
        assert c.scalar(select(events.c.id).where(events.c.id=='send-event'))=='send-event'
        unfinished=c.execute(select(invitation_generation_batches).where(
            invitation_generation_batches.c.batch_id=='unfinished-batch')).mappings().one()
        assert unfinished['status']=='PROCESSING' and unfinished['selection_snapshot']=='{"recover":"this"}'
        assert c.scalar(select(invitation_generation_items.c.id).where(
            invitation_generation_items.c.id=='unfinished-item'))=='unfinished-item'
