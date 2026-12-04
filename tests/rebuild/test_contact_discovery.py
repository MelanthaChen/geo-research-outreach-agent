import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, func

from outreach_v2.db import (Database, candidates, contacts, contact_discovery_campaigns,
    contact_discovery_items, contact_discovery_findings, schema_migrations, now)
from outreach_v2 import contact_discovery as discovery


@pytest.fixture
def db(tmp_path):
    database=Database('sqlite:///'+str(tmp_path/'contact-discovery.sqlite'))
    database.initialize()
    return database


def add_candidate(db,ident,*,page=None,email=None,contact_kind='EMAIL',purpose='PURPOSE_SPECIFIC',fixture=False,suppressed=False):
    stamp=now();website=f'https://{ident}.business.org'
    with db.transaction() as c:
        c.execute(candidates.insert().values(id=ident,kind='company',name=ident,website=website,domain=f'{ident}.business.org',
            website_status='VERIFIED',qualification='ELIGIBLE',suppressed=suppressed,fixture=fixture,
            created_at=stamp,updated_at=stamp))
        if page:
            c.execute(contacts.insert().values(id=f'page-{ident}',candidate_id=ident,kind='CONTACT_PAGE',url=page,
                source_url=page,email=None,suppressed=False,verification='UNKNOWN'))
        if email:
            c.execute(contacts.insert().values(id=f'email-{ident}',candidate_id=ident,kind=contact_kind,email=email,
                source_url=website,evidence=f'Official listing for {email}',purpose=purpose,suppressed=False,
                verification='PENDING'))
    return ident


def fake_fetch(url):
    return url, '<html><body><p>For general business inquiries, write hello@acme.business.org.</p></body></html>', False


def test_v22_migration_and_three_scopes_are_separate_and_fixture_safe(db,monkeypatch):
    add_candidate(db,'scope-a',page='https://scope-a.business.org/contact')
    add_candidate(db,'scope-b')
    add_candidate(db,'scope-c',email='press@scope-c.business.org',contact_kind='SUPPORT_EMAIL')
    add_candidate(db,'fixture-a',page='https://fixture-a.business.org/contact',fixture=True)
    add_candidate(db,'suppressed-a',page='https://suppressed-a.business.org/contact',suppressed=True)
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','false')
    data=discovery.preview(db)
    assert data['scopes']=={'A':1,'B':1,'C':1}
    assert data['pilot']['total_http_requests_upper_bound']==1600
    assert data['enabled'] is False
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(schema_migrations).where(schema_migrations.c.version==22))==1
    with pytest.raises(PermissionError,match='disabled'):
        discovery.start_campaign(db,scope='A',candidate_limit=100,concurrency=2,domain_delay_seconds=3,actor='admin@example.edu',allow_sqlite=True)
    db.initialize()
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(schema_migrations).where(schema_migrations.c.version==22))==1


def test_admin_routes_are_protected_and_runner_stays_off_by_default(db,monkeypatch):
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','false')
    app=create_app(db)
    with TestClient(app) as client:
        assert app.state.contact_discovery_runner_status=='DISABLED'
        assert client.get('/api/admin/contact-discovery').status_code==401
        assert client.post('/api/admin/contact-discovery/campaigns',json={}).status_code==401


def test_campaign_discovers_exact_public_email_persists_once_without_inviting(db,monkeypatch):
    add_candidate(db,'acme',page='https://acme.business.org/contact')
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    monkeypatch.setattr(discovery,'_public_address',lambda _url:None)
    campaign=discovery.start_campaign(db,scope='A',candidate_limit=100,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    assert campaign['status']=='RUNNING' and campaign['counts']=={'QUEUED':1}
    result=discovery.tick(db,campaign_id=campaign['id'],fetcher=fake_fetch,allow_sqlite=True)
    assert result['claimed']==1
    status=discovery.campaign_status(db,campaign['id'])
    assert status['status']=='COMPLETED'
    assert status['emails_discovered']==1 and status['new_contacts_persisted']==1, discovery.campaign_items(db,campaign['id'])
    assert status['counts']=={'EMAIL_FOUND':1}
    with db.transaction() as c:
        saved=c.execute(select(contacts).where(contacts.c.candidate_id=='acme',contacts.c.email=='hello@acme.business.org')).mappings().all()
        assert len(saved)==1
        assert saved[0]['verification']=='VERIFIED'
        assert 'hello@acme.business.org' in saved[0]['evidence']
        assert c.scalar(select(func.count()).select_from(contact_discovery_findings))>=1
        assert c.scalar(select(func.count()).select_from(contact_discovery_items))==1
    # A second poll sees the completed checkpoint and cannot create another row.
    discovery.tick(db,campaign_id=campaign['id'],fetcher=fake_fetch,allow_sqlite=True)
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(contacts).where(contacts.c.email=='hello@acme.business.org'))==1
        assert c.scalar(select(func.count()).select_from(contact_discovery_items).where(contact_discovery_items.c.status=='EMAIL_FOUND'))==1


