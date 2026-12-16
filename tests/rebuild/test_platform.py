import csv,io,json,zipfile,sqlite3,threading,hashlib,shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import pytest
from sqlalchemy import select,func
from outreach_v2.db import Database,candidates,contacts,invitations,batches,jobs,submissions,deliveries,reports,report_reviews,sessions,worker_runs,now,sources,source_rows,source_memberships,email_templates,events
from outreach_v2.service import list_candidates,preview_generation, batch_by_request_key
from outreach_v2.consent import process
from outreach_v2.template import render,render_template,BULK_SUBJECT,DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
from outreach_v2.migrate import dump,sha
from outreach_v2.worker import tick,claim,research_step,report_step,delivery_step
from outreach_v2.invitation_generation import enqueue as enqueue_invitation_generation, process_one as process_invitation_chunk, progress as invitation_generation_progress, resume as resume_invitation_generation
from outreach_v2.integrations import ConfigurationBlocked,OutcomeUncertain,Engine,verified_form_rows,VerifiedFormResponse,_sheet_row
from outreach_agent.google_forms_integration import parse_sheet_row
from outreach_v2.owner_test_fixtures import OWNER_TEST_FIXTURES

@pytest.fixture
def db(tmp_path):
    import os
    os.environ.setdefault('OUTREACH_RESEARCHER_NAME','Yuxuan Chen')
    os.environ.setdefault('OUTREACH_UNIVERSITY_AFFILIATION','Northeastern University')
    os.environ.setdefault('OUTREACH_REPLY_TO','chen.yuxuan9@northeastern.edu')
    result=Database('sqlite:///'+str(tmp_path/'test.db'));result.initialize();return result

def candidate(db,ident='a',email='yuxuan.chen.1031@outlook.com',website='https://geo-ai-resume.vercel.app',name='GeoAIResume',suppressed=False,fixture=False):
    with db.transaction() as c:
        c.execute(candidates.insert().values(id=ident,kind='company',name=name,website=website,domain=website.split('//')[1],industry='Software',location='Unknown',website_status='VERIFIED',qualification='ELIGIBLE',geography='UNKNOWN',suppressed=suppressed,source='isolated-unit-test',fixture=fixture,created_at=now(),updated_at=now()))
        c.execute(contacts.insert().values(id='contact-'+ident,candidate_id=ident,kind='EMAIL',email=email,source_url=website,evidence=f'For general business inquiries, contact {email} on the verified official website.',verification='OWNER_AUTHORIZED' if fixture else 'VERIFIED',purpose='general business',verified_at=None if fixture else now(),verification_reason='unit-test fresh page verification',authorization_reason='Exact address in first-party evidence; general business purpose.',suppressed=False))
    return ident

def generate(db, selection, key):
    from outreach_v2.invitation_generation import enqueue, process_pending
    enqueue(db, selection, key)
    for _ in range(100):
        state = process_pending(db, max_batches=4, chunk_size=100)
        batch = batch_by_request_key(db, key)
        if not state or state[-1]['status'] not in {'PROCESSING'}:
            return batch
    raise AssertionError('Durable invitation generation did not finish')

def invite(db,ids=['a'],key='stable-request-key-123'):
    selection={'ids':ids};preview=preview_generation(db,selection)
    return generate(db,{**selection,'preview_sha256':preview['preview_sha256']},key)

def reviewed_generate(db,selection,key):
    preview=preview_generation(db,selection)
    return generate(db,{**selection,'preview_sha256':preview['preview_sha256']},key)

def test_durable_invitation_generation_is_chunked_idempotent_and_review_gated(db):
    candidate(db,'generation-a');candidate(db,'generation-b',email='contact@generation-b.org',website='https://generation-b.org',name='Generation B')
    selection={'ids':['generation-a','generation-b']}
    preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},'durable-generation-request-key')
    assert queued['generation_status']=='QUEUED' and queued['total_items']==2
    assert count(db,invitations)==0
    replay=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},'durable-generation-request-key')
    assert replay['batch_id']==queued['batch_id'] and replay['idempotent_replay'] is True
    first=process_invitation_chunk(db,chunk_size=1)
    assert first['status']=='PROCESSING' and first['completed_items']==1
    assert count(db,invitations)==1
    database_url=str(db.engine.url);db.engine.dispose()
    recovered_db=Database(database_url);recovered_db.initialize()
    second=process_invitation_chunk(recovered_db,chunk_size=1)
    assert second['status']=='COMPLETED' and second['invitation_count']==2
    state=invitation_generation_progress(recovered_db,queued['batch_id'])
    assert state['status']=='COMPLETED' and state['review_status']=='PENDING_REVIEW'
    assert state['generated_items']==2 and state['completed_count']==2
    with recovered_db.transaction() as c:
        batch=c.execute(select(batches).where(batches.c.id==queued['batch_id'])).mappings().one()
        assert batch['package'] and batch['pilot_review_status']=='PENDING_REVIEW'
        assert c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==queued['batch_id']))==2


def _assert_interrupted_finalization_recovers_only_from_persisted_invitation_rows(db,monkeypatch):
    from datetime import datetime,timedelta,timezone
    from uuid import uuid4
    from outreach_v2 import invitation_generation
    from outreach_v2.db import invitation_generation_batches,invitation_generation_items
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Yuxuan Chen')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Northeastern University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','chen.yuxuan9@northeastern.edu')
    ident='finalize-recovery-'+uuid4().hex[:10]
    candidate(db,ident)
    selection={'ids':[ident]};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        'finalize-recovery-'+uuid4().hex)
    created=[];original=invitation_generation._invitation_row
    def count_create(*args,**kwargs):
        row=original(*args,**kwargs);created.append(row['id']);return row
    monkeypatch.setattr(invitation_generation,'_invitation_row',count_create)
    monkeypatch.setattr(invitation_generation,'build_package',lambda *args,**kwargs:
        (_ for _ in ()).throw(RuntimeError('simulated process termination during package construction')))
    failed=invitation_generation.process_pending(db,max_batches=1,chunk_size=1)
    assert failed[0]['status']=='RETRY_PENDING'
    database_url=str(db.engine.url);db.engine.dispose()
    restarted_db=Database(database_url);restarted_db.initialize()
    with restarted_db.transaction() as c:
        saved=c.execute(select(invitation_generation_items).where(
            invitation_generation_items.c.batch_id==queued['batch_id'])).mappings().one()
        existing_id=c.scalar(select(invitations.c.id).where(invitations.c.batch_id==queued['batch_id']))
        assert saved['status']=='GENERATED' and saved['invitation_id']==existing_id
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==queued['batch_id']).values(
                status='FINALIZING',next_attempt_at=None,lease_token=None,lease_until=None,
                last_heartbeat_at=(datetime.now(timezone.utc)-timedelta(minutes=10)).isoformat()))
    client,headers=_invitation_api_client(restarted_db,monkeypatch)
    unauthorized=client.post(f"/api/batches/{queued['batch_id']}/recover-finalization",headers=headers,json={})
    assert unauthorized.status_code==422
    with restarted_db.transaction() as c:
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==queued['batch_id']).values(
                lease_token='live-finalizer',lease_until=(datetime.now(timezone.utc)+timedelta(minutes=1)).isoformat()))
    active=client.post(f"/api/batches/{queued['batch_id']}/recover-finalization",headers=headers,
        json={'confirm_finalization_recovery':True})
    assert active.status_code==422 and 'active worker lease' in active.json()['error']
    with restarted_db.transaction() as c:
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==queued['batch_id']).values(
                lease_token=None,lease_until=None))
    recovery=client.post(f"/api/batches/{queued['batch_id']}/recover-finalization",headers=headers,
        json={'confirm_finalization_recovery':True})
    assert recovery.status_code==200,recovery.text
    recovered=recovery.json()
    assert recovered['reused_saved_results'] is True and recovered['invitation_count']==1
    monkeypatch.setattr(invitation_generation,'build_package',__import__('outreach_v2.package',fromlist=['build_package']).build_package)
    result=invitation_generation.process_one(restarted_db,chunk_size=1,batch_id=queued['batch_id'])
    assert result['status']=='COMPLETED' and result['invitation_count']==1
    assert created==[existing_id]
    assert invitation_generation.progress(restarted_db,queued['batch_id'])['review_status']=='PENDING_REVIEW'
    with restarted_db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.batch_id==queued['batch_id']))==1


def test_interrupted_finalization_recovers_only_from_persisted_invitation_rows(db,monkeypatch):
    _assert_interrupted_finalization_recovers_only_from_persisted_invitation_rows(db,monkeypatch)


def test_postgres_interrupted_finalization_recovers_only_from_persisted_rows(isolated_postgres_db,monkeypatch):
    _assert_interrupted_finalization_recovers_only_from_persisted_invitation_rows(isolated_postgres_db,monkeypatch)




def test_durable_invitation_generation_batches_chunk_writes_and_isolates_candidate_render_failure(db,monkeypatch):
    from sqlalchemy import event
    from outreach_v2 import invitation_generation
    from outreach_v2.db import invitation_generation_items
    candidate(db,'generation-bulk-a')
    candidate(db,'generation-bulk-b',email='contact@generation-bulk-b.org',
        website='https://generation-bulk-b.org',name='Generation Bulk B')
    candidate(db,'generation-bulk-c',email='contact@generation-bulk-c.org',
        website='https://generation-bulk-c.org',name='Generation Bulk C')
    selection={'ids':['generation-bulk-a','generation-bulk-b','generation-bulk-c']}
    preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        'generation-bulk-write-request-key')
    original=invitation_generation._invitation_row
    def render_one(connection,row,*args,**kwargs):
        if row['id']=='generation-bulk-b':raise ValueError('fixture render failure')
        return original(connection,row,*args,**kwargs)
    monkeypatch.setattr(invitation_generation,'_invitation_row',render_one)
    calls=[]
    def capture(_conn,_cursor,statement,_params,_context,executemany):
        normalized=statement.lower()
        if (normalized.lstrip().startswith('insert') and 'invitations' in normalized) or (
                normalized.lstrip().startswith('update') and 'invitation_generation_items' in normalized):
            calls.append((normalized.split()[0:3],executemany))
    event.listen(db.engine,'before_cursor_execute',capture)
    try:
        result=process_invitation_chunk(db,chunk_size=3)
    finally:
        event.remove(db.engine,'before_cursor_execute',capture)
    assert result['status']=='COMPLETED_WITH_EXCLUSIONS', result
    assert len(calls)==2 and all(batch for _statement,batch in calls)
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(invitation_generation_items).where(
            invitation_generation_items.c.batch_id==queued['batch_id']))==0
        batch=c.execute(select(batches).where(batches.c.id==queued['batch_id'])).mappings().one()
        assert any('fixture render failure' in item['reasons'][0] for item in json.loads(batch['excluded']))
        assert c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.batch_id==queued['batch_id']))==2


def test_durable_invitation_generation_skips_changed_candidate_snapshot(db):
    candidate(db,'generation-changed')
    selection={'ids':['generation-changed']};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},'generation-stale-snapshot-key')
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='generation-changed').values(name='Changed after review'))
    result=process_invitation_chunk(db,chunk_size=1)
    assert result['status']=='BLOCKED' and count(db,invitations)==0
    assert invitation_generation_progress(db,queued['batch_id'])['status']=='BLOCKED'


def test_dedicated_invitation_worker_is_disabled_by_default_and_processes_one_chunk_when_enabled(db,monkeypatch):
    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2 import invitation_generation
    token='test-invitation-worker-token-'+('x'*32)
    monkeypatch.setenv('OUTREACH_WORKER_TOKEN',token)
    monkeypatch.delenv('OUTREACH_INVITATION_GENERATION_ENABLED',raising=False)
    client=TestClient(create_app(db))
    headers={'Authorization':'Bearer '+token}
    disabled=client.post('/api/internal/invitation-generation-tick',headers=headers,json={})
    assert disabled.status_code==200 and disabled.json()['status']=='DISABLED'
    observed=[]
    monkeypatch.setattr(invitation_generation,'process_pending',lambda database,**kwargs:
        observed.append((database,kwargs)) or [{'batch_id':'batch-exact','status':'PROCESSING'}])
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    db.postgres=True
    @contextmanager
    def lock():yield True
    monkeypatch.setattr(db,'worker_lock',lock)
    result=client.post('/api/internal/invitation-generation-tick',headers=headers,json={})
    assert result.status_code==200 and result.json()['status']=='COMPLETED'
    assert observed==[(db,{'max_batches':4,'chunk_size':250})]
    assert client.post('/api/internal/invitation-generation-tick',headers=headers,json={'batch_id':'unrelated'}).status_code==400


def test_dedicated_invitation_worker_empty_queue_is_successful_and_side_effect_free(db,monkeypatch):
    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    token='test-empty-invitation-worker-token-'+('x'*32)
    monkeypatch.setenv('OUTREACH_WORKER_TOKEN',token)
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    db.postgres=True
    @contextmanager
    def lock():yield True
    monkeypatch.setattr(db,'worker_lock',lock)
    before_invitations=count(db,invitations)
    response=TestClient(create_app(db)).post('/api/internal/invitation-generation-tick',
        headers={'Authorization':'Bearer '+token},json={})
    assert response.status_code==200
    assert response.json()['status']=='COMPLETED'
    assert response.json()['processed_chunks']==0
    assert response.json()['external_provider_calls']==0
    assert response.json()['emails_sent']==0
    assert count(db,invitations)==before_invitations==0
    from outreach_v2.db import invitation_generation_batches
    assert count(db,invitation_generation_batches)==0


def test_admin_batch_list_exposes_durable_generation_failure(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import invitation_generation_batches
    candidate(db,'generation-visible-error')
    selection={'ids':['generation-visible-error']}
    preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        'generation-visible-error-request-key')
    with db.transaction() as c:
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==queued['batch_id']).values(
                status='RETRY_PENDING',error='Chunk transaction rolled back; checkpoint is recoverable'))
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-worker-status-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu',
        'password':'local-only-worker-status-password'})
    assert login.status_code==200 and login.json()['role']=='ADMIN'
    listed=client.get('/api/batches').json()['rows']
    batch=next(row for row in listed if row['id']==queued['batch_id'])
    assert batch['generation_status']=='RETRY_PENDING'
    assert batch['generation_completed']==0 and batch['generation_total']==1
    assert batch['generation_error']=='Chunk transaction rolled back; checkpoint is recoverable'
    progress=client.get(f"/api/batches/{queued['batch_id']}/generation").json()
    assert progress['error']==batch['generation_error']
    assert count(db,invitations)==0


def test_durable_invitation_generation_rolls_back_and_recovers_same_chunk(db,monkeypatch):
    from outreach_v2 import invitation_generation
    from outreach_v2.db import invitation_generation_batches
    candidate(db,'generation-retry')
    selection={'ids':['generation-retry']};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},'generation-retry-key-123')
    original=invitation_generation._invitation_row
    monkeypatch.setattr(invitation_generation,'_invitation_row',lambda *args,**kwargs:(_ for _ in ()).throw(RuntimeError('local renderer crash')))
    result=invitation_generation.process_pending(db,max_batches=1,chunk_size=1)
    assert result[0]['status']=='RETRY_PENDING' and count(db,invitations)==0
    with db.transaction() as c:
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==queued['batch_id']).values(next_attempt_at=now()))
    monkeypatch.setattr(invitation_generation,'_invitation_row',original)
    recovered=process_invitation_chunk(db,chunk_size=1)
    assert recovered['status']=='COMPLETED' and recovered['invitation_count']==1
    assert count(db,invitations)==1


def test_durable_invitation_generation_bounds_ambiguous_chunk_retries(db,monkeypatch):
    from outreach_v2 import invitation_generation
    from outreach_v2.db import invitation_generation_batches
    candidate(db,'generation-blocked')
    selection={'ids':['generation-blocked']};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},'generation-bounded-retry-key')
    monkeypatch.setattr(invitation_generation,'_invitation_row',lambda *args,**kwargs:(_ for _ in ()).throw(RuntimeError('render interrupted')))
    result=None
    for _ in range(8):
        result=invitation_generation.process_pending(db,max_batches=1,chunk_size=1)
        with db.transaction() as c:
            c.execute(invitation_generation_batches.update().where(
                invitation_generation_batches.c.batch_id==queued['batch_id']).values(next_attempt_at=now()))
    assert result[0]['status']=='BLOCKED' and count(db,invitations)==0
    state=invitation_generation_progress(db,queued['batch_id'])
    assert state['status']=='BLOCKED' and state['completed_items']==0


def test_manual_batch_recovery_reuses_checkpoint_without_duplicate_invitations(db):
    from outreach_v2.db import invitation_generation_batches
    candidate(db,'generation-resume-a');candidate(db,'generation-resume-b',email='contact@generation-resume-b.org',website='https://generation-resume-b.org',name='Generation Resume B')
    selection={'ids':['generation-resume-a','generation-resume-b']};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},'generation-manual-recovery-key')
    first=process_invitation_chunk(db,chunk_size=1)
    assert first['status']=='PROCESSING' and count(db,invitations)==1
    with db.transaction() as c:
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==queued['batch_id']).values(status='BLOCKED'))
    resumed=resume_invitation_generation(db,queued['batch_id'])
    assert resumed['status']=='RETRY_PENDING' and resumed['completed_items']==1
    result=process_invitation_chunk(db,chunk_size=1)
    assert result['status']=='COMPLETED' and count(db,invitations)==2
    with db.transaction() as c:
        generated=c.execute(select(invitations).where(invitations.c.batch_id==queued['batch_id'])).mappings().first()
    assert generated['body'].startswith('Hi there,')
    assert generated['subject']=='Invitation to participate in a study on AI search visibility'
    assert 'Yuxuan Chen' in generated['body'] and 'Northeastern University' in generated['body']
    assert generated['reference'] in generated['body'] and 'Click here' in generated['body']
    assert generated['form_url'].endswith('='+generated['reference'])

def response(db,interest='YES',authorization='YES',id='a',email=None):
    with db.transaction() as c:r=c.execute(select(invitations).where(invitations.c.candidate_id==id)).mappings().one()
    return {'Timestamp':'10/27/2026 22:30:00','Invitation Reference':r['reference'],'Business Name':r['company_name'],'Business Website':r['website'],
      'Is your company interested in participating in this research?':interest,
      'Does your company authorize our research team to conduct the research described above?':authorization,
      'Full Name of the Authorized Company Representative':'Yuxuan Chen','Job Title of the Authorized Company Representative':'Owner',
      'Business Email Address of the Authorized Company Representative':email or r['recipient'],
      'Do you confirm that you are authorized to provide this permission on behalf of your business?':'Yes'}

def verified_form(row):
    return {'provider':'GOOGLE_FORMS_VERIFIED',
        'email':row['Business Email Address of the Authorized Company Representative'],
        'response_id':'verified-'+sha(dump(row))[:16],'email_collection_type':'VERIFIED'}

def count(db,table):
    with db.transaction() as c:return c.scalar(select(func.count()).select_from(table))

def evidence_site(base, name):
    pages={
      base: f'''<html><head><title>{name}</title></head><body>
      <p>Opened in 2003, {name} offers books on literary fiction, art, history, science, and books for young readers.</p>
      <p>Missed readings can be watched on YouTube.</p><a href="https://www.youtube.com/@192Books/streams">YouTube</a>
      <a href="{base.rstrip('/')}/upcoming-events/">Events</a><a href="{base.rstrip('/')}/staff-picks/">Staff Picks</a>
      <a href="{base.rstrip('/')}/personal-library/">Personal Library</a></body></html>''',
      base.rstrip('/')+'/upcoming-events/': '''<html><head><title>EVENTS</title></head><body>
      <p>Archived recordings of readings are available on Youtube.</p><a href="https://paulacoopergallery-studio.com/posts">Youtube</a>
      <h2>Wednesday, September 16, 6pm | Pamela Hanson: The 90s</h2>
      <p>Pamela Hanson presents a book of photographs from fashion editorials and candid moments.</p></body></html>''',
      base.rstrip('/')+'/staff-picks/': '''<html><head><title>STAFF PICKS</title></head><body>
      <p>Fall 2026—Books We Are Reading, Have Read, Recommend, or Want You to Read.</p>
      <p>Staff picks are available for purchase in our store and online. Terrence’s Pick The Recognitions by William Gaddis.</p></body></html>''',
      base.rstrip('/')+'/personal-library/': '''<html><head><title>PERSONAL LIBRARY</title></head><body>
      <p>Our booksellers prepare custom library lists of art and literary books for homes, offices, and businesses.</p></body></html>'''
    }
    pages[base.rstrip('/')]=pages[base]
    return pages






def test_company_participation_status_uses_consent_and_send_evidence_not_batch_lifecycle(db):
    from outreach_v2.service import detail, invitation_history_reconciliation, primary_status_expression, refresh_contact_eligibility_projection
    candidate(db,'participation-pending','pending@participation.org','https://pending.participation.org','Pending')
    candidate(db,'participation-draft','draft@participation.org','https://draft.participation.org','Draft')
    candidate(db,'participation-exported','exported@participation.org','https://exported.participation.org','Exported')
    candidate(db,'participation-discarded','discarded@participation.org','https://discarded.participation.org','Discarded')
    candidate(db,'participation-legacy-sent','legacy@participation.org','https://legacy.participation.org','Legacy SENT')
    candidate(db,'participation-invited','invited@participation.org','https://invited.participation.org','Invited')
    candidate(db,'participation-accepted','accepted@participation.org','https://accepted.participation.org','Accepted')
    candidate(db,'participation-rejected','rejected@participation.org','https://rejected.participation.org','Rejected')
    candidate(db,'participation-no-contact','nocontact@participation.org','https://nocontact.participation.org','No Contact')
    draft=invite(db,['participation-draft'],'participation-draft-key')
    exported=invite(db,['participation-exported'],'participation-exported-key')
    discarded=invite(db,['participation-discarded'],'participation-discarded-key')
    legacy_sent=invite(db,['participation-legacy-sent'],'participation-legacy-sent-key')
    sent=invite(db,['participation-invited'],'participation-invited-key')
    accepted=invite(db,['participation-accepted'],'participation-accepted-key')
    rejected=invite(db,['participation-rejected'],'participation-rejected-key')
    with db.transaction() as c:
        c.execute(contacts.delete().where(contacts.c.candidate_id=='participation-no-contact'))
        # The installed deletion trigger queues this candidate for projection refresh.
        for batch_id in (draft['id'],discarded['id']):
            c.execute(batches.update().where(batches.c.id==batch_id).values(
                discarded_at=now(),discarded_by='admin@example.org'))
        c.execute(batches.update().where(batches.c.id==exported['id']).values(
            pilot_review_status='APPROVED'))
        sent_inv=c.execute(select(invitations).where(invitations.c.batch_id==sent['id'])).mappings().one()
        c.execute(invitations.update().where(invitations.c.id==sent_inv['id']).values(
            send_status='MANUALLY_CONFIRMED_SENT',manual_sent_at=now(),manual_sent_by='admin@example.org'))
        legacy_inv=c.execute(select(invitations).where(invitations.c.batch_id==legacy_sent['id'])).mappings().one()
        c.execute(invitations.update().where(invitations.c.id==legacy_inv['id']).values(send_status='SENT'))
        for created,decision,status in ((accepted,('YES','YES'),'AUTHORIZED'),(rejected,('NO','YES'),'DECLINED')):
            inv=c.execute(select(invitations).where(invitations.c.batch_id==created['id'])).mappings().one()
            c.execute(invitations.update().where(invitations.c.id==inv['id']).values(consent_status=status))
            c.execute(submissions.insert().values(id='submission-'+inv['id'],invitation_id=inv['id'],
                reference=inv['reference'],interest=decision[0],authorization=decision[1],
                representative_name='Test Respondent',representative_role='Authorized representative',
                representative_email='respondent@example.org',submitted_at=now(),received_at=now(),
                identity_provider='GOOGLE_FORMS_VERIFIED',identity_verified_email='respondent@example.org',
                identity_reference='verified-form-response',status=status,reason='test evidence'))
        assert c.scalar(select(primary_status_expression()).where(candidates.c.id=='participation-accepted'))=='ACCEPTED'
        assert c.scalar(select(primary_status_expression()).where(candidates.c.id=='participation-rejected'))=='REJECTED'
        # Contact changes cannot erase stronger consent/participation states.
        c.execute(contacts.delete().where(contacts.c.candidate_id.in_(
            ['participation-accepted','participation-rejected'])))
        c.execute(contacts.delete().where(contacts.c.candidate_id=='participation-no-contact'))
        refresh_contact_eligibility_projection(c)
        assert c.scalar(select(primary_status_expression()).where(candidates.c.id=='participation-no-contact'))=='NO_CONTACT'
        # A newly found first-party contact makes a previously No Contact business Pending.
        c.execute(contacts.insert().values(id='contact-participation-no-contact',
            candidate_id='participation-no-contact',kind='EMAIL',email='nocontact@participation.org',
            source_url='https://nocontact.participation.org',
            evidence='For general business inquiries contact nocontact@participation.org.',
            verification='UNKNOWN',purpose='general business inquiries',suppressed=False))
    rows=list_candidates(db,{},1,100)
    by_id={row['id']:row for row in rows['rows']}
    assert {key:by_id['participation-'+key]['primary_status'] for key in
        ('pending','draft','exported','discarded','legacy-sent','invited','accepted','rejected','no-contact')}=={
            'pending':'PENDING','draft':'PENDING','exported':'PENDING','discarded':'PENDING','legacy-sent':'PENDING','invited':'INVITED',
            'accepted':'ACCEPTED','rejected':'REJECTED','no-contact':'PENDING'}
    assert by_id['participation-accepted']['contact_readiness']=='MISSING_OR_UNAUTHORIZED'
    assert by_id['participation-rejected']['contact_readiness']=='MISSING_OR_UNAUTHORIZED'
    assert by_id['participation-draft']['eligible'] is True
    assert by_id['participation-discarded']['eligible'] is True
    assert not ({'lifecycle_status','status_label','send_status'} & set(by_id['participation-discarded']['invitation']))
    assert list_candidates(db,{'primary_status':'REJECTED'})['total']==1
    assert list_candidates(db,{'primary_status':'ACCEPTED'})['total']==1
    assert detail(db,'participation-discarded')['primary_status']=='PENDING'
    assert 'INVITATION_DISCARDED' not in detail(db,'participation-discarded')
    lifecycle=invitation_history_reconciliation(db)
    assert lifecycle['invitation_records']['INVITATION_DISCARDED']==2
    assert 'INVITATION_EXPORTED' not in lifecycle['invitation_records']


def test_unverified_yes_yes_does_not_count_as_accepted(db):
    candidate(db,'participation-unverified','unverified@participation.org',
        'https://unverified.participation.org','Unverified')
    created=invite(db,['participation-unverified'],'participation-unverified-key')
    with db.transaction() as c:
        inv=c.execute(select(invitations).where(invitations.c.batch_id==created['id'])).mappings().one()
        c.execute(invitations.update().where(invitations.c.id==inv['id']).values(consent_status='AUTHORIZED'))
        c.execute(submissions.insert().values(id='submission-unverified-yes',invitation_id=inv['id'],
            reference=inv['reference'],interest='YES',authorization='YES',status='AUTHORIZED',
            identity_provider='SELF_REPORTED',identity_verified_email='respondent@example.org',
            identity_reference='untrusted-form-value'))
    assert list_candidates(db,{'q':'Unverified'})['rows'][0]['primary_status']=='PENDING'

def test_two_recipient_package_and_exact_binding(db):
    candidate(db);candidate(db,'b','contact@secondbusiness.org','https://secondbusiness.org/','Second Company')
    batch=invite(db,['a','b']);z=zipfile.ZipFile(io.BytesIO(batch['package']))
    assert z.testzip() is None
    assert {'Invitation_Template.docx','Part_01.xlsx','manifest.json','READ-ME.txt'}==set(z.namelist())
    from openpyxl import load_workbook
    workbook=load_workbook(io.BytesIO(z.read('Part_01.xlsx')),read_only=True)
    data=list(workbook.active.iter_rows(values_only=True));headers=data[0]
    rows=[dict(zip(headers,row)) for row in data[1:]]
    assert [r['Email Address'] for r in rows]==['yuxuan.chen.1031@outlook.com','contact@secondbusiness.org']
    assert len({r['questionnaire_url'] for r in rows})==2
    assert set(headers)=={'Email Address','questionnaire_url','body_paragraph_01','body_paragraph_02','body_paragraph_03','body_paragraph_04','body_paragraph_05','body_paragraph_06'}
    assert all('Click here' in '\n'.join(str(v) for v in row.values()) for row in rows)
    assert all(row['questionnaire_url'].startswith('https://') for row in rows)
    for row in rows:
        assert row['Email Address'] in {'yuxuan.chen.1031@outlook.com','contact@secondbusiness.org'}
        merged_body='\n'.join(str(value) for key,value in row.items() if key.startswith('body_paragraph_'))
        assert 'Invitation reference:' in merged_body and 'Click here' in merged_body
        assert row['questionnaire_url'] not in merged_body
    xml=zipfile.ZipFile(io.BytesIO(z.read('Invitation_Template.docx'))).read('word/document.xml').decode()
    import re
    assert 'HYPERLINK' in xml and 'MERGEFIELD questionnaire_url' in xml
    assert all(name not in headers for name in ('reply_to','sender_name','sender_email','recipient_email','email_body','email_subject','bulk_subject','company_name','invitation_id','company_id'))
    assert 'invitation_reference' not in headers
    with db.transaction() as c:
        saved=c.execute(select(invitations).order_by(invitations.c.candidate_id)).mappings().all()
        assert [json.loads(x['authority'])['method'] for x in saved]==[
            'PUBLIC_FIRST_PARTY_EVIDENCE','PUBLIC_FIRST_PARTY_EVIDENCE']
        assert [x['website'] for x in saved]==['https://geo-ai-resume.vercel.app','https://secondbusiness.org/']
    assert batch['send_status']=='UNVERIFIED'
    assert invite(db,['a','b'])['package']==batch['package']
    assert count(db,invitations)==2


def test_select_all_filtered_not_page_limited(db):
    for i in range(3):candidate(db,str(i))
    data=list_candidates(db,{'q':'GeoAI'},1,1)
    assert len(data['rows'])==1 and data['eligible_matching']==3
    result=reviewed_generate(db,{'all_matching':True,'filters':{'q':'GeoAI'}},'select-all-request-123')
    # all three were considered, two duplicate email addresses were excluded.
    assert len(json.loads(result['excluded']))==2

@pytest.mark.parametrize('interest,authorization',[('YES','NO'),('NO','YES'),('NO','NO'),('YES','')])
def test_negative_consent_never_starts(db,interest,authorization):
    candidate(db);invite(db);process(db,response(db,interest,authorization));assert count(db,jobs)==0

def test_unknown_reference_blocks_and_removed_scope_fields_are_optional(db):
    candidate(db);invite(db);row=response(db);row['Invitation Reference']='GEO-INVALID'
    assert process(db,row)=='BLOCKED_REFERENCE';assert count(db,jobs)==0
    row=response(db);row.pop('Business Name');row.pop('Business Website')
    assert process(db,row,verified_identity=verified_form(row))=='AUTHORIZED';assert count(db,jobs)==1

def test_ordinary_scope_is_resolved_from_invitation_not_self_reported_fields(db):
    candidate(db);invite(db);row=response(db)
    row['Business Name']='An unrelated self-reported name';row['Business Website']='https://other.example'
    assert process(db,row,verified_identity=verified_form(row))=='AUTHORIZED';assert count(db,jobs)==1

def test_historical_reference_does_not_authorize_clean_invitation(db):
    candidate(db);invite(db);row=response(db);row['Invitation Reference']='historical-response-reference'
    assert process(db,row)=='BLOCKED_REFERENCE';assert count(db,jobs)==0

def test_owner_consent_is_automatic_and_duplicate_safe(db):
    candidate(db);invite(db);row=response(db)
    assert process(db,row,verified_identity=verified_form(row))=='AUTHORIZED';assert count(db,jobs)==1
    assert process(db,row,verified_identity=verified_form(row))=='DUPLICATE';row['Timestamp']='10/27/2026 22:31:00'
    assert process(db,row,verified_identity=verified_form(row))=='DUPLICATE_CONSENT';assert count(db,jobs)==1

def test_fresh_owner_binding_preserves_distinct_verified_google_and_invitation_accounts(db):
    from outreach_v2.consent import record_owner_identity_binding
    from outreach_v2.db import events
    from outreach_v2.migrate import parse
    from outreach_v2.db import now
    candidate_id='geo-e2e-rerun-20261105-neu-owner'
    invitation_id='inv-e2e-rerun-20261105-neu-owner'
    reference='GEO-5C95D39DB2AB9BAFA950C7BA99FEE206'
    website='https://geo-ai-resume.vercel.app/'
    recipient='yuxuan.chen.1031@outlook.com'
    respondent='yuxuan.chen.1031@gmail.com'
    stamp=now()
    with db.transaction() as c:
        c.execute(candidates.insert().values(id=candidate_id,kind='company',name='GeoAIResume owner test',website=website,
            domain='geo-ai-resume.vercel.app',suppressed=False,fixture=True,created_at=stamp,updated_at=stamp))
        c.execute(batches.insert().values(id='fresh-test-batch',request_key='fresh-test-invitation-key-001',selection_hash='fresh-selection-hash'))
        authority={'method':'OWNER_BINDING','website':website,'recipient':recipient,'representative':recipient}
        c.execute(invitations.insert().values(id=invitation_id,candidate_id=candidate_id,batch_id='fresh-test-batch',
            reference=reference,recipient=recipient,website=website,company_name='GeoAIResume owner test',
            consent_status='NOT_RECEIVED',authority=dump(authority)))
    assert record_owner_identity_binding(db,invitation_id,respondent,'chen.yuxuan9@northeastern.edu')=='RECORDED'
    assert record_owner_identity_binding(db,invitation_id,respondent,'chen.yuxuan9@northeastern.edu')=='ALREADY_RECORDED'
    row={'Timestamp':'11/05/2026 20:16:00','Invitation Reference':reference,
        'Is your company interested in participating in this research?':'Yes',
        'Does your company authorize our research team to conduct the research described above?':'Yes',
        'Full Name of the Authorized Company Representative':'Yuxuan Chen',
        'Job Title of the Authorized Company Representative':'CTO',
        'Business Email Address of the Authorized Company Representative':respondent,
        'Do you confirm that you are authorized to provide this permission on behalf of your business?':'Yes'}
    identity={'provider':'GOOGLE_FORMS_VERIFIED','email':respondent,'response_id':'forms-response-real-1','email_collection_type':'VERIFIED'}
    assert process(db,row,verified_identity=identity)=='AUTHORIZED'
    assert process(db,row,verified_identity=identity)=='DUPLICATE'
    with db.transaction() as c:
        inv=c.execute(select(invitations).where(invitations.c.id==invitation_id)).mappings().one()
        sub=c.execute(select(submissions).where(submissions.c.invitation_id==invitation_id)).mappings().one()
        event_rows=c.execute(select(events).where(events.c.entity_id==invitation_id)).mappings().all()
    binding=parse(inv['authority'])['owner_identity_binding']
    assert inv['recipient']==recipient and inv['consent_status']=='AUTHORIZED'
    assert sub['representative_email']==respondent
    assert sub['identity_verified_email']==respondent and sub['identity_reference']=='forms-response-real-1'
    assert binding['verified_respondent_email']==respondent and binding['invitation_recipient']==recipient
    assert binding['website']==website and binding['authorization']=='EXPLICIT_OWNER_CONTROLLED_STAGING_BINDING'
    audit=[parse(e['detail']) for e in event_rows if e['event']=='AUTHORIZED']
    assert audit and audit[-1]['verified_respondent_email']==respondent and audit[-1]['invitation_recipient']==recipient
    assert count(db,jobs)==1


@pytest.mark.parametrize(('ident','website','recipient','respondent'),[
    ('simulated-company-one','https://one.example/','contact@one.org','owner-one@gmail.com'),
    ('simulated-company-two','https://two.example/','contact@two.org','owner-two@gmail.com'),
])
def test_generic_admin_identity_binding_authorizes_two_distinct_company_scopes(db,ident,website,recipient,respondent):
    from outreach_v2.consent import record_owner_identity_binding
    from outreach_v2.migrate import parse
    candidate(db,ident=ident,email=recipient,website=website,name=ident,fixture=False)
    invite(db,ids=[ident],key='invitation-'+ident)
    with db.transaction() as c:
        invitation=c.execute(select(invitations).where(invitations.c.candidate_id==ident)).mappings().one()
    assert record_owner_identity_binding(db,invitation['id'],respondent,'admin@example.edu')=='RECORDED'
    row=response(db,id=ident)
    verified={'provider':'GOOGLE_FORMS_VERIFIED','email':respondent,
        'response_id':'forms-'+ident,'email_collection_type':'VERIFIED'}
    assert process(db,row,verified_identity=verified)=='AUTHORIZED'
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.id==invitation['id'])).mappings().one()
        submission=c.execute(select(submissions).where(submissions.c.invitation_id==invitation['id'])).mappings().one()
    binding=parse(saved['authority'])['owner_identity_binding']
    assert saved['consent_status']=='AUTHORIZED'
    assert saved['website']==website and saved['recipient']==recipient
    assert submission['identity_verified_email']==respondent
    assert binding['verified_respondent_email']==respondent and binding['website']==website

def test_exact_response_tick_processes_only_selected_google_forms_response(db,monkeypatch):
    from outreach_v2.integrations import VerifiedFormResponse
    from outreach_v2.worker import tick
    selected={'Invitation Reference':'GEO-selected','Timestamp':'11/05/2026 20:16:00'}
    unrelated={'Invitation Reference':'GEO-unrelated','Timestamp':'11/05/2026 20:17:00'}
    class SheetsFixture:
        def read(self,*,response_id=None,response_reference=None):
            assert response_id is None and response_reference=='GEO-selected'
            return [VerifiedFormResponse(selected,{'response_id':'response-selected'}),
                    VerifiedFormResponse(unrelated,{'response_id':'response-unrelated'})]
    processed=[]
    monkeypatch.setattr('outreach_v2.worker.process',lambda _db,row,verified_identity=None:processed.append((row['Invitation Reference'],verified_identity['response_id'])))
    result=tick(db,sheets=SheetsFixture(),response_reference='GEO-selected',max_jobs=0)
    assert result['processed_stages']==0
    assert processed==[('GEO-selected','response-selected')]

def test_duplicate_legacy_blocked_scope_does_not_revalidate_without_verified_identity_and_ordinary_mismatch_stays_blocked(db):
    candidate(db,ident='geoairesume-owner-test-v1',name='GeoAIResume',fixture=True)
    invite(db,['geoairesume-owner-test-v1'],key='geoairesume-recovery-test-key')
    ref='GEO-A67A912BDB53E20447BD1E323C935738'
    row=response(db,id='geoairesume-owner-test-v1');row['Invitation Reference']=ref
    row['Business Name']='GeoAIResume'
    with db.transaction() as c:
        inv=c.execute(select(invitations).where(invitations.c.candidate_id=='geoairesume-owner-test-v1')).mappings().one()
        c.execute(invitations.update().where(invitations.c.id==inv['id']).values(reference=ref,company_name='GeoAIResume controlled test website',consent_status='BLOCKED_SCOPE'))
        ident='submission-'+sha(dump({'answers':row,'verified_identity':{}}))
        c.execute(submissions.insert().values(id=ident,invitation_id=inv['id'],reference=ref,interest='YES',authorization='YES',
            representative_name='Yuxuan Chen',representative_role='Owner',representative_email=inv['recipient'],submitted_at=row['Timestamp'],
            received_at=now(),identity_provider=None,identity_verified_email=None,identity_reference=None,status='BLOCKED_SCOPE',
            reason='Declared business identity or website differs from the invitation',raw=dump({'answers':row,'verified_identity':{}})))
    assert process(db,row)=='DUPLICATE'
    assert process(db,row)=='DUPLICATE'
    with db.transaction() as c:
        saved=c.execute(select(submissions).where(submissions.c.id==ident)).mappings().one()
        invitation=c.execute(select(invitations).where(invitations.c.reference==ref)).mappings().one()
        assert saved['status']=='BLOCKED_SCOPE' and json.loads(saved['raw'])['answers']==row
        assert invitation['consent_status']=='BLOCKED_SCOPE'
        assert c.scalar(select(jobs.c.id).where(jobs.c.invitation_id==invitation['id'])) is None

    candidate(db,ident='ordinary-company',email='owner@ordinary.org',website='https://ordinary.example',name='Ordinary Company',fixture=False)
    invite(db,['ordinary-company'],key='ordinary-mismatch-test-key')
    ordinary=response(db,id='ordinary-company');ordinary['Business Name']='Ordinary Co';ordinary['Business Website']='https://unrelated.example'
    # Respondent-entered scope labels are ignored; this non-fixture still cannot
    # authorize from a self-reported business email without verified identity.
    assert process(db,ordinary)=='BLOCKED_IDENTITY'
    with db.transaction() as c:
        assert c.scalar(select(jobs.c.id).where(jobs.c.invitation_id==invitations.c.id).where(invitations.c.candidate_id=='ordinary-company')) is None

def test_withdrawn_candidate_cannot_create_research_job(db):
    candidate(db);invite(db)
    with db.transaction() as c:c.execute(candidates.update().values(suppressed=True))
    assert process(db,response(db))=='WITHDRAWN';assert count(db,jobs)==0

def test_foreign_representative_does_not_redirect_report(db):
    candidate(db);invite(db);row=response(db,email='someone@other.org')
    assert process(db,row)=='BLOCKED_IDENTITY';assert count(db,jobs)==0
    with db.transaction() as c:assert c.scalar(select(invitations.c.recipient))=='yuxuan.chen.1031@outlook.com'

def test_real_company_requires_google_verified_invited_mailbox(db):
    candidate(db,ident='real',email='research@company.org',website='https://company.example',name='Example Company',fixture=False)
    invite(db,['real'],key='real-invite-key-12345')
    row=response(db,id='real',email='research@company.org')
    assert process(db,row)=='BLOCKED_IDENTITY'
    assert count(db,jobs)==0
    identity={'provider':'GOOGLE_FORMS_VERIFIED','email':'research@company.org','response_id':'forms-response-1','email_collection_type':'VERIFIED'}
    assert process(db,row,verified_identity=identity)=='AUTHORIZED'
    assert count(db,jobs)==1
    with db.transaction() as c:
        sub=c.execute(select(submissions).where(submissions.c.identity_reference=='forms-response-1')).mappings().one()
        assert sub['identity_provider']=='GOOGLE_FORMS_VERIFIED' and sub['identity_verified_email']=='research@company.org'

@pytest.mark.parametrize('email',[None,'someone@company.org','research@other.org'])
def test_real_company_verified_identity_must_match_invited_recipient(db,email):
    candidate(db,ident='real',email='research@company.org',website='https://company.example',name='Example Company',fixture=False)
    invite(db,['real'],key='real-invite-key-12345')
    row=response(db,id='real',email='research@company.org')
    identity={'provider':'GOOGLE_FORMS_VERIFIED','email':email or '','response_id':'forms-response-1','email_collection_type':'VERIFIED'}
    assert process(db,row,verified_identity=identity)=='BLOCKED_IDENTITY'
    assert count(db,jobs)==0

def test_google_forms_verified_rows_require_verified_collection_and_match_sheet_contract():
    from outreach_v2.consent import REQUIRED_HEADERS
    form={'settings':{'emailCollectionType':'VERIFIED'},'items':[{'title':h,'questionItem':{'question':{'questionId':str(i)}}} for i,h in enumerate(sorted(REQUIRED_HEADERS-{'Timestamp'}))]}
    row={'responseId':'r1','respondentEmail':'research@company.org','lastSubmittedTime':'2026-10-28T06:00:00Z',
         'answers':{str(i):{'textAnswers':{'answers':[{'value':'GEO-1'}]}} for i,_ in enumerate(sorted(REQUIRED_HEADERS-{'Timestamp'}))}}
    historical=row|{'responseId':'old','lastSubmittedTime':'2026-10-27T22:15:44Z'}
    result=verified_form_rows(form,[historical,row],list(REQUIRED_HEADERS))
    assert len(result)==1 and isinstance(result[0],VerifiedFormResponse)
    assert result[0].identity['email']=='research@company.org'
    assert result[0].answers['Invitation Reference']=='GEO-1'
    form['settings']['emailCollectionType']='RESPONDER_INPUT'
    with pytest.raises(ConfigurationBlocked,match='VERIFIED'):verified_form_rows(form,[row],list(REQUIRED_HEADERS))

def test_current_single_authorization_form_rows_keep_explicit_identity():
    from outreach_v2.consent import CURRENT_FORM_HEADERS
    form={'settings':{'emailCollectionType':'VERIFIED'},'items':[{'title':h,'questionItem':{'question':{'questionId':str(i)}}}
        for i,h in enumerate(sorted(CURRENT_FORM_HEADERS-{'Timestamp'}))]}
    titles=sorted(CURRENT_FORM_HEADERS-{'Timestamp'})
    response_row={'responseId':'current-r1','respondentEmail':'owner@example.org','lastSubmittedTime':'2026-12-04T18:00:00Z',
        'answers':{str(i):{'textAnswers':{'answers':[{'value':('GEO-1' if title=='Invitation Reference' else
            'Yes' if title=='Does your company authorize our research team to conduct the research described above?' else
            'owner@example.org' if title=='Your business email address' else 'Owner' if title=='Your job title' else 'Owner Name')} ]}}
            for i,title in enumerate(titles)}}
    result=verified_form_rows(form,[response_row],list(CURRENT_FORM_HEADERS))
    assert len(result)==1 and result[0].identity['email']=='owner@example.org'
    parsed=parse_sheet_row(result[0].answers)
    assert parsed.research_interest=='NOT_ASKED' and parsed.research_authorization=='YES'

def test_current_form_recovery_preserves_nonblank_historical_interest():
    from outreach_v2.consent import CURRENT_FORM_HEADERS
    auth='Does your company authorize our research team to conduct the research described above?'
    form={'settings':{'emailCollectionType':'VERIFIED'},'items':[{'title':h,'questionItem':{'question':{'questionId':str(i)}}}
        for i,h in enumerate(sorted(CURRENT_FORM_HEADERS-{'Timestamp'}))]}
    titles=sorted(CURRENT_FORM_HEADERS-{'Timestamp'})
    stamp='2026-12-04T18:00:00Z'
    response_row={'responseId':'historical-r1','respondentEmail':'owner@example.org','lastSubmittedTime':stamp,
        'answers':{str(i):{'textAnswers':{'answers':[{'value':('GEO-1' if title=='Invitation Reference' else 'Yes' if title==auth else 'Owner')} ]}}
            for i,title in enumerate(titles)}}
    sheet=[{'Timestamp':stamp,'Is your company interested in participating in this research?':'No'}]
    result=verified_form_rows(form,[response_row],list(CURRENT_FORM_HEADERS)+['Is your company interested in participating in this research?'],sheet_rows=sheet)
    assert parse_sheet_row(result[0].answers).research_interest=='NO'

@pytest.mark.parametrize('authorization,expected', [('Yes','AUTHORIZED'),('No','DECLINED'),('','BLOCKED_CONSENT'),('Maybe','BLOCKED_CONSENT')])
def test_current_authorization_alone_controls_consent_without_synthesized_interest(db,authorization,expected):
    from outreach_agent.google_forms_integration import CURRENT_AUTHORIZATION_HEADER
    from outreach_v2.service import primary_status_expression
    candidate(db,'single-auth',email='owner@single-auth.org',website='https://single-auth.org',name='Single Auth')
    created=invite(db,['single-auth'],key='single-authorization-form-test-key')
    with db.transaction() as c:inv=c.execute(select(invitations).where(invitations.c.batch_id==created['id'])).mappings().one()
    row={'Timestamp':'2026-12-04T18:00:00Z','Invitation Reference':inv['reference'],CURRENT_AUTHORIZATION_HEADER:authorization,
        'Your full name':'Owner Name','Your job title':'Owner','Your business email address':inv['recipient']}
    identity={'provider':'GOOGLE_FORMS_VERIFIED','email':inv['recipient'],'response_id':'single-auth-response-'+(authorization or 'missing'),
        'email_collection_type':'VERIFIED'}
    assert parse_sheet_row(row).research_interest=='NOT_ASKED'
    assert process(db,row,verified_identity=identity)==expected
    assert count(db,jobs)==(1 if authorization=='Yes' else 0)
    with db.transaction() as c:
        saved=c.execute(select(submissions).where(submissions.c.reference==inv['reference'])).mappings().one()
        assert saved['interest']=='NOT_ASKED'
        assert c.scalar(select(primary_status_expression()).where(candidates.c.id=='single-auth'))==(
            'ACCEPTED' if authorization=='Yes' else 'REJECTED' if authorization=='No' else 'PENDING')

def test_current_google_form_yes_no_rows_preserve_decline_and_authorization_safeguards(db):
    from outreach_agent.google_forms_integration import CURRENT_INTEREST_HEADER
    no={'Timestamp':'2026-10-28T06:00:00Z',CURRENT_INTEREST_HEADER:'No, I do not wish to participate.'}
    parsed=parse_sheet_row(no)
    assert parsed.research_interest=='NO' and parsed.research_authorization=='NOT_ASKED'
    assert process(db,no)=='DECLINED_UNMATCHED'
    yes={'Timestamp':'2026-10-28T06:01:00Z','Invitation Reference':'UNKNOWN-REF',
         CURRENT_INTEREST_HEADER:'Yes, I agree to participate.','Your full name':'A Person',
         'Your job title':'Owner','Your business email address':'person@example.org'}
    assert process(db,yes)=='BLOCKED_REFERENCE'
    # A known invitation with a new-form YES is recorded, but cannot authorize a job.
    candidate(db,'current-form-yes');invite(db,['current-form-yes'],key='current-form-yes-key-12345')
    with db.transaction() as c:inv=c.execute(select(invitations).where(invitations.c.candidate_id=='current-form-yes')).mappings().one()
    yes['Invitation Reference']=inv['reference'];yes['Timestamp']='2026-10-28T06:02:00Z'
    assert process(db,yes)=='BLOCKED_CONSENT'
    assert count(db,jobs)==0

def test_sheet_aliases_and_duplicate_headers_are_canonical_and_fail_closed():
    row=_sheet_row(
        ['Your Role / Position','Job Title of the Authorized Company Representative',
         'Business Name','Business Name',
         'Do you confirm that you are authorized to provide this permission on behalf of your business?',
         'Do you confirm that you are authorized to provide this permission on behalf of your business?'],
        ['Founder','','GeoAIResume','','Yes',''])
    parsed=parse_sheet_row(row)
    assert parsed.representative_role=='Founder'
    assert row['Business Name']=='GeoAIResume'
    assert row['Do you confirm that you are authorized to provide this permission on behalf of your business?']=='Yes'
    conflict=_sheet_row(['Business Name','Business Name'],['GeoAIResume','Other Company'])
    assert conflict['Business Name']==''

def test_existing_sqlite_schema_gets_additive_identity_migration(tmp_path):
    path=tmp_path/'prior.db'
    with sqlite3.connect(path) as c:
        c.execute('create table submissions (id text primary key, invitation_id text, reference text, interest text, authorization text, representative_name text, representative_role text, representative_email text, submitted_at text, received_at text, status text, reason text, raw text)')
    migrated=Database('sqlite:///'+str(path));migrated.initialize();migrated.initialize()
    with migrated.engine.connect() as c:
        names={row[1] for row in c.exec_driver_sql('pragma table_info(submissions)')}
        assert {'identity_provider','identity_verified_email','identity_reference'}<=names
        assert c.exec_driver_sql('select count(*) from schema_migrations').scalar_one()==29









def test_bulk_export_subject_matches_professor_approved_subject():
    from outreach_v2.template import BULK_SUBJECT,DEFAULT_INVITATION_SUBJECT
    assert BULK_SUBJECT==DEFAULT_INVITATION_SUBJECT






@pytest.mark.parametrize('column_already_added',[False,True])
def test_generation_heartbeat_migration_recovers_partial_upgrade_idempotently(tmp_path,column_already_added):
    path=tmp_path/'generation-v15.db'
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY,name TEXT NOT NULL,applied_at TEXT NOT NULL)')
        c.executemany('INSERT INTO schema_migrations VALUES(?,?,?)',[(i,f'v{i}','2026-01-01') for i in range(1,17)])
        c.execute('''CREATE TABLE invitation_generation_batches (
            batch_id TEXT PRIMARY KEY,status TEXT NOT NULL,selection_snapshot TEXT NOT NULL,
            excluded_snapshot TEXT NOT NULL,total_items INTEGER NOT NULL,completed_items INTEGER NOT NULL,
            attempts INTEGER NOT NULL,recovery_attempts INTEGER NOT NULL,next_attempt_at TEXT,
            lease_token TEXT,lease_until TEXT,error TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL)''')
        if column_already_added:c.execute('ALTER TABLE invitation_generation_batches ADD COLUMN last_heartbeat_at TEXT')
    migrated=Database('sqlite:///'+str(path));migrated.initialize();migrated.initialize()
    with migrated.engine.connect() as c:
        names={row[1] for row in c.exec_driver_sql('pragma table_info(invitation_generation_batches)')}
        assert 'last_heartbeat_at' in names
        assert c.exec_driver_sql('SELECT count(*) FROM schema_migrations WHERE version=17').scalar_one()==1

def test_v7_and_v8_upgrade_preserves_populated_invitation_and_template_rows(tmp_path):
    path=tmp_path/'v6-populated.db'
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY,name TEXT NOT NULL,applied_at TEXT NOT NULL)')
        c.executemany('INSERT INTO schema_migrations VALUES(?,?,?)',[(i,f'v{i}','2026-01-01') for i in range(1,7)])
        c.execute('CREATE TABLE email_templates (id TEXT PRIMARY KEY,version INTEGER NOT NULL,subject TEXT NOT NULL,body TEXT NOT NULL,sender TEXT,active BOOLEAN NOT NULL,created_by TEXT,created_at TEXT NOT NULL)')
        c.execute("INSERT INTO email_templates VALUES('report-v1',1,'Report','Existing report template','reports@businessmail.org',1,'admin','2026-01-01')")
        c.execute('CREATE TABLE invitations (id TEXT PRIMARY KEY,reference TEXT,recipient TEXT,company_name TEXT,body TEXT)')
        c.execute("INSERT INTO invitations VALUES('inv-legacy','GEO-LEGACY','owner@businessmail.org','Legacy Company','Original persisted body')")
    db=Database('sqlite:///'+str(path));db.initialize()
    with db.engine.connect() as c:
        inv=c.exec_driver_sql("SELECT id,reference,recipient,company_name,body,sender_email,sender_name FROM invitations WHERE id='inv-legacy'").one()
        template=c.exec_driver_sql("SELECT id,version,subject,body,sender,active,template_kind,sender_name FROM email_templates WHERE id='report-v1'").one()
        assert c.exec_driver_sql('SELECT count(*) FROM schema_migrations').scalar_one()==29
        assert c.exec_driver_sql('SELECT count(*) FROM invitations').scalar_one()==1
        invitation_columns={row[1] for row in c.exec_driver_sql('pragma table_info(invitations)')}
        batch_columns={row[1] for row in c.exec_driver_sql('pragma table_info(batches)')}
        assert {'manual_sent_at','manual_sent_by','manual_send_note','manual_send_corrected_at','manual_send_corrected_by','provider_message_id'}<=invitation_columns
        assert {'discarded_at','discarded_by','discard_reason'}<=batch_columns
        assert not ({'first_downloaded_at','last_downloaded_at','last_downloaded_by','download_count'} & batch_columns)
    assert tuple(inv[:5])==('inv-legacy','GEO-LEGACY','owner@businessmail.org','Legacy Company','Original persisted body')
    assert inv.sender_email is None and inv.sender_name is None
    assert tuple(template[:6])==('report-v1',1,'Report','Existing report template','reports@businessmail.org',1)
    assert template.template_kind=='REPORT' and template.sender_name is None
    db.engine.dispose()

def test_conflicting_submission_blocks_queued_job(db):
    candidate(db);invite(db);first=response(db)
    process(db,first,verified_identity=verified_form(first))
    row=response(db,'YES','NO');row['Timestamp']='10/27/2026 22:32:00';process(db,row)
    with db.transaction() as c:assert c.scalar(select(jobs.c.status))=='BLOCKED_CONSENT'

def test_concurrent_requests_create_one_batch(db):
    candidate(db)
    with ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda _:invite(db),range(2)))
    assert results[0]['id']==results[1]['id'];assert count(db,batches)==1
    with pytest.raises(ValueError,match='different selection'):invite(db,['other'])

def test_auth_sessions_csrf_restart_and_private_endpoints(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('test-password-only'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db));assert client.get('/api/candidates').status_code==401
    assert client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu','password':'bad'}).status_code==403
    login=client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu','password':'test-password-only'});assert login.status_code==200
    csrf=login.json()['csrf'];assert client.get('/api/candidates').status_code==200
    assert client.post('/api/auth/logout').status_code==403
    restarted=TestClient(create_app(Database(str(db.engine.url))));restarted.cookies.update(client.cookies)
    assert restarted.get('/api/auth/session').json()['authenticated'] is True
    assert restarted.post('/api/auth/logout',headers={'X-CSRF-Token':csrf}).status_code==200
    assert client.get('/api/candidates').status_code==401




class EmptySheets:
    def read(self):return []

def test_scheduler_configuration_failure_is_truthful(db,monkeypatch):
    candidate(db);invite(db);row=response(db);process(db,row,verified_identity=verified_form(row))
    with db.transaction() as c:key=c.scalar(select(jobs.c.idempotency_key))
    monkeypatch.setenv('GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST',key)
    monkeypatch.setenv('GEO_OUTREACH_RESEARCH_ENABLED','true')
    def unavailable():raise ConfigurationBlocked('Engine unavailable for this isolated test')
    result=tick(db,sheets=EmptySheets(),engine_factory=unavailable)
    assert result['status']=='ATTENTION_REQUIRED'
    with db.transaction() as c:
        assert c.scalar(select(jobs.c.status))=='BLOCKED_CONFIGURATION'
        assert c.scalar(select(jobs.c.completed_at)) is None
    assert count(db,reports)==0 and count(db,deliveries)==0

def test_worker_consent_intake_automatically_creates_job_without_research_execution(db,monkeypatch):
    candidate(db);invite(db)
    submitted=response(db)
    class ConsentSheets:
        def read(self):return [VerifiedFormResponse(submitted,{'provider':'GOOGLE_FORMS_VERIFIED',
            'email':submitted['Business Email Address of the Authorized Company Representative'],'response_id':'google-verified-intake',
            'email_collection_type':'VERIFIED'})]
    class ReadOnlyEngine:
        def reconcile(self,key):return None
        def start(self,*_):pytest.fail('Research must not start while execution is disabled')
        def advance(self,*_):pytest.fail('Research must not advance while execution is disabled')
    monkeypatch.delenv('GEO_OUTREACH_RESEARCH_ENABLED',raising=False)
    result=tick(db,sheets=ConsentSheets(),engine_factory=ReadOnlyEngine)
    assert result['status']=='COMPLETED' and result['invocation_status']=='COMPLETED'
    assert result['processed_stages']==0
    with db.transaction() as c:
        invitation=c.execute(select(invitations).where(invitations.c.candidate_id=='a')).mappings().one()
        sub=c.execute(select(submissions).where(submissions.c.reference==invitation['reference'])).mappings().one()
        job=c.execute(select(jobs).where(jobs.c.invitation_id==invitation['id'])).mappings().one()
        assert sub['status']=='AUTHORIZED'
        from outreach_v2.consent import BUSINESS_ROUTINE_RESEARCH_STAGE
        assert job['stage']==BUSINESS_ROUTINE_RESEARCH_STAGE and job['status']=='QUEUED'
        assert job['attempts']==0 and job['lease_token'] is None
        run=c.execute(select(worker_runs).where(worker_runs.c.id==result['worker_run_id'])).mappings().one()
        assert run['finished_at'] is not None
    assert count(db,reports)==0 and count(db,deliveries)==0

def test_worker_does_not_report_failed_form_ingestion_as_completed(db,monkeypatch):
    class BrokenSheets:
        def read(self):raise ConfigurationBlocked('Google Forms response access unavailable (HTTP 403)')
    monkeypatch.delenv('GEO_OUTREACH_RESEARCH_ENABLED',raising=False)
    monkeypatch.delenv('GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST',raising=False)
    result=tick(db,sheets=BrokenSheets(),max_jobs=0)
    assert result['status']=='ATTENTION_REQUIRED'
    assert result['invocation_status']=='ATTENTION_REQUIRED'
    assert result['subsystems']['consent']['status']=='ATTENTION_REQUIRED'
    with db.transaction() as c:
        run=c.execute(select(worker_runs).where(worker_runs.c.id==result['worker_run_id'])).mappings().one()
        assert run['status']=='ATTENTION_REQUIRED'
        assert 'HTTP 403' in run['detail']

def test_scheduled_claim_is_restricted_to_one_allowlisted_job_and_safe_stages(db,monkeypatch):
    candidate(db,ident='allowed',email='owner@allowed.org',website='https://allowed.example/',fixture=False)
    candidate(db,ident='other',email='owner@other.org',website='https://other.example/',fixture=False)
    invite(db,['allowed','other'])
    for ident in ('allowed','other'):
        row=response(db,id=ident)
        assert process(db,row,verified_identity=verified_form(row))=='AUTHORIZED'
    with db.transaction() as c:
        allowed_key=c.execute(select(jobs.c.idempotency_key).join(invitations).where(invitations.c.candidate_id=='allowed')).scalar_one()
        other_key=c.execute(select(jobs.c.idempotency_key).join(invitations).where(invitations.c.candidate_id=='other')).scalar_one()
    monkeypatch.setenv('GEO_OUTREACH_RESEARCH_ENABLED','true')
    monkeypatch.setenv('GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST',allowed_key)
    claimed=claim(db,scheduled=True)
    with db.transaction() as c:
        allowed_job=c.execute(select(jobs).where(jobs.c.idempotency_key==allowed_key)).mappings().one()
        other_job=c.execute(select(jobs).where(jobs.c.idempotency_key==other_key)).mappings().one()
    assert claimed and claimed['id']==allowed_job['id']
    with db.transaction() as c:
        rows={r['id']:dict(r) for r in c.execute(select(jobs)).mappings()}
    assert rows[allowed_job['id']]['attempts']==1 and rows[allowed_job['id']]['lease_token']==claimed['lease_token']
    assert rows[other_job['id']]['attempts']==0 and rows[other_job['id']]['lease_token'] is None

def test_scheduled_claim_does_not_lease_research_while_switch_is_off(db,monkeypatch):
    candidate(db,ident='allowed',website='https://allowed.example/',fixture=False)
    invite(db,['allowed'])
    row=response(db,id='allowed')
    assert process(db,row,verified_identity=verified_form(row))=='AUTHORIZED'
    monkeypatch.delenv('GEO_OUTREACH_RESEARCH_ENABLED',raising=False)
    with db.transaction() as c:key=c.scalar(select(jobs.c.idempotency_key))
    monkeypatch.setenv('GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST',key)
    assert claim(db,scheduled=True) is None
    with db.transaction() as c:
        row=c.execute(select(jobs)).mappings().one()
    assert row['attempts']==0 and row['lease_token'] is None

def _authorized_leased_job(db):
    candidate(db);invite(db);row=response(db)
    assert process(db,row,verified_identity={'provider':'GOOGLE_FORMS_VERIFIED',
        'email':row['Business Email Address of the Authorized Company Representative'],
        'response_id':'forms-authorized-test','email_collection_type':'VERIFIED'})=='AUTHORIZED'
    # This helper models a historical legacy job. New Forms intake is
    # tested separately through the default experiment queue.
    with db.transaction() as c:
        c.execute(jobs.update().values(stage='RESEARCH'))
    return claim(db)

def _completed_engine_result(job):
    return {'status':'COMPLETED','job_id':'engine-job-existing','property_id':'property-existing',
        'audit_id':'audit-existing','opportunity_ids':['opportunity-existing'],
        'result':{'record_id':'result-existing','contract_version':'geo-research-integration/v1',
            'source_profile_id':'a','source_profile_version':job['invitation_id'],'property_id':'property-existing',
            'site':'https://geo-ai-resume.vercel.app','retrieved_at':now(),
            'observed_pages':[{'url':'https://geo-ai-resume.vercel.app/','title':'Resume tools',
                'headings':['Build a resume'],'exact_quotes':['Create your resume online.']}],
            'recommendations':[{'rank':1,'title':'Clarify resume builder value','page_url':'https://geo-ai-resume.vercel.app/',
                'original_quote':'Create your resume online.','proposed_revision':'Build a polished resume online.',
                'rationale':'The page should describe the core outcome.'}],
            'questions':['What resume formats are supported?'],
            'baseline':{'provider':'exa','model':'gpt-6-luna','model_calls':1,'response_archive':'archive-existing',
                'results':[{'query':'resume builder'}],'interpretation':'Provider observations recorded.'},
            'research_sources':[{'rank':1,'title':'Resume tools','url':'https://geo-ai-resume.vercel.app/',
                'source_type':'target website','relevance':'Test evidence','evidence_id':'test:source:1','content_sha256':'a'*64}],
            'limitations':['One bounded test result.']}}

def _business_envelope(job, *, measured=True):
    old = _completed_engine_result(job)['result']
    site = old['site']
    pages = [
        {'id':'home','url':site,'title':'Studio services',
         'excerpt':'Personalized application support. Visit our downtown studio for application workshops.',
         'content_sha256':'a'*64},
        {'id':'workshops','url':site+'/workshops','title':'Application workshops',
         'excerpt':'In-person application workshops in Cambridge, Massachusetts.',
         'content_sha256':'b'*64},
    ]
    queries = [
        {'id': 'q1', 'text': 'Where can I find an application workshop in Cambridge?',
         'category': 'career services', 'intent': 'local discovery', 'evidence_ids':['workshops']},
        {'id': 'q2', 'text': 'Which in-person career studios in Cambridge explain workshop options?',
         'category': 'career services', 'intent': 'service comparison', 'evidence_ids':['home','workshops']},
        {'id': 'q3', 'text': 'What local help is available preparing job application materials?',
         'category': 'career services', 'intent': 'local discovery', 'evidence_ids':['home']},
    ]
    facts = [
        ('home','Services','The page mentions application support without naming its in-person workshop option.',
         'Personalized application support.', 'Visit our downtown studio for an in-person application workshop in Cambridge.'),
        ('workshops','Workshop location','The workshop page identifies the city but does not explain what to bring.',
         'In-person application workshops in Cambridge, Massachusetts.',
         'Join an in-person application workshop in Cambridge, Massachusetts. Bring a current draft if you want to discuss it.'),
    ]
    return old | {
        'report_version':'business-v2',
        'source_profile_version':job['invitation_id']+':business-v2', 'record_id':'result-business-v2',
        'consent_evidence':{'invitation_id':job['invitation_id'],
                            'submission_id':job['submission_id'],'scope_website':site},
        'report_evidence':{
            'schema_version':'geo-business-report/v2',
            'identity':{'status':'VERIFIED','business_name':'GeoAIResume','website':site,
                        'location':'Cambridge, Massachusetts','evidence_ids':['home','workshops']},
            'pages':pages,'queries':queries,
            'visibility':{
                'platforms':[{'id':'exa','label':'Exa','status':'MEASURED' if measured else 'UNAVAILABLE',
                              'reason':'Bounded public web retrieval' if measured else 'No measure obtained',
                              'measurement_type':'search_result_placement'}]+[
                    {'id':platform.lower(),'label':platform,'status':'UNAVAILABLE',
                     'reason':'No authorized consumer measurement integration',
                     'measurement_type':'consumer_recommendation'} for platform in ('ChatGPT','Gemini','Google')],
                'observations':[
                    {'platform_id':'exa','query_id':query['id'],'status':'MEASURED','measured_at':'2026-12-16T12:00:00+00:00',
                     'source_id':f"observed:{query['id']}",'top_k':5,'target_appeared':False,'target_position':None,
                     'mentions':None,'recommendations':None,'citations':None,'cited_urls':[],
                     'results':[{'rank':1,'title':'Career Center','url':'https://career.example/workshops',
                                 'source_id':f"retrieved:{query['id']}:1", 'is_target':False}]}
                    for query in queries
                ] if measured else [],
            },
            'competitors':[{'name':'Career Center','url':'https://career.example/workshops','position':1,'query_id':'q1',
                          'evidence_ids':['retrieved:q1:1'],'observed':True,
                          'content_excerpt':'Bring a draft to the in-person application workshop.',
                          'information_topics':['Preparation'], 'limitation':'One public page, not a causation finding.'}] if measured else [],
            'findings':[{'id':'finding-'+page,'page_url':next(i['url'] for i in pages if i['id']==page),
                         'section':section,'observation':gap,'evidence_ids':[page]}
                        for page,section,gap,_,_ in facts],
            'recommendations':[{'id':'edit-'+page,'page_url':next(i['url'] for i in pages if i['id']==page),
                                'section':section,'original_quote':quote,'problem':gap,'proposed_copy':copy,
                                'evidence_ids':[page],'rationale':'Clarifies the local service for a prospective visitor.',
                                'priority':'High','effort':'One copy edit','validation':'Repeat the same discovery queries.'}
                               for page,section,gap,quote,copy in facts],
            'limitations':['Search placement is a bounded observation, not an AI answer citation.'],
            'roadmap':['Confirm wording with the studio owner.', 'Publish the services-page clarification.'],
            'measurement_plan':{'baseline':'Keep the recorded query and top-five cutoff.',
                                'followup':'Repeat after recrawl.',
                                'metrics':['Presence','Position'],
                                'attribution':'Do not infer a causal effect from one pass.'},
        },
    }