def test_restart_reclaims_expired_item_and_pause_resume_cancel_are_persistent(db,monkeypatch):
    add_candidate(db,'restart',page='https://restart.business.org/contact')
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    monkeypatch.setattr(discovery,'_public_address',lambda _url:None)
    campaign=discovery.start_campaign(db,scope='A',candidate_limit=1,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    with db.transaction() as c:
        c.execute(contact_discovery_items.update().where(contact_discovery_items.c.campaign_id==campaign['id']).values(
            status='PROCESSING',attempts=1,lease_token='interrupted',
            lease_until=(datetime.now(timezone.utc)-timedelta(seconds=5)).isoformat()))
    discovery.tick(db,campaign_id=campaign['id'],fetcher=fake_fetch,allow_sqlite=True)
    assert discovery.campaign_status(db,campaign['id'])['status']=='COMPLETED'
    add_candidate(db,'restart2',page='https://restart2.business.org/contact')
    paused=discovery.start_campaign(db,scope='A',candidate_limit=1,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    assert discovery.pause_campaign(db,paused['id'],'admin@example.edu')['status']=='PAUSED'
    assert discovery.resume_campaign(db,paused['id'],'admin@example.edu')['status']=='RUNNING'
    assert discovery.cancel_campaign(db,paused['id'],'admin@example.edu')['status']=='CANCELLED'


def test_scope_c_revalidation_preserves_old_contact_and_adds_only_supported_new_channel(db,monkeypatch):
    add_candidate(db,'recovery',email='support@recovery.business.org',contact_kind='SUPPORT_EMAIL')
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    monkeypatch.setattr(discovery,'_public_address',lambda _url:None)
    campaign=discovery.start_campaign(db,scope='C',candidate_limit=1,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    discovery.tick(db,campaign_id=campaign['id'],fetcher=fake_fetch,allow_sqlite=True)
    with db.transaction() as c:
        old=c.execute(select(contacts).where(contacts.c.id=='email-recovery')).mappings().one()
        assert old['kind']=='SUPPORT_EMAIL' and old['email']=='support@recovery.business.org'
        added=c.execute(select(contacts).where(contacts.c.candidate_id=='recovery',contacts.c.email=='hello@acme.business.org')).mappings().one()
        assert added['kind']=='GENERAL_BUSINESS_EMAIL'
        finding=c.execute(select(contact_discovery_findings).where(contact_discovery_findings.c.candidate_id=='recovery')).mappings().one()
        assert finding['review_status']=='PERSISTED' and finding['extraction_method']=='VISIBLE_HTML'
        assert 'hello@acme.business.org' in finding['evidence']


def test_scope_c_revalidates_matching_historical_contact_with_append_only_history(db,monkeypatch):
    import json
    from outreach_v2.db import events
    from outreach_v2.migrate import dump
    add_candidate(db,'history',email='info@history.business.org',contact_kind='CONTACT',purpose='Unknown legacy purpose')
    with db.transaction() as c:
        c.execute(contacts.update().where(contacts.c.id=='email-history').values(
            evidence='Legacy excerpt without an exact address',source_checksum='old-checksum',raw=dump({'legacy':'kept'})))
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    monkeypatch.setattr(discovery,'_public_address',lambda _url:None)
    campaign=discovery.start_campaign(db,scope='C',candidate_limit=1,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    def fetch(url):
        return url,'<main>For general business inquiries: info@history.business.org</main>',False
    discovery.tick(db,campaign_id=campaign['id'],fetcher=fetch,allow_sqlite=True)
    status=discovery.campaign_status(db,campaign['id'])
    assert status['existing_contacts_revalidated']==1 and status['new_contacts_persisted']==0
    with db.transaction() as c:
        saved=c.execute(select(contacts).where(contacts.c.id=='email-history')).mappings().one()
        event=c.execute(select(events).where(events.c.entity_id=='history',events.c.event=='CONTACT_DISCOVERY_CONTACT_REVALIDATED')).mappings().one()
    raw=json.loads(saved['raw'])
    assert saved['kind']=='GENERAL_BUSINESS_EMAIL' and saved['verification']=='VERIFIED'
    assert saved['purpose']=='GENERAL_BUSINESS' and saved['source_checksum']!='old-checksum'
    assert raw['legacy']=='kept'
    history=raw['contact_reverification_history'][0]
    assert history['prior_evidence']=='Legacy excerpt without an exact address'
    assert history['prior_source_checksum']=='old-checksum'
    assert event['detail']


def test_unsuitable_support_address_is_rejected_without_purpose_review(db,monkeypatch):
    add_candidate(db,'purpose',page='https://purpose.business.org/contact')
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    monkeypatch.setattr(discovery,'_public_address',lambda _url:None)
    campaign=discovery.start_campaign(db,scope='A',candidate_limit=1,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    fetch=lambda url:(url,'<p>Support inquiries: support@purpose.business.org</p>',False)
    discovery.tick(db,campaign_id=campaign['id'],fetcher=fetch,allow_sqlite=True)
    status=discovery.campaign_status(db,campaign['id'])
    assert status['counts']=={'EVIDENCE_REJECTED':1}
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(contacts).where(contacts.c.candidate_id=='purpose',contacts.c.email.is_not(None)))==0
        findings=c.execute(select(contact_discovery_findings).where(contact_discovery_findings.c.candidate_id=='purpose')).mappings().all()
        assert findings and all(finding['review_status']=='REJECTED' and finding['purpose_classification']=='PURPOSE_SPECIFIC' for finding in findings)



def test_specific_and_unclassified_public_business_contacts_persist(db,monkeypatch):
    add_candidate(db,'specific',page='https://specific.business.org/contact')
    add_candidate(db,'uncategorized',page='https://uncategorized.business.org/contact')
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    monkeypatch.setattr(discovery,'_public_address',lambda _url:None)
    campaign=discovery.start_campaign(db,scope='A',candidate_limit=2,concurrency=2,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    def fetch(url):
        address='sales@specific.business.org' if 'specific.' in url else 'team@uncategorized.business.org'
        return url,(f'<p>Public contact: {address}</p>' if '/contact' in url else '<p>Company homepage.</p>'),False
    discovery.tick(db,campaign_id=campaign['id'],fetcher=fetch,allow_sqlite=True)
    with db.transaction() as c:
        saved=c.execute(select(contacts).where(contacts.c.email.in_(['sales@specific.business.org','team@uncategorized.business.org']))).mappings().all()
        assert {row['email'] for row in saved}=={'sales@specific.business.org','team@uncategorized.business.org'}
        assert {row['kind'] for row in saved}=={'EMAIL'}
        found=c.execute(select(contact_discovery_findings).where(contact_discovery_findings.c.campaign_id==campaign['id'])).mappings().all()
        assert {row['purpose_classification'] for row in found}=={'PURPOSE_SPECIFIC','UNCLASSIFIED'}
        assert all(row['review_status']=='PERSISTED' for row in found)


def test_saved_purpose_findings_reprocess_without_fetch_and_preserve_identity(db,monkeypatch):
    from outreach_v2.db import contact_discovery_items as items
    add_candidate(db,'saved',page='https://saved.business.org/contact')
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    monkeypatch.setattr(discovery,'_public_address',lambda _url:None)
    campaign=discovery.start_campaign(db,scope='A',candidate_limit=1,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    discovery.tick(db,campaign_id=campaign['id'],fetcher=lambda url:(url,('<p>General inquiries: info@saved.business.org</p>' if '/contact' in url else '<p>Homepage.</p>'),False),allow_sqlite=True)
    with db.transaction() as c:
        row=c.execute(select(contact_discovery_findings).where(contact_discovery_findings.c.campaign_id==campaign['id'],contact_discovery_findings.c.email=='info@saved.business.org')).mappings().first()
        c.execute(contact_discovery_findings.update().where(contact_discovery_findings.c.id==row['id']).values(
            review_status='REJECTED',rejection_reason='PURPOSE_REJECTED',purpose_classification='GENERAL_BUSINESS'))
        c.execute(items.update().where(items.c.id==row['item_id']).values(status='PURPOSE_REJECTED'))
    monkeypatch.setattr(discovery,'_discovery_result',lambda *_a,**_k:pytest.fail('must not fetch during saved reprocessing'))
    result=discovery.reprocess_saved_findings(db,campaign['id'])
    assert result=={'processed':1,'persisted':1,'manual':0,'rejected':0,'fetches':0}
    with db.transaction() as c:
        updated=c.execute(select(contact_discovery_findings).where(contact_discovery_findings.c.id==row['id'])).mappings().one()
        assert updated['id']==row['id'] and updated['evidence']==row['evidence'] and updated['source_url']==row['source_url']
        assert updated['contact_id'] and updated['review_status']=='REVALIDATED'
        assert c.scalar(select(func.count()).select_from(contacts).where(contacts.c.email=='info@saved.business.org'))==1
        assert c.scalar(select(items.c.status).where(items.c.id==row['item_id']))=='EMAIL_FOUND'


def test_candidate_suppressed_during_fetch_blocks_persistence(db,monkeypatch):
    add_candidate(db,'changes',page='https://changes.business.org/contact')
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    monkeypatch.setattr(discovery,'_public_address',lambda _url:None)
    campaign=discovery.start_campaign(db,scope='A',candidate_limit=1,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    def suppress_then_fetch(url):
        with db.transaction() as c:c.execute(candidates.update().where(candidates.c.id=='changes').values(suppressed=True))
        return url,'<p>General inquiries: hello@changes.business.org</p>',False
    discovery.tick(db,campaign_id=campaign['id'],fetcher=suppress_then_fetch,allow_sqlite=True)
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(contacts).where(contacts.c.candidate_id=='changes',contacts.c.email.is_not(None)))==0
        assert c.scalar(select(func.count()).select_from(contact_discovery_findings))==0
        assert c.scalar(select(func.count()).select_from(contact_discovery_items).where(contact_discovery_items.c.status=='MANUAL_REVIEW_REQUIRED'))==1


def test_claim_is_idempotent_under_concurrent_workers(db,monkeypatch):
    add_candidate(db,'claim',page='https://claim.business.org/contact')
    monkeypatch.setenv('OUTREACH_CONTACT_DISCOVERY_ENABLED','true')
    campaign=discovery.start_campaign(db,scope='A',candidate_limit=1,concurrency=1,domain_delay_seconds=2,actor='admin@example.edu',allow_sqlite=True)
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims=list(pool.map(lambda _n:discovery._claim(db,campaign['id']),range(8)))
    assert sum(value is not None for value in claims)==1
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(contact_discovery_items).where(
            contact_discovery_items.c.campaign_id==campaign['id'],contact_discovery_items.c.status=='PROCESSING'))==1


@pytest.mark.parametrize(('markup','expected'),[
    ('<html><body><p>Contact us: hello@sample.business.org</p><span hidden>fake@sample.business.org</span></body></html>','hello@sample.business.org'),
    ('<html><body><a href="mailto:info@sample.business.org?subject=Hi">General inquiries</a></body></html>','info@sample.business.org'),
    ('<script type="application/ld+json">{"@type":"Organization","email":"contact@sample.business.org"}</script>','contact@sample.business.org'),
])
def test_deterministic_email_extraction_keeps_exact_evidence(markup,expected):
    extracted,*_=discovery._extract(markup,'https://sample.business.org/contact')
    assert expected in {item['email'] for item in extracted}
    item=next(item for item in extracted if item['email']==expected)
    assert expected.casefold() in item['evidence'].casefold()