def _adopt_business_report(db, leased, *, measured=True):
    from outreach_v2.worker import business_report_step
    envelope = _business_envelope(leased, measured=measured)
    class VersionedEngine:
        def reconcile(self, key):
            assert key=='outreach-v2:'+leased['invitation_id']+':business-v2'
            return {'status':'COMPLETED','result':envelope}
        def start(self,*_):pytest.fail('Report-only adoption must not create research')
        def advance(self,*_):pytest.fail('Report-only adoption must not run research')
    return business_report_step(db,leased,VersionedEngine,version='business-v2')


def test_disabled_outreach_reconciles_completed_engine_result_and_creates_docx_without_delivery(db,monkeypatch):
    leased=_authorized_leased_job(db)
    monkeypatch.setenv('GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST',leased['idempotency_key'])
    monkeypatch.delenv('GEO_OUTREACH_RESEARCH_ENABLED',raising=False)
    engine_result=_completed_engine_result(leased)
    class ExistingCompletedEngine:
        def reconcile(self,key):
            assert key==leased['idempotency_key'];return engine_result
        def start(self,*_):pytest.fail('Disabled Outreach must not start research')
        def advance(self,*_):pytest.fail('Disabled Outreach must not advance research')
    research_step(db,leased,ExistingCompletedEngine)
    with db.transaction() as c:stored=dict(c.execute(select(jobs).where(jobs.c.id==leased['id'])).mappings().one())
    assert stored['stage']=='REPORT' and stored['status']=='COMPLETED'
    stored|={'lease_token':leased['lease_token']}
    report_step(db,stored)
    with db.transaction() as c:
        report=dict(c.execute(select(reports).where(reports.c.job_id==leased['id'])).mappings().one())
        final=dict(c.execute(select(jobs).where(jobs.c.id==leased['id'])).mappings().one())
    assert final['stage']=='DELIVERY' and final['status']=='COMPLETED'
    assert report['result_id']=='result-existing' and report['document'].startswith(b'PK')
    with zipfile.ZipFile(io.BytesIO(report['document'])) as docx:
        assert 'word/document.xml' in docx.namelist()
    assert count(db,deliveries)==0

def test_report_delivery_requires_approval_of_exact_docx_version(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    leased=_authorized_leased_job(db)
    monkeypatch.setenv('GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST',leased['idempotency_key'])
    class CompletedEngine:
        def reconcile(self,key):return _completed_engine_result(leased)
    research_step(db,leased,CompletedEngine)
    with db.transaction() as c:leased=dict(c.execute(select(jobs).where(jobs.c.id==leased['id'])).mappings().one())|{'lease_token':leased['lease_token']}
    def genuine_docx(_result):
        from docx import Document
        from io import BytesIO
        document=Document();document.add_paragraph('Research findings for the verified company website.')
        output=BytesIO();document.save(output);return output.getvalue()
    report_step(db,leased,renderer=genuine_docx)
    adopted=_adopt_business_report(db,leased)
    assert adopted['quality_status']=='READY_FOR_ADMIN_REVIEW'
    with db.transaction() as c:
        report=dict(c.execute(select(reports).where(reports.c.id==adopted['report_id'])).mappings().one())
        historical=c.execute(select(reports).where(reports.c.job_id==leased['id'],reports.c.is_active.is_(False))).mappings().one()
        assert historical['document'].startswith(b'PK') and historical['result_id']=='result-existing'
        archived=c.execute(select(events.c.detail).where(events.c.event=='BUSINESS_REPORT_VERSION_ADOPTED')).scalar_one()
        assert json.loads(archived)['prior_result']['record_id']=='result-existing'
    class Mail:
        def __init__(self):self.calls=[]
        def configure_message(self,subject,body,sender,**kwargs):self.calls.append(('configure',subject,body,sender,kwargs))
        def reconcile(self,key):self.calls.append(('reconcile',key));return None
        def create(self,key,recipient,document):self.calls.append(('create',recipient,document));return {'id':'draft-1'}
        def send(self,message_id):self.calls.append(('send',message_id));return {'status':'ACCEPTED'}
    mail=Mail()
    def forbidden_mail_factory():pytest.fail('Mail provider must not be initialized before exact-version review')
    with pytest.raises(ConfigurationBlocked,match='Exact DOCX version awaits approval'):
        delivery_step(db,leased,forbidden_mail_factory)
    assert count(db,deliveries)==0
    monkeypatch.setenv('OUTREACH_REPORT_SENDER','reports@businessmail.org')
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id='mail-template-test',version=1,subject='Approved report notice',
            body='Your {{report_name}} for {{company_name}} is ready. Reply to {{reply_to}}.',sender='reports@businessmail.org',sender_name='Yuxuan Chen',reply_to='reports-reply@businessmail.org',active=True,
            created_by='chen.yuxuan9@northeastern.edu',created_at=now()))
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    assert login.status_code==200 and login.json()['role']=='ADMIN'
    from outreach_v2.db import admin_users
    approver_password='local-approver-password-strong'
    with db.transaction() as c:c.execute(admin_users.insert().values(id='report-approver',email='approver@businessmail.org',
        password_hash=PasswordHasher().hash(approver_password),role='APPROVER',status='ACTIVE',created_by='test',created_at=now()))
    approver=TestClient(create_app(db));approver_login=approver.post('/api/auth/login',json={
        'email':'approver@businessmail.org','password':approver_password})
    assert approver_login.status_code==200 and approver_login.json()['role']=='APPROVER'
    approver_headers={'X-CSRF-Token':approver_login.json()['csrf']}
    assert approver.get('/api/admin/users').status_code==403
    assert approver.post('/api/admin/invites',headers=approver_headers,json={'email':'new@businessmail.org','role':'APPROVER'}).status_code==403
    stale=approver.post(f"/api/reports/{report['id']}/review",headers=approver_headers,
        json={'decision':'APPROVED','document_sha256':'0'*64})
    assert stale.status_code==422
    approved=approver.post(f"/api/reports/{report['id']}/review",headers=approver_headers,
        json={'decision':'APPROVED','document_sha256':report['sha256']})
    assert approved.status_code==200 and approved.json()['status']=='APPROVED'
    changes=approver.post(f"/api/reports/{report['id']}/review",headers=approver_headers,
        json={'decision':'CHANGES_REQUESTED','document_sha256':report['sha256'],'note':'Clarify one finding.'})
    assert changes.status_code==200
    with pytest.raises(ConfigurationBlocked,match='Exact DOCX version awaits approval'):
        delivery_step(db,leased,forbidden_mail_factory)
    assert count(db,deliveries)==0
    reapproved=approver.post(f"/api/reports/{report['id']}/review",headers=approver_headers,
        json={'decision':'APPROVED','document_sha256':report['sha256']})
    assert reapproved.status_code==200
    monkeypatch.delenv('OUTREACH_VERIFIED_INVITATION_SENDERS',raising=False)
    monkeypatch.setenv('OUTREACH_REPORT_DELIVERY_ENABLED','false')
    with pytest.raises(ConfigurationBlocked,match='Automatic report delivery is disabled'):
        delivery_step(db,leased,forbidden_mail_factory)
    assert count(db,deliveries)==0
    monkeypatch.setenv('OUTREACH_REPORT_DELIVERY_ENABLED','true')
    delivery_step(db,leased,lambda:mail)
    assert [call[0] for call in mail.calls]==['configure','reconcile','create','send']
    assert mail.calls[0][:4]==('configure','Approved report notice','Your GEO research report for GeoAIResume is ready. Reply to reports-reply@businessmail.org.','reports@businessmail.org')
    assert mail.calls[0][4]=={'reply_to':'reports-reply@businessmail.org','sender_name':'Yuxuan Chen'}
    assert mail.calls[2][2]==report['document']
    with db.transaction() as c:
        current=dict(c.execute(select(reports).where(reports.c.id==report['id'])).mappings().one())
        review=dict(c.execute(select(report_reviews).where(report_reviews.c.report_id==report['id'])
            .order_by(report_reviews.c.reviewed_at.desc()).limit(1)).mappings().one())
    assert review['document_sha256']==current['sha256']==hashlib.sha256(current['document']).hexdigest()
    assert count(db,deliveries)==1

def test_incomplete_business_report_stays_admin_visible_but_cannot_be_approved_or_sent(db,monkeypatch):
    from argon2 import PasswordHasher
    from docx import Document
    from fastapi.testclient import TestClient
    from outreach_agent.report_quality import assess_report
    from outreach_v2.app import create_app
    from outreach_v2.db import admin_users

    leased=_authorized_leased_job(db)
    class CompletedEngine:
        def reconcile(self,key):return _completed_engine_result(leased)
    research_step(db,leased,CompletedEngine)
    prior=_business_envelope(leased)
    assert not assess_report(prior)
    prior['report_evidence']['visibility']['observations'][0]['citations']=12
    assert any('dated search observations' in issue for issue in assess_report(prior))
    wrong_scope=_business_envelope(leased)
    wrong_scope['consent_evidence']['submission_id']='wrong-consent'
    class WrongConsentEngine:
        def reconcile(self,key):return {'status':'COMPLETED','result':wrong_scope}
    from outreach_v2.worker import business_report_step
    with pytest.raises(ConfigurationBlocked,match='consent version'):
        business_report_step(db,leased,WrongConsentEngine,version='business-v2')
    assert count(db,reports)==0

    outcome=_adopt_business_report(db,leased,measured=False)
    assert outcome['quality_status']=='INCOMPLETE_DRAFT'
    with db.transaction() as c:
        report=dict(c.execute(select(reports).where(reports.c.id==outcome['report_id'])).mappings().one())
        current=dict(c.execute(select(jobs).where(jobs.c.id==leased['id'])).mappings().one())
    assert current['stage']=='REPORT' and current['status']=='DRAFT_INCOMPLETE'
    assert claim(db) is None
    doc=Document(io.BytesIO(report['document']))
    doc_text='\n'.join(p.text for p in doc.paragraphs)
    assert 'DO NOT SEND' in doc_text and 'No verified search observations' in doc_text
    assert 'Publish the services-page clarification.' not in doc_text
    assert 'Resolve the draft issues before authorizing changes' in doc_text
    assert 'Repeat after recrawl.' in doc_text
    assert 'Career Center' not in doc_text

    admin_email='admin@example.org'
    password='local-test-password-strong'
    encoded=PasswordHasher().hash(password)
    monkeypatch.setenv('OUTREACH_ADMIN_EMAIL',admin_email)
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',encoded)
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={'email':admin_email,'password':password})
    headers={'X-CSRF-Token':login.json()['csrf']}
    resource='/api/reports/'+report['id']
    assert client.get(resource).status_code==200
    assert client.get(resource+'/review').json()['status']=='INCOMPLETE_DRAFT'
    assert client.get('/api/research?q=geoairesume').json()['rows'][0]['report_quality']=='INCOMPLETE_DRAFT'
    assert not client.get('/api/research?q=nonexistent').json()['rows']
    forbidden=client.post(resource+'/review',headers=headers,
        json={'decision':'APPROVED','document_sha256':report['sha256']})
    assert forbidden.status_code==403 and count(db,report_reviews)==0

    with db.transaction() as c:
        c.execute(admin_users.insert().values(id='operator-id',email='operator@example.org',
            password_hash=encoded,role='OPERATOR',status='ACTIVE',created_at=now()))
        # Demonstrate that even a preexisting exact-hash approval cannot bypass quality.
        c.execute(report_reviews.insert().values(id='obsolete-approval',report_id=report['id'],
            document_sha256=report['sha256'],decision='APPROVED',reviewer_email=admin_email,reviewed_at=now()))
    operator=TestClient(create_app(db))
    assert operator.post('/api/auth/login',json={'email':'operator@example.org','password':password}).status_code==200
    assert operator.get(resource).status_code==403
    monkeypatch.setenv('OUTREACH_REPORT_DELIVERY_ENABLED','true')
    with pytest.raises(ConfigurationBlocked,match='Business report quality gate'):
        delivery_step(db,leased,lambda:pytest.fail('Provider must not initialize for a draft'))
    assert count(db,deliveries)==0
    retry=_adopt_business_report(db,leased,measured=False)
    assert retry==outcome and count(db,reports)==1


def test_exact_business_run_starts_once_advances_once_and_holds_new_docx_for_review(db,monkeypatch):
    from outreach_v2 import worker
    original=_authorized_leased_job(db)
    class OriginalEngine:
        def reconcile(self,key):return _completed_engine_result(original)
    research_step(db,original,OriginalEngine)
    current=dict(original)
    from docx import Document
    def historical_document(_):
        document=Document();document.add_paragraph('Historical approved findings')
        output=io.BytesIO();document.save(output);return output.getvalue()
    worker.report_step(db,current,renderer=historical_document)
    with db.transaction() as c:
        old=dict(c.execute(select(reports).where(reports.c.job_id==original['id'])).mappings().one())
        c.execute(deliveries.insert().values(id='historical-ledger',report_id=old['id'],recipient=old['recipient'],
            status='ACCEPTED',provider='MICROSOFT_GRAPH',provider_message_id='historic-id',idempotency_key='historic-send'))
        c.execute(jobs.update().where(jobs.c.id==original['id']).values(
            stage='DONE',status='COMPLETED',lease_token=None,lease_until=None,next_attempt_at=None))
    version_key='outreach-v2:'+original['invitation_id']+':business-v2'
    envelope=_business_envelope(original)
    _add_grounded_fixture(envelope)
    timeline=[]
    class VersionedEngine:
        def reconcile(self,key):
            assert key==version_key
            timeline.append('reconcile')
            return None
        def start_versioned(self,key,payload):
            timeline.append('start')
            assert key==version_key and payload=={'report_version':'business-v2',
                'invitation_id':original['invitation_id'],'submission_id':original['submission_id'],
                'profile_id':'a','website':envelope['site']}
            return {'job_id':key,'status':'QUEUED'}
        def advance(self,key):
            assert key==version_key
            timeline.append('advance')
            return {'job_id':key,'status':'COMPLETED','result':envelope}
    outcome=worker.run_exact_business_report(db,original['id'],VersionedEngine,version='business-v2')
    assert timeline==['reconcile','start','advance']
    assert outcome['quality_status']=='READY_FOR_ADMIN_REVIEW' and outcome['review_only'] is True
    again=worker.run_exact_business_report(db,original['id'],lambda:pytest.fail('Saved report needs no Engine calls'),version='business-v2')
    assert again==outcome
    monkeypatch.setenv('OUTREACH_REPORT_DELIVERY_ENABLED','true')
    assert worker.claim(db) is None
    with db.transaction() as c:
        archived=c.execute(select(reports).where(reports.c.id==old['id'])).mappings().one()
        ledger=c.execute(select(deliveries)).mappings().one()
        assert archived['document']==old['document'] and archived['is_active'] is False
        assert ledger['report_id']==old['id'] and ledger['provider_message_id']=='historic-id'
        assert c.scalar(select(jobs.c.stage))==worker.BUSINESS_REVIEW_STAGE
        assert c.scalar(select(jobs.c.lease_token)) is None
        c.execute(jobs.update().where(jobs.c.id==original['id']).values(lease_token='test-release-lease'))
    with pytest.raises(ConfigurationBlocked,match='administrator review only'):
        worker.delivery_step(db,{**original,'lease_token':'test-release-lease'},
            lambda:pytest.fail('Review-only versions cannot construct the mail provider'))


def test_review_only_reconciles_one_running_execution_and_rejects_other_job(db):
    from outreach_v2 import worker
    original=_authorized_leased_job(db)
    class OriginalEngine:
        def reconcile(self,key):return _completed_engine_result(original)
    research_step(db,original,OriginalEngine)
    with db.transaction() as c:
        c.execute(jobs.update().where(jobs.c.id==original['id']).values(lease_token=None,lease_until=None))
    with pytest.raises(LookupError):
        worker.run_exact_business_report(db,'wrong-job',lambda:pytest.fail('Unknown job must not touch Engine'))
    class RunningEngine:
        def reconcile(self,key):return {'job_id':key,'status':'RUNNING'}
        def start_versioned(self,*_):pytest.fail('Already running version must not resubmit')
        def advance(self,*_):pytest.fail('Already running version must not be advanced concurrently')
    result=worker.run_exact_business_report(db,original['id'],RunningEngine)
    assert result=={'execution_status':'RUNNING','report_id':None,'review_only':True}
    assert count(db,reports)==0 and count(db,deliveries)==0


def test_admin_business_report_requires_confirmation_csrf_and_admin_role(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import admin_users
    from outreach_v2 import worker

    address='admin@example.org'
    password='isolated-test-password-strong'
    encoded=PasswordHasher().hash(password)
    monkeypatch.setenv('OUTREACH_ADMIN_EMAIL',address)
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',encoded)
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    with db.transaction() as c:
        c.execute(admin_users.insert().values(id='approver-id',email='approver@example.org',
            password_hash=encoded,role='APPROVER',status='ACTIVE',created_at=now()))
    monkeypatch.setattr(worker,'run_exact_business_report',lambda *_:pytest.fail('Rejected route must not run'))
    client=TestClient(create_app(db))
    route='/api/admin/research/job-existing/business-report'
    assert client.post(route,json={'confirm_research':True}).status_code==401
    admin=client.post('/api/auth/login',json={'email':address,'password':password}).json()
    assert client.post(route,json={'confirm_research':True}).status_code==403
    headers={'X-CSRF-Token':admin['csrf']}
    assert client.post(route,json={'confirm_research':False},headers=headers).status_code==422
    assert client.post(route,json={'confirm_research':True},headers=headers).status_code==503
    approver=TestClient(create_app(db))
    login=approver.post('/api/auth/login',json={'email':'approver@example.org','password':password}).json()
    assert approver.post(route,json={'confirm_research':True},headers={'X-CSRF-Token':login['csrf']}).status_code==403


def _add_grounded_fixture(result):
    evidence=result['report_evidence'];site=evidence['identity']['website']
    visibility=evidence['visibility']
    visibility['platforms'].append({'id':'openai_web_recommendations','label':'OpenAI Responses API with web search',
                                    'status':'MEASURED','measurement_type':'web_grounded_recommendation'})
    for query in evidence['queries']:
        visibility['observations'].append({'platform_id':'openai_web_recommendations','model':'gpt-6-luna',
            'query_id':query['id'],'measured_at':'2026-12-16T12:00:00+00:00','status':'MEASURED',
            'measurement_type':'web_grounded_recommendation','source_id':'answer:'+query['id'],
            'protocol':'openai-grounded-discovery/v1','web_tool_calls':1,
            'provider_response_id':'resp_'+query['id'],'target_appeared':True,'target_recommended':True,
            'target_position':1,'mentions':1,'recommendations':1,'citations':1,'cited_urls':[site],
            'citation_evidence':[{'id':'cite:'+query['id'],'url':site}],
            'recommendation_entries':[{'position':1,'name':'GeoAIResume','is_target':True,
                'citation_urls':[site],'evidence_ids':['cite:'+query['id']]}]})


def test_grounded_api_recommendations_are_reported_separately_from_search():
    from outreach_agent.report_quality import assess_report,supported_observations
    result=_business_envelope({'invitation_id':'inv-test','submission_id':'submission-test'})
    assert any('Exa web placement alone' in issue for issue in assess_report(result,require_grounded=True))
    _add_grounded_fixture(result)
    evidence=result['report_evidence'];site=evidence['identity']['website']
    visibility=evidence['visibility']
    queries={query['id'] for query in evidence['queries']}
    assert len(supported_observations(evidence,site,queries))==6
    assert not assess_report(result,require_grounded=True)
    visibility['observations'][-1]['recommendation_entries'][0]['citation_urls']=['https://similar-name.example/']
    assert len(supported_observations(evidence,site,queries))==5


def _v3_envelope(job):
    result=_business_envelope(job)
    _add_grounded_fixture(result)
    result.update(report_version='business-v3',source_profile_version=job['invitation_id']+':business-v3',
                  record_id='research-result:a:'+job['invitation_id']+':business-v3')
    evidence=result['report_evidence']
    evidence['business_understanding']={'method':'evidence_bound_llm','status':'VALIDATED','facts':[
        {'id':'fact-one','kind':'service','value':'application workshops',
         'quote':'Visit our downtown studio for application workshops.','evidence_ids':['home']},
        {'id':'fact-two','kind':'location','value':'Cambridge, Massachusetts',
         'quote':'In-person application workshops in Cambridge, Massachusetts.','evidence_ids':['workshops']},
        {'id':'fact-three','kind':'service','value':'Personalized application support',
         'quote':'Personalized application support.','evidence_ids':['home']},
    ]}
    evidence['semantic_analysis']={'method':'evidence_bound_llm','status':'VALIDATED'}
    evidence['competitor_evidence']=[{'id':'competitor-page','status':'VERIFIED','competitor_name':'Career Center',
        'query_id':'q1','provider_evidence_ids':['retrieved:q1:1'],'url':'https://career.example/workshops',
        'excerpt':'An application workshop listing and what to bring.','captured_at':'2026-12-16T13:00:00+00:00',
        'content_sha256':'d'*64}]
    for edit in evidence['recommendations']:
        edit.update(method='evidence_bound_llm',placement='Add after the heading',implementation='Update the existing content block',
                    related_query_ids=['q1'],related_observation_ids=['observed:q1'],competitor_evidence_ids=['competitor-page'])
        edit['proposed_copy']+=' If you are already working on a draft, review it before your visit. You can use it to think through which part of the application you want to discuss.'
    evidence['findings'][0]['competitor_evidence_ids']=['competitor-page']
    evidence['provider_budget']={'currency':'USD','is_invoice':False,'estimated_usd_by_known_usage':0.021,
        'configured_ceiling_usd':0.25,'reserved_or_accounted_usd':0.04,'unresolved_provider_usage':False,'surfaces':{
            'openai_web_recommendations':{'requests_reserved':3,'responses_settled':3,'estimated_usd_by_known_usage':0.021}}}
    return result


def _experiment_envelope(job, *, version=None):
    from hashlib import sha256
    from outreach_agent.report_quality import EXPERIMENT_VERSION,GROUNDED_PLATFORM
    result=_v3_envelope(job)
    version=version or EXPERIMENT_VERSION
    result.update(report_version=version,source_profile_version=job['invitation_id']+':'+version,
                  record_id='research-result:a:'+job['invitation_id']+':'+version)
    evidence=result['report_evidence']
    answers=[item for item in evidence['visibility']['observations'] if item['platform_id']==GROUNDED_PLATFORM]
    for row in answers:
        row['target_resolution']='VERIFIED_PRESENT'
    # One provider-ranked target cites a tourism directory rather than the
    # business website; the archived page independently verifies its identity.
    row=answers[0]
    evidence["identity"]["address"]="18 Cambridge Avenue, Cambridge, MA 02139"
    citation_url='https://directory.example/geoairesume'
    row['citation_evidence'][0]['url']=citation_url
    row['cited_urls']=[citation_url]
    row['recommendation_entries'][0].update(citation_urls=[citation_url],identity_resolution={
        'basis':'CORROBORATED_THIRD_PARTY_ENTITY','evidence_ids':['public-directory-identity']})
    row['source_observation_id']=row['source_id']
    row['web_tool_calls']=2
    row['identity_evidence']=[{'id':'public-directory-identity','url':citation_url,'observed_name':'GeoAIResume',
        'official_website':evidence['identity']['website'],'observed_address':'18 Cambridge Avenue, Cambridge, MA 02139',
        'observed_locality':'Cambridge','citation_id':row['citation_evidence'][0]['id'],
        'verification':'INDEPENDENT_NAME_FULL_ADDRESS_LOCALITY_OFFICIAL_LINK','name_evidence':'GeoAIResume',
        'captured_at':'2026-12-16T13:00:00+00:00','content_sha256':'e'*64,
        'source_observation_id':row['source_observation_id']}]
    edit=evidence['recommendations'][0]
    evidence['controlled_intervention']={
        'status':'COMPLETE','protocol':'outreach-controlled-intervention/v1','environment':'controlled_fixed_document_context',
        'recommendation_id':edit['id'],'proposed_copy_sha256':sha256(edit['proposed_copy'].encode()).hexdigest(),
        'query_id':'q1','query_text':evidence['queries'][0]['text'],'experiment_id':42,
        'plan_sha256':'f'*64,'model':'gpt-6-luna','settings':{'temperature':'provider default','web_search':False},
        'target_url':edit['page_url'],'original_sha256':'a'*64,'treatment_sha256':'1'*64,
        'references':[{'evidence_id':'competitor-page','url':'https://career.example/workshops',
                       'content_sha256':'a'*64,'captured_at':'2026-12-16T11:00:00+00:00'}],
        'samples':[{'condition':condition,'pair_index':pair,'provider_response_id':f'exp-{condition}-{pair}',
                    'answer':'Synthetic fixture answer [1].' if condition=='treatment' else 'Synthetic fixture answer.',
                    'captured_at':'2026-12-16T14:00:00+00:00',
                    'citation_count':1 if condition=='treatment' else 0,
                    'pawc':0.6 if condition=='treatment' else 0.1,'visibility_score':0.6 if condition=='treatment' else 0.1}
                   for pair in (1,2) for condition in ('original','treatment')],
        'paired_deltas':[{'pair_index':pair,'citation_count':1,'pawc':0.5,'visibility_score':0.5} for pair in (1,2)],
        'limitations':['Controlled environment only.'],
    }
    return result


def test_experiment_gate_rejects_replayed_pair_and_uncorroborated_same_name():
    from outreach_agent.report_quality import GROUNDED_PLATFORM,assess_report,controlled_evidence,supported_observations
    result=_experiment_envelope({'invitation_id':'inv-test','submission_id':'submission-test'})
    assert not assess_report(result)
    evidence=result['report_evidence']
    assert controlled_evidence(evidence,evidence['identity']['website']) is not None
    experiment=evidence['controlled_intervention']
    experiment['samples'][-1]['provider_response_id']=experiment['samples'][0]['provider_response_id']
    assert any('paired controlled experiment' in issue for issue in assess_report(result))
    row=next(row for row in evidence['visibility']['observations'] if row['platform_id']==GROUNDED_PLATFORM)
    row['identity_evidence'][0]['official_website']='https://unrelated.example'
    observations=supported_observations(evidence,evidence['identity']['website'],{'q1'},experimental=True)
    assert all(row['platform_id']!=GROUNDED_PLATFORM for row in observations)
    assert any('resolved target identity' in issue for issue in assess_report(result))


def test_future_form_to_automatic_routine_report_resumes_render_without_second_engine_call(db,monkeypatch):
    from datetime import timedelta
    from docx import Document
    from outreach_v2 import worker
    from outreach_v2.integrations import SheetRead
    from outreach_agent.report_quality import ROUTINE_VERSION
    from outreach_v2 import report_editions
    newest_presentation=report_editions.PRESENTATION_VERSION
    monkeypatch.setattr(report_editions,'PRESENTATION_VERSION','paired-editions-v2')

    candidate(db)
    candidate(db,'history',email='editor@historical.org',website='https://historical.org',name='Historical')
    invite(db,['a','history'])
    historical=response(db,id='history')
    assert process(db,historical,verified_identity=verified_form(historical))=='AUTHORIZED'
    with db.transaction(serialized=True) as c:
        c.execute(jobs.update().values(stage='RESEARCH'))
        history_before=dict(c.execute(select(submissions)).mappings().one())
    floor=worker.business_intake_floor(db)
    fresh=response(db) | {'Timestamp':(floor+timedelta(seconds=2)).isoformat()}
    invitation={**fresh,'Invitation Reference':fresh['Invitation Reference']}
    settings={'emailCollectionType':'VERIFIED'}
    questions=[name for name in fresh if name!='Timestamp']
    form={'settings':settings,'items':[{'title':field,'questionItem':{'question':{'questionId':str(i)}}}
          for i,field in enumerate(questions)]}
    def api_row(row,created,ident):
        return {'responseId':ident,'respondentEmail':row['Business Email Address of the Authorized Company Representative'],
            'createTime':created,'lastSubmittedTime':fresh['Timestamp'],'answers':{str(i):{'textAnswers':{
            'answers':[{'value':row[field]}]}} for i,field in enumerate(questions)}}
    class Forms:
        def read(self,*,submitted_after):
            assert submitted_after==floor
            entries=verified_form_rows(form,
                [api_row(historical,(floor-timedelta(days=1)).isoformat(),'ignored-historical'),
                 api_row(invitation,fresh['Timestamp'],'new-response')],list(fresh),submitted_after=submitted_after)
            assert len(entries)==1 and entries[0].identity['response_id']=='new-response'
            return SheetRead(entries,'VERIFIED')

    calls=[]
    class Engine:
        def reconcile(self,key):
            calls.append(('reconcile',key));return None
        def start_business(self,key,payload):
            assert key=='outreach-v2:'+payload['invitation_id']+':'+ROUTINE_VERSION
            assert payload['consent']['research_authorization']=='YES'
            assert payload['report_version']==ROUTINE_VERSION and payload['profile_id']=='a'
            self.payload=payload;calls.append(('submit',key))
            return {'job_id':key,'status':'QUEUED'}
        def advance(self,key):
            calls.append(('advance',key))
            result=_routine_envelope_fixture({'invitation_id':self.payload['invitation_id'],
                                            'submission_id':self.payload['consent']['submission_id']})
            return {'job_id':key,'status':'COMPLETED','property_id':'property-existing',
                    'audit_id':'audit-v3','result':result}
    no_mail=lambda:pytest.fail('The normal business queue must never initialize delivery')
    monkeypatch.setenv('OUTREACH_REPORT_TEMPLATE','missing-local-test-template.docx')
    blocked=worker.tick(db,sheets=Forms(),engine_factory=Engine,mail_factory=no_mail,business_queue=True,max_jobs=1)
    assert blocked['status']=='ATTENTION_REQUIRED'
    assert list(item[0] for item in calls)==['reconcile','submit','advance']
    assert count(db,submissions)==2 and count(db,reports)==0
    with db.transaction(serialized=True) as c:
        saved=c.execute(select(jobs).where(jobs.c.stage==worker.BUSINESS_REPORT_STAGE)).mappings().one()
        assert saved['result_id'].endswith(':'+ROUTINE_VERSION) and saved['engine_job_id']==calls[0][1]
        untouched=c.execute(select(submissions).where(submissions.c.id==history_before['id'])).mappings().one()
        assert dict(untouched)==history_before
        c.execute(jobs.update().where(jobs.c.id==saved['id']).values(next_attempt_at=None))
    monkeypatch.delenv('OUTREACH_REPORT_TEMPLATE')
    pending=worker.tick(db,ingest_forms=False,business_queue=True,max_jobs=1,
        engine_factory=lambda:pytest.fail('Report retry must use saved research only'),mail_factory=no_mail)
    assert pending.get('business_report',{}).get('quality_status')=='RENDERING_EDITIONS',pending
    assert count(db,reports)==1
    ready=worker.tick(db,ingest_forms=False,business_queue=True,max_jobs=1,
        engine_factory=lambda:pytest.fail('Edition rendering must use saved research only'),mail_factory=no_mail)
    assert ready.get('business_report',{}).get('quality_status')=='READY_FOR_ADMIN_REVIEW',ready
    assert count(db,deliveries)==0 and count(db,reports)==3 and count(db,jobs)==2
    with db.transaction() as c:
        report=c.execute(select(reports).where(reports.c.is_active.is_(True))).mappings().one()
        assert c.scalar(select(jobs.c.stage).where(jobs.c.id==report['job_id']))==worker.BUSINESS_REVIEW_STAGE
        doc=Document(io.BytesIO(report['document']))
        paragraphs='\n'.join(p.text for p in doc.paragraphs)
        assert 'Provider requests and estimated usage' in paragraphs and 'USD 0.0210' in paragraphs
        assert 'Independently captured website' in paragraphs and 'Business facts grounded' in paragraphs
        assert 'Additional matched tests' in paragraphs and 'only the page being edited was supplied' in paragraphs.lower()
        assert 'Untested optimization hypothesis' in paragraphs and 'independently corroborated' in paragraphs
        report_id,digest=report['id'],report['sha256']
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    admin_email='admin@example.org'
    password='local-test-password-strong'
    monkeypatch.setenv('OUTREACH_ADMIN_EMAIL',admin_email)
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash(password))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={'email':admin_email,'password':password})
    headers={'X-CSRF-Token':login.json()['csrf']}
    row=client.get('/api/research?q=geoairesume').json()['rows'][0]
    assert row['report_id']==report_id and row['report_sha256']==digest
    pair=row['report_editions']
    brief,technical=pair['business'],pair['technical']
    assert brief['review_status']=='PENDING_REVIEW'
    assert len({digest,brief['sha256'],technical['sha256']})==3
    for edition in pair.values():
        file=client.get('/api/report-editions/'+edition['id'])
        assert file.status_code==200 and hashlib.sha256(file.content).hexdigest()==edition['sha256']
    parent_route='/api/reports/'+report_id
    assert client.post(parent_route+'/review',json={'decision':'APPROVED','document_sha256':digest},headers=headers).status_code==403
    assert client.post(parent_route+'/delivery-authorization',headers=headers,
                       json={'document_sha256':digest,'confirm_delivery_authorization':True}).status_code==403
    review='/api/report-editions/'+brief['id']+'/review'
    approve={'decision':'APPROVED','document_sha256':brief['sha256']}
    authority='/api/reports/'+brief['id']+'/delivery-authorization'
    grant={'document_sha256':brief['sha256'],'confirm_delivery_authorization':True}
    assert client.post(review,headers=headers,json={**approve,'document_sha256':digest}).status_code==422
    assert client.post('/api/report-editions/'+technical['id']+'/review',headers=headers,
        json={**approve,'document_sha256':technical['sha256']}).status_code==404
    assert client.post(authority,json=grant,headers=headers).status_code==403
    assert client.post(review,json=approve,headers=headers).status_code==200
    assert client.get('/api/research?q=geoairesume').json()['rows'][0]['delivery_status']=='AUTHORIZATION_REQUIRED'
    assert client.post(authority,json={**grant,'confirm_delivery_authorization':False},headers=headers).status_code==422
    authorized=client.post(authority,json=grant,headers=headers)
    assert authorized.status_code==200 and authorized.json()['status']=='AUTHORIZED_NOT_SCHEDULED'
    assert client.post(authority,json=grant,headers=headers).json()==authorized.json()
    replay=client.post('/api/admin/research/'+row['id']+'/report-editions',headers=headers,
        json={'confirm_presentation_only':True,'source_sha256':digest})
    assert replay.status_code==200 and replay.json()['business']['id']==brief['id']
    assert client.get('/api/research?q=geoairesume').json()['rows'][0]['delivery_status']=='AUTHORIZED_NOT_SCHEDULED'
    assert count(db,deliveries)==0 and count(db,reports)==3
    idle=worker.tick(db,ingest_forms=False,business_queue=True,max_jobs=1,engine_factory=Engine,mail_factory=no_mail)
    assert idle['processed_stages']==0 and len(calls)==3

    # A later business presentation keeps the technical bytes and never
    # inherits an approval tied to the old business document's exact ID.
    monkeypatch.setattr(report_editions,'PRESENTATION_VERSION',newest_presentation)
    from outreach_agent import technical_brief
    monkeypatch.setattr(technical_brief,'build_technical_docx',
        lambda *args,**kw:pytest.fail('Re-rendering the established technical packet is unnecessary'))
    revised=client.post('/api/admin/research/'+row['id']+'/report-editions',headers=headers,
        json={'confirm_presentation_only':True,'source_sha256':digest})
    assert revised.status_code==200,revised.text
    new_pair=revised.json()
    assert new_pair['business']['id']!=brief['id']
    assert new_pair['technical']['sha256']==technical['sha256']
    assert client.get('/api/research?q=geoairesume').json()['rows'][0]['report_editions']['business']['review_status']=='PENDING_REVIEW'
    assert client.post(review,json=approve,headers=headers).status_code==403
    assert count(db,deliveries)==0 and count(db,reports)==5 and len(calls)==3


def test_v3_controlled_run_archives_v2_admin_review_without_automatic_claim(db):
    from outreach_v2 import worker
    original=_authorized_leased_job(db)
    class OriginalEngine:
        def reconcile(self,key):return _completed_engine_result(original)
    research_step(db,original,OriginalEngine)
    result=_business_envelope(original,measured=False)
    class V2:
        def reconcile(self,key):return {'job_id':key,'status':'COMPLETED','result':result}
    old_info=worker.business_report_step(db,original,V2,review_only=True,version='business-v2')
    assert old_info['quality_status']=='INCOMPLETE_DRAFT'
    with db.transaction(serialized=True) as c:
        old=dict(c.execute(select(reports).where(reports.c.id==old_info['report_id'])).mappings().one())
        c.execute(jobs.update().values(lease_token=None,lease_until=None))
    assert worker.claim(db,scheduled=True,business_queue=True) is None
    calls=[]
    class V3:
        def reconcile(self,key):
            assert key=='outreach-v2:'+original['invitation_id']+':business-v3'
            calls.append(('reconcile',key))
            return {'job_id':key,'status':'BLOCKED_CONFIGURATION'}
        def start_versioned(self,*_):
            pytest.fail('A saved blocked checkpoint must never create another job')
        def advance(self,key):
            assert key==calls[0][1]
            calls.append(('advance',key))
            return {'job_id':key,'status':'COMPLETED','result':_v3_envelope(original)}
    outcome=worker.run_exact_business_report(db,original['id'],V3)
    assert [action for action,_ in calls]==['reconcile','advance']
    repeat=worker.run_exact_business_report(db,original['id'],
        lambda:pytest.fail('An already saved report requires no Engine request'),version='business-v3')
    assert repeat==outcome
    assert outcome['report_id']!=old['id'] and outcome['quality_status']=='READY_FOR_ADMIN_REVIEW'
    with db.transaction() as c:
        preserved=c.execute(select(reports).where(reports.c.id==old['id'])).mappings().one()
        assert preserved['document']==old['document'] and preserved['sha256']==old['sha256'] and not preserved['is_active']
        assert c.scalar(select(jobs.c.stage))==worker.BUSINESS_REVIEW_STAGE
    assert count(db,deliveries)==0 and count(db,submissions)==1


def test_experiment_upgrade_reuses_v3_checkpoint_but_protects_approved_report(db):
    from outreach_agent.report_quality import EXPERIMENT_V1
    from outreach_v2 import worker
    original=_authorized_leased_job(db)
    class Legacy:
        def reconcile(self,key):return _completed_engine_result(original)
    research_step(db,original,Legacy)
    previous=_v3_envelope(original)
    class Previous:
        def reconcile(self,key):return {'job_id':key,'status':'COMPLETED','result':previous}
    info=worker.business_report_step(db,original,Previous,review_only=True,version='business-v3')
    old_id=info['report_id']
    with db.transaction() as c:
        old=dict(c.execute(select(reports).where(reports.c.id==old_id)).mappings().one())
        c.execute(jobs.update().values(lease_token=None,lease_until=None))
        c.execute(report_reviews.insert().values(id='prior-review',report_id=old_id,document_sha256=old['sha256'],
            decision='APPROVED',reviewer_email='admin@example.org',reviewed_at='2026-12-16T15:00:00+00:00'))
    with pytest.raises(ConfigurationBlocked,match='approved report'):
        worker.run_exact_business_report(db,original['id'],lambda:pytest.fail('No spend before supersession gate'))
    with db.transaction() as c:
        c.execute(report_reviews.insert().values(id='requires-changes',report_id=old_id,document_sha256=old['sha256'],
            decision='CHANGES_REQUESTED',reviewer_email='admin@example.org',reviewed_at='2026-12-16T16:00:00+00:00'))
    calls=[]
    class Experimental:
        def reconcile(self,key):
            assert key=='outreach-v2:'+original['invitation_id']+':'+EXPERIMENT_V1
            calls.append('reconcile')
            return {'job_id':key,'status':'BLOCKED_CONFIGURATION'}
        def start_versioned(self,*_):pytest.fail('A known Engine checkpoint never starts a second job')
        def advance(self,key):
            calls.append('advance')
            return {'job_id':key,'status':'COMPLETED','result':_experiment_envelope(original,version=EXPERIMENT_V1)}
    outcome=worker.run_exact_business_report(db,original['id'],Experimental)
    assert calls==['reconcile','advance'] and outcome['quality_status']=='READY_FOR_ADMIN_REVIEW'
    with db.transaction() as c:
        archived=c.execute(select(reports).where(reports.c.id==old_id)).mappings().one()
        assert archived['document']==old['document'] and not archived['is_active']
        assert worker.report_admission(c,original['id'],outcome['report_id'])['admission_mode']=='controlled'
    assert count(db,report_reviews)==2 and count(db,deliveries)==0



@pytest.mark.parametrize('analysis_pending',[False,True,'refine'])
def test_experiment_v2_uses_only_exact_unapproved_v1_draft_and_replays_without_engine(db,analysis_pending):
    from outreach_agent.report_quality import EXPERIMENT_V1,EXPERIMENT_V2,EXPERIMENT_VERSION
    from outreach_v2 import worker
    original=_authorized_leased_job(db)
    class Legacy:
        def reconcile(self,key):return _completed_engine_result(original)
    research_step(db,original,Legacy)
    first=_v3_envelope(original)
    class V3:
        def reconcile(self,key):return {'job_id':key,'status':'COMPLETED','result':first}
    worker.business_report_step(db,original,V3,review_only=True,version='business-v3')
    with db.transaction() as c:
        c.execute(jobs.update().values(lease_token=None,lease_until=None))
    no_engine=lambda:pytest.fail('An ineligible or already saved follow-up must not reach Engine')
    with pytest.raises(ConfigurationBlocked,match='not bound'):
        worker.run_exact_business_report(db,original['id'],no_engine,version=EXPERIMENT_V2)
    v1=_experiment_envelope(original,version=EXPERIMENT_V1)
    v1['report_evidence']['controlled_intervention']={'status':'BLOCKED','reason':'No identical experiment context.'}
    class V1:
        def reconcile(self,key):
            assert key.endswith(':'+EXPERIMENT_V1)
            return {'job_id':key,'status':'COMPLETED','result':v1}
    initial=worker.run_exact_business_report(db,original['id'],V1,version=EXPERIMENT_V1)
    assert initial['quality_status']=='INCOMPLETE_DRAFT'
    with pytest.raises(ConfigurationBlocked,match='Explicitly confirm'):
        worker.run_exact_business_report(db,original['id'],no_engine)
    with db.transaction() as c:
        old=dict(c.execute(select(reports).where(reports.c.id==initial['report_id'])).mappings().one())
        c.execute(report_reviews.insert().values(id='v1-approved',report_id=old['id'],document_sha256=old['sha256'],
            decision='APPROVED',reviewer_email='admin@example.org',reviewed_at='2026-12-16T15:00:00+00:00'))
        c.execute(report_reviews.insert().values(id='draft-changes',report_id=old['id'],document_sha256=old['sha256'],
            decision='CHANGES_REQUESTED',reviewer_email='admin@example.org',reviewed_at='2026-12-16T16:00:00+00:00'))
    with pytest.raises(ConfigurationBlocked,match='previously approved'):
        worker.run_exact_business_report(db,original['id'],no_engine,version=EXPERIMENT_V2)
    with db.transaction() as c:
        c.execute(report_reviews.delete().where(report_reviews.c.id=='v1-approved'))
        c.execute(jobs.update().values(status='COMPLETED'))
    with pytest.raises(ConfigurationBlocked,match='not bound'):
        worker.run_exact_business_report(db,original['id'],no_engine,version=EXPERIMENT_V2)
    with db.transaction() as c:
        c.execute(jobs.update().values(status='DRAFT_INCOMPLETE'))
        consent_before=dict(c.execute(select(submissions)).mappings().one())
    calls=[]
    class V2:
        key='outreach-v2:'+original['invitation_id']+':'+EXPERIMENT_V2
        def reconcile(self,key):
            calls.append('reconcile')
            assert key==self.key
            return None
        def start_versioned(self,key,payload):
            calls.append('submit')
            assert key==self.key
            assert payload=={'report_version':EXPERIMENT_V2,'invitation_id':original['invitation_id'],
                'submission_id':original['submission_id'],'profile_id':'a','website':'https://geo-ai-resume.vercel.app'}
            return {'job_id':key,'status':'QUEUED'}
        def advance(self,key):
            assert key==self.key
            calls.append('advance')
            prior=_experiment_envelope(original,version=EXPERIMENT_V2)
            if analysis_pending:
                prior['report_evidence']['semantic_analysis']['status']='INCOMPLETE'
            return {'job_id':key,'status':'COMPLETED','result':prior}
    final=worker.run_exact_business_report(db,original['id'],V2,version=EXPERIMENT_V2)
    assert final['quality_status']==('INCOMPLETE_DRAFT' if analysis_pending else 'READY_FOR_ADMIN_REVIEW') and calls==['reconcile','submit','advance']
    assert worker.run_exact_business_report(db,original['id'],no_engine,version=EXPERIMENT_V2)==final
    assert count(db,jobs)==1 and count(db,reports)==3 and count(db,deliveries)==0
    with db.transaction() as c:
        archived=c.execute(select(reports).where(reports.c.id==old['id'])).mappings().one()
        assert not archived['is_active'] and archived['document']==old['document'] and archived['sha256']==old['sha256']
        assert dict(c.execute(select(submissions)).mappings().one())==consent_before
        assert worker.report_admission(c,original['id'],final['report_id'])['admission_mode']=='controlled'


    if not analysis_pending:
        with pytest.raises(ConfigurationBlocked,match='not bound'):
            worker.run_exact_business_report(db,original['id'],no_engine,version=EXPERIMENT_VERSION)
        return
    completed=_experiment_envelope(original)
    class Analysis:
        def reconcile(self,key):
            assert key.endswith(':'+EXPERIMENT_VERSION)
            return {'job_id':key,'status':'COMPLETED','result':completed}
    experiment=completed['report_evidence']['controlled_intervention']
    saved=experiment['samples'][0]['provider_response_id']
    experiment['samples'][0]['provider_response_id']='different'
    with pytest.raises(ConfigurationBlocked,match='preserve the saved intervention'):
        worker.run_exact_business_report(db,original['id'],Analysis,version=EXPERIMENT_VERSION)
    experiment['samples'][0]['provider_response_id']=saved
    if analysis_pending=='refine':
        completed['report_evidence']['semantic_analysis']['status']='INCOMPLETE'
    followup=worker.run_exact_business_report(db,original['id'],Analysis,version=EXPERIMENT_VERSION)
    assert followup['quality_status']==('INCOMPLETE_DRAFT' if analysis_pending=='refine' else 'READY_FOR_ADMIN_REVIEW')
    assert worker.run_exact_business_report(db,original['id'],no_engine,version=EXPERIMENT_VERSION)==followup
    assert count(db,jobs)==1 and count(db,reports)==4 and count(db,deliveries)==0
    with db.transaction() as c:
        assert dict(c.execute(select(submissions)).mappings().one())==consent_before
        assert worker.report_admission(c,original['id'],followup['report_id'])['admission_mode']=='controlled'


    from outreach_agent.report_quality import EXPERIMENT_REFINEMENT_VERSION as V4
    if analysis_pending!='refine':
        with pytest.raises(ConfigurationBlocked, match="not bound"):
            worker.run_exact_business_report(db, original['id'], no_engine, version=V4)
        return
    with pytest.raises(ConfigurationBlocked,match='Explicitly confirm'):
        worker.run_exact_business_report(db, original['id'], no_engine)
    recovered=_experiment_envelope(original,version=V4)
    class Refined:
        def reconcile(self,key):
            assert key.endswith(':'+V4)
            return {'job_id':key,'status':'COMPLETED','result':recovered}
    paid=recovered['report_evidence']['controlled_intervention']['samples'][0]
    paid['provider_response_id']='different'
    with pytest.raises(ConfigurationBlocked,match='preserve the saved intervention'):
        worker.run_exact_business_report(db,original['id'],Refined,version=V4)
    paid['provider_response_id']=saved
    latest=worker.run_exact_business_report(db,original['id'],Refined,version=V4)
    assert latest['quality_status']=='READY_FOR_ADMIN_REVIEW'
    assert worker.run_exact_business_report(db,original['id'],no_engine,version=V4)==latest
    assert count(db,jobs)==1 and count(db,reports)==5 and count(db,deliveries)==0
    with db.transaction() as c:
        assert dict(c.execute(select(submissions)).mappings().one())==consent_before
        assert worker.report_admission(c,original['id'],latest['report_id'])['admission_mode']=='controlled'
        assert not c.scalar(select(reports.c.is_active).where(reports.c.id==followup['report_id']))

    from outreach_agent.report_quality import EXPERIMENT_DEPTH_VERSION as V5
    assert worker.next_controlled_report_version(V4, 'COMPLETED')==V5
    assert worker.next_controlled_report_version(V4, 'DRAFT_INCOMPLETE') is None
    from outreach_agent.report_quality import EXPERIMENT_SOURCE_VERSION as V6
    from outreach_agent.report_quality import EXPERIMENT_FINAL_VERSION as V8
    assert worker.next_controlled_report_version(V5, 'COMPLETED') == V8
    with db.transaction() as c:
        saved_v4=dict(c.execute(select(reports).where(reports.c.id==latest['report_id'])).mappings().one())
        c.execute(report_reviews.insert().values(id='v4-old-approval',report_id=saved_v4['id'],document_sha256=saved_v4['sha256'],
            decision='APPROVED',reviewer_email='admin@example.org',reviewed_at='2026-12-16T15:00:00+00:00'))
        c.execute(report_reviews.insert().values(id='v4-later-review',report_id=saved_v4['id'],document_sha256=saved_v4['sha256'],
            decision='CHANGES_REQUESTED',reviewer_email='admin@example.org',reviewed_at='2026-12-16T16:00:00+00:00'))
    with pytest.raises(ConfigurationBlocked,match='previously approved'):
        worker.run_exact_business_report(db,original['id'],no_engine,version=V5)
    with db.transaction() as c:
        c.execute(report_reviews.delete().where(report_reviews.c.report_id==saved_v4['id']))
    v5,_=_depth_case(original)
    class Depth:
        def reconcile(self,key):
            assert key.endswith(':'+V5)
            return {'job_id':key,'status':'COMPLETED','result':v5}
    changed=v5['report_evidence']['queries'][0]
    name=changed['text']
    changed['text']='Changed baseline text'
    with pytest.raises(ConfigurationBlocked,match='preserve the captured baseline'):
        worker.run_exact_business_report(db,original['id'],Depth,version=V5)
    changed['text']=name
    expanded=worker.run_exact_business_report(db,original['id'],Depth,version=V5)
    assert expanded['quality_status']=='READY_FOR_ADMIN_REVIEW' and expanded['review_only']
    assert worker.run_exact_business_report(db,original['id'],no_engine,version=V5)==expanded
    assert count(db,jobs)==1 and count(db,reports)==6 and count(db,deliveries)==0
    with db.transaction() as c:
        archived=c.execute(select(reports).where(reports.c.id==saved_v4['id'])).mappings().one()
        assert not archived['is_active'] and archived['document']==saved_v4['document']
        assert dict(c.execute(select(submissions)).mappings().one())==consent_before
        assert worker.report_admission(c,original['id'],expanded['report_id'])['admission_mode']=='controlled'
    with pytest.raises(ConfigurationBlocked,match='completed expanded search'):
        worker.run_exact_business_report(db,original['id'],no_engine,version=V6)



def _depth_case(original):
    from outreach_agent.report_quality import EXPERIMENT_DEPTH_VERSION, DEPTH_METRICS
    result=_experiment_envelope(original,version=EXPERIMENT_DEPTH_VERSION)
    evidence=result['report_evidence']
    old=evidence['controlled_intervention']
    tested=evidence['recommendations'][-1]
    from hashlib import sha256
    arms={}
    samples=[]
    for arm in ("original","treatment"):
        values={"target_listed":1,"target_position":1,"target_reciprocal_rank":1,"target_source_cited":1,
                "fact_quote_support":1,"required_fact_coverage":float(arm=="treatment")}
        arms[arm]={"valid_samples":2,**{key:{"mean":value,"scored_samples":2} for key,value in values.items()}}
        samples.extend({"pair_index":i,"condition":arm,"provider_response_id":f"depth-{i}-{arm}","metrics":dict(values),
                        "captured_at":"2026-12-16T14:30:00+00:00","answer":"Fixture report answer"} for i in (1,2))
    evaluation={**old,"protocol":"bounded-geo-depth/v1","sampling_protocol":old["protocol"],
                "recommendation_id":tested["id"],"target_url":tested["page_url"],
                "proposed_copy_sha256":sha256(tested["proposed_copy"].encode()).hexdigest(),
                "evaluation_record_id":"depth-evaluation-xyz","samples":samples,"arms":arms,"fact_checks":[],
                "paired_deltas":[{"pair_index":i,**{name:int(name=="required_fact_coverage") for name in DEPTH_METRICS}}
                                 for i in (1,2)]}
    evidence["deep_study"]={"new_candidate_ids":[tested["id"]],"evaluations":[evaluation]}
    return result,evaluation


def _routine_envelope_fixture(job):
    """Mock paid outputs only; the actual validators and renderers remain active."""
    from outreach_agent.report_quality import ROUTINE_VERSION, SOURCE_PROTOCOL
    result=_experiment_envelope(job,version=ROUTINE_VERSION)
    evidence=result["report_evidence"]
    evidence.pop("controlled_intervention")
    tested=evidence["recommendations"][-1]
    page=next(row for row in evidence["pages"] if row["id"]==tested["evidence_ids"][0])
    question=next(row for row in evidence["queries"] if row["id"] in tested["related_query_ids"])
    actual_before=page["excerpt"]
    actual_after=tested["proposed_copy"]
    original_sha=sha(actual_before)
    pair_plan=sha(dump({"query":question,"source":page["url"],"before":actual_before,"after":actual_after,
                        "arms":[[1,"original"],[1,"treatment"],[2,"treatment"],[2,"original"]]}))
    criterion="in Cambridge, Massachusetts"
    model_output={
        "original":{"detail_quotes":[{"source":1,"quote":"In-person application workshops"}]},
        "treatment":{"detail_quotes":[{"source":1,"quote":"application workshop in Cambridge, Massachusetts"}]},
    }
    samples=[]
    arms={}
    for arm in ("original","treatment"):
        value=int(arm=="treatment")
        arms[arm]={"valid_samples":2,"target_source_cited":{"mean":1,"scored_samples":2},
                   "fact_quote_support":{"mean":1,"scored_samples":2},
                   "required_fact_coverage":{"mean":value,"scored_samples":2}}
    for second,(pair,arm) in enumerate(((1,"original"),(1,"treatment"),(2,"treatment"),(2,"original"))):
        value=int(arm=="treatment")
        samples.append({"pair_index":pair,"condition":arm,"provider_response_id":f"routine-sample-{pair}-{arm}",
            "captured_at":f"2026-12-16T14:30:0{second}+00:00","answer":json.dumps(model_output[arm]),
            "metrics":{"target_source_cited":1,"fact_quote_support":1,"required_fact_coverage":value,
                       "emitted_fact_quotes":1,"supported_fact_quotes":1,
                       "required_facts_recovered":["workshop-location"] if value else []}})
    trial={
        "status":"COMPLETE","protocol":SOURCE_PROTOCOL,"sampling_protocol":"outreach-controlled-intervention/v1",
        "mode":"source_only_fact_extraction","environment":"controlled_single_first_party_context",
        "experiment_id":109,"recommendation_id":tested["id"],"target_url":tested["page_url"],
        "query_id":question["id"],"query_text":question["text"],"proposed_copy_sha256":sha(actual_after),
        "original_sha256":original_sha,"treatment_sha256":sha(actual_after),"plan_sha256":pair_plan,
        "evaluation_record_id":"routine-depth:"+pair_plan,"model":"gpt-6-luna",
        "settings":{"repetitions_per_condition":2,"web_search":False},"references":[],
        "target_source":{"evidence_id":page["id"],"url":page["url"],"content_sha256":original_sha,
                         "snapshot_sha256":page["content_sha256"],"captured_at":"2026-12-16T14:00:00+00:00"},
        "fact_checks":[{"id":"workshop-location","page_id":page["id"],"quote":page["excerpt"],"criterion":criterion}],
        "samples":samples,"arms":arms,
        "paired_deltas":[{"pair_index":i,"target_source_cited":0,"fact_quote_support":0,
                          "required_fact_coverage":1} for i in (1,2)],
        "metric_definitions":{"target_source_cited":"Cited destination page",
                              "fact_quote_support":"Quotes verified against captured text",
                              "required_fact_coverage":"Predefined location facts recovered"},
        "limitations":["Controlled supplied page only; not a live ranking."],
    }
    evidence["deep_study"]={"new_candidate_ids":[tested["id"]],"evaluations":[trial],"status":"COMPLETE",
        "expanded_discovery":{"status":"UNAVAILABLE","reason":"No additional intent qualified."}}
    evidence["final_study"]={
        "expanded_grounded":{"status":"UNAVAILABLE","observations":[],"reason":"No additional intent qualified."},
        "competitive_evaluation":{"status":"NOT_RUN","reason":"No eligible matched comparison was available."}}
    return result


def test_experiment_depth_docx_keeps_audit_separate_and_does_not_claim_fake_gains(tmp_path):
    from docx import Document
    from outreach_agent.business_reporting import generate_business_report
    from outreach_agent.report_quality import assess_report
    job={'invitation_id':'inv-test','submission_id':'submission-test'}
    result,data=_depth_case(job)
    evidence=result['report_evidence']
    competitor=evidence['competitors'][0]
    evidence['competitors'].append(dict(competitor))
    evidence['findings'].append(dict(evidence['findings'][0],
         observation="This is a complete sentence. The archived long sentence does not state wh"))
    assert not assess_report(result)
    path=tmp_path/'depth.docx'
    generate_business_report(result,path,Path('templates/company_geo_analysis_report_template.docx'))
    doc=Document(path)
    paragraphs='\n'.join(p.text for p in doc.paragraphs)
    body,appendix=paragraphs.split('Appendix A · Technical evidence')
    assert appendix.count('\n'+competitor['name']+'\n')==1
    assert 'This is a complete sentence.' in appendix and 'does not state wh' not in paragraphs
    assert 'First-party facts and additional findings' not in body
    assert 'Review first for clearer answers' in body and 'Consumer' not in body
    assert 'depth-evaluation-xyz' not in body and 'depth-evaluation-xyz' in appendix
    assert 'Plan fingerprint' not in body and 'Plan fingerprint' in appendix
    data['arms']['treatment']['required_fact_coverage']['mean']=.5
    assert any('lacks valid responses' in issue for issue in assess_report(result))
    generate_business_report(result,path,Path('templates/company_geo_analysis_report_template.docx'))
    assert 'Review first for clearer answers' not in '\n'.join(p.text for p in Document(path).paragraphs)


@pytest.mark.parametrize('version_number',[6,7])
def test_experiment_source_only_reports_facts_without_rank(tmp_path,version_number):
    from docx import Document
    from outreach_agent.business_reporting import generate_business_report
    from outreach_agent.report_quality import (
        EXPERIMENT_SOURCE_VERSION, SOURCE_PROTOCOL, SOURCE_METRICS, assess_report, depth_evaluation
    )
    result,data=_depth_case({'invitation_id':'inv-test','submission_id':'submission-test'})
    result['report_version']=f'business-v3-experiment-v{version_number}'
    evidence=result['report_evidence']
    candidate=evidence['recommendations'][-1]
    gold=candidate['original_quote']
    page=next(row for row in evidence['pages'] if row['id']==candidate['evidence_ids'][0])
    data.update(protocol=SOURCE_PROTOCOL,mode='source_only_fact_extraction',
                environment='controlled_single_first_party_context',references=[],
                fact_checks=[{'id':'gold','page_id':page['id'],'quote':gold,'criterion':'in Cambridge, Massachusetts'}],
                target_source={'evidence_id':page['id'],'url':candidate['page_url'],
                    'content_sha256':data['original_sha256'],'snapshot_sha256':page['content_sha256'],
                    'captured_at':'2026-12-16T14:30:00+00:00'})
    for sample in data['samples']:
        outcome=sample['condition']=='treatment'
        sample['metrics']={key:sample['metrics'][key] for key in SOURCE_METRICS}
        sample['metrics'].update(emitted_fact_quotes=1,supported_fact_quotes=1,
                                 required_facts_recovered=['gold'] if outcome else [])
    for arm in data['arms'].values():
        for key in set(arm)-set(SOURCE_METRICS)-{'valid_samples'}:
            del arm[key]
    for deltas in data['paired_deltas']:
        for key in set(deltas)-set(SOURCE_METRICS)-{'pair_index'}:
            del deltas[key]
    candidate["validation"]="No verified comparison corpus: not a controlled test. Compare when the page is"
    evidence["recommendations"][0]["validation"]="Confirm the page loads. Retest when the listing is"
    evidence["competitor_evidence"][0]["excerpt"]="Your browser does not support the video tag. Bring a current draft to the workshop."
    original=evidence["controlled_intervention"]
    for sample in original["samples"]:
        sample.update(answer="Observation for a test fixture [1]",citation_count=1,pawc=1,visibility_score=1)
    for delta in original["paired_deltas"]:
        delta.update(citation_count=0,pawc=0,visibility_score=0)
    assert depth_evaluation(data,evidence,evidence['identity']['website'])
    assert not assess_report(result)
    path=tmp_path/'source-only.docx'
    generate_business_report(result,path,Path('templates/company_geo_analysis_report_template.docx'))
    doc=Document(path)
    paragraphs='\n'.join(p.text for p in doc.paragraphs)
    assert 'Shortlist placement and public ranking are not applicable' in paragraphs
    assert 'Single source snapshot' in paragraphs
    assert 'Other edits have not been tested' not in paragraphs
    assert 'No verified comparison corpus: not a controlled test' not in paragraphs
    assert 'Retest when the listing is' not in paragraphs
    assert 'Your browser does not support the video tag' not in paragraphs
    assert 'No ranking is scored.' in paragraphs

    measures=[cell.text for table in doc.tables for row in table.rows for cell in row.cells]
    assert 'Preselected details reproduced' in measures and 'Mean shortlist position when listed' not in measures
    data['samples'][0]['metrics']['target_position']=1
    assert not depth_evaluation(data,evidence,evidence['identity']['website'])


def test_experiment_locked_layout_preview_is_admin_read_only_and_not_a_review_copy(db,monkeypatch):
    from argon2 import PasswordHasher
    from docx import Document
    from fastapi.testclient import TestClient
    from hashlib import sha256
    from outreach_agent.report_quality import EXPERIMENT_LOCKED_VERSION as version, RENDERER
    from outreach_v2.app import create_app
    from outreach_v2 import worker
    from outreach_v2.migrate import dump
    original=_authorized_leased_job(db)
    def completed():
        case,_=_depth_case(original)
        exact=_experiment_envelope(original,version=version)
        exact["report_evidence"]["deep_study"]=case["report_evidence"]["deep_study"]
        return exact
    result=completed()
    report_id=worker._business_report_id(original["id"],result)
    document=io.BytesIO()
    old=Document()
    old.add_paragraph("Original administrator review copy.")
    old.save(document)
    blob=document.getvalue()
    digest=sha256(blob).hexdigest()
    with db.transaction() as c:
        c.execute(jobs.update().where(jobs.c.id==original["id"]).values(status='COMPLETED',stage='ADMIN_REVIEW',
            property_id=result['property_id'],result_id=result['record_id'],result=dump(result),lease_token=None,lease_until=None))
        recipient=c.scalar(select(invitations.c.recipient).where(invitations.c.id==original['invitation_id']))
        c.execute(reports.insert().values(id=report_id,job_id=original['id'],recipient=recipient,
            result_id=result['record_id'],document=blob,sha256=digest,is_active=True,renderer_version=RENDERER,
            created_at='2026-12-16T14:30:00+00:00'))
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db))
    path=f"/api/reports/{report_id}/layout-preview"
    assert client.get(path).status_code in (401,403)
    login=client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    assert login.status_code==200
    preview=client.get(path)
    assert preview.status_code==200,preview.text
    assert preview.headers['x-source-report-sha256']==digest
    assert preview.headers['x-report-preview-sha256']==sha256(preview.content).hexdigest()
    assert 'no-store' in preview.headers['cache-control']
    assert 'NOT AN APPROVAL COPY' in '\n'.join(p.text for p in Document(io.BytesIO(preview.content)).paragraphs)
    assert client.get(f"/api/reports/{report_id}").content==blob
    assert count(db,reports)==1 and count(db,deliveries)==0 and count(db,report_reviews)==0
    with db.transaction() as c:
        c.execute(report_reviews.insert().values(id='render-marked-approved',report_id=report_id,document_sha256=digest,
            decision='APPROVED',reviewer_email='admin@example.org',reviewed_at='2026-12-16T15:30:00+00:00'))
    assert client.get(path).status_code==409


def test_experiment_source_parent_requires_genuine_expanded_search_and_no_candidate():
    from copy import deepcopy
    from outreach_v2.worker import source_only_parent_eligible,source_locked_parent_eligible,next_controlled_report_version
    from outreach_agent.report_quality import EXPERIMENT_DEPTH_VERSION, EXPERIMENT_SOURCE_VERSION, EXPERIMENT_LOCKED_VERSION, EXPERIMENT_FINAL_VERSION
    result,_=_depth_case({'invitation_id':'inv-test','submission_id':'submission-test'})
    evidence=result['report_evidence']
    old=next(row for row in evidence['visibility']['observations'] if row['platform_id']=='exa')
    new=deepcopy(old)
    old['status']='UNAVAILABLE'
    query=next(row for row in evidence['queries'] if row['id']==new['query_id'])
    depth=evidence['deep_study']
    depth['expanded_discovery']={'status':'COMPLETE','protocol':'bounded-geo-depth/v1','platform_id':'exa',
                                  'queries':[query],'observations':[new]}
    assert not source_only_parent_eligible(result)
    depth.update(new_candidate_ids=[],evaluations=[])
    assert source_only_parent_eligible(result)
    assert next_controlled_report_version(EXPERIMENT_DEPTH_VERSION,'COMPLETED')==EXPERIMENT_FINAL_VERSION
    assert next_controlled_report_version(EXPERIMENT_DEPTH_VERSION,'DRAFT_INCOMPLETE') is None
    assert not source_locked_parent_eligible(result)
    depth.update(status="PARTIAL",editorial={"diagnostics":[{"code":"NUMBERS_OR_POLICIES_REQUIRE_VERBATIM_SOURCE"}]})
    assert source_locked_parent_eligible(result)
    assert next_controlled_report_version(EXPERIMENT_SOURCE_VERSION,'COMPLETED')==EXPERIMENT_FINAL_VERSION
    assert next_controlled_report_version(EXPERIMENT_SOURCE_VERSION,'DRAFT_INCOMPLETE') is None
    assert next_controlled_report_version(EXPERIMENT_LOCKED_VERSION,'COMPLETED')==EXPERIMENT_FINAL_VERSION
    from outreach_agent.report_quality import EXPERIMENT_GROUNDED_RETRY_VERSION
    assert next_controlled_report_version(EXPERIMENT_FINAL_VERSION,'COMPLETED')==EXPERIMENT_GROUNDED_RETRY_VERSION
    assert next_controlled_report_version(EXPERIMENT_GROUNDED_RETRY_VERSION,'COMPLETED') is None
    new['measured_at']=None
    assert not source_only_parent_eligible(result)


def test_experiment_final_separates_exa_and_openai_intent_cohorts(tmp_path):
    from copy import deepcopy
    from docx import Document
    from outreach_agent.business_reporting import generate_business_report
    from outreach_agent.report_quality import EXPERIMENT_FINAL_VERSION,GROUNDED_PLATFORM,assess_report
    result=_experiment_envelope({'invitation_id':'inv-test','submission_id':'submission-test'},version=EXPERIMENT_FINAL_VERSION)
    evidence=result["report_evidence"]
    original=evidence["visibility"]["observations"]
    site=evidence["identity"]["website"]
    def add_target(row):
        row["results"].append({"rank":2,"title":"Official site","url":site,
                               "source_id":row["source_id"]+":site","is_target":True})
        row.update(target_appeared=True,target_position=2)
    for row in original:
        if row["platform_id"]=="exa":
            add_target(row)
    exa=next(row for row in original if row["platform_id"]=="exa")
    ai=next(row for row in original if row["platform_id"]==GROUNDED_PLATFORM and row["query_id"]=="q2")
    extra_queries,exa_rows,ai_rows=[],[],[]
    for index in (4,5):
        qid=f"q{index}"
        q={"id":qid,"text":f"Which studios offer an evening workshop option {index}?",
           "category":"workshop","intent":f"follow-up {index}","evidence_ids":["home"]}
        evidence["queries"].append(q)
        extra_queries.append(q)
        new_exa=deepcopy(exa)
        new_exa.update(query_id=qid,source_id=f"exa-extra:{qid}",results=[],target_appeared=False,target_position=None)
        if index==4:
            add_target(new_exa)
        exa_rows.append(new_exa)
        original.append({"platform_id":GROUNDED_PLATFORM,"query_id":qid,"status":"UNAVAILABLE","target_resolution":"UNSAMPLED"})
        new_ai=deepcopy(ai)
        new_ai.update(query_id=qid,source_id=f"ai-extra:{qid}",provider_response_id=f"id-for-{qid}")
        ai_rows.append(new_ai)
    evidence["deep_study"]={"new_candidate_ids":[],"evaluations":[],"expanded_discovery":{
        "status":"COMPLETE","protocol":"bounded-geo-depth/v1","platform_id":"exa","queries":extra_queries,"observations":exa_rows}}
    evidence["final_study"]={"expanded_grounded":{"status":"COMPLETE","platform_id":GROUNDED_PLATFORM,
        "queries":extra_queries,"observations":ai_rows},
        "competitive_evaluation":{"status":"NOT_RUN","reason":"No separately validated competing page was used."}}
    assert not assess_report(result),assess_report(result)
    file=tmp_path/'final.docx'
    generate_business_report(result,file,Path('templates/company_geo_analysis_report_template.docx'))
    doc=Document(file)
    table_rows=[[cell.text for cell in row.cells] for table in doc.tables for row in table.rows]
    assert ["Original frozen intents","3/3"] in table_rows
    assert ["Expanded intents","1/2"] in table_rows
    assert ["Combined across both distinct cohorts","4/5"] in table_rows
    assert sum("Excluded from original sample" in row for row in table_rows)==2
    body="\n".join(p.text for p in doc.paragraphs)
    assert "ADMINISTRATOR LAYOUT PREVIEW" not in body
    assert "OpenAI API · follow-up on originally excluded intents: 2 captured." in body
    assert "No validated competitive comparison is available" in body
    from outreach_agent.report_quality import EXPERIMENT_GROUNDED_RETRY_VERSION,exact_grounded_recovery
    from outreach_v2.worker import grounded_retry_parent_eligible
    assert "Exa website appearances: 3/3 original, 1/2 expanded, 4/5 combined." in body
    prior=deepcopy(result)
    first=prior["report_evidence"]["final_study"]["expanded_grounded"]
    first["status"]="PARTIAL"
    original_failed=first["observations"][1]
    original_failed.update(status="UNAVAILABLE",target_resolution="FAILED",target_appeared=None,
                           record_id=original_failed["source_id"])
    assert grounded_retry_parent_eligible(prior)
    retry=deepcopy(result)
    retry["report_version"]=EXPERIMENT_GROUNDED_RETRY_VERSION
    recovered=retry["report_evidence"]["final_study"]["expanded_grounded"]
    recovered["attempt_history"]=[deepcopy(original_failed)]
    active=recovered["observations"][1]
    active.update(source_id="fresh-grounded-v9",record_id="fresh-grounded-v9",provider_response_id="fresh-paid-answer-v9")
    assert exact_grounded_recovery(prior["report_evidence"],retry["report_evidence"],site)
    assert not assess_report(retry)
    generate_business_report(retry,file,Path('templates/company_geo_analysis_report_template.docx'))
    rendered="\n".join(p.text for p in Document(file).paragraphs)
    assert "One earlier response was unusable and excluded from the answer counts." in rendered
    assert "Earlier failed attempt retained for audit" in rendered and "fresh-paid-answer-v9" in rendered
    active["provider_response_id"]=original_failed["provider_response_id"]
    assert not exact_grounded_recovery(prior["report_evidence"],retry["report_evidence"],site)
    first["observations"][0]["target_resolution"]="FAILED"
    assert not grounded_retry_parent_eligible(prior)
    ai_rows[0]["provider_response_id"]=ai["provider_response_id"]
    assert any("expanded answer cohort" in item for item in assess_report(result))


def test_experiment_final_cap_is_only_passed_on_initial_exact_case_start(monkeypatch):
    from outreach_v2 import worker
    from outreach_v2.migrate import dump
    from outreach_agent.report_quality import EXPERIMENT_FINAL_VERSION,EXPERIMENT_LOCKED_VERSION,EXPERIMENT_VERSION,EXPERIMENT_DEPTH_VERSION
    assert worker.validated_case_ceiling(EXPERIMENT_FINAL_VERSION,'3')=='3.00'
    assert worker.validated_case_ceiling(EXPERIMENT_FINAL_VERSION,None) is None
    for bad in ('-1','5.01','NaN','1e0','0',3):
        with pytest.raises(ValueError):
            worker.validated_case_ceiling(EXPERIMENT_FINAL_VERSION,bad)
    with pytest.raises(ValueError):
        worker.validated_case_ceiling(EXPERIMENT_LOCKED_VERSION,'3.00')
    assert worker.next_controlled_report_version(EXPERIMENT_VERSION,'COMPLETED')==EXPERIMENT_DEPTH_VERSION
    monkeypatch.setattr(worker,'_require_research_binding',lambda *_: None)
    receipt=[]
    class Engine:
        state=None
        def reconcile(self,key):
            return self.state
        def start_versioned(self,key,payload):
            receipt.append((key,payload))
            self.state={'job_id':key,'status':'COMPLETED'}
            return self.state
    engine=Engine()
    worker._exact_versioned_execution(None,{},{"id":"invite-test","candidate_id":"profile","website":"https://example.org"},
        {"result":dump({"report_version":EXPERIMENT_LOCKED_VERSION}),"submission_id":"response"},engine,EXPERIMENT_FINAL_VERSION,
        case_budget_ceiling_usd='3.00')
    assert receipt==[("outreach-v2:invite-test:"+EXPERIMENT_FINAL_VERSION,
        {"invitation_id":"invite-test","profile_id":"profile","website":"https://example.org","submission_id":"response",
         "report_version":EXPERIMENT_FINAL_VERSION,"source_report_version":EXPERIMENT_LOCKED_VERSION,"case_budget_ceiling_usd":"3.00"})]
    worker._exact_versioned_execution(None,{},{"id":"invite-test","candidate_id":"profile","website":"https://example.org"},
        {"result":dump({"report_version":EXPERIMENT_LOCKED_VERSION}),"submission_id":"response"},engine,EXPERIMENT_FINAL_VERSION,
        case_budget_ceiling_usd='3.00')
    assert len(receipt)==1
    from outreach_agent.report_quality import EXPERIMENT_GROUNDED_RETRY_VERSION
    engine.state=None
    worker._exact_versioned_execution(None,{},{"id":"invite-test","candidate_id":"profile","website":"https://example.org"},
        {"result":dump({"report_version":EXPERIMENT_FINAL_VERSION}),"submission_id":"response"},engine,EXPERIMENT_GROUNDED_RETRY_VERSION)
    assert len(receipt)==2
    assert receipt[-1][1]=={"invitation_id":"invite-test","profile_id":"profile","website":"https://example.org",
                            "submission_id":"response","report_version":EXPERIMENT_GROUNDED_RETRY_VERSION}
    with pytest.raises(ValueError):
        worker.validated_case_ceiling(EXPERIMENT_GROUNDED_RETRY_VERSION,'3.00')



def test_experiment_v3_neutral_docx_and_exact_quote_requirement(tmp_path):
    from docx import Document
    from outreach_agent.business_reporting import generate_business_report
    from outreach_agent.report_quality import assess_report
    result=_experiment_envelope({'invitation_id':'inv-test','submission_id':'submission-test'})
    evidence=result['report_evidence']
    certificate=evidence['controlled_intervention']
    for row in certificate['samples']:
        row.update(answer="Fixture [1]",citation_count=1,pawc=1,visibility_score=1)
    for row in certificate['paired_deltas']:
        row.update(citation_count=0,pawc=0,visibility_score=0)
    assert not assess_report(result)
    output=tmp_path/'neutral.docx'
    generate_business_report(result,output,Path('templates/company_geo_analysis_report_template.docx'))
    paragraphs='\n'.join(p.text for p in Document(output).paragraphs)
    assert 'Defer this edit.' in paragraphs and 'maximum score' in paragraphs
    assert 'Untested optimization hypothesis' in paragraphs and 'identity-resolved recommendation rate' in paragraphs
    evidence['recommendations'][0].pop('original_quote')
    assert any('copy-ready' in issue for issue in assess_report(result))


def test_experiment_v2_docx_replaces_rank_prose_with_resolved_scope_and_keeps_page_analysis(tmp_path):
    from docx import Document
    from outreach_agent.business_reporting import generate_business_report
    from outreach_agent.report_quality import GROUNDED_PLATFORM,assess_report,website_narrative
    result=_experiment_envelope({'invitation_id':'inv-test','submission_id':'submission-test'})
    evidence=result['report_evidence']
    qid=evidence['queries'][0]['id']
    obs=next(item for item in evidence['visibility']['observations']
             if item['platform_id']==GROUNDED_PLATFORM and item['query_id']==qid)
    obs.update(target_appeared=None,target_recommended=None,target_position=None,
               target_resolution='UNRESOLVED',mentions=None)
    obs['recommendation_entries'][0]['is_target']=None
    evidence['findings'][0].update(
        observation='The inn was recommended #2. The current landing page buries an important service detail.',
        related_observation_ids=[obs['source_id']])
    edit=evidence['recommendations'][0]
    edit.update(problem='It was placed at No. 2. The link to visit information is hard to find.',
                rationale='Put the visit details alongside the workshop overview. The AI ranked it second.',
                related_observation_ids=[obs['source_id']])
    output=tmp_path/'safe.docx'
    generate_business_report(result,output,Path('templates/company_geo_analysis_report_template.docx'))
    paragraphs='\n'.join(p.text for p in Document(output).paragraphs)
    assert 'recommended #2' not in paragraphs and 'placed at No. 2' not in paragraphs and 'ranked it second' not in paragraphs
    assert 'landing page buries an important service detail' in paragraphs
    assert 'link to visit information is hard to find' in paragraphs and 'Put the visit details alongside' in paragraphs
    assert 'target identity unresolved; neither absence nor position is established' in paragraphs
    assert 'An unverified measurement statement was omitted' in paragraphs
    assert 'INCOMPLETE DRAFT' in paragraphs and 'resolved target identity' in ' '.join(assess_report(result))
    assert website_narrative('It was recommended No. 2. Useful next step.')[0]=='Useful next step.'
    edit['proposed_copy']+=' OpenAI recommended us #2.'
    assert any('copy-ready' in issue for issue in assess_report(result))
    generate_business_report(result,output,Path('templates/company_geo_analysis_report_template.docx'))
    paragraphs='\n'.join(p.text for p in Document(output).paragraphs)
    assert 'Replacement copy withheld' in paragraphs and 'OpenAI recommended us #2' not in paragraphs


def test_admin_invites_are_one_time_and_role_scoped(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    csrf=login.json()['csrf'];headers={'X-CSRF-Token':csrf}
    invite_result=client.post('/api/admin/invites',headers=headers,json={'email':'reviewer@businessmail.org','role':'APPROVER'})
    assert invite_result.status_code==200 and invite_result.json()['delivery']=='MANUAL_HANDOFF_REQUIRED'
    token=invite_result.json()['token']
    too_short=client.post('/api/admin/invites/accept',json={'token':token,'password':'lower12char'})
    assert too_short.status_code==422 and too_short.json()['error']=='Password must contain 12 to 1024 characters'
    accepted=client.post('/api/admin/invites/accept',json={'token':token,'password':'lower12char!'})
    assert accepted.status_code==200 and accepted.json()['role']=='APPROVER'
    assert client.post('/api/admin/invites/accept',json={'token':token,'password':'lower12char!'}).status_code==403
    reviewer=TestClient(create_app(db));review_login=reviewer.post('/api/auth/login',json={
        'email':'reviewer@businessmail.org','password':'lower12char!'})
    assert review_login.status_code==200 and review_login.json()['role']=='APPROVER'
    assert reviewer.get('/api/admin/users').status_code==403
    frontend=(Path(__file__).parents[2]/'src/outreach_v2/static/app.js').read_text()
    assert 'unique password of at least 12 characters' in frontend

def test_template_preview_works_without_fixture_and_does_not_persist_or_send(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','chen.yuxuan9@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Yuxuan Chen')
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id='preview-existing-active-template',version=1,
            subject=DEFAULT_INVITATION_SUBJECT,body=DEFAULT_INVITATION_BODY,
            sender='chen.yuxuan9@northeastern.edu',sender_name='Yuxuan Chen',active=True,
            created_by='test',created_at=now(),template_kind='INVITATION',
            reply_to='chen.yuxuan9@northeastern.edu',researcher_name='Yuxuan Chen',
            university_affiliation='Northeastern University'))
        before={table.name:c.scalar(select(func.count()).select_from(table)) for table in (batches,invitations,events)}
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    samples=client.get('/api/admin/email-templates/preview-samples',headers=headers)
    assert samples.status_code==200 and samples.json()['samples']==[]
    active=client.get('/api/admin/email-templates',headers=headers).json()['rows'][0]
    preview=client.post(f"/api/admin/email-templates/{active['id']}/preview",headers=headers,json={
        'company_name':'Preview Company','subject':DEFAULT_INVITATION_SUBJECT,
        'body':DEFAULT_INVITATION_BODY.replace('Hi there,','Hi there,\n\nA local draft edit.')})
    assert preview.status_code==200
    result=preview.json()
    assert result['status']=='REVIEW_PREVIEW_NOT_SENT' and result['sent'] is False
    assert result['persisted_invitation'] is False and result['sample'] is None
    assert result['reference']=='PREVIEW-NOT-SENDABLE'
    assert result['body'].startswith('Hi there,\n\nA local draft edit.')
    assert 'Click here\nInvitation reference:' in result['body'] and 'entry.1505759718=PREVIEW-NOT-SENDABLE' in result['questionnaire_url'] and 'entry.1505759718=' not in result['body']
    with db.transaction() as c:
        after={table.name:c.scalar(select(func.count()).select_from(table)) for table in (batches,invitations,events)}
    assert after==before

def test_admin_can_version_existing_questionnaire_and_email_preset(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false');monkeypatch.setenv('OUTREACH_REPORT_SENDER','reports@businessmail.org')
    for key in ('OUTREACH_GRAPH_TENANT_ID','OUTREACH_GRAPH_CLIENT_ID','OUTREACH_GRAPH_CLIENT_SECRET'):monkeypatch.setenv(key,'test-configured')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    form='https://docs.google.com/forms/d/e/existing-form-id/viewform'
    monkeypatch.setenv('GEO_RESEARCH_FORM_URL',form);monkeypatch.setenv('GEO_RESEARCH_FORM_ENTRY_ID','entry.123456')
    first=client.post('/api/admin/questionnaires',headers=headers,json={'form_url':form,
        'field_map':{'invitation_reference_entry_id':'entry.123456'}})
    second=client.post('/api/admin/questionnaires',headers=headers,json={'form_url':form,
        'field_map':{'invitation_reference_entry_id':'entry.123456'}})
    assert first.status_code==second.status_code==200
    question_rows=client.get('/api/admin/questionnaires').json()['rows']
    assert len(question_rows)==2 and [r['active'] for r in question_rows]==[True,False]
    saved=client.post('/api/admin/email-templates',headers=headers,json={'kind':'REPORT','subject':'{{company_name}} research report',
        'body':'Hello {{company_name}}, the {{report_name}} is ready. Reply to {{reply_to}}.',
        'sender':'reports@businessmail.org','sender_name':'Yuxuan Chen','reply_to':'reply@northeastern.edu',
        'researcher_name':'Yuxuan Chen','university_affiliation':'Northeastern University'})
    assert saved.status_code==200 and saved.json()['sender_configured'] is True and saved.json()['active'] is True
    report_rows=client.get('/api/admin/email-templates').json()
    assert any(s['kind']=='REPORT' and s['email']=='reports@businessmail.org' for s in report_rows['authorized_senders'])
    assert report_rows['rows'][0]['body']=='Hello {{company_name}}, the {{report_name}} is ready. Reply to {{reply_to}}.'
    report_preview=client.post(f"/api/admin/email-templates/{saved.json()['id']}/preview",headers=headers,json={'company_name':'Sample Company'})
    assert report_preview.status_code==200 and report_preview.json()['status']=='REVIEW_PREVIEW_NOT_SENT'
    assert report_preview.json()['subject']=='Sample Company research report' and report_preview.json()['sent'] is False
    assert client.post(f"/api/admin/email-templates/{saved.json()['id']}/activate",headers=headers,json={}).status_code==404
    candidate(db,ident='questionnaire-check',email='check@external-example.org',website='https://check.external-example.org',
        name='Questionnaire Check',fixture=False)
    package=invite(db,['questionnaire-check'],key='questionnaire-versioned-package-123')
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.candidate_id=='questionnaire-check')).mappings().one()
    assert saved['questionnaire_id']==second.json()['id']
    assert 'entry.123456' in saved['form_url'] and form.split('/viewform')[0] in saved['form_url']

def test_invitation_template_edits_active_record_without_history_and_keeps_shared_bulk_subject(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','researcher@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Yuxuan Chen')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    template={
        'kind':'INVITATION','subject':'{{company_name}} research invitation',
        'body':('Hi there, Please review the questionnaire: Click here {{form_url}} '
            'Invitation reference: {{reference}} {{researcher_name}}, {{university_affiliation}}. Reply to {{reply_to}}.'),
        'sender':'researcher@northeastern.edu','sender_name':'Yuxuan Chen','reply_to':'reply@northeastern.edu',
        'researcher_name':'Yuxuan Chen','university_affiliation':'Northeastern University'}
    missing=client.post('/api/admin/email-templates',headers=headers,json={**template,'body':'Hello {{company_name}}'})
    assert missing.status_code==422
    arbitrary=client.post('/api/admin/email-templates',headers=headers,json={**template,'sender':'arbitrary@businessmail.org'})
    assert arbitrary.status_code==422
    first=client.post('/api/admin/email-templates',headers=headers,json=template)
    second=client.post('/api/admin/email-templates',headers=headers,json=template)
    assert first.status_code==second.status_code==200
    assert first.json()['active'] is True and second.json()['active'] is True
    assert first.json()['id']==second.json()['id'] and 'version' not in second.json()
    preview=client.post(f"/api/admin/email-templates/{second.json()['id']}/preview",headers=headers,json={'company_name':'Preview Company'})
    assert preview.status_code==200 and preview.json()['status']=='REVIEW_PREVIEW_NOT_SENT'
    assert preview.json()['reference']=='PREVIEW-NOT-SENDABLE' and preview.json()['sent'] is False
    versions_response=client.get('/api/admin/email-templates').json()
    assert any(s['kind']=='INVITATION' and s['email']=='researcher@northeastern.edu' for s in versions_response['authorized_senders'])
    versions=versions_response['rows']
    invitation_versions=[row for row in versions if row['template_kind']=='INVITATION']
    assert len(invitation_versions)==1 and invitation_versions[0]['active'] is True
    assert invitation_versions[0]['body']==template['body']
    assert invitation_versions[0]['sender']=='researcher@northeastern.edu' and invitation_versions[0]['reply_to']=='reply@northeastern.edu'
    assert 'version' not in invitation_versions[0] and 'created_at' not in invitation_versions[0]
    candidate(db,ident='templated',email='contact@templated.org',website='https://templated.example',
        name='Templated Company',fixture=False)
    batch=invite(db,['templated'],key='versioned-template-stable-request')
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.candidate_id=='templated')).mappings().one()
    assert saved['template_version']=='invitation-template-v1'
    assert saved['subject']=='Templated Company research invitation'
    assert saved['sender_email']=='researcher@northeastern.edu' and saved['reply_to']=='reply@northeastern.edu'
    assert saved['body'].startswith('Hi there,') and 'Click here' in saved['body']
    package=zipfile.ZipFile(io.BytesIO(batch['package']))
    from openpyxl import load_workbook
    workbook=load_workbook(io.BytesIO(package.read('Part_01.xlsx')),read_only=True)
    data=list(workbook.active.iter_rows(values_only=True));rows=[dict(zip(data[0],row)) for row in data[1:]]
    assert rows[0]['bulk_subject']==BULK_SUBJECT
    assert rows[0]['sender_email']=='researcher@northeastern.edu' and rows[0]['reply_to']=='reply@northeastern.edu'
    assert rows[0]['sender_name']=='Yuxuan Chen'
    from outreach_v2.db import admin_users
    reviewer_password='local-approver-password-strong'
    with db.transaction() as c:c.execute(admin_users.insert().values(id='template-approver',email='approver@businessmail.org',
        password_hash=PasswordHasher().hash(reviewer_password),role='APPROVER',status='ACTIVE',created_by='test',created_at=now()))
    reviewer=TestClient(create_app(db));review_login=reviewer.post('/api/auth/login',json={
        'email':'approver@businessmail.org','password':reviewer_password})
    assert review_login.status_code==200 and review_login.json()['role']=='APPROVER'
    reviewer_headers={'X-CSRF-Token':review_login.json()['csrf']}
    batch_review=reviewer.get(f"/api/batches/{batch['id']}/review")
    assert batch_review.status_code==200 and batch_review.json()['status']=='PENDING_REVIEW'
    batch_approved=reviewer.post(f"/api/batches/{batch['id']}/approve",headers=reviewer_headers,
        json={'package_sha256':batch_review.json()['package_sha256'],'confirm_reviewed':True})
    assert batch_approved.status_code==200, batch_approved.text
    assert batch_approved.json()['sent'] is False
    assert reviewer.get(f"/api/batches/{batch['id']}/download").status_code==200
    assert reviewer.get('/api/admin/users').status_code==403
    assert count(db,submissions)==count(db,jobs)==count(db,deliveries)==0
    third=client.post('/api/admin/email-templates',headers=headers,json={**template,'subject':'Updated {{company_name}} invitation'})
    assert third.status_code==200 and third.json()['active'] is True
    refreshed=client.get('/api/admin/email-templates').json()['rows']
    assert next(row for row in refreshed if row['id']==third.json()['id'])['subject']=='Updated {{company_name}} invitation'
    assert next(row for row in refreshed if row['id']==third.json()['id'])['active'] is True
    with db.transaction() as c:
        still_original=c.execute(select(invitations).where(invitations.c.candidate_id=='templated')).mappings().one()
    assert still_original['template_version']==saved['template_version'] and still_original['subject']==saved['subject']
    assert still_original['body']==saved['body'] and still_original['sender_name']=='Yuxuan Chen'
    assert third.json()['id']==second.json()['id']
    assert len([row for row in refreshed if row['template_kind']=='INVITATION'])==1

def test_email_template_sender_choices_include_active_admins_but_not_inactive_and_preview_selected_identity(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import admin_users
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','researcher@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Yuxuan Chen')
    monkeypatch.setenv('OUTREACH_REPLY_TO','reply@northeastern.edu')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Yuxuan Chen')
    with db.transaction() as c:
        for ident,email,status in [('admin-duplicate','Researcher@Northeastern.edu','ACTIVE'),
                ('admin-shan','g.shan@northeastern.edu','ACTIVE'),
                ('admin-hbs','gshan@hbs.edu','ACTIVE'),('admin-inactive','inactive@example.edu','INACTIVE')]:
            c.execute(admin_users.insert().values(id=ident,email=email,password_hash='unused',role='ADMIN',
                status=status,created_by='test',created_at=now()))
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    listing=client.get('/api/admin/email-templates').json()
    choices=[item for item in listing['authorized_senders'] if item['kind']=='INVITATION']
    assert {item['email'] for item in choices}=={
        'researcher@northeastern.edu','g.shan@northeastern.edu','gshan@hbs.edu','chen.yuxuan9@northeastern.edu'}
    assert sum(item['email'].casefold()=='researcher@northeastern.edu' for item in choices)==1
    assert all(item['selectable'] is True and item['delivery_authorized'] is False for item in choices)
    assert 'not verified' in next(item['delivery_status'] for item in choices if item['email']=='researcher@northeastern.edu')
    assert 'not configured' in next(item['delivery_status'] for item in choices if item['email']=='gshan@hbs.edu')
    template={'kind':'INVITATION','subject':'{{company_name}} research invitation',
        'body':('Hi there, questionnaire Click here {{form_url}} Invitation reference {{reference}}. '
            '{{sender_name}} {{researcher_name}} {{university_affiliation}} {{reply_to}}'),
        'sender':'gshan@hbs.edu','sender_name':'G Shan','reply_to':'gshan@hbs.edu',
        'researcher_name':'G Shan','university_affiliation':'Harvard Business School'}
    unauthorized=client.post('/api/admin/email-templates',headers=headers,json={**template,'sender':'inactive@example.edu'})
    assert unauthorized.status_code==422
    saved=client.post('/api/admin/email-templates',headers=headers,json=template)
    assert saved.status_code==200 and saved.json()['delivery_authorized'] is False
    row=next(row for row in client.get('/api/admin/email-templates').json()['rows'] if row['id']==saved.json()['id'])
    assert row['sender']=='gshan@hbs.edu' and row['sender_name']=='G Shan'
    assert row['reply_to']=='gshan@hbs.edu' and row['researcher_name']=='G Shan'
    preview=client.post(f"/api/admin/email-templates/{saved.json()['id']}/preview",headers=headers,json={
        'company_name':'Preview Business','sender':'g.shan@northeastern.edu','sender_name':'G Shan',
        'reply_to':'g.shan@northeastern.edu','researcher_name':'G Shan',
        'university_affiliation':'Northeastern University'})
    assert preview.status_code==200
    rendered=preview.json()
    assert rendered['sender']=='g.shan@northeastern.edu' and rendered['reply_to']=='g.shan@northeastern.edu'
    assert rendered['sender_name']=='' and rendered['delivery_authorized'] is False
    assert rendered['sender']=='g.shan@northeastern.edu'
    assert rendered['body'].startswith('Hi there,') and 'Click here' in rendered['body']
    assert 'G Shan <g.shan@northeastern.edu>' not in rendered['body']
    assert 'Active project identity' in rendered['delivery_status']
    assert rendered['mailbox_delivery_authorized'] is False
    assert 'G Shan' in rendered['body'] and 'Yuxuan Chen' not in rendered['body']
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','gshan@hbs.edu')
    verified=client.get('/api/admin/email-templates').json()['authorized_senders']
    assert next(item for item in verified if item['email']=='gshan@hbs.edu')['delivery_authorized'] is True

def test_companies_sender_selection_is_explicit_authorized_and_flows_to_approved_export(db,monkeypatch):
    from outreach_v2.db import admin_users
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','sender-a@example.org')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Sender A')
    monkeypatch.setenv('OUTREACH_REPLY_TO','sender-a@example.org')
    monkeypatch.delenv('OUTREACH_VERIFIED_INVITATION_SENDERS',raising=False)
    with db.transaction() as c:
        c.execute(admin_users.insert().values(id='sender-admin-b',email='sender-b@example.org',
            password_hash='unused',role='ADMIN',status='ACTIVE',created_by='test',created_at=now()))
        c.execute(email_templates.insert().values(id='sender-template-a',version=2,
            subject=DEFAULT_INVITATION_SUBJECT,body=DEFAULT_INVITATION_BODY,sender='sender-a@example.org',
            sender_name='Sender A',reply_to='sender-a@example.org',active=True,created_by='test',
            created_at=now(),template_kind='INVITATION'))
        c.execute(email_templates.insert().values(id='sender-template-b',version=1,
            subject=DEFAULT_INVITATION_SUBJECT,body=DEFAULT_INVITATION_BODY,sender='sender-b@example.org',
            sender_name='Sender B',reply_to='sender-b@example.org',active=False,created_by='test',
            created_at=now(),template_kind='INVITATION'))
    candidate(db,'sender-batch-a','a@sender-test.org','https://sender-test.org/a','Sender Batch A',fixture=False)
    candidate(db,'sender-batch-b','b@sender-test.org','https://sender-test.org/b','Sender Batch B',fixture=False)
    client,headers=_invitation_api_client(db,monkeypatch)
    choices=client.get('/api/invitation-senders',headers=headers)
    assert choices.status_code==200
    identities={item['email']:item for item in choices.json()['senders']}
    assert set(identities)=={'sender-a@example.org','sender-b@example.org'}
    assert all(item['project_authorized'] and not item['mailbox_delivery_authorized'] for item in identities.values())
    assert (identities['sender-a@example.org']['sender_name'],identities['sender-a@example.org']['reply_to'])==('Sender A','sender-a@example.org')
    assert (identities['sender-b@example.org']['sender_name'],identities['sender-b@example.org']['reply_to'])==('Sender B','sender-b@example.org')
    assert client.post('/api/batches',headers={**headers,'Idempotency-Key':'missing-sender-selection-key'},
        json={'ids':['sender-batch-a']}).status_code==422
    assert client.post('/api/batches',headers={**headers,'Idempotency-Key':'unauthorized-sender-choice-key'},
        json={'ids':['sender-batch-a'],'sender_email':'not-authorized@example.org'}).status_code==422
    for suffix,identity in [('a','sender-a@example.org'),('b','sender-b@example.org')]:
        selection={'ids':[f'sender-batch-{suffix}']}
        preview=client.post('/api/batches/preview',headers=headers,json=selection)
        assert preview.status_code==200 and preview.json()['valid_recipient_count']==1
        request_key=f'explicit-sender-batch-{suffix}-request-key'
        queued=client.post('/api/batches',headers={**headers,'Idempotency-Key':request_key},json={
            **selection,'sender_email':identity,'preview_sha256':preview.json()['preview_sha256']})
        assert queued.status_code==200,queued.text
        result=process_invitation_chunk(db,chunk_size=1,batch_id=queued.json()['batch_id'])
        assert result['status']=='COMPLETED'
        with db.transaction() as c:
            saved=c.execute(select(invitations).where(invitations.c.batch_id==queued.json()['batch_id'])).mappings().one()
        expected_name=f'Sender {suffix.upper()}'
        assert (saved['sender_email'],saved['sender_name'],saved['reply_to'])==(identity,expected_name,identity)
        review=client.get(f"/api/batches/{queued.json()['batch_id']}/review",headers=headers).json()
        approved=client.post(f"/api/batches/{queued.json()['batch_id']}/approve",headers=headers,json={
            'package_sha256':review['package_sha256'],'confirm_reviewed':True})
        assert approved.status_code==200
        exported=client.get(f"/api/batches/{queued.json()['batch_id']}/download",headers=headers)
        assert exported.status_code==200
        archive=zipfile.ZipFile(io.BytesIO(exported.content))
        from openpyxl import load_workbook
        workbook=load_workbook(io.BytesIO(archive.read('Part_01.xlsx')),read_only=True)
        sheet=list(workbook.active.iter_rows(values_only=True));row=dict(zip(sheet[0],sheet[1]))
        assert (row['sender_name'],row['sender_email'],row['reply_to'])==(expected_name,identity,identity)

def test_companies_sender_default_follows_signed_in_admin_and_preserves_session_choice(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import admin_users
    password='two-admin-sender-test-password'
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash(password))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_ADMIN_EMAIL','chen.yuxuan9@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','chen.yuxuan9@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Yuxuan Chen')
    monkeypatch.delenv('OUTREACH_VERIFIED_INVITATION_SENDERS',raising=False)
    with db.transaction() as c:
        c.execute(admin_users.insert().values(id='sender-default-shan',email='g.shan@northeastern.edu',
            password_hash=PasswordHasher().hash(password),role='ADMIN',status='ACTIVE',created_by='test',created_at=now()))
        c.execute(email_templates.insert().values(id='sender-default-shan-template',version=1,
            subject=DEFAULT_INVITATION_SUBJECT,body=DEFAULT_INVITATION_BODY,sender='g.shan@northeastern.edu',
            sender_name='Guohou Shan',reply_to='g.shan@northeastern.edu',active=False,created_by='test',
            created_at=now(),template_kind='INVITATION'))
    client=TestClient(create_app(db))
    for email in ('chen.yuxuan9@northeastern.edu','g.shan@northeastern.edu'):
        login=client.post('/api/auth/login',json={'email':email,'password':password})
        assert login.status_code==200 and login.json()['role']=='ADMIN'
        assert login.json()['email'].casefold()==email
        senders=client.get('/api/invitation-senders')
        assert senders.status_code==200
        assert email in {item['email'].casefold() for item in senders.json()['senders']}
    static=Path(__file__).parents[2]/'src/outreach_v2/static'
    html=(static/'index.html').read_text();app=(static/'app.js').read_text()
    assert 'id="senderSelect"' in html and '>Send from<' in html
    assert "api('invitation-senders')" in app
    assert 'function resolveInvitationSender(choices,previous,authenticatedEmail)' in app
    assert 'selectedSenderEmail=resolveInvitationSender(senderChoices,previous,currentUserEmail)' in app
    assert 'function renderInvitationPreview(target,content,url)' in app
    assert 'renderInvitationPreview(body,result.body,result.questionnaire_url)' in app
    assert 'if(currentUserEmail&&authenticatedEmail!==currentUserEmail)resetSenderSelection()' in app
    assert "function showLogin(){csrf='';resetSenderSelection()" in app
    assert 'Outlook mailbox permission is separate' in app
    assert "sender_email:state.senderEmail" in app

def test_companies_sender_dropdown_defaults_to_authenticated_identity_and_carries_manual_selection():
    import subprocess
    static=Path(__file__).parents[2]/'src/outreach_v2/static'
    html=(static/'index.html').read_text();app=(static/'app.js').read_text()
    assert 'id="senderSelect"' in html and '>Send from<' in html
    assert "api('invitation-senders')" in app
    assert "new Option(senderChoices.length?'Choose a sender'" in app
    assert 'Outlook mailbox permission is separate' in app
    assert 'selectedSenderEmail=resolveInvitationSender(senderChoices,previous,currentUserEmail)' in app
    assert 'function renderInvitationPreview(target,content,url)' in app
    assert 'renderInvitationPreview(body,result.body,result.questionnaire_url)' in app
    assert 'return(match(previous)||match(authenticatedEmail))?.email||\'\'' in app
    assert "select.onchange=()=>{selectedSenderEmail=select.value;invalidateRecipientReview();updateSelection()}" in app
    assert "sender_email:state.senderEmail" in app
    script=r'''const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync(process.argv[1],'utf8');
const helper=source.match(/function resolveInvitationSender\([^\n]+/)[0];
vm.runInThisContext(helper);
const choices=[{email:'chen.yuxuan9@northeastern.edu'},{email:'g.shan@northeastern.edu'}];
assert.equal(resolveInvitationSender(choices,'','chen.yuxuan9@northeastern.edu'),choices[0].email);
assert.equal(resolveInvitationSender(choices,'','g.shan@northeastern.edu'),choices[1].email);
assert.equal(resolveInvitationSender(choices,choices[1].email,choices[0].email),choices[1].email);
assert.equal(resolveInvitationSender(choices,'','unavailable@example.org'),'');'''
    subprocess.run(['node','-e',script,str(static/'app.js')],check=True,capture_output=True,text=True)

def test_companies_sender_list_supports_operator_and_approver_without_granting_generation(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import admin_users
    password='local-only-role-test-password'
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash(password))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','sender@example.org')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Authorized Sender')
    monkeypatch.delenv('OUTREACH_VERIFIED_INVITATION_SENDERS',raising=False)
    with db.transaction() as c:
        for role in ('OPERATOR','APPROVER'):
            c.execute(admin_users.insert().values(id=f'sender-role-{role.lower()}',
                email=f'{role.lower()}@example.org',password_hash=PasswordHasher().hash(password),
                role=role,status='ACTIVE',created_by='test',created_at=now()))
    client=TestClient(create_app(db))
    for role in ('OPERATOR','APPROVER'):
        login=client.post('/api/auth/login',json={'email':f'{role.lower()}@example.org','password':password})
        assert login.status_code==200 and login.json()['role']==role
        headers={'X-CSRF-Token':login.json()['csrf']}
        assert client.get('/api/candidates',headers=headers).status_code==200
        senders=client.get('/api/invitation-senders',headers=headers)
        assert senders.status_code==200 and [s['email'] for s in senders.json()['senders']]==['sender@example.org']
        assert senders.json()['senders'][0]['project_authorized'] is True
        assert senders.json()['senders'][0]['mailbox_delivery_authorized'] is False
        if role=='APPROVER':
            assert client.post('/api/batches/preview',headers=headers,json={'ids':[]}).status_code==403

def test_email_template_composer_uses_shared_full_width_email_and_removes_advanced_panel():
    from pathlib import Path
    root=Path(__file__).parents[2]/'src/outreach_v2/static'
    app=(root/'app.js').read_text()
    css=(root/'style.css').read_text()
    assert 'Advanced settings' not in app and 'template-advanced' not in app
    assert "fields.subjectDisplay.textContent=result.subject" in app
    assert "body.textContent=result.body" in app
    assert 'template-full-width' in app and '.template-full-width{max-width:none;padding:20px 24px}' in css
    assert '.email-document{width:100%;max-width:none' in css
    assert '.rendered-body{width:100%;max-width:none' in css
    assert "const keys=[...new Set(expectedTokens)]" in app
    assert "['company_name','company_name','form_url','reference']" in app
    assert "mergeFieldValues.recipient_name" in app
    assert "recipient_name:values.recipient_name" not in app
    assert "Version history" not in app and "Restore this version" not in app

def test_fixed_professor_template_allows_email_only_sender_identity():
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,validate_invitation_template
    validate_invitation_template(DEFAULT_INVITATION_SUBJECT,DEFAULT_INVITATION_BODY,
        sender='g.shan@northeastern.edu',sender_name='',reply_to='reply@northeastern.edu',
        researcher_name='Research team',university_affiliation='Northeastern University')

def test_current_approved_invitation_template_validates_previews_and_generates(db,monkeypatch):
    """Version 12's three placeholders work consistently without legacy personalization fields."""
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.template import validate_invitation_template
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','researcher@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Yuxuan Chen')
    body=('Hi there,\n\nWe invite {{company_name}} to consider the study.\n\n'
        'Participation form: {{form_url}}\nInvitation reference: {{reference}}')
    identity={'sender':'researcher@northeastern.edu','sender_name':'Yuxuan Chen',
        'reply_to':'reply@northeastern.edu','researcher_name':'Yuxuan Chen',
        'university_affiliation':'Northeastern University'}
    validate_invitation_template(DEFAULT_INVITATION_SUBJECT,body,**identity)
    for invalid in (body.replace('{{form_url}}',''),body.replace('{{reference}}','')):
        with pytest.raises(ValueError,match='questionnaire/reference template contract'):
            validate_invitation_template(DEFAULT_INVITATION_SUBJECT,invalid,**identity)
    with pytest.raises(ValueError,match='professor-approved subject'):
        validate_invitation_template('Changed subject',body,**identity)

    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu',
        'password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    saved=client.post('/api/admin/email-templates',headers=headers,json={
        'kind':'INVITATION','subject':DEFAULT_INVITATION_SUBJECT,'body':body,**identity})
    assert saved.status_code==200,saved.text
    template_id=saved.json()['id']
    preview=client.post('/api/admin/email-templates/'+template_id+'/preview',headers=headers,json={
        'subject':DEFAULT_INVITATION_SUBJECT,'body':body,'company_name':'Preview Company',**identity})
    assert preview.status_code==200,preview.text
    preview=preview.json()
    assert preview['subject']==DEFAULT_INVITATION_SUBJECT
    assert 'Hi there,' in preview['body'] and 'Preview Company' in preview['body']
    assert 'entry.1505759718=PREVIEW-NOT-SENDABLE' in preview['questionnaire_url']
    assert 'Invitation reference: PREVIEW-NOT-SENDABLE' in preview['body']
    rejected_preview=client.post('/api/admin/email-templates/'+template_id+'/preview',headers=headers,json={
        'subject':DEFAULT_INVITATION_SUBJECT,'body':body.replace('{{reference}}',''),**identity})
    assert rejected_preview.status_code==422

    candidate(db,ident='current-template-generation',email='owner@current-template.org',
        website='https://current-template.org',name='Current Template Company')
    batch=invite(db,['current-template-generation'],key='current-template-generation-key')
    with db.transaction() as c:
        invitation=c.execute(select(invitations).where(invitations.c.batch_id==batch['id'])).mappings().one()
    assert invitation['subject']==DEFAULT_INVITATION_SUBJECT
    assert 'Hi there,' in invitation['body']
    assert 'Invitation reference: '+invitation['reference'] in invitation['body']
    assert 'entry.1505759718='+invitation['reference'] in invitation['form_url']
    assert 'recipient_name' not in invitation['body'] and 'participation_interest' not in invitation['body']

def test_invitation_template_draft_preview_uses_canonical_renderer_without_persistence(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','researcher@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Yuxuan Chen')
    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu',
        'password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    version={'kind':'INVITATION','subject':DEFAULT_INVITATION_SUBJECT,'body':DEFAULT_INVITATION_BODY,
        'sender':'researcher@northeastern.edu','sender_name':'Yuxuan Chen',
        'reply_to':'reply@northeastern.edu','researcher_name':'Yuxuan Chen',
        'university_affiliation':'Northeastern University'}
    saved=client.post('/api/admin/email-templates',headers=headers,json=version)
    assert saved.status_code==200, saved.text
    with db.transaction() as connection:
        before_count=connection.scalar(select(func.count()).select_from(email_templates))
        active_before=connection.execute(select(email_templates).where(
            email_templates.c.active.is_(True),email_templates.c.template_kind=='INVITATION')).mappings().one()
        prior_body=active_before['body']
    edited_body=DEFAULT_INVITATION_BODY+'\n\nTemporary unsaved editor change.'
    response=client.post('/api/admin/email-templates/'+saved.json()['id']+'/preview',
        headers=headers,json={'subject':DEFAULT_INVITATION_SUBJECT,'body':edited_body,
            'company_name':'Example Business','recipient_name':'Alex Morgan',
            'sender':'researcher@northeastern.edu','sender_name':'Yuxuan Chen',
            'reply_to':'reply@northeastern.edu','researcher_name':'Yuxuan Chen',
            'university_affiliation':'Northeastern University'})
    assert response.status_code==200
    preview=response.json()
    assert preview['subject']==DEFAULT_INVITATION_SUBJECT
    assert preview['body'].startswith('Hi there,\n\n')
    assert '{{label}}' not in preview['body'] and 'REVIEW PREVIEW' not in preview['body']
    assert preview['body'].endswith('Temporary unsaved editor change.')
    assert 'Example Business' not in preview['body'], preview['body']
    assert 'Click here\nInvitation reference:' in preview['body'] and 'entry.1505759718=' not in preview['body']
    assert preview['reference']=='PREVIEW-NOT-SENDABLE'
    assert 'entry.1505759718=PREVIEW-NOT-SENDABLE' in preview['questionnaire_url']
    assert preview['sent'] is False and preview['persisted_invitation'] is False
    with db.transaction() as connection:
        assert connection.scalar(select(func.count()).select_from(email_templates))==before_count
        active_after=connection.execute(select(email_templates).where(
            email_templates.c.active.is_(True),email_templates.c.template_kind=='INVITATION')).mappings().one()
        assert prior_body==DEFAULT_INVITATION_BODY
        assert active_after['body']==prior_body and active_after['id']==active_before['id']

def test_manual_sent_confirmation_is_scoped_and_never_sends_email(db,monkeypatch):
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','researcher@northeastern.edu')
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','researcher@northeastern.edu')
    candidate(db,ident='send-authorization-test',email='contact@send-auth.org',
        website='https://send-auth.example',name='Send Authorization Test',fixture=False)
    batch=invite(db,['send-authorization-test'],key='send-auth-template-test-key')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    review=client.get(f"/api/batches/{batch['id']}/review")
    approved=client.post(f"/api/batches/{batch['id']}/approve",headers=headers,json={
        'package_sha256':review.json()['package_sha256'],'confirm_reviewed':True})
    assert approved.status_code==200
    with db.transaction() as c:
        invitation_id=c.scalar(select(invitations.c.id).where(invitations.c.batch_id==batch['id']))
    confirmed=client.post(f"/api/batches/{batch['id']}/mark-sent",headers=headers,json={
        'invitation_ids':[invitation_id],'confirm_sent':True,'note':'confirmed outside Outreach'})
    assert confirmed.status_code==200
    assert confirmed.json()['status']=='INVITATION_MANUALLY_SENT'
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.id==invitation_id)).mappings().one()
        event=c.execute(select(events).where(events.c.entity_id==invitation_id,
            events.c.event=='INVITATION_MANUALLY_MARKED_SENT')).mappings().one()
    assert saved['manual_sent_by']=='chen.yuxuan9@northeastern.edu'
    assert json.loads(event['detail'])['note']=='confirmed outside Outreach'
    assert client.get(f"/api/batches/{batch['id']}/download").status_code==200





def _add_incomplete_business(db,ident,email,website,name):
    candidate(db,ident=ident,email=email,website=website,name=name,fixture=False)
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            website_status='UNASSESSED',qualification='UNASSESSED'))
        c.execute(contacts.update().where(contacts.c.candidate_id==ident).values(
            kind='LEGACY_CHANNEL',purpose='UNCLASSIFIED',verification='UNKNOWN',verified_at=None))


def _assert_large_invitation_approval_is_batched(db,monkeypatch):
    from sqlalchemy import event
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Yuxuan Chen')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Northeastern University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','chen.yuxuan9@northeastern.edu')
    candidate(db,ident='large-approval-candidate',email='review@large-approval.org',
        website='https://large-approval.org',name='Large Approval',fixture=False)
    batch=invite(db,['large-approval-candidate'],key='large-approval-fixture-key')
    with db.transaction() as c:
        base=dict(c.execute(select(invitations).where(invitations.c.batch_id==batch['id'])).mappings().one())
        candidate_base=dict(c.execute(select(candidates).where(candidates.c.id=='large-approval-candidate')).mappings().one())
        rows=[];candidate_rows=[]
        for index in range(1,2951):
            suffix=f'{index:04d}';candidate_id=f'large-approval-candidate-{suffix}'
            company=f'Large Approval {suffix}';website=f'https://large-approval-{suffix}.org'
            candidate_row=dict(candidate_base);candidate_row.update(id=candidate_id,name=company,website=website,
                domain=f'large-approval-{suffix}.org',updated_at=now())
            candidate_rows.append(candidate_row)
            row=dict(base);row.update(id=f"{base['id']}-{suffix}",candidate_id=candidate_id,
                recipient=f'review+{suffix}@large-approval.org',website=website,company_name=company,
                reference=f"{base['reference']}-{suffix}")
            row['form_url']=base['form_url'].replace(base['reference'],row['reference'])
            row['body']=base['body'].replace(base['company_name'],company).replace(base['reference'],row['reference'])
            rows.append(row)
        c.execute(candidates.insert(),candidate_rows)
        c.execute(invitations.insert(),rows)
    client,headers=_invitation_api_client(db,monkeypatch)
    review=client.get(f"/api/batches/{batch['id']}/review?page=1&page_size=1").json()
    statements=[]
    def capture(_conn,_cursor,statement,_parameters,_context,_many):
        if statement.lstrip().lower().startswith('select'):statements.append(statement.lower())
    event.listen(db.engine,'before_cursor_execute',capture)
    try:
        response=client.post(f"/api/batches/{batch['id']}/approve",headers=headers,json={
            'package_sha256':review['package_sha256'],'confirm_reviewed':True})
    finally:event.remove(db.engine,'before_cursor_execute',capture)
    assert response.status_code==200,response.text
    candidate_reads=[statement for statement in statements if 'candidates' in statement]
    # Approval validates the persisted invitation/package snapshot directly;
    # candidate reads would make approval depend on mutable source rows.
    assert candidate_reads==[]
    assert len(statements)<10
    with db.transaction() as c:
        saved=c.execute(select(batches).where(batches.c.id==batch['id'])).mappings().one()
        assert saved['pilot_review_status']=='APPROVED'
        assert saved['pilot_review_sha256']==review['package_sha256']
        assert saved['pilot_reviewed_by']=='chen.yuxuan9@northeastern.edu'
        assert c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.batch_id==batch['id'],invitations.c.manual_sent_at.is_not(None)))==0


def test_large_invitation_approval_uses_batched_candidate_reads(db,monkeypatch):
    """A large exact-package approval avoids one candidate round trip per invitation."""
    _assert_large_invitation_approval_is_batched(db,monkeypatch)


def test_postgres_large_invitation_approval_uses_batched_candidate_reads(isolated_postgres_db,monkeypatch):
    """Run the large approval path against the disposable PostgreSQL integration database."""
    _assert_large_invitation_approval_is_batched(isolated_postgres_db,monkeypatch)




def test_disabled_outreach_does_not_start_or_advance_incomplete_engine_job(db,monkeypatch):
    leased=_authorized_leased_job(db)
    monkeypatch.setenv('GEO_OUTREACH_RESEARCH_JOB_ALLOWLIST',leased['idempotency_key'])
    monkeypatch.delenv('GEO_OUTREACH_RESEARCH_ENABLED',raising=False)
    class ExistingQueuedEngine:
        def reconcile(self,key):return {'status':'QUEUED','job_id':'engine-job-existing','property_id':'property-existing'}
        def start(self,*_):pytest.fail('Disabled Outreach must not start research')
        def advance(self,*_):pytest.fail('Disabled Outreach must not advance research')
    research_step(db,leased,ExistingQueuedEngine)
    with db.transaction() as c:
        stored=dict(c.execute(select(jobs).where(jobs.c.id==leased['id'])).mappings().one())
    assert stored['stage']=='RESEARCH' and stored['status']=='QUEUED'
    assert stored['engine_job_id']=='engine-job-existing' and stored['result'] is None




def c_count(db, relation):
    return count(db, relation)






def test_engine_reconciliation_reports_sanitized_http_auth_stage():
    class Response:
        status_code=401
    class Client:
        def get(self,path,**kwargs):
            assert path.startswith('/api/v1/integration/outreach-jobs/')
            assert kwargs['timeout'].read == 120.0
            return Response()
    engine=Engine.__new__(Engine);engine.client=Client()
    with pytest.raises(ConfigurationBlocked,match=r'job reconciliation GET authorization denied: HTTP 401'):
        engine.reconcile('existing-stable-key')

def test_geoairesume_candidate_paths_with_existing_invitation_and_job(db,monkeypatch):
    """Regression for the live fixture shape that previously broke candidate search."""
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app

    geo_id='geoairesume-owner-test-v1'
    candidate(db,ident=geo_id,name='GeoAIResume controlled test website')
    candidate(db,ident='ordinary-company',email='contact@ordinary.org',
              website='https://ordinary.example',name='Ordinary Company')
    invite(db,[geo_id],key='geoairesume-existing-invitation-123')
    geo_response=response(db,id=geo_id)
    assert process(db,geo_response,verified_identity=verified_form(geo_response))=='AUTHORIZED'

    # Exercise the same service call and record relationships that exist in Neon.
    found=list_candidates(db,{'q':'GeoAIResume'})
    assert found['total']==1 and found['rows'][0]['id']==geo_id
    assert found['rows'][0]['invitation']['consent_status']=='AUTHORIZED'
    assert found['rows'][0]['primary_status']=='ACCEPTED'
    assert found['rows'][0]['research']['status']
    assert found['rows'][0]['delivery'] is None
    ordinary=list_candidates(db,{})
    assert {row['id'] for row in ordinary['rows']}=={geo_id,'ordinary-company'}
    assert list_candidates(db,{'q':'Ordinary Company'})['total']==1

    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    assert login.status_code==200
    assert client.get('/api/candidates').status_code==200
    search=client.get('/api/candidates',params={'q':'GeoAIResume'})
    assert search.status_code==200 and search.json()['rows'][0]['id']==geo_id
    detail_response=client.get('/api/candidates/'+geo_id)
    assert detail_response.status_code==200 and detail_response.json()['id']==geo_id
    overview=client.get('/api/dashboard')
    assert overview.status_code==200 and overview.json()['companies']==2
    research=client.get('/api/research')
    assert research.status_code==200
    assert any(row['invitation_id'] for row in research.json()['rows'])





def test_recipient_preview_is_read_only_and_lists_contact_blockers(db):
    from outreach_v2.service import preview_generation
    candidate(db,'preview-valid','one@geo-ai-resume.vercel.app')
    candidate(db,'preview-no-contact',None)
    candidate(db,'preview-suppressed','blocked@geo-ai-resume.vercel.app')
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='preview-suppressed').values(suppressed=True))
    selection={'ids':['preview-valid','preview-no-contact','preview-suppressed']}
    result=preview_generation(db,selection)
    assert (result['selected_total'],result['valid_recipient_count'],result['excluded_count'])==(3,1,2)
    reasons={item['candidate_id']:item['reasons'] for item in result['excluded']}
    assert any('No single valid first-party business email' in x for x in reasons['preview-no-contact'])
    assert 'Candidate suppressed or withdrawn' in reasons['preview-suppressed']
    assert count(db,batches)==0 and count(db,invitations)==0

def test_recipient_preview_database_work_runs_outside_asgi_event_loop(db,monkeypatch):
    import asyncio
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2 import service
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-preview-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-preview-test-password'})
    assert login.status_code==200 and login.json()['role']=='ADMIN'
    selection={'all_matching':True,'filters':{'primary_status':'PENDING'}}
    def blocking_preview(database,received):
        assert database is db and received==selection
        try:asyncio.get_running_loop()
        except RuntimeError:running_on_event_loop=False
        else:running_on_event_loop=True
        assert not running_on_event_loop
        return {'selected_total':1,'valid_recipient_count':1,'excluded_count':0,'excluded':[],
            'preview_sha256':'current-preview-hash'}
    monkeypatch.setattr(service,'preview_generation',blocking_preview)
    response=client.post('/api/batches/preview',json=selection,headers={'X-CSRF-Token':login.json()['csrf']})
    assert response.status_code==200
    assert response.json()['preview_sha256']=='current-preview-hash'
    assert count(db,batches)==0 and count(db,invitations)==0

def test_reviewed_generation_rechecks_suppression_and_first_party_contact_provenance(db):
    from outreach_v2.service import eligible_recipient,preview_generation
    from outreach_v2.db import suppressions
    candidate(db,'contact-guard','person@businessmail.org',website='https://example.org',name='Example Company',fixture=False)
    with db.transaction() as c:
        row=c.execute(select(candidates).where(candidates.c.id=='contact-guard')).mappings().one()
        c.execute(contacts.update().where(contacts.c.candidate_id=='contact-guard').values(source_url='https://unrelated.example/contact'))
        result,reasons=eligible_recipient(c,row)
    assert result is None and 'No single valid first-party business email' in reasons
    with db.transaction() as c:
        c.execute(contacts.update().where(contacts.c.candidate_id=='contact-guard').values(source_url='https://example.org/contact'))
        c.execute(suppressions.insert().values(email='person@businessmail.org',reason='test suppression',recorded_at=now()))
        row=c.execute(select(candidates).where(candidates.c.id=='contact-guard')).mappings().one()
        result,reasons=eligible_recipient(c,row)
    assert result is None and 'No single valid first-party business email' in reasons
    with pytest.raises(ValueError,match='No eligible invitations'):
        reviewed_generate(db,{'ids':['contact-guard']},'suppressed-contact-review-key')
    assert count(db,invitations)==0

def test_multiple_authorized_contacts_use_deterministic_recipient_and_allow_valid_override(db):
    from outreach_v2.service import eligible_recipient,preview_generation
    candidate(db,'multi-contact','first@businessmail.org',website='https://example.org',name='Example Company',fixture=False)
    with db.transaction() as c:
        c.execute(contacts.insert().values(id='contact-second',candidate_id='multi-contact',kind='EMAIL',
            email='info@businessmail.org',source_url='https://example.org/contact',evidence='For general business inquiries, contact info@businessmail.org.',
            verification='VERIFIED',purpose='general business',verified_at=now(),verification_reason='fresh',
            authorization_reason='Exact address in first-party evidence; general business purpose.',suppressed=False))
    row=list_candidates(db,{'q':'Example Company'})['rows'][0]
    assert row['primary_status']=='PENDING' and row['eligible'] is True and row['contact_readiness']=='READY'
    with db.transaction() as c:
        saved=c.execute(select(candidates).where(candidates.c.id=='multi-contact')).mappings().one()
        recipient,reasons=eligible_recipient(c,saved)
    assert recipient=='info@businessmail.org' and reasons==[]
    selection={'ids':['multi-contact']};preview=preview_generation(db,selection)
    assert preview['valid_recipient_count']==1 and preview['excluded_count']==0
    chosen={**selection,'recipient_choices':{'multi-contact':'first@businessmail.org'}}
    approved=preview_generation(db,chosen)
    assert approved['valid_recipient_count']==1 and approved['excluded_count']==0
    generated=generate(db,{**chosen,'preview_sha256':approved['preview_sha256']},'manual-recipient-choice-key')
    assert count(db,invitations)==1
    with db.transaction() as c:
        recipients=set(c.execute(select(invitations.c.recipient).where(invitations.c.candidate_id=='multi-contact')).scalars())
        assert recipients=={'first@businessmail.org'}

@pytest.mark.parametrize('state',['PENDING','UNKNOWN'])
def test_pending_and_unknown_public_contacts_are_draft_eligible_but_remain_unverified(db,state):
    from outreach_v2.service import preview_generation
    candidate(db,'unverified-contact','contact@businessmail.org',website='https://company.example',name='Company',fixture=False)
    with db.transaction() as c:
        c.execute(contacts.update().where(contacts.c.candidate_id=='unverified-contact').values(
            verification=state,verified_at=None,evidence='For general business inquiries contact contact@businessmail.org.'))
    row=list_candidates(db,{'q':'Company'})['rows'][0]
    assert row['primary_status']=='PENDING' and row['eligible'] is True
    assert row['contact_readiness']=='READY'
    preview=preview_generation(db,{'ids':['unverified-contact']})
    assert preview['valid_recipient_count']==1
    generated=generate(db,{'ids':['unverified-contact'],'preview_sha256':preview['preview_sha256']},
        'unverified-contact-draft-'+state.lower())
    with db.transaction() as c:
        saved=c.execute(select(contacts.c.verification,contacts.c.verified_at).where(
            contacts.c.candidate_id=='unverified-contact')).one()
        invitation=c.execute(select(invitations).where(invitations.c.candidate_id=='unverified-contact')).mappings().one()
        batch=c.execute(select(batches).where(batches.c.id==generated['id'])).mappings().one()
    assert saved.verification==state and saved.verified_at is None
    assert invitation['send_status']=='DRAFT_GENERATED'
    assert json.loads(invitation['authority'])['contact_verification']==state
    assert json.loads(invitation['authority'])['contact_verification_current'] is False
    assert batch['pilot_review_status']=='PENDING_REVIEW' and batch['send_status']=='UNVERIFIED'

@pytest.mark.parametrize('evidence,expected',[
    ('General business contact: info@businessmail.org.',1),
    ('General business contact: prefixinfo@businessmail.org.evil',0),
    ('General business inquiries: info@businessXorg',0),
])
def test_recipient_requires_complete_exact_address_in_preserved_evidence(db,evidence,expected):
    from outreach_v2.service import preview_generation
    candidate(db,'exact-evidence','info@businessmail.org',website='https://business.example',name='Evidence Business',fixture=False)
    with db.transaction() as c:c.execute(contacts.update().where(contacts.c.candidate_id=='exact-evidence').values(evidence=evidence))
    preview=preview_generation(db,{'ids':['exact-evidence']})
    assert preview['valid_recipient_count']==expected

@pytest.mark.parametrize('email,purpose,evidence,expected',[
    ('press@businessmail.org','Press inquiries','For press inquiries, contact press@businessmail.org.',0),
    ('newsletter@businessmail.org','GENERAL_BUSINESS','Subscribe to our newsletter at newsletter@businessmail.org.',0),
    ('info@businessmail.org','hotel reservations','Reservations: info@businessmail.org.',0),
    ('reservations@businessmail.org','PURPOSE_SPECIFIC','Reservations: reservations@businessmail.org.',0),
    ('info@mysite.com','GENERAL_BUSINESS','Contact us at info@mysite.com.',0),
    ('info@businessmail.org','PR','Press questions: info@businessmail.org.',0),
    ('support@businessmail.org','PURPOSE_SPECIFIC','For general inquiries, contact support@businessmail.org.',1),
])
def test_recipient_purpose_and_placeholder_domains_are_rejected(db,email,purpose,evidence,expected):
    from outreach_v2.service import preview_generation
    candidate(db,'restricted-contact',email,website='https://business.example',name='Purpose Business',fixture=False)
    with db.transaction() as c:c.execute(contacts.update().where(contacts.c.candidate_id=='restricted-contact').values(purpose=purpose,evidence=evidence))
    preview=preview_generation(db,{'ids':['restricted-contact']})
    assert preview['valid_recipient_count']==expected

@pytest.mark.parametrize('email,purpose,evidence,source_url,expected',[
    ('info@businessmail.org','Contact page | Email: info@businessmail.org','Contact Us · Email: info@businessmail.org.','https://business.example/contact-us',1),
    ('hello@businessmail.org','For all other questions/comments contact hello@businessmail.org','For all other questions/comments, contact hello@businessmail.org.','https://business.example/contact',1),
    ('enquiries@businessmail.org','General enquiries: enquiries@businessmail.org','General enquiries: enquiries@businessmail.org.','https://business.example/contact',1),
    ('team@businessmail.org','Questions? Reach us at team@businessmail.org','Questions? Reach us at team@businessmail.org.','https://business.example/about',1),
    ('admin@businessmail.org','Admin email: admin@businessmail.org','admin@businessmail.org','https://business.example/',0),
    ('info@businessmail.org','info@businessmail.org','info@businessmail.org','https://business.example/',1),
    ('reservations@businessmail.org','For reservations email reservations@businessmail.org','For reservations email reservations@businessmail.org.','https://business.example/contact',0),
    ('support@businessmail.org','For general inquiries contact support@businessmail.org','For general inquiries contact support@businessmail.org.','https://business.example/contact',1),
])
def test_freeform_contact_purpose_uses_exact_first_party_context(db,email,purpose,evidence,source_url,expected):
    from outreach_v2.service import preview_generation
    candidate(db,'purpose-context',email,website='https://business.example',name='Purpose Context',fixture=False)
    with db.transaction() as c:c.execute(contacts.update().where(contacts.c.candidate_id=='purpose-context').values(
        purpose=purpose,evidence=evidence,source_url=source_url,verification='UNKNOWN',verified_at=None))
    preview=preview_generation(db,{'ids':['purpose-context']})
    assert preview['valid_recipient_count']==expected

def test_normalized_purpose_ingestion_preserves_original_context_and_source(db):
    from outreach_v2.service import add_contact_from_first_party_page,detail
    candidate(db,'normalized-purpose',None,website='https://business.example',name='Normalized Purpose',fixture=False)
    html='<html><main><h1>Contact Us</h1><p>For all other questions/comments, contact hello@business.org.</p></main></html>'
    record=add_contact_from_first_party_page(db,'normalized-purpose','hello@business.org','https://business.example/contact',
        fetcher=lambda url:('https://business.example/contact',html,False))
    assert record['purpose']=='GENERAL_BUSINESS'
    saved=next(row for row in detail(db,'normalized-purpose')['contacts'] if row['email']=='hello@business.org')
    raw=json.loads(saved['raw'])
    assert saved['purpose']=='GENERAL_BUSINESS'
    assert raw['classification_version']=='first-party-contact-purpose-v1'
    assert raw['original_purpose_text'] and 'hello@business.org' in saved['evidence']
    assert saved['source_url']=='https://business.example/contact'

def test_stale_or_undated_verified_contact_is_draft_eligible_but_not_claimed_current(db):
    from datetime import datetime,timedelta,timezone
    from outreach_v2.service import preview_generation
    candidate(db,'stale-contact','contact@businessmail.org',website='https://business.example',name='Stale Company',fixture=False)
    stale=(datetime.now(timezone.utc)-timedelta(days=181)).isoformat()
    with db.transaction() as c:c.execute(contacts.update().where(contacts.c.candidate_id=='stale-contact').values(verified_at=stale))
    preview=preview_generation(db,{'ids':['stale-contact']})
    assert preview['valid_recipient_count']==1
    generated=generate(db,{'ids':['stale-contact'],'preview_sha256':preview['preview_sha256']},'stale-contact-draft-key')
    with db.transaction() as c:
        invitation=c.execute(select(invitations).where(invitations.c.candidate_id=='stale-contact')).mappings().one()
    assert json.loads(invitation['authority'])['contact_verification_current'] is False
    assert generated['pilot_review_status']=='PENDING_REVIEW'


@pytest.mark.parametrize('state',['INVALID','REJECTED','SUPPRESSED'])
def test_explicitly_rejected_invalid_or_suppressed_contact_is_never_draft_eligible(db,state):
    from outreach_v2.service import preview_generation
    candidate(db,'blocked-contact-state','contact@businessmail.org',website='https://company.example',name='Company',fixture=False)
    with db.transaction() as c:c.execute(contacts.update().where(
        contacts.c.candidate_id=='blocked-contact-state').values(verification=state,verified_at=None))
    preview=preview_generation(db,{'ids':['blocked-contact-state']})
    assert preview['valid_recipient_count']==0
    assert count(db,invitations)==0

def test_generation_timeout_after_commit_reconciles_original_request_key(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2 import invitation_generation
    from outreach_v2.app import create_app
    from outreach_v2.service import preview_generation
    candidate(db,'timeout-after-commit')
    selection={'ids':['timeout-after-commit']};preview=preview_generation(db,selection)
    body={**selection,'preview_sha256':preview['preview_sha256']};key='timeout-after-commit-request-01'
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('timeout-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','chen.yuxuan9@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Yuxuan Chen')
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','chen.yuxuan9@northeastern.edu')
    body['sender_email']='chen.yuxuan9@northeastern.edu'
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu','password':'timeout-test-password'})
    assert login.status_code==200
    headers={'X-CSRF-Token':login.json()['csrf'],'Idempotency-Key':key}
    calls={'n':0};real_enqueue=invitation_generation.enqueue
    def commit_then_drop_response(database,payload,request_key,**kwargs):
        import asyncio
        with pytest.raises(RuntimeError, match='no running event loop'):
            asyncio.get_running_loop()
        result=real_enqueue(database,payload,request_key,**kwargs);calls['n']+=1
        if calls['n']==1:raise OSError('simulated connection loss after durable enqueue')
        return result
    monkeypatch.setattr(invitation_generation,'enqueue',commit_then_drop_response)
    lost=client.post('/api/batches',headers=headers,json=body)
    assert lost.status_code==503
    recovered=client.get('/api/batches/by-request-key/'+key)
    assert recovered.status_code==200 and recovered.json()['generation_status']=='QUEUED'
    assert recovered.json()['invitation_count']==0
    retried=client.post('/api/batches',headers=headers,json=body)
    assert retried.status_code==200 and retried.json()['batch_id']==recovered.json()['batch_id']
    assert retried.json()['idempotent_replay'] is True
    assert count(db,batches)==1 and count(db,invitations)==0
    generated=process_invitation_chunk(db,chunk_size=1)
    assert generated['status']=='COMPLETED' and generated['invitation_count']==1
    final=client.get('/api/batches/by-request-key/'+key)
    assert final.json()['generation_status']=='COMPLETED' and final.json()['invitation_count']==1

def test_first_party_contact_discovery_persists_verifiable_provenance_without_creating_invitation(db):
    from outreach_v2.service import add_contact_from_first_party_page,detail
    candidate(db,'contact-discovery',None,website='https://business.example',name='Business Example',fixture=False)
    html='<html><main><p>For business inquiries, contact info@business.org.</p></main></html>'
    record=add_contact_from_first_party_page(db,'contact-discovery','info@business.org','https://business.example/contact',
        fetcher=lambda url:('https://business.example/contact',html,False))
    assert record['verification']=='VERIFIED' and record['purpose']=='GENERAL_BUSINESS'
    saved=detail(db,'contact-discovery')['contacts']
    assert len(saved)==2
    found=next(row for row in saved if row['email']=='info@business.org')
    assert found['source_url']=='https://business.example/contact'
    assert found['source_checksum']==hashlib.sha256(html.encode()).hexdigest()
    assert 'info@business.org' in found['evidence']
    assert count(db,invitations)==0

def test_first_party_contact_discovery_cannot_authorize_suppressed_or_unrelated_contacts(db):
    from outreach_v2.service import add_contact_from_first_party_page
    from outreach_v2.db import suppressions
    from sqlalchemy import insert
    candidate(db,'suppressed-discovery','ignored@business.org',website='https://business.example',name='Business Example',suppressed=True,fixture=False)
    candidate(db,'global-suppression-discovery',None,website='https://business.example',name='Business Example',fixture=False)
    html='<html><main><p>Contact info@business.org for business inquiries.</p></main></html>'
    fetcher=lambda url:('https://business.example/contact',html,False)
    with pytest.raises(ValueError,match='verified website identity|suppressed'):
        add_contact_from_first_party_page(db,'suppressed-discovery','info@business.org','https://business.example/contact',fetcher)
    with db.transaction() as c:
        c.execute(suppressions.insert().values(email='info@business.org',reason='test',recorded_at=now()))
    with pytest.raises(ValueError,match='global suppression'):
        add_contact_from_first_party_page(db,'global-suppression-discovery','info@business.org','https://business.example/contact',fetcher)
    with pytest.raises(ValueError,match='verified business website'):
        add_contact_from_first_party_page(db,'global-suppression-discovery','info@business.org','https://unrelated.example/contact',fetcher)
    assert count(db,invitations)==0

def test_first_party_contact_discovery_rejects_nonbusiness_purpose_and_unpublished_email(db):
    from outreach_v2.service import add_contact_from_first_party_page
    candidate(db,'purpose-discovery',None,website='https://business.example',name='Business Example',fixture=False)
    def fetcher(url):return ('https://business.example/careers',
        '<html><main><p>Send resumes to jobs@business.org.</p></main></html>',False)
    with pytest.raises(ValueError,match='restricted contact purpose'):
        add_contact_from_first_party_page(db,'purpose-discovery','jobs@business.org','https://business.example/careers',fetcher)
    def no_email(url):return ('https://business.example/contact','<html><main>Call our office.</main></html>',False)
    with pytest.raises(ValueError,match='not visible'):
        add_contact_from_first_party_page(db,'purpose-discovery','info@business.org','https://business.example/contact',no_email)
    assert count(db,invitations)==0

def test_review_hash_invalidates_if_contact_is_suppressed_after_preview(db):
    from outreach_v2.service import preview_generation
    from outreach_v2.db import suppressions
    candidate(db,'review-race','race@businessmail.org',website='https://example.org',name='Example Company',fixture=False)
    selection={'ids':['review-race']};preview=preview_generation(db,selection)
    assert preview['valid_recipient_count']==1
    with db.transaction() as c:
        c.execute(suppressions.insert().values(email='race@businessmail.org',reason='new suppression',recorded_at=now()))
    with pytest.raises(ValueError,match='eligibility changed'):
        generate(db,{**selection,'preview_sha256':preview['preview_sha256']},'stale-recipient-review-key')
    assert count(db,batches)==0 and count(db,invitations)==0

































































@pytest.mark.parametrize('legacy_state', [
    'DRAFT_GENERATED','PENDING_REVIEW','EXPORTED','DISCARDED','SENT','READY_TO_SEND'])
def test_historical_unsent_invitation_states_allow_a_new_versioned_draft(db,legacy_state):
    ident='regen-'+legacy_state.lower().replace('_','-')
    candidate(db,ident,email=f'{legacy_state.lower()}@regen.org',website=f'https://{ident}.org',
        name=f'Regeneration {legacy_state}')
    first=invite(db,[ident],f'regen-first-{legacy_state.lower()}-request')
    first_inv=next(row for row in invitation_rows(db) if row['batch_id']==first['id'])
    with db.transaction() as c:
        c.execute(invitations.update().where(invitations.c.id==first_inv['id']).values(send_status=legacy_state))
        if legacy_state=='PENDING_REVIEW':
            c.execute(batches.update().where(batches.c.id==first['id']).values(pilot_review_status='PENDING_REVIEW'))
        elif legacy_state=='EXPORTED':
            # Legacy text values alone are not valid download or send evidence.
            c.execute(batches.update().where(batches.c.id==first['id']).values(
                send_status='EXPORTED'))
        elif legacy_state=='DISCARDED':
            c.execute(batches.update().where(batches.c.id==first['id']).values(
                discarded_at=now(),discarded_by='unit-test-admin'))
    selection={'ids':[ident]}
    preview=preview_generation(db,selection)
    assert preview['valid_recipient_count']==1 and preview['excluded_count']==0
    projected=next(row for row in list_candidates(db,{'q':ident})['rows'] if row['id']==ident)
    assert projected['eligible'] is True
    assert projected['invitation_readiness']=='READY'
    second=generate(db,{**selection,'preview_sha256':preview['preview_sha256']},
        f'regen-second-{legacy_state.lower()}-request')
    assert second['id']!=first['id']
    assert second['pilot_review_status']=='PENDING_REVIEW'
    assert len([row for row in invitation_rows(db) if row['candidate_id']==ident])==2
    replay=generate(db,{**selection,'preview_sha256':preview['preview_sha256']},
        f'regen-second-{legacy_state.lower()}-request')
    assert replay['id']==second['id']
    assert len([row for row in invitation_rows(db) if row['candidate_id']==ident])==2


def test_confirmed_manual_and_provider_sends_block_candidate_and_recipient_reuse(db):
    candidate(db,'regen-manual-sent','manual@confirmed-send.org','https://manual-send.org','Manual Sent')
    candidate(db,'regen-provider-sent','provider@confirmed-send.org','https://provider-send.org','Provider Sent')
    candidate(db,'regen-same-recipient','manual@confirmed-send.org','https://other-company.org','Other Company')
    manual=invite(db,['regen-manual-sent'],'regen-manual-send-first-request')
    provider=invite(db,['regen-provider-sent'],'regen-provider-send-first-request')
    with db.transaction() as c:
        manual_inv=c.execute(select(invitations).where(invitations.c.batch_id==manual['id'])).mappings().one()
        provider_inv=c.execute(select(invitations).where(invitations.c.batch_id==provider['id'])).mappings().one()
        c.execute(invitations.update().where(invitations.c.id==manual_inv['id']).values(
            send_status='MANUALLY_CONFIRMED_SENT',manual_sent_at=now(),manual_sent_by='admin@example.org'))
        c.execute(invitations.update().where(invitations.c.id==provider_inv['id']).values(
            send_status='PROVIDER_CONFIRMED_SENT',provider_message_id='provider-message-123'))
    for ident,expected_reason in (
        ('regen-manual-sent','confirmed invitation was already sent'),
        ('regen-provider-sent','confirmed invitation was already sent'),
        ('regen-same-recipient','confirmed sent invitation')):
        preview=preview_generation(db,{'ids':[ident]})
        assert preview['valid_recipient_count']==0
        assert any(expected_reason in reason.lower() for reason in preview['excluded'][0]['reasons'])
        from outreach_v2.service import detail
        assert detail(db,ident)['eligible'] is False


def test_send_confirmed_after_preview_invalidates_generation_without_duplicate(db):
    candidate(db,'regen-send-race','race@confirmed-send.org','https://race.org','Send Race')
    selection={'ids':['regen-send-race']}
    preview=preview_generation(db,selection)
    first=invite(db,['regen-send-race'],'regen-send-race-initial-request')
    # A later review can still create a new draft while there is no send evidence.
    selection_preview=preview_generation(db,selection)
    sent=next(row for row in invitation_rows(db) if row['batch_id']==first['id'])
    with db.transaction(serialized=True) as c:
        c.execute(invitations.update().where(invitations.c.id==sent['id']).values(
            send_status='MANUALLY_CONFIRMED_SENT',manual_sent_at=now(),manual_sent_by='admin@example.org'))
    with pytest.raises(ValueError,match='eligibility changed after review'):
        generate(db,{**selection,'preview_sha256':selection_preview['preview_sha256']},
            'regen-send-race-after-confirmed-send')
    assert len([row for row in invitation_rows(db) if row['candidate_id']=='regen-send-race'])==1
    assert preview['valid_recipient_count']==1




def invitation_rows(db):
    with db.transaction() as c:
        return [dict(row) for row in c.execute(select(invitations)).mappings()]












def _invitation_api_client(db, monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH', PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE', 'false')
    client = TestClient(create_app(db))
    login = client.post('/api/auth/login', json={
        'email': 'chen.yuxuan9@northeastern.edu', 'password': 'local-only-test-password'})
    return client, {'X-CSRF-Token': login.json()['csrf']}


def test_creation_approval_and_download_never_mark_invitation_sent(db, monkeypatch):
    # Invitation export is a local package operation, independent of report
    # delivery settings. Approval remains an exact-package, human-reviewed gate.
    monkeypatch.setenv('OUTREACH_REPORT_DELIVERY_ENABLED', 'false')
    candidate(db, ident='lifecycle-draft', email='draft@lifecycle.org', website='https://lifecycle.example',
        name='Lifecycle Draft', fixture=False)
    batch = invite(db, ['lifecycle-draft'], key='lifecycle-create-approve-download')
    with db.transaction() as c:
        invitation = c.execute(select(invitations).where(invitations.c.batch_id == batch['id'])).mappings().one()
        assert invitation['send_status'] == 'DRAFT_GENERATED'
    client, headers = _invitation_api_client(db, monkeypatch)
    pending = client.get('/api/batches?page=1&page_size=20').json()
    pending_batch = next(row for row in pending['rows'] if row['id'] == batch['id'])
    assert pending_batch['pilot_review_status'] == 'PENDING_REVIEW'
    assert pending_batch['download_available'] is False
    blocked = client.get(f"/api/batches/{batch['id']}/download")
    assert blocked.status_code == 403
    review = client.get(f"/api/batches/{batch['id']}/review").json()
    approved = client.post(f"/api/batches/{batch['id']}/approve", headers=headers, json={
        'package_sha256': review['package_sha256'], 'confirm_reviewed': True})
    assert approved.status_code == 200 and approved.json()['sent'] is False
    persisted = client.get('/api/batches?page=1&page_size=20').json()
    approved_batch = next(row for row in persisted['rows'] if row['id'] == batch['id'])
    assert approved_batch['pilot_review_status'] == 'APPROVED'
    assert approved_batch['download_available'] is True
    with db.transaction() as c:
        invitation = c.execute(select(invitations).where(invitations.c.id == invitation['id'])).mappings().one()
        assert invitation['send_status'] == 'DRAFT_GENERATED'
        assert invitation['manual_sent_at'] is None
    downloaded = client.get(f"/api/batches/{batch['id']}/download")
    assert downloaded.status_code == 200 and downloaded.headers['content-type'] == 'application/zip'
    with db.transaction() as c:
        saved = c.execute(select(invitations).where(invitations.c.id == invitation['id'])).mappings().one()
        saved_batch = c.execute(select(batches).where(batches.c.id == batch['id'])).mappings().one()
        assert saved['send_status'] == 'DRAFT_GENERATED' and saved['manual_sent_at'] is None
        assert saved_batch['pilot_review_status']=='APPROVED'
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id == batch['id'],
            events.c.event == 'INVITATION_PACKAGE_DOWNLOADED')) == 0


def test_partial_manual_send_marks_only_selected_invitation(db, monkeypatch):
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','chen.yuxuan9@northeastern.edu')
    candidate(db, ident='partial-one', email='one@partial.org', website='https://partial.example', name='Partial One', fixture=False)
    candidate(db, ident='partial-two', email='two@partial.org', website='https://partial.example', name='Partial Two', fixture=False)
    batch = invite(db, ['partial-one', 'partial-two'], key='partial-manual-send-batch-key')
    with db.transaction() as c:
        rows = c.execute(select(invitations.c.id, invitations.c.candidate_id).where(
            invitations.c.batch_id == batch['id'])).all()
        selected = next(row.id for row in rows if row.candidate_id == 'partial-one')
        untouched = next(row.id for row in rows if row.candidate_id == 'partial-two')
    client, headers = _invitation_api_client(db, monkeypatch)
    review = client.get(f"/api/batches/{batch['id']}/review").json()
    assert client.post(f"/api/batches/{batch['id']}/approve", headers=headers, json={
        'package_sha256': review['package_sha256'], 'confirm_reviewed': True}).status_code == 200
    response = client.post(f"/api/batches/{batch['id']}/mark-sent", headers=headers, json={
        'invitation_ids': [selected], 'confirm_sent': True, 'note': 'Only one was sent'})
    assert response.status_code == 200 and response.json()['status'] == 'PARTIALLY_SENT'
    with db.transaction() as c:
        sent = c.execute(select(invitations).where(invitations.c.id == selected)).mappings().one()
        draft = c.execute(select(invitations).where(invitations.c.id == untouched)).mappings().one()
        assert sent['send_status'] == 'MANUALLY_CONFIRMED_SENT' and sent['manual_sent_by']
        assert draft['send_status'] == 'DRAFT_GENERATED' and draft['manual_sent_at'] is None
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id == selected,
            events.c.event == 'INVITATION_MANUALLY_MARKED_SENT')) == 1
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id == untouched,
            events.c.event == 'INVITATION_MANUALLY_MARKED_SENT')) == 0


def test_discard_is_soft_audited_and_hidden_from_active_batch_list(db, monkeypatch):
    candidate(db, ident='discard-only', email='info@discard.org', website='https://discard.example',
        name='Discard Only', fixture=False)
    batch = invite(db, ['discard-only'], key='discard-only-batch-key')
    client, headers = _invitation_api_client(db, monkeypatch)
    response = client.post(f"/api/batches/{batch['id']}/discard", headers=headers, json={
        'confirm_discard': True, 'reason': 'Operator intentionally abandoned this draft'})
    assert response.status_code == 200 and response.json()['status'] == 'DISCARDED'
    assert batch['id'] not in [row['id'] for row in client.get('/api/batches').json()['rows']]
    archived = client.get('/api/batches?include_discarded=true').json()['rows']
    assert any(row['id'] == batch['id'] and row['discarded_at'] for row in archived)
    discarded_only = client.get('/api/batches?include_discarded=true&discarded_only=true').json()['rows']
    assert [row['id'] for row in discarded_only] == [batch['id']]
    invitations_json = client.get('/api/invitations?include_discarded=true').json()['rows']
    invitation = next(row for row in invitations_json if row['batch_id'] == batch['id'])
    assert invitation['status_label'] == 'Discarded'
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id == batch['id'])) == 1
        event = c.execute(select(events).where(events.c.entity_id == batch['id'],
            events.c.event == 'INVITATION_BATCH_DISCARDED')).mappings().one()
        assert json.loads(event['detail'])['actor'] == 'chen.yuxuan9@northeastern.edu'






def test_compact_batch_routes_require_authorized_session(db):
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    client=TestClient(create_app(db))
    assert client.get('/api/batches').status_code==401
    assert client.get('/api/batches/unknown/invitations').status_code==401
    assert client.get('/api/invitations/unknown/content?part=body').status_code==401


def _seed_batch_listing_data(db, sizes, prefix='compact-ui'):
    result=[];stamp=now()
    with db.transaction() as c:
        for batch_index,size in enumerate(sizes):
            batch_id=f'{prefix}-batch-{batch_index}'
            c.execute(batches.insert().values(id=batch_id,request_key=f'{prefix}-request-{batch_index}',
                selection_hash=f'{prefix}-selection-{batch_index}',created_at=stamp,package=b'local-test-package',
                pilot_review_status='APPROVED' if batch_index==0 else 'PENDING_REVIEW',excluded='[]'))
            ids=[]
            for item_index in range(size):
                ident=f'{prefix}-candidate-{batch_index}-{item_index}';invitation_id=f'{prefix}-invitation-{batch_index}-{item_index}'
                ids.append(invitation_id)
                c.execute(candidates.insert().values(id=ident,kind='company',name=f'Local Company {batch_index}-{item_index}',
                    website=f'https://company-{batch_index}-{item_index}.example',domain='example',created_at=stamp,updated_at=stamp))
                c.execute(invitations.insert().values(id=invitation_id,candidate_id=ident,batch_id=batch_id,
                    reference=f'{prefix}-reference-{batch_index}-{item_index}',recipient=f'contact{batch_index}-{item_index}@example.test',
                    website=f'https://company-{batch_index}-{item_index}.example',company_name=f'Local Company {batch_index}-{item_index}',
                    subject=f'Local subject {item_index}',body=f'Local full email body {item_index}',generated_at=stamp,
                    send_status='DRAFT_GENERATED',sender_email='chen.yuxuan9@northeastern.edu'))
            result.append((batch_id,size,ids))
    return result


def test_compact_batch_actions_reflect_sender_authorization_for_whole_and_partial_send(db,monkeypatch):
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','chen.yuxuan9@northeastern.edu')
    seeded=_seed_batch_listing_data(db,[2],prefix='compact-sender-policy')
    batch_id,_,ids=seeded[0]
    with db.transaction() as c:
        c.execute(invitations.update().where(invitations.c.id==ids[1]).values(sender_email='other@example.org'))
    client,_=_invitation_api_client(db,monkeypatch)
    summary=next(row for row in client.get('/api/batches').json()['rows'] if row['id']==batch_id)
    assert summary['mark_sent_available'] is False
    assert summary['partial_send_available'] is True and summary['manual_send_blocked_count']==1
    page=client.get(f'/api/batches/{batch_id}/invitations').json()['rows']
    assert next(row for row in page if row['id']==ids[0])['manual_send_available'] is True
    assert next(row for row in page if row['id']==ids[1])['manual_send_available'] is False


@pytest.fixture
def isolated_postgres_db():
    import os
    url=os.environ.get('OUTREACH_TEST_POSTGRES_URL')
    if not url:pytest.skip('OUTREACH_TEST_POSTGRES_URL is not configured; this test must use an isolated disposable PostgreSQL database')
    result=Database(url);result.initialize()
    from outreach_v2.db import metadata
    with result.transaction(serialized=True) as connection:
        for table in reversed(metadata.sorted_tables):
            if table.name not in {'schema_migrations','contact_eligibility_state'}:
                connection.execute(table.delete())
    yield result
    result.engine.dispose()


def test_postgres_company_participation_status_is_independent_of_invitation_batch(isolated_postgres_db,monkeypatch):
    from outreach_v2.service import detail
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db
    candidate(db,'pg-status-sent','sent@pg-status.org','https://sent.pg-status.org','Sent')
    candidate(db,'pg-status-legacy-sent','legacy@pg-status.org','https://legacy.pg-status.org','Legacy SENT')
    candidate(db,'pg-status-accepted','accepted@pg-status.org','https://accepted.pg-status.org','Accepted')
    candidate(db,'pg-status-rejected','rejected@pg-status.org','https://rejected.pg-status.org','Rejected')
    candidate(db,'pg-status-no-contact','none@pg-status.org','https://none.pg-status.org','No Contact')
    discarded_ids=[]
    for index in range(156):
        ident=f'pg-status-discarded-{index:03d}';discarded_ids.append(ident)
        candidate(db,ident,f'discarded{index}@pg-status.org',f'https://discarded-{index}.pg-status.test',
            f'PG Status Discarded {index:03d}')
    discarded=invite(db,discarded_ids,'pg-status-discarded-key')
    legacy_sent=invite(db,['pg-status-legacy-sent'],'pg-status-legacy-sent-key')
    sent=invite(db,['pg-status-sent'],'pg-status-sent-key')
    accepted=invite(db,['pg-status-accepted'],'pg-status-accepted-key')
    rejected=invite(db,['pg-status-rejected'],'pg-status-rejected-key')
    with db.transaction() as c:
        c.execute(batches.update().where(batches.c.id==discarded['id']).values(
            discarded_at=now(),discarded_by='postgres-test-admin'))
        sent_inv=c.execute(select(invitations).where(invitations.c.batch_id==sent['id'])).mappings().one()
        c.execute(invitations.update().where(invitations.c.id==sent_inv['id']).values(
            send_status='MANUALLY_CONFIRMED_SENT',manual_sent_at=now(),manual_sent_by='postgres-test-admin'))
        legacy_inv=c.execute(select(invitations).where(invitations.c.batch_id==legacy_sent['id'])).mappings().one()
        c.execute(invitations.update().where(invitations.c.id==legacy_inv['id']).values(send_status='SENT'))
        c.execute(contacts.delete().where(contacts.c.candidate_id=='pg-status-no-contact'))
        for created,decision,status in ((accepted,('YES','YES'),'AUTHORIZED'),(rejected,('NO','YES'),'DECLINED')):
            inv=c.execute(select(invitations).where(invitations.c.batch_id==created['id'])).mappings().one()
            c.execute(invitations.update().where(invitations.c.id==inv['id']).values(consent_status=status))
            c.execute(submissions.insert().values(id='pg-submission-'+inv['id'],invitation_id=inv['id'],
                reference=inv['reference'],interest=decision[0],authorization=decision[1],
                submitted_at=now(),received_at=now(),identity_provider='GOOGLE_FORMS_VERIFIED',
                identity_verified_email='verified@pg-status.org',identity_reference='pg-response-'+inv['id'],
                status=status,reason='PostgreSQL status regression fixture'))
    found=list_candidates(db,{'q':'pg-status'},page=1,page_size=100)
    statuses={row['id']:row['primary_status'] for row in found['rows']}
    next_page=list_candidates(db,{'q':'pg-status'},page=2,page_size=100,cursor=found['next_cursor'])
    statuses.update({row['id']:row['primary_status'] for row in next_page['rows']})
    assert len([key for key in statuses if key.startswith('pg-status-discarded-')])==156
    assert all(statuses[ident]=='PENDING' for ident in discarded_ids)
    assert list_candidates(db,{'q':'pg-status','primary_status':'PENDING'},page_size=100)['total']==157
    assert list_candidates(db,{'q':'pg-status','primary_status':'REJECTED'},page_size=100)['total']==1
    assert list_candidates(db,{'q':'pg-status','primary_status':'INVITED'},page_size=100)['total']==1
    assert list_candidates(db,{'q':'pg-status','primary_status':'ACCEPTED'},page_size=100)['total']==1
    assert list_candidates(db,{'q':'pg-status','primary_status':'NO_CONTACT'},page_size=100)['total']==1
    assert detail(db,'pg-status-discarded-000')['primary_status']=='PENDING'






def test_postgres_v18_marker_replay_preserves_saved_template_and_invitation_snapshots(isolated_postgres_db,monkeypatch):
    from uuid import uuid4
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
    historical_body=DEFAULT_INVITATION_BODY.replace('Hi there,','Dear {{company_name}} Team,')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db;ident='pg-v18-template-'+uuid4().hex[:10]
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id='pg-v18-legacy-'+uuid4().hex,version=1,
            subject=DEFAULT_INVITATION_SUBJECT,body=historical_body,
            sender='researcher@example.org',sender_name='Postgres Test Researcher',active=True,
            created_by='postgres-test',created_at=now(),template_kind='INVITATION',
            reply_to='researcher@example.org',researcher_name='Postgres Test Researcher',
            university_affiliation='Test University'))
    candidate(db,ident,email=f'contact@{ident}.businessmail.org',website=f'https://{ident}.businessmail.org',name='Template Migration Co')
    old_batch=invite(db,[ident],f'pg-v18-old-{uuid4().hex[:12]}-key')
    with db.transaction() as c:
        old=c.execute(select(invitations).where(invitations.c.candidate_id==ident)).mappings().one()
        old_snapshot=(old['id'],old['batch_id'],old['template_version'],old['subject'],old['body'],old['form_url'])
        old_reference=old['reference']
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==18))
    db.initialize()
    with db.transaction() as c:
        unchanged=c.execute(select(invitations).where(invitations.c.id==old_snapshot[0])).mappings().one()
        assert (unchanged['id'],unchanged['batch_id'],unchanged['template_version'],unchanged['subject'],
            unchanged['body'],unchanged['form_url'])==old_snapshot
        active=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().one()
        assert active['body']==historical_body
    assert old_batch['id']==old_snapshot[1]
    new_batch=invite(db,[ident],f'pg-v18-new-{uuid4().hex[:12]}-key')
    with db.transaction() as c:
        drafts=c.execute(select(invitations).where(invitations.c.candidate_id==ident)).mappings().all()
    assert new_batch['id']!=old_batch['id'] and len(drafts)==2
    old_body=next(row for row in drafts if row['batch_id']==old_batch['id'])['body']
    new_body=next(row for row in drafts if row['batch_id']==new_batch['id'])['body']
    rendered_prefix='Dear Template Migration Co Team,'
    assert old_body.startswith(rendered_prefix) and new_body.startswith(rendered_prefix)
    assert f'Invitation reference: {old_reference}' in old_body
    assert f'Invitation reference: {next(row for row in drafts if row["batch_id"]==new_batch["id"])["reference"]}' in new_body
    assert '{{' not in new_body


def test_postgres_v19_marker_replay_preserves_active_template_without_new_version(isolated_postgres_db):
    from uuid import uuid4
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
    db=isolated_postgres_db;tag=uuid4().hex[:10]
    legacy_body=' '.join(DEFAULT_INVITATION_BODY.replace('Hi there,','Dear {{company_name}} Team,').split())
    with db.transaction() as c:
        # Keep reruns deterministic if a prior interrupted test left templates.
        c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True)).values(active=False))
        c.execute(email_templates.insert().values(id='pg-v19-legacy-'+tag,version=1,
            subject=DEFAULT_INVITATION_SUBJECT,body=legacy_body,
            sender='research@example.org',sender_name='Researcher',active=True,
            created_by='postgres-test',created_at=now(),template_kind='INVITATION',
            reply_to='research@example.org',researcher_name='Feng Zhu',
            university_affiliation='Harvard Business School'))
        expected_version=1
    candidate(db,'pg-v19-template-'+tag,email=f'contact-{tag}@template.businessmail.org',
        website=f'https://{tag}.template.businessmail.org',name='Template Migration Co')
    old_batch=invite(db,['pg-v19-template-'+tag],f'pg-v19-before-{tag}-key')
    with db.transaction() as c:
        old=c.execute(select(invitations).where(invitations.c.batch_id==old_batch['id'])).mappings().one()
        frozen=(old['id'],old['batch_id'],old['template_version'],old['subject'],old['body'],old['form_url'])
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==19))
    db.initialize();db.initialize()
    with db.transaction() as c:
        old=c.execute(select(invitations).where(invitations.c.id==frozen[0])).mappings().one()
        active=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().one()
    assert (old['id'],old['batch_id'],old['template_version'],old['subject'],old['body'],old['form_url'])==frozen
    assert active['subject']==DEFAULT_INVITATION_SUBJECT and active['body']==legacy_body
    assert active['version']==expected_version


def test_postgres_v20_marker_replay_preserves_template_and_invitation_snapshot(isolated_postgres_db):
    from uuid import uuid4
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
    db=isolated_postgres_db;tag=uuid4().hex[:10]
    historical_body=DEFAULT_INVITATION_BODY.replace('Hi there,','Dear {{company_name}} Team,')
    with db.transaction() as c:
        c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True)).values(active=False))
        version=(c.scalar(select(func.max(email_templates.c.version)).where(
            email_templates.c.template_kind=='INVITATION')) or 0)+1
        c.execute(email_templates.insert().values(id='pg-v20-legacy-'+tag,version=version,
            subject=DEFAULT_INVITATION_SUBJECT,body=historical_body,
            sender='sender@example.org',sender_name='Researcher',active=True,created_by='postgres-test',
            created_at=now(),template_kind='INVITATION',reply_to='reply@example.org',
            researcher_name='Feng Zhu',university_affiliation='Harvard Business School'))
    candidate(db,'pg-v20-template-'+tag,email=f'contact-{tag}@template.businessmail.org',
        website=f'https://{tag}.template.businessmail.org',name='Template Preservation Co')
    batch=invite(db,['pg-v20-template-'+tag],f'pg-v20-before-{tag}-key')
    with db.transaction() as c:
        prior=c.execute(select(invitations).where(invitations.c.batch_id==batch['id'])).mappings().one()
        frozen=(prior['id'],prior['template_version'],prior['subject'],prior['body'])
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==20))
    db.initialize();db.initialize()
    with db.transaction() as c:
        prior=c.execute(select(invitations).where(invitations.c.id==frozen[0])).mappings().one()
        active=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().one()
    assert (prior['id'],prior['template_version'],prior['subject'],prior['body'])==frozen
    assert active['subject']==DEFAULT_INVITATION_SUBJECT and active['body']==historical_body




def test_postgres_current_form_response_import_keeps_unmatched_no_unlinked_and_yes_blocked(isolated_postgres_db,monkeypatch):
    from outreach_agent.google_forms_integration import CURRENT_INTEREST_HEADER
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db
    candidate(db,'pg-pr43-form-target',email='contact@form-target.businessmail.org',
        website='https://form-target.businessmail.org',name='Form Target')
    candidate(db,'pg-pr43-form-unrelated',email='contact@form-unrelated.businessmail.org',
        website='https://form-unrelated.businessmail.org',name='Form Unrelated')
    candidate(db,'pg-pr43-form-history',email='contact@form-history.businessmail.org',
        website='https://form-history.businessmail.org',name='Form History')
    invite(db,['pg-pr43-form-target'],'pg-pr43-form-target-invitation-key')
    invite(db,['pg-pr43-form-unrelated'],'pg-pr43-form-unrelated-invitation-key')
    invite(db,['pg-pr43-form-history'],'pg-pr43-form-history-invitation-key')
    historical=response(db,id='pg-pr43-form-history')
    assert process(db,historical)=='BLOCKED_IDENTITY'
    with db.transaction() as c:
        historic_record=c.execute(select(submissions).where(
            submissions.c.invitation_id==invitations.c.id).where(
                invitations.c.candidate_id=='pg-pr43-form-history')).mappings().first()
        original_invitation_states={row['candidate_id']:row['consent_status'] for row in
            c.execute(select(invitations.c.candidate_id,invitations.c.consent_status)).mappings()}
    no_row={'Timestamp':'2026-12-02T12:00:00Z',CURRENT_INTEREST_HEADER:'No, I do not wish to participate.'}
    assert process(db,no_row)=='DECLINED_UNMATCHED'
    yes_row={'Timestamp':'2026-12-02T12:01:00Z',CURRENT_INTEREST_HEADER:'Yes, I agree to participate.',
        'Invitation Reference':next(row['reference'] for row in invitation_rows(db)
            if row['candidate_id']=='pg-pr43-form-target'),'Your full name':'Example Person',
        'Your job title':'Owner','Your business email address':'person@form-target.businessmail.org'}
    assert process(db,yes_row)=='BLOCKED_CONSENT'
    assert count(db,jobs)==0
    with db.transaction() as c:
        current_invitation_states={row['candidate_id']:row['consent_status'] for row in
            c.execute(select(invitations.c.candidate_id,invitations.c.consent_status)).mappings()}
        preserved=c.execute(select(submissions).where(submissions.c.id==historic_record['id'])).mappings().one()
    assert current_invitation_states['pg-pr43-form-unrelated']==original_invitation_states['pg-pr43-form-unrelated']
    assert current_invitation_states['pg-pr43-form-target']=='BLOCKED_CONSENT'
    assert dict(preserved)==dict(historic_record)
    with db.transaction() as c:
        declined=c.execute(select(submissions).where(submissions.c.status=='DECLINED_UNMATCHED')).mappings().one()
    assert declined['invitation_id'] is None and not declined['reference']












def test_incident_projection_keeps_review_counts_current_and_bounds_all_matching_preview(db):
    from outreach_v2.db import suppressions
    from outreach_v2.service import contact_readiness_counts,preview_generation
    candidate(db,'incident-review-ready',email='hello@incident-review.org',
        website='https://incident-review.org',name='Incident Review Ready',fixture=False)
    candidate(db,'incident-review-suppressed',email='hello@suppressed-review.org',
        website='https://suppressed-review.org',name='Incident Review Suppressed',fixture=False)
    with db.transaction() as c:
        c.execute(contacts.delete().where(contacts.c.candidate_id=='incident-review-suppressed'))
        c.execute(candidates.update().where(candidates.c.id=='incident-review-suppressed').values(kind='hotel'))
    before=contact_readiness_counts(db)
    assert before['eligible_for_invitation_drafting']==1
    selection={'all_matching':True,'filters':{'q':'Incident Review'}}
    preview=preview_generation(db,selection)
    assert (preview['selected_total'],preview['valid_recipient_count'],preview['excluded_count'])==(2,1,1)
    assert preview['excluded'][0]['count']==1
    assert preview_generation(db,{'all_matching':True,'filters':{}})['selected_total']==2
    hotels=preview_generation(db,{'all_matching':True,'filters':{'kind':'hotel'}})
    assert (hotels['selected_total'],hotels['valid_recipient_count'],hotels['excluded_count'])==(1,0,1)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        'incident-bulk-selection-key')
    assert queued['total_items']==1
    explicit=preview_generation(db,{'ids':['incident-review-suppressed']})
    assert explicit['selected_total']==1 and explicit['valid_recipient_count']==0
    assert explicit['excluded_count']==1
    with db.transaction() as c:
        c.execute(suppressions.insert().values(email='hello@incident-review.org',
            reason='incident projection invalidation',recorded_at=now()))
    after=contact_readiness_counts(db)
    assert after['eligible_for_invitation_drafting']==0
    suppressed_preview=preview_generation(db,{'ids':['incident-review-ready']})
    assert suppressed_preview['selected_total']==1 and suppressed_preview['valid_recipient_count']==0
    assert suppressed_preview['excluded_count']==1
    with db.transaction() as c:
        c.execute(suppressions.delete().where(suppressions.c.email=='hello@incident-review.org'))
    restored=contact_readiness_counts(db)
    assert restored['eligible_for_invitation_drafting']==1
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='incident-review-ready').values(
            website='https://changed-incident-review.example',domain='changed-incident-review.example'))
    changed=contact_readiness_counts(db)
    assert changed['eligible_for_invitation_drafting']==0


def test_postgres_incident_projection_triggers_and_review_path(isolated_postgres_db,monkeypatch):
    from outreach_v2.db import contact_eligibility_state,suppressions
    from outreach_v2.service import contact_readiness_counts
    from uuid import uuid4
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    token=uuid4().hex[:10];ident='pg-incident-review-'+token
    email=f'hello-{token}@incident-review.org'
    candidate(isolated_postgres_db,ident,email=email,website='https://incident-review.org',
        name='Incident Review '+token,fixture=False)
    with isolated_postgres_db.transaction() as c:
        c.execute(contact_eligibility_state.update().where(contact_eligibility_state.c.id==1).values(
            initialized=False,updated_at=now()))
    isolated_postgres_db.initialize()
    with isolated_postgres_db.transaction() as c:
        assert c.scalar(select(contact_eligibility_state.c.initialized).where(
            contact_eligibility_state.c.id==1)) is True
    before=contact_readiness_counts(isolated_postgres_db)['eligible_for_invitation_drafting']
    assert before>=1
    preview=preview_generation(isolated_postgres_db,{'all_matching':True,'filters':{'q':'Incident Review '+token}})
    assert preview['selected_total']==1 and preview['valid_recipient_count']==1
    with isolated_postgres_db.transaction() as c:
        c.execute(suppressions.insert().values(email=email,reason='projection test',recorded_at=now()))
    assert contact_readiness_counts(isolated_postgres_db)['eligible_for_invitation_drafting']==before-1
    rejected=preview_generation(isolated_postgres_db,{'ids':[ident]})
    assert rejected['selected_total']==1 and rejected['valid_recipient_count']==0
    assert rejected['excluded_count']==1
    with isolated_postgres_db.transaction() as c:
        c.execute(suppressions.delete().where(suppressions.c.email==email))
    assert contact_readiness_counts(isolated_postgres_db)['eligible_for_invitation_drafting']==before
    with isolated_postgres_db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            website='https://changed-incident-review.org',domain='changed-incident-review.org'))
    assert contact_readiness_counts(isolated_postgres_db)['eligible_for_invitation_drafting']==before-1


def test_postgres_compact_batch_summary_uses_bounded_queries(isolated_postgres_db,monkeypatch):
    from time import perf_counter
    from sqlalchemy import event
    import uuid
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','chen.yuxuan9@northeastern.edu')
    db=isolated_postgres_db;prefix='pg-compact-'+uuid.uuid4().hex[:10]
    seeded=_seed_batch_listing_data(db,[1,5,15,156],prefix=prefix)
    client,_=_invitation_api_client(db,monkeypatch);statements=[]
    def capture(_conn,_cursor,statement,_params,_context,_executemany):statements.append(statement)
    event.listen(db.engine,'before_cursor_execute',capture);started=perf_counter()
    try:response=client.get('/api/batches?page=1&page_size=20')
    finally:
        elapsed=(perf_counter()-started)*1000;event.remove(db.engine,'before_cursor_execute',capture)
    assert response.status_code==200
    rows=response.json()['rows'];by_id={row['id']:row for row in rows}
    expected_ids={batch_id for batch_id,_size,_ids in seeded}
    assert expected_ids<=set(by_id)
    assert {by_id[batch_id]['invitation_count'] for batch_id in expected_ids}=={1,5,15,156}
    assert all('package' not in row and 'excluded' not in row and 'body' not in row for row in rows)
    assert len(statements)<=6
    summary_statement_count=len(statements)
    large=next(batch_id for batch_id,size,_ids in seeded if size==156)
    statements.clear();event.listen(db.engine,'before_cursor_execute',capture);started=perf_counter()
    try:expanded=client.get(f'/api/batches/{large}/invitations?page=4&page_size=50')
    finally:
        expanded_elapsed=(perf_counter()-started)*1000;event.remove(db.engine,'before_cursor_execute',capture)
    page=expanded.json()
    assert page['total']==156 and len(page['rows'])==6 and page['has_more'] is False
    assert len(statements)<=5
    print(f'PostgreSQL expanded invitation page: {len(statements)} SQL statements, {expanded_elapsed:.1f} ms, 6 rows')
    invitation_id=page['rows'][0]['id'];statements.clear();event.listen(db.engine,'before_cursor_execute',capture);started=perf_counter()
    try:content=client.get(f'/api/invitations/{invitation_id}/content?part=body')
    finally:
        content_elapsed=(perf_counter()-started)*1000;event.remove(db.engine,'before_cursor_execute',capture)
    assert content.status_code==200 and len(statements)<=3
    print(f'PostgreSQL lazy email preview: {len(statements)} SQL statements, {content_elapsed:.1f} ms, one body')
    print(f'PostgreSQL compact batch summary: {summary_statement_count} SQL statements, {elapsed:.1f} ms, 4 batches / 177 invitations')


def test_manual_send_correction_appends_event_and_preserves_original_confirmation(db, monkeypatch):
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','chen.yuxuan9@northeastern.edu')
    candidate(db, ident='correct-send', email='info@correct-send.org', website='https://correct-send.example',
        name='Correct Send', fixture=False)
    batch = invite(db, ['correct-send'], key='correct-send-batch-key')
    with db.transaction() as c:
        invitation_id = c.scalar(select(invitations.c.id).where(invitations.c.batch_id == batch['id']))
    client, headers = _invitation_api_client(db, monkeypatch)
    review = client.get(f"/api/batches/{batch['id']}/review").json()
    assert client.post(f"/api/batches/{batch['id']}/approve", headers=headers, json={
        'package_sha256': review['package_sha256'], 'confirm_reviewed': True}).status_code == 200
    assert client.post(f"/api/batches/{batch['id']}/mark-sent", headers=headers, json={
        'invitation_ids': [invitation_id], 'confirm_sent': True}).status_code == 200
    corrected = client.post(f"/api/invitations/{invitation_id}/correct-manual-send", headers=headers, json={
        'confirm_correction': True, 'reason': 'Sent confirmation was entered by mistake'})
    assert corrected.status_code == 200
    with db.transaction() as c:
        row = c.execute(select(invitations).where(invitations.c.id == invitation_id)).mappings().one()
        assert row['send_status'] == 'DRAFT_GENERATED' and row['manual_sent_at'] is None
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id == invitation_id,
            events.c.event == 'INVITATION_MANUALLY_MARKED_SENT')) == 1
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id == invitation_id,
            events.c.event == 'INVITATION_MANUAL_SEND_CONFIRMATION_CORRECTED')) == 1
        from outreach_v2.service import invitation_history_reconciliation
        assert invitation_history_reconciliation(db)['invitation_records']['INVITATION_DRAFT'] >= 1


def test_legacy_send_labels_without_evidence_are_normalized_but_real_audit_evidence_survives(db):
    from outreach_v2.service import invitation_history_reconciliation, list_candidates
    candidate(db, ident='legacy-send-label', email='legacy@status.org', website='https://status.example',
        name='Legacy Status', fixture=False)
    candidate(db, ident='provider-send-label', email='provider@status.org', website='https://status.example',
        name='Provider Status', fixture=False)
    first = invite(db, ['legacy-send-label'], key='legacy-send-status-key')
    second = invite(db, ['provider-send-label'], key='provider-send-status-key')
    with db.transaction() as c:
        legacy_inv=c.execute(select(invitations).where(invitations.c.batch_id==first['id'])).mappings().one()
        provider_inv=c.execute(select(invitations).where(invitations.c.batch_id==second['id'])).mappings().one()
        # The old app wrote EXPORTED at generation and READY_TO_SEND at review.
        c.execute(invitations.update().where(invitations.c.id==legacy_inv['id']).values(
            send_status='READY_TO_SEND'))
        c.execute(batches.update().where(batches.c.id==first['id']).values(
            send_status='READY_TO_SEND',pilot_review_status='APPROVED'))
        c.execute(events.insert().values(id='legacy-generation-export-event',entity_id=first['id'],event='EXPORTED',
            detail='generation only; not proof of download',created_at=now()))
        c.execute(invitations.update().where(invitations.c.id==provider_inv['id']).values(send_status='PROVIDER_CONFIRMED_SENT'))
        c.execute(events.insert().values(id='provider-accepted-event',entity_id=provider_inv['id'],
            event='INVITATION_PROVIDER_SEND_ACCEPTED',detail='provider message accepted',created_at=now()))
    page=list_candidates(db,{'q':'Legacy Status'})
    assert page['rows'][0]['primary_status']=='PENDING'
    assert list_candidates(db,{'q':'Provider Status'})['rows'][0]['primary_status']=='INVITED'
    report=invitation_history_reconciliation(db)
    assert report['invitation_records']['INVITATION_DRAFT'] == 1
    assert report['invitation_records']['INVITATION_PROVIDER_SENT'] == 1
    assert report['invitation_records']['INVITATION_MANUALLY_SENT'] == 0


def test_postgres_lifecycle_status_queries_avoid_grouping_bound_case_expression(db,monkeypatch):
    from sqlalchemy.dialects import postgresql
    from outreach_v2.service import invitation_state_rows_query,invitation_history_reconciliation
    candidate(db,ident='lifecycle-query-portability',email='public@portable.org',
        website='https://portable.example',name='Lifecycle Query Portability')
    batch=invite(db,['lifecycle-query-portability'],key='lifecycle-query-portability-key')
    statement=str(invitation_state_rows_query(batch['id']).compile(dialect=postgresql.dialect())).upper()
    assert 'GROUP BY' not in statement
    client,_=_invitation_api_client(db,monkeypatch)
    listing=client.get('/api/batches')
    assert listing.status_code==200
    assert listing.json()['rows'][0]['invitation_counts']=={'INVITATION_PENDING_REVIEW':1}
    reconciliation=client.get('/api/admin/invitations/reconciliation')
    assert reconciliation.status_code==200
    assert reconciliation.json()['invitation_records']['INVITATION_PENDING_REVIEW']==1




def test_legacy_manual_send_can_be_corrected_without_removing_original_audit(db, monkeypatch):
    from outreach_v2.service import invitation_history_reconciliation
    candidate(db, ident='legacy-manual-send', email='legacy-manual@status.org', website='https://legacy-status.example',
        name='Legacy Manual Send', fixture=False)
    batch = invite(db, ['legacy-manual-send'], key='legacy-manual-send-key')
    with db.transaction() as c:
        invitation_id=c.scalar(select(invitations.c.id).where(invitations.c.batch_id==batch['id']))
        c.execute(batches.update().where(batches.c.id==batch['id']).values(send_status='OPERATOR_REPORTED',
            send_evidence='legacy operator attestation',send_recorded_at=now(),pilot_review_status='APPROVED'))
        c.execute(invitations.update().where(invitations.c.id==invitation_id).values(send_status='OPERATOR_REPORTED'))
        c.execute(events.insert().values(id='legacy-manual-send-event',entity_id=batch['id'],event='OPERATOR_REPORTED_SEND',
            detail='historic manual confirmation',created_at=now()))
    before=invitation_history_reconciliation(db)
    assert before['invitation_records']['INVITATION_MANUALLY_SENT']==1
    client,headers=_invitation_api_client(db,monkeypatch)
    response=client.post(f"/api/invitations/{invitation_id}/correct-manual-send",headers=headers,json={
        'confirm_correction':True,'reason':'Historic confirmation was mistaken'})
    assert response.status_code==200 and response.json()['lifecycle_status']=='INVITATION_DRAFT'
    after=invitation_history_reconciliation(db)
    assert after['invitation_records']['INVITATION_MANUALLY_SENT']==0
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(events).where(events.c.id=='legacy-manual-send-event'))==1
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id==invitation_id,
            events.c.event=='INVITATION_MANUAL_SEND_CONFIRMATION_CORRECTED'))==1


def test_whole_batch_manual_send_confirms_all_unsent_invitations_without_row_selection(db, monkeypatch):
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','chen.yuxuan9@northeastern.edu')
    candidate(db, ident='whole-send-one', email='one@whole-send.org', website='https://whole-send.example', name='Whole One', fixture=False)
    candidate(db, ident='whole-send-two', email='two@whole-send.org', website='https://whole-send.example', name='Whole Two', fixture=False)
    batch = invite(db, ['whole-send-one','whole-send-two'], key='whole-batch-manual-confirm-key')
    client,headers=_invitation_api_client(db,monkeypatch)
    review=client.get(f"/api/batches/{batch['id']}/review").json()
    approved=client.post(f"/api/batches/{batch['id']}/approve",headers=headers,json={
        'package_sha256':review['package_sha256'],'confirm_reviewed':True})
    assert approved.status_code==200
    response=client.post(f"/api/batches/{batch['id']}/mark-sent",headers=headers,json={
        'whole_batch':True,'confirm_sent':True,'note':'Whole batch sent outside Outreach'})
    assert response.status_code==200
    assert response.json()['selected_count']==2
    assert response.json()['status']=='INVITATION_MANUALLY_SENT'
    with db.transaction() as c:
        rows=c.execute(select(invitations).where(invitations.c.batch_id==batch['id'])).mappings().all()
        assert len(rows)==2 and all(row['send_status']=='MANUALLY_CONFIRMED_SENT' for row in rows)
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id==batch['id'],
            events.c.event=='INVITATION_BATCH_MANUALLY_CONFIRMED_SENT'))==1
        assert c.scalar(select(func.count()).select_from(deliveries))==0


def test_invitation_generation_poller_dispatches_queued_batch_on_disposable_sqlite(db,monkeypatch):
    import asyncio
    from outreach_v2.invitation_generation_runner import poll_loop
    candidate(db,'poller-startup')
    selection={'ids':['poller-startup']};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        'poller-startup-request-key')
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    async def exercise():
        stop=asyncio.Event()
        task=asyncio.create_task(poll_loop(db,stop,interval=0.02,allow_sqlite=True))
        for _ in range(100):
            if invitation_generation_progress(db,queued['batch_id'])['display_status']=='COMPLETED':break
            await asyncio.sleep(0.02)
        stop.set();await task
    asyncio.run(exercise())
    result=invitation_generation_progress(db,queued['batch_id'])
    assert result['status']=='COMPLETED' and result['display_status']=='COMPLETED'
    assert result['generated_items']==1 and result['pending_items']==0
    assert result['invitation_count']==1 and count(db,batches)==1


def test_invitation_generation_worker_startup_hook_is_active_only_when_enabled(db,monkeypatch):
    from fastapi.testclient import TestClient
    from outreach_v2 import invitation_generation_runner
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    monkeypatch.setattr(db,'postgres',True)
    started=threading.Event()
    async def idle_loop(_database,stop,**_kwargs):
        started.set();await stop.wait()
    monkeypatch.setattr(invitation_generation_runner,'poll_loop',idle_loop)
    with TestClient(create_app(db)) as client:
        assert client.get('/health').status_code==200
        assert started.wait(1)
        assert client.app.state.invitation_generation_runner_status=='RUNNING'


def test_invitation_generation_inactive_queue_is_reported_stalled(db):
    from datetime import datetime,timedelta,timezone
    from outreach_v2.db import invitation_generation_batches
    candidate(db,'stalled-generation')
    selection={'ids':['stalled-generation']};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        'stalled-generation-request-key')
    stale=(datetime.now(timezone.utc)-timedelta(minutes=4)).isoformat()
    with db.transaction() as c:
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==queued['batch_id']).values(
                created_at=stale,updated_at=stale,last_heartbeat_at=None))
    result=invitation_generation_progress(db,queued['batch_id'])
    assert result['status']=='QUEUED' and result['display_status']=='STALLED'
    assert result['last_heartbeat_at'] is None and result['last_checkpoint_at']==stale
    assert result['pending_items']==1 and result['generated_items']==0 and result['error'] is None


def test_invitation_generation_status_api_exposes_progress_heartbeat_and_dispatch_state(db,monkeypatch):
    from datetime import datetime,timedelta,timezone
    from outreach_v2.db import invitation_generation_batches
    candidate(db,'status-api-generation')
    selection={'ids':['status-api-generation']};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        'status-api-generation-request-key')
    stale=(datetime.now(timezone.utc)-timedelta(minutes=4)).isoformat()
    with db.transaction() as c:
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==queued['batch_id']).values(
                created_at=stale,updated_at=stale,last_heartbeat_at=None))
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','false')
    client,_headers=_invitation_api_client(db,monkeypatch)
    status=client.get(f"/api/batches/{queued['batch_id']}/generation")
    assert status.status_code==200
    payload=status.json()
    assert payload['status']=='QUEUED' and payload['display_status']=='STALLED'
    assert payload['pending_items']==1 and payload['generated_items']==0
    assert payload['last_heartbeat_at'] is None and payload['last_checkpoint_at']==stale
    assert payload['runner_enabled'] is False
    listing=client.get('/api/batches').json()['rows'][0]
    assert listing['generation_display_status']=='STALLED'
    assert listing['generation_pending_count']==1 and listing['generation_runner_enabled'] is False


def test_invitation_generation_resumes_after_restart_and_duplicate_claims_are_idempotent(db,monkeypatch):
    candidate(db,'resume-runner-a')
    candidate(db,'resume-runner-b',email='resume@runner-b.org',website='https://runner-b.org',name='Runner B')
    selection={'ids':['resume-runner-a','resume-runner-b']};preview=preview_generation(db,selection)
    queued=enqueue_invitation_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        'resume-runner-request-key')
    partial=process_invitation_chunk(db,chunk_size=1)
    assert partial['status']=='PROCESSING' and partial['completed_items']==1, partial
    database_url=str(db.engine.url);db.engine.dispose()
    restarted=Database(database_url);restarted.initialize()
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    from outreach_v2.invitation_generation_runner import run_once
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _index:run_once(restarted,allow_sqlite=True),range(2)))
    state=invitation_generation_progress(restarted,queued['batch_id'])
    assert state['status']=='COMPLETED' and state['generated_items']==2
    assert state['pending_items']==0 and state['invitation_count']==2
    assert count(restarted,batches)==1
    with restarted.transaction() as c:
        generated=c.scalar(select(func.count()).select_from(events).where(
            events.c.entity_id==queued['batch_id'],events.c.event=='INVITATION_BATCH_GENERATED'))
        invitations_for_batch=c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.batch_id==queued['batch_id']))
    assert generated==1 and invitations_for_batch==2
    assert sum(bool(result and result.get('processed_chunks')) for result in results)<=1




def _set_verified_consent(db,ident,interest,authorization,status):
    invitation=invite(db,[ident],key='simplified-consent-'+ident)
    with db.transaction() as c:
        row=c.execute(select(invitations).where(invitations.c.batch_id==invitation['id'])).mappings().one()
        consent='AUTHORIZED' if status=='AUTHORIZED' else 'DECLINED'
        c.execute(invitations.update().where(invitations.c.id==row['id']).values(consent_status=consent))
        c.execute(submissions.insert().values(id='response-'+ident,invitation_id=row['id'],reference=row['reference'],
            interest=interest,authorization=authorization,submitted_at=now(),received_at=now(),
            identity_provider='GOOGLE_FORMS_VERIFIED',identity_verified_email='respondent@example.org',
            identity_reference='verified-response-'+ident,status=status,reason='focused eligibility regression'))


def _exercise_simplified_eligibility(db,monkeypatch):
    from outreach_v2.db import suppressions
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Eligibility Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Eligibility Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','eligibility-test@example.org')
    from outreach_v2.service import contact_readiness_counts,dashboard
    import uuid
    token=uuid.uuid4().hex[:12]
    prefix='simple-eligibility-'+token
    shared=f'hello-{token}@shared-{token}.org'
    _add_incomplete_business(db,prefix+'-a',shared,f'https://a-{token}.simple-business.org','Simple '+prefix+' A')
    _add_incomplete_business(db,prefix+'-b',shared,f'https://b-{token}.simple-business.org','Simple '+prefix+' B')
    _add_incomplete_business(db,prefix+'-suppressed',f'suppressed-{token}@suppression-{token}.org',
        f'https://suppressed-{token}.simple-business.org','Simple '+prefix+' Suppressed')
    _add_incomplete_business(db,prefix+'-accepted',f'accepted-{token}@accepted-{token}.org',
        f'https://accepted-{token}.simple-business.org','Simple '+prefix+' Accepted')
    _add_incomplete_business(db,prefix+'-declined',f'declined-{token}@declined-{token}.org',
        f'https://declined-{token}.simple-business.org','Simple '+prefix+' Declined')
    _add_incomplete_business(db,prefix+'-sent',f'sent-{token}@sent-{token}.org',
        f'https://sent-{token}.simple-business.org','Simple '+prefix+' Sent')
    _set_verified_consent(db,prefix+'-accepted','YES','YES','AUTHORIZED')
    _set_verified_consent(db,prefix+'-declined','NO','YES','DECLINED')
    sent_batch=invite(db,[prefix+'-sent'],key='simplified-sent-'+prefix)
    with db.transaction() as c:
        sent_inv=c.execute(select(invitations).where(invitations.c.batch_id==sent_batch['id'])).mappings().one()
        c.execute(invitations.update().where(invitations.c.id==sent_inv['id']).values(
            send_status='MANUALLY_CONFIRMED_SENT',manual_sent_at=now(),manual_sent_by='focused-test'))
        c.execute(suppressions.insert().values(email=f'suppressed-{token}@suppression-{token}.org',
            reason='focused eligibility regression',recorded_at=now()))

    filters={'q':prefix,'primary_status':'PENDING'}
    pending=list_candidates(db,filters,page_size=100)
    review=preview_generation(db,{'all_matching':True,'filters':filters})
    assert pending['total']==pending['eligible_matching']==1
    assert pending['status_counts']['PENDING']==1
    assert review['selected_total']==pending['total']
    assert review['valid_recipient_count']==1 and review['excluded_count']==0
    generated=reviewed_generate(db,{'all_matching':True,'filters':filters},'simple-generation-'+prefix)
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.candidate_id.in_([prefix+'-a',prefix+'-b'])))==1
        saved=c.execute(select(invitations).where(invitations.c.batch_id==generated['id'])).mappings().one()
        assert saved['candidate_id']==prefix+'-a'
        assert c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.candidate_id==prefix+'-b'))==0
    ready_count=contact_readiness_counts(db)['eligible_for_invitation_drafting']
    assert dashboard(db)['ready_to_invite']==ready_count
    assert pending['total']==1


def test_simplified_eligibility_pending_preview_generation_and_safeguards_sqlite(db,monkeypatch):
    _exercise_simplified_eligibility(db,monkeypatch)


def test_simplified_eligibility_pending_preview_generation_and_safeguards_postgres(isolated_postgres_db,monkeypatch):
    _exercise_simplified_eligibility(isolated_postgres_db,monkeypatch)


def _exercise_initialized_projection_v26_rebuild(db,monkeypatch):
    from outreach_v2.db import contact_eligibility_cache,contact_eligibility_state,schema_migrations
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Eligibility Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Eligibility Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','eligibility-test@example.org')
    import uuid
    token=uuid.uuid4().hex[:12]
    ident='projection-v26-'+token
    email=f'legacy-{token}@projection-v26-{token}.org'
    _add_incomplete_business(db,ident,email,f'https://projection-v26-{token}.simple-business.org','Projection V26 '+token)
    with db.transaction() as c:
        c.execute(contact_eligibility_cache.delete().where(contact_eligibility_cache.c.candidate_id==ident))
        c.execute(contact_eligibility_state.update().where(contact_eligibility_state.c.id==1).values(
            initialized=True,updated_at=now()))
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==26))
    db.initialize()
    with db.transaction() as c:
        assert c.scalar(select(contact_eligibility_state.c.initialized).where(
            contact_eligibility_state.c.id==1)) is True
        assert c.scalar(select(func.count()).select_from(contact_eligibility_cache).where(
            contact_eligibility_cache.c.candidate_id==ident,
            contact_eligibility_cache.c.email==email))==1
        assert c.scalar(select(func.count()).select_from(schema_migrations).where(
            schema_migrations.c.version==26,
            schema_migrations.c.name=='simplified-public-business-invitation-eligibility'))==1
    pending=list_candidates(db,{'q':token,'primary_status':'PENDING'})
    assert pending['total']==1
    review=preview_generation(db,{'all_matching':True,'filters':{'q':token,'primary_status':'PENDING'}})
    assert review['selected_total']==1 and review['valid_recipient_count']==1


def test_initialized_projection_is_rebuilt_by_v26_sqlite(db,monkeypatch):
    _exercise_initialized_projection_v26_rebuild(db,monkeypatch)


def test_initialized_projection_is_rebuilt_by_v26_postgres(isolated_postgres_db,monkeypatch):
    _exercise_initialized_projection_v26_rebuild(isolated_postgres_db,monkeypatch)


def test_sending_group_export_and_confirmation_are_scoped_and_idempotent(db, monkeypatch):
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS', 'chen.yuxuan9@northeastern.edu')
    candidate(db, ident='group-one', email='one@group.org', website='https://group.org', name='Group One', fixture=False)
    candidate(db, ident='group-two', email='two@group.org', website='https://group.org', name='Group Two', fixture=False)
    batch = invite(db, ['group-one', 'group-two'], key='sending-group-workflow-key')
    client, headers = _invitation_api_client(db, monkeypatch)
    review = client.get(f"/api/batches/{batch['id']}/review").json()
    assert client.post(f"/api/batches/{batch['id']}/approve", headers=headers, json={
        'package_sha256': review['package_sha256'], 'confirm_reviewed': True}).status_code == 200
    with db.transaction() as c:
        prior_rows = c.execute(select(invitations.c.id, invitations.c.reference).where(
            invitations.c.batch_id == batch['id'])).all()
        c.execute(invitations.update().where(invitations.c.batch_id == batch['id']).values(sending_group=None))

    groups = client.get(f"/api/batches/{batch['id']}/sending-groups").json()
    assert groups['recipient_count'] == 2 and len(groups['groups']) == 1
    group_number = groups['groups'][0]['group_number']
    assert client.get(f"/api/batches/{batch['id']}/sending-groups").json()['groups'][0]['group_number'] == group_number
    with db.transaction() as c:
        current_rows = c.execute(select(invitations.c.id, invitations.c.reference).where(
            invitations.c.batch_id == batch['id'])).all()
    assert {(row.id, row.reference) for row in current_rows} == {(row.id, row.reference) for row in prior_rows}
    assert client.get(f"/api/batches/{batch['id']}/sending-groups/{group_number}/download").status_code == 404
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.batch_id == batch['id'], invitations.c.send_status == 'DRAFT_GENERATED')) == 2

    sent = client.post(f"/api/batches/{batch['id']}/mark-sent", headers=headers, json={
        'sending_group': group_number, 'confirm_sent': True, 'note': 'Group merge completed'})
    assert sent.status_code == 200, sent.text
    assert sent.json()['selected_count'] == 2
    replay = client.post(f"/api/batches/{batch['id']}/mark-sent", headers=headers, json={
        'sending_group': group_number, 'confirm_sent': True, 'note': 'Repeated confirmation'})
    assert replay.status_code == 200 and replay.json()['selected_count'] == 0
    assert replay.json()['idempotent_replay'] is True
    remaining = client.get(f"/api/batches/{batch['id']}/sending-groups").json()
    assert remaining['sent_count'] == 2 and remaining['remaining_count'] == 0
    assert client.get(f"/api/batches/{batch['id']}/sending-groups/{group_number}/download").status_code == 404
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(events).where(
            events.c.event == 'INVITATION_MANUALLY_MARKED_SENT',
            events.c.entity_id.in_(select(invitations.c.id).where(invitations.c.batch_id == batch['id'])))) == 2


def test_split_workbook_groups_allow_partial_confirmation_and_keep_original_zip(db, monkeypatch):
    from openpyxl import load_workbook
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS', 'chen.yuxuan9@northeastern.edu')
    ids=['split-group-a','split-group-b','split-group-c']
    for ident in ids:
        candidate(db,ident,email=f'{ident}@split-groups.org',website='https://split-groups.org',name=ident,fixture=False)
    selection={'ids':ids}
    preview=preview_generation(db,selection)
    batch=generate(db,{**selection,'recipients_per_file':2,'preview_sha256':preview['preview_sha256']},
        'split-groups-request-key')
    client,headers=_invitation_api_client(db,monkeypatch)
    review=client.get(f"/api/batches/{batch['id']}/review").json()
    assert client.post(f"/api/batches/{batch['id']}/approve",headers=headers,json={
        'package_sha256':review['package_sha256'],'confirm_reviewed':True}).status_code==200
    original=client.get(f"/api/batches/{batch['id']}/download")
    assert original.status_code==200
    with zipfile.ZipFile(io.BytesIO(original.content)) as archive:
        assert {'Invitation_Template.docx','Part_01.xlsx','Part_02.xlsx'}<=set(archive.namelist())
        part_ids={}
        for name in ('Part_01.xlsx','Part_02.xlsx'):
            sheet=load_workbook(io.BytesIO(archive.read(name)),read_only=True).active
            part_ids[name]={row[0] for row in sheet.iter_rows(min_row=2,values_only=True)}
    assert sum(map(len,part_ids.values()))==3 and len(set.union(*part_ids.values()))==3
    with db.transaction() as c:
        group_one=c.execute(select(invitations.c.id).where(
            invitations.c.batch_id==batch['id'],invitations.c.sending_group==1).order_by(invitations.c.id)).scalars().all()
        group_two=c.execute(select(invitations.c.id).where(
            invitations.c.batch_id==batch['id'],invitations.c.sending_group==2)).scalars().all()
    assert len(group_one)==2 and len(group_two)==1
    assert part_ids['Part_01.xlsx']==set(group_one) and part_ids['Part_02.xlsx']==set(group_two)
    groups=client.get(f"/api/batches/{batch['id']}/sending-groups").json()
    assert [(g['recipient_count'],g['sent_count'],g['remaining_count']) for g in groups['groups']]==[(2,0,2),(1,0,1)]

    partial=client.post(f"/api/batches/{batch['id']}/mark-sent",headers=headers,json={
        'sending_group':1,'invitation_ids':[group_one[0]],'confirm_sent':True})
    assert partial.status_code==200 and partial.json()['selected_count']==1
    assert partial.json()['invitation_counts']['INVITATION_MANUALLY_SENT']==1
    cross_group=client.post(f"/api/batches/{batch['id']}/mark-sent",headers=headers,json={
        'sending_group':1,'invitation_ids':group_two,'confirm_sent':True})
    assert cross_group.status_code==422 and 'belong to the selected sending group' in cross_group.json()['error']
    repeated=client.post(f"/api/batches/{batch['id']}/mark-sent",headers=headers,json={
        'sending_group':1,'invitation_ids':[group_one[0]],'confirm_sent':True})
    assert repeated.status_code==200 and repeated.json()['selected_count']==0
    assert repeated.json()['idempotent_replay'] is True
    finish_group=client.post(f"/api/batches/{batch['id']}/mark-sent",headers=headers,json={
        'sending_group':1,'confirm_sent':True})
    assert finish_group.status_code==200 and finish_group.json()['sent_count']==2
    finish_batch=client.post(f"/api/batches/{batch['id']}/mark-sent",headers=headers,json={
        'sending_group':2,'confirm_sent':True})
    assert finish_batch.status_code==200 and finish_batch.json()['status']=='INVITATION_MANUALLY_SENT'
    final_groups=client.get(f"/api/batches/{batch['id']}/sending-groups").json()
    assert final_groups['sent_count']==3 and final_groups['remaining_count']==0
    parent=next(row for row in client.get('/api/batches?page=1&page_size=100').json()['rows'] if row['id']==batch['id'])
    assert parent['send_status']=='INVITATION_MANUALLY_SENT'
    assert parent['invitation_counts']['INVITATION_MANUALLY_SENT']==3 and parent['unsent_count']==0
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.batch_id==batch['id'],invitations.c.send_status=='MANUALLY_CONFIRMED_SENT'))==3
    repeated_zip=client.get(f"/api/batches/{batch['id']}/download")
    assert repeated_zip.status_code==200 and repeated_zip.content==original.content
    with zipfile.ZipFile(io.BytesIO(repeated_zip.content)) as archive:
        assert {'Part_01.xlsx','Part_02.xlsx'}<=set(archive.namelist())
        assert len(json.loads(archive.read('manifest.json'))['invitations'])==3


def test_approved_legacy_package_download_is_split_by_persisted_groups(db, monkeypatch):
    from openpyxl import load_workbook
    from outreach_v2.package import build_package
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS', 'chen.yuxuan9@northeastern.edu')
    ids=['legacy-split-a','legacy-split-b','legacy-split-c']
    for ident in ids:
        candidate(db,ident,email=f'{ident}@legacy-split.org',website='https://legacy-split.org',name=ident,fixture=False)
    selection={'ids':ids}
    preview=preview_generation(db,selection)
    batch=generate(db,{**selection,'recipients_per_file':2,'preview_sha256':preview['preview_sha256']},
        'legacy-split-package-request-key')
    with db.transaction() as c:
        saved_rows=[dict(row) for row in c.execute(select(invitations).where(
            invitations.c.batch_id==batch['id']).order_by(invitations.c.sending_group,invitations.c.id)).mappings()]
        saved_batch=c.execute(select(batches).where(batches.c.id==batch['id'])).mappings().one()
        legacy_zip=build_package(saved_rows,[],saved_batch['bulk_subject'] or '')
        legacy_sha=hashlib.sha256(legacy_zip).hexdigest()
        c.execute(batches.update().where(batches.c.id==batch['id']).values(package=legacy_zip))
    client,headers=_invitation_api_client(db,monkeypatch)
    review=client.get(f"/api/batches/{batch['id']}/review").json()
    assert review['package_sha256']==legacy_sha
    approved=client.post(f"/api/batches/{batch['id']}/approve",headers=headers,json={
        'package_sha256':legacy_sha,'confirm_reviewed':True})
    assert approved.status_code==200,approved.text
    with db.transaction() as c:
        approval_before=c.execute(select(batches.c.pilot_review_sha256,batches.c.pilot_review_status).where(
            batches.c.id==batch['id'])).one()
        expected={row['id']:(row['sending_group'],row['reference'],row['form_url']) for row in saved_rows}

    downloaded=client.get(f"/api/batches/{batch['id']}/download")
    assert downloaded.status_code==200
    with zipfile.ZipFile(io.BytesIO(downloaded.content)) as archive:
        names=set(archive.namelist())
        assert {'Invitation_Template.docx','Part_01.xlsx','Part_02.xlsx'}<=names
        assert 'invitations.xlsx' not in names
        actual={}
        for part in (1,2):
            workbook=load_workbook(io.BytesIO(archive.read(f'Part_{part:02}.xlsx')),read_only=True,data_only=True)
            sheet=workbook.active
            headers=next(sheet.iter_rows(min_row=1,max_row=1,values_only=True))
            indexes={name:headers.index(name) for name in ('invitation_id','invitation_reference','questionnaire_url')}
            for row in sheet.iter_rows(min_row=2,values_only=True):
                ident=row[indexes['invitation_id']]
                actual[ident]=(part,row[indexes['invitation_reference']],row[indexes['questionnaire_url']])
    assert actual==expected
    with db.transaction() as c:
        stored=c.execute(select(batches).where(batches.c.id==batch['id'])).mappings().one()
        assert stored['package']==legacy_zip
        assert stored['pilot_review_status']==approval_before.pilot_review_status=='APPROVED'
        assert stored['pilot_review_sha256']==approval_before.pilot_review_sha256==legacy_sha
        events_for_batch=c.execute(select(events.c.event,events.c.detail).where(
            events.c.entity_id==batch['id']).order_by(events.c.created_at)).all()
    approval_events=[json.loads(row.detail) for row in events_for_batch if row.event=='INVITATION_BATCH_APPROVED']
    assert len(approval_events)==1 and approval_events[0]['sha256']==legacy_sha
    assert not any(row.event=='INVITATION_PACKAGE_DOWNLOADED' for row in events_for_batch)
