import csv,io,json,zipfile,sqlite3,threading,hashlib,shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import pytest
from sqlalchemy import select,func
from outreach_v2.db import Database,candidates,contacts,invitations,batches,jobs,submissions,deliveries,reports,report_reviews,sessions,worker_runs,now,sources,source_rows,source_memberships,email_templates,personalization_attempts,events
from outreach_v2.service import list_candidates,preview_generation, batch_by_request_key
from outreach_v2.consent import process
from outreach_v2.template import render,render_template,BULK_SUBJECT,DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
from outreach_v2.migrate import Migrator,dump,pack,sha,postgres_text
from outreach_v2.worker import tick,claim,research_step,report_step,delivery_step
from outreach_v2.invitation_generation import enqueue as enqueue_invitation_generation, process_one as process_invitation_chunk, progress as invitation_generation_progress, resume as resume_invitation_generation
from outreach_v2.integrations import ConfigurationBlocked,OutcomeUncertain,Engine,verified_form_rows,VerifiedFormResponse,_sheet_row
from outreach_agent.google_forms_integration import parse_sheet_row
from outreach_v2.owner_test_fixtures import OWNER_TEST_FIXTURES, SYNTHETIC_CLASSIFICATION

@pytest.fixture
def db(tmp_path):
    import os
    os.environ.setdefault('OUTREACH_RESEARCHER_NAME','Yuxuan Chen')
    os.environ.setdefault('OUTREACH_UNIVERSITY_AFFILIATION','Northeastern University')
    os.environ.setdefault('OUTREACH_REPLY_TO','chen.yuxuan9@northeastern.edu')
    result=Database('sqlite:///'+str(tmp_path/'test.db'));result.initialize();return result

def candidate(db,ident='a',email='yuxuan.chen.1031@outlook.com',website='https://geo-ai-resume.vercel.app',name='GeoAIResume',suppressed=False,personalization=True,fixture=False):
    source_excerpt='GeoAIResume offers online tools that help job seekers build and organize professional resumes for their applications.'
    p={'data_classification':'OBSERVED','analysis_version':'structured-evidence-v2','pipeline_version':'semantic-openai-v1',
       'business_description':'GeoAIResume offers online tools that help job seekers build and organize professional resumes for their applications.',
       'company_strength':'Its online tools help applicants build resumes and organize materials for job applications.',
       'recipient_copy':{'business_summary':'GeoAIResume offers online resume-building tools for job seekers.',
           'distinctive_detail':'Its online tools help applicants build resumes and organize job-application materials.',
           'research_relevance':'That pairing is useful for studying whether AI-powered search carries a product’s stated use through to the people and task it serves.',
           'supported_observation':'','support':{'business_summary':['main'],'distinctive_detail':['main'],'research_relevance':['main']}},
       'claim_support':{'business_description':['main'],'company_strength':['main']},
       'evidence_profile':{'pages':[{'url':website,'type':'home_or_other','title':name,'headings':[],'truncated':False}],
           'facts':[{'id':'main','statement':source_excerpt,'evidence_excerpt':source_excerpt,'source_urls':[website],
              'assertion_type':'FIRST_PARTY_PAGE_CLAIM','attribution':'COMPANY_STATED'}]},
       'source_urls':[website],'retrieved_at':now(),'evidence':{'visible_text_excerpt':source_excerpt},
       'recommendations':[],'assessment':{'geo_observation':'NOT_ESTABLISHED'}}
    with db.transaction() as c:
        from outreach_v2.quality import quality_reasons
        errors=quality_reasons(p) if personalization else ['INSUFFICIENT_EVIDENCE']
        c.execute(candidates.insert().values(id=ident,kind='company',name=name,website=website,domain=website.split('//')[1],industry='Software',location='Unknown',website_status='VERIFIED',qualification='ELIGIBLE',geography='UNKNOWN',suppressed=suppressed,source='isolated-unit-test',personalization=dump(p if personalization else {}),personalization_status='READY' if personalization else 'INCOMPLETE',personalization_quality_status='PASS' if not errors else 'FAIL',personalization_quality_errors=dump(errors),fixture=fixture,personalization_version=1 if personalization else 0,personalization_analysis_version='semantic-openai-v1' if personalization else None,personalization_fingerprint='unit-test-fingerprint' if personalization else None,created_at=now(),updated_at=now()))
        c.execute(contacts.insert().values(id='contact-'+ident,candidate_id=ident,kind='EMAIL',email=email,source_url=website,
            evidence=f'For general business inquiries, contact {email} on the verified official website.',verification='OWNER_AUTHORIZED' if fixture else 'VERIFIED',purpose='general business',verified_at=None if fixture else now(),verification_reason='unit-test fresh page verification',authorization_reason='Exact address in first-party evidence; general business purpose.',suppressed=False))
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


def test_large_invitation_package_contains_every_saved_record():
    import io
    from openpyxl import load_workbook
    from outreach_v2.package import build_package
    count=2951
    rows=[{'id':f'inv-{index}','candidate_id':f'candidate-{index}',
        'company_name':f'Company {index}','recipient':f'contact{index}@example.org',
        'subject':'Invitation to participate in a study on AI search visibility',
        'body':f'Hello Company {index} Team,\n\nPlease consider the invitation.\n\nInvitation reference: GEO-{index}',
        'reference':f'GEO-{index}','form_url':f'https://example.org/form?ref=GEO-{index}',
        'personalization':'{}'} for index in range(count)]
    package=build_package(rows,[],'Invitation to participate in a study on AI search visibility')
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        assert archive.testzip() is None
        manifest=json.loads(archive.read('manifest.json'))
        assert manifest['count']==count and len(manifest['invitations'])==count
        workbook=load_workbook(io.BytesIO(archive.read('invitations.xlsx')),read_only=True)
        assert workbook['Invitations'].max_row==count+1
        csv_rows=list(csv.reader(io.StringIO(archive.read('invitations.csv').decode('utf-8-sig'))))
        assert len(csv_rows)==count+1
        preview=__import__('docx').Document(io.BytesIO(archive.read('personalized-previews.docx')))
        assert sum(1 for paragraph in preview.paragraphs if paragraph.style.name=='Title')==count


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
    def render_one(row,*args,**kwargs):
        if row['id']=='generation-bulk-b':raise ValueError('fixture render failure')
        return original(row,*args,**kwargs)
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
    assert result['status']=='COMPLETED_WITH_EXCLUSIONS'
    assert len(calls)==2 and all(batch for _statement,batch in calls)
    with db.transaction() as c:
        rows=c.execute(select(invitation_generation_items.c.candidate_id,
            invitation_generation_items.c.status,invitation_generation_items.c.error).where(
                invitation_generation_items.c.batch_id==queued['batch_id'])).all()
        assert {(row.candidate_id,row.status) for row in rows}=={
            ('generation-bulk-a','GENERATED'),('generation-bulk-b','FAILED'),('generation-bulk-c','GENERATED')}
        assert next(row.error for row in rows if row.candidate_id=='generation-bulk-b')=='fixture render failure'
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
    assert 'Hi there,' in generated['body']
    assert generated['subject']=='Invitation to participate in a study on AI search visibility'
    assert 'Feng Zhu' in generated['body'] and 'Guohou (Jack) Shan' in generated['body']
    assert ('Feng Zhu\nHarry E. Figgie, Jr. Professor of Business Administration\nHarvard Business School'
        in generated['body'])
    assert ('Guohou (Jack) Shan\nAssistant Professor, Supply Chain & Information Management\n'
        'D’Amore-McKim School of Business, Northeastern University\nVisiting Scholar, Harvard Business School'
        in generated['body'])
    assert generated['reference'] in generated['body'] and generated['form_url'] in generated['body']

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


def test_generic_invitation_is_independent_of_personalization_completion(db):
    candidate(db,ident='legacy-ready')
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='legacy-ready').values(
            personalization_analysis_version=None,personalization_version=0,personalization_fingerprint=None,
            personalization_quality_status='PASS'))
        before=c.execute(select(candidates.c.personalization).where(candidates.c.id=='legacy-ready')).scalar_one()
    preview=preview_generation(db,{'ids':['legacy-ready']})
    assert preview['valid_recipient_count']==1 and preview['excluded_count']==0
    generated=reviewed_generate(db,{'ids':['legacy-ready']},'legacy-ready-request-key')
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.batch_id==generated['id'])).mappings().one()
        after=c.execute(select(candidates.c.personalization).where(candidates.c.id=='legacy-ready')).scalar_one()
    assert saved['body'].startswith('Hi there,')
    assert saved['body'].count('GeoAIResume')==1
    assert 'Business representative' not in saved['body']
    assert before==after
    assert count(db,invitations)==1 and count(db,batches)==1

def test_dashboard_generic_readiness_count_does_not_require_personalization(db,monkeypatch):
    from outreach_v2.service import candidate_filter_predicates
    candidate(db,ident='dashboard-generic-ready',personalization=False)
    candidate(db,ident='dashboard-generic-already-drafted')
    invite(db,['dashboard-generic-already-drafted'],key='dashboard-generic-existing-draft')
    with db.transaction() as c:
        generic_count=c.scalar(select(func.count()).select_from(candidates).where(
            *candidate_filter_predicates({'primary_status':'PENDING'})))
    client,_=_invitation_api_client(db,monkeypatch)
    response=client.get('/api/dashboard')
    assert response.status_code==200
    assert response.json()['ready_to_invite']==generic_count==1
    assert response.json()['invitations_pending_review']==1

def test_primary_business_statuses_are_derived_and_mutually_exclusive(db):
    candidate(db,'status-ready','ready@businessmail.org','https://ready.example.test','Ready Business',fixture=False)
    # Legacy READY is only a cache: complete semantic PASS plus valid contact is sufficient.
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='status-ready').values(personalization_status='INCOMPLETE'))
    candidate(db,'status-no-contact','none@businessmail.org','https://none.example.test','No Contact Business',fixture=False)
    candidate(db,'status-invited','invited@businessmail.org','https://invited.example.test','Invited Business',fixture=False)
    invite(db,['status-invited'],'status-invited-idempotency-key')
    candidate(db,'status-pending','pending@businessmail.org','https://pending.example.test','Pending Business',fixture=False,personalization=False)
    candidate(db,'status-duplicate-recipient','pending@businessmail.org','https://duplicate.example.test','Duplicate Recipient Business',fixture=False)
    candidate(db,'status-blocked','blocked@businessmail.org','https://blocked.example.test','Blocked Business',fixture=False,suppressed=True)
    with db.transaction() as c:
        c.execute(contacts.delete().where(contacts.c.candidate_id=='status-no-contact'))
        c.execute(candidates.update().where(candidates.c.id=='status-pending').values(
            personalization_quality_status='UNVERIFIED',personalization_quality_errors='[]'))
        # Draft existence does not change the company's participation state.
        c.execute(candidates.update().where(candidates.c.id=='status-invited').values(
            personalization_quality_status='FAIL',personalization_quality_errors='[\"INSUFFICIENT_EVIDENCE\"]'))
    listed=list_candidates(db,{},1,100)
    by_id={row['id']:row for row in listed['rows']}
    assert {ident:by_id[ident]['primary_status'] for ident in (
        'status-ready','status-no-contact','status-invited','status-pending','status-blocked')}=={
        'status-ready':'PENDING','status-no-contact':'NO_CONTACT',
        'status-invited':'PENDING','status-pending':'PENDING','status-blocked':'PENDING'}
    assert by_id['status-ready']['eligible'] is True
    assert listed['completed_personalization_count']==4
    assert sum(listed['status_counts'].values())==6
    pending=list_candidates(db,{'primary_status':'PENDING'})
    assert pending['total']==3 and pending['eligible_matching']==3
    assert {row['id'] for row in pending['rows']}=={'status-ready','status-invited','status-duplicate-recipient'}
    from outreach_v2.service import preview_generation
    preview=preview_generation(db,{'all_matching':True,'filters':{'primary_status':'PENDING'}})
    assert preview['selected_total']==pending['total']
    assert preview['valid_recipient_count']==pending['total'] and preview['excluded_count']==0
    assert list_candidates(db,{'primary_status':'NO_CONTACT'})['total']==1
    with pytest.raises(ValueError,match='Unknown primary status'):
        list_candidates(db,{'primary_status':'INVITATION_PENDING_REVIEW'})
    assert list_candidates(db,{'completed_personalization':'1'})['total']==4


def test_company_participation_status_uses_consent_and_send_evidence_not_batch_lifecycle(db):
    from outreach_v2.service import detail, invitation_history_reconciliation, primary_status_expression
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
        for batch_id in (draft['id'],discarded['id']):
            c.execute(batches.update().where(batches.c.id==batch_id).values(
                discarded_at=now(),discarded_by='admin@example.org'))
        c.execute(batches.update().where(batches.c.id==exported['id']).values(
            pilot_review_status='APPROVED',first_downloaded_at=now(),last_downloaded_at=now(),download_count=1))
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
    assert lifecycle['invitation_records']['INVITATION_EXPORTED']==1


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

@pytest.mark.parametrize('ident,name,website,summary,detail,relevance', [
    ('geoairesume-owner-test-v1','GeoAIResume controlled test website','https://geo-ai-resume.vercel.app',
     'GeoAIResume is a test website demonstrating how an AI-assisted resume platform can present its features, workflows, and product information to visitors.',
     'Its test scenario focuses on helping users explore resume creation, content refinement, and the presentation of professional experience through an AI-assisted workflow.',
     "This website provides a controlled example for studying how AI-powered search systems interpret a digital product's purpose, features, and intended audience."),

])
def test_owner_fixture_batch_generation_uses_exact_synthetic_policy_without_mutating_send_state(
    db, monkeypatch, ident, name, website, summary, detail, relevance
):
    recipient=OWNER_TEST_FIXTURES[ident]['recipient']
    candidate(db,ident=ident,email=recipient,website=website,name=name,fixture=True)
    with db.transaction() as c:
        saved=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().one()
        personalization=json.loads(saved['personalization'])
        personalization['recipient_copy']={
            'business_summary':summary,'distinctive_detail':detail,'research_relevance':relevance,
            'supported_observation':None,'data_classification':SYNTHETIC_CLASSIFICATION,
        }
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            personalization=dump(personalization),personalization_status='READY',
            personalization_quality_status='FAIL',personalization_quality_errors='["INSUFFICIENT_EVIDENCE"]',
            personalization_analysis_version=None,personalization_version=0))
        c.execute(email_templates.insert().values(id='invitation-template-v2',version=2,
            subject=DEFAULT_INVITATION_SUBJECT,body=DEFAULT_INVITATION_BODY,
            sender='chen.yuxuan9@northeastern.edu',sender_name='Yuxuan Chen',
            reply_to='chen.yuxuan9@northeastern.edu',researcher_name='Yuxuan Chen',
            university_affiliation='Northeastern University',template_kind='INVITATION',active=True,
            created_by='unit-test',created_at=now()))

    listed=list_candidates(db,{'q':name})
    assert listed['eligible_matching']==0
    assert listed['rows'][0]['id']==ident and listed['rows'][0]['eligible'] is False
    assert listed['rows'][0]['primary_status']=='PENDING'
    assert 'No verified participation response' in listed['rows'][0]['status_reason']

    result=reviewed_generate(db,{'ids':[ident]},'owner-fixture-invitation-'+ident)
    assert result['pilot_review_status']=='PENDING_REVIEW'
    assert result['send_status']=='UNVERIFIED'
    manifest=json.loads(zipfile.ZipFile(io.BytesIO(result['package'])).read('manifest.json'))
    assert manifest['count']==1 and manifest['excluded']==[]
    with db.transaction() as c:
        invitation=c.execute(select(invitations).where(invitations.c.candidate_id==ident)).mappings().one()
        assert invitation['recipient']==recipient
        assert invitation['template_version']=='invitation-template-v2'
        assert invitation['send_status']=='DRAFT_GENERATED' and invitation['consent_status']=='NOT_RECEIVED'
        assert invitation['exported_at'] is None
        assert json.loads(invitation['authority'])['method']=='OWNER_BINDING'
        assert json.loads(invitation['personalization'])['recipient_copy']['data_classification']==SYNTHETIC_CLASSIFICATION
        assert c.scalar(select(func.count()).select_from(batches))==1
        assert c.scalar(select(func.count()).select_from(invitations))==1
    assert 'SYNTHETIC PERSONALIZATION - NOT VERIFIED WEBSITE EVIDENCE' in invitation['body']
    for text in (summary,detail,relevance):assert text not in invitation['body']
    assert invitation['body'].startswith('OWNER-CONTROLLED STAGING TEST - NOT PRODUCTION OUTREACH')
    assert f'Hello {name} Team,' in invitation['body']
    assert count(db,jobs)==0

    # The exact fixture exception carries through the human review gate; it
    # does not send or create any delivery record.
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    assert login.status_code==200
    headers={'X-CSRF-Token':login.json()['csrf']}
    review=client.get(f"/api/batches/{result['id']}/review")
    assert review.status_code==200 and review.json()['status']=='PENDING_REVIEW'
    assert review.json()['invitations'][0]['personalization_quality_errors']==['INSUFFICIENT_EVIDENCE']
    approved=client.post(f"/api/batches/{result['id']}/approve",headers=headers,
        json={'package_sha256':review.json()['package_sha256'],'confirm_reviewed':True})
    assert approved.status_code==200 and approved.json()['sent'] is False
    assert count(db,deliveries)==0

def test_synthetic_fixture_policy_still_requires_exact_owner_contact(db):
    from outreach_v2.service import eligible_recipient
    ident='geoairesume-owner-test-v1';recipient=OWNER_TEST_FIXTURES[ident]['recipient']
    candidate(db,ident=ident,email=recipient,website=OWNER_TEST_FIXTURES[ident]['website'],fixture=True)
    with db.transaction() as c:
        row=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().one()
        personalization=json.loads(row['personalization'])
        personalization['recipient_copy']={
            'business_summary':'Synthetic summary','distinctive_detail':'Synthetic detail',
            'research_relevance':'Synthetic relevance','supported_observation':None,
            'data_classification':SYNTHETIC_CLASSIFICATION,
        }
        c.execute(candidates.update().where(candidates.c.id==ident).values(personalization=dump(personalization),
            personalization_quality_status='FAIL',personalization_quality_errors='["INSUFFICIENT_EVIDENCE"]',
            personalization_analysis_version=None,personalization_version=0))
        c.execute(contacts.update().where(contacts.c.candidate_id==ident).values(verification='VERIFIED'))
        row=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().one()
        resolved,reasons=eligible_recipient(c,row)
    assert resolved==recipient
    assert 'Synthetic test copy requires its exact unsuppressed OWNER_AUTHORIZED fixture recipient' in reasons

def test_two_recipient_package_and_exact_binding(db):
    from openpyxl import load_workbook
    candidate(db);candidate(db,'b','contact@second.org','https://second.org/','Second Company',fixture=False)
    batch=invite(db,['a','b']);z=zipfile.ZipFile(io.BytesIO(batch['package']))
    xlsx_names=sorted(name for name in z.namelist() if name.endswith('.xlsx'))
    rows=[];columns=None
    for xlsx_name in xlsx_names:
        workbook=load_workbook(io.BytesIO(z.read(xlsx_name)),read_only=True,data_only=True)
        values=list(workbook.active.iter_rows(values_only=True));columns=list(values[0])
        rows.extend(dict(zip(columns,row)) for row in values[1:])
    assert len(rows)==2
    assert [(r['company_name'],r['recipient_email']) for r in rows]==[('GeoAIResume','yuxuan.chen.1031@outlook.com'),('Second Company','contact@second.org')]
    assert len({r['invitation_reference'] for r in rows})==2
    assert list(rows[0])==columns
    from outreach_v2.template import DEFAULT_INVITATION_SUBJECT
    for row in rows:
        assert row['email_subject']==DEFAULT_INVITATION_SUBJECT
        assert row['bulk_subject']==DEFAULT_INVITATION_SUBJECT
        assert 'entry.' in row['questionnaire_url'] and row['invitation_reference'] in row['questionnaire_url']
        assert 'Feng Zhu' in row['email_body'] and 'Guohou (Jack) Shan' in row['email_body']
    xml=zipfile.ZipFile(io.BytesIO(z.read('Invitation_Template.docx'))).read('word/document.xml').decode()
    import re
    fields=re.findall('MERGEFIELD (body_paragraph_\\d+)',xml)
    assert fields and set(fields)<=set(rows[0])
    assert 'HYPERLINK' in xml and 'MERGEFIELD questionnaire_url' in xml and 'Click here' in xml
    assert 'Email Address' in rows[0] and 'questionnaire_url' in rows[0]
    for r in rows:
        assert r['invitation_reference'] in r['email_body'] and 'Click here' in r['email_body'] and r['questionnaire_url'] not in r['email_body']
        assert r['bulk_subject']==BULK_SUBJECT
        assert r['Email Address']==r['recipient_email']
    with db.transaction() as c:
        saved=c.execute(select(invitations).order_by(invitations.c.candidate_id)).mappings().all()
        assert [json.loads(x['authority'])['method'] for x in saved]==[
            'PUBLIC_FIRST_PARTY_EVIDENCE','PUBLIC_FIRST_PARTY_EVIDENCE']
        assert [x['website'] for x in saved]==['https://geo-ai-resume.vercel.app','https://second.org/']
    assert batch['send_status']=='UNVERIFIED'
    assert invite(db,['a','b'])['package']==batch['package']
    assert count(db,invitations)==2

def test_batch_excludes_bad_record_and_duplicate_recipient(db):
    candidate(db);candidate(db,'b',suppressed=True);candidate(db,'c',personalization=False);candidate(db,'d')
    result=invite(db,['a','b','c','d']);excluded=json.loads(result['excluded'])
    assert len(excluded)==3 and count(db,invitations)==1
    assert 'Duplicate recipient within batch' in excluded[-1]['reasons']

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
        assert c.exec_driver_sql('select count(*) from schema_migrations').scalar_one()==21

def test_template_migration_versions_only_the_exact_builtin_default(db):
    from outreach_v2.template import PREVIOUS_PROFESSOR_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,LEGACY_DEFAULT_INVITATION_BODY,LEGACY_DEFAULT_INVITATION_SUBJECT
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id='legacy-built-in',version=1,
            subject=LEGACY_DEFAULT_INVITATION_SUBJECT,body=LEGACY_DEFAULT_INVITATION_BODY,
            sender='sender@example.org',sender_name='Researcher',active=True,created_by='test',created_at=now(),
            template_kind='INVITATION',reply_to='reply@example.org',researcher_name='Researcher',
            university_affiliation='University'))
        c.exec_driver_sql('DELETE FROM schema_migrations WHERE version=18')
    db.initialize();db.initialize()
    with db.transaction() as c:
        rows=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION').order_by(email_templates.c.version)).mappings().all()
    assert len(rows)==2 and not rows[0]['active'] and rows[1]['active']
    assert rows[0]['body']==LEGACY_DEFAULT_INVITATION_BODY
    assert rows[1]['body']==PREVIOUS_PROFESSOR_INVITATION_BODY and rows[1]['subject']==DEFAULT_INVITATION_SUBJECT


def test_v19_promotes_only_known_legacy_template_variant_and_keeps_history(db):
    from uuid import uuid4
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import (PREVIOUS_PROFESSOR_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,
        LEGACY_DEFAULT_INVITATION_BODY,LEGACY_DEFAULT_INVITATION_SUBJECT)
    legacy_id='legacy-v19-'+uuid4().hex
    legacy_body=' '.join(LEGACY_DEFAULT_INVITATION_BODY.replace(
        '\nBest regards\n','\nBest regards,\n').split())
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id=legacy_id,version=1,
            subject=LEGACY_DEFAULT_INVITATION_SUBJECT,body=legacy_body,sender='research@example.org',
            sender_name='Researcher',active=True,created_by='admin',created_at=now(),
            template_kind='INVITATION',reply_to='reply@example.org',researcher_name='Feng Zhu',
            university_affiliation='Harvard Business School'))
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==19))
    db.initialize();db.initialize()
    with db.transaction() as c:
        old=c.execute(select(email_templates).where(email_templates.c.id==legacy_id)).mappings().one()
        new=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().one()
        assert not old['active'] and old['body']==legacy_body
        assert new['subject']==DEFAULT_INVITATION_SUBJECT and new['body']==PREVIOUS_PROFESSOR_INVITATION_BODY
        assert new['sender']=='research@example.org' and new['reply_to']=='reply@example.org'
        assert new['version']==2

    customized_id='custom-v19-'+uuid4().hex
    customized_body=legacy_body+'\nAdministrator-approved wording.'
    with db.transaction() as c:
        c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION').values(active=False))
        c.execute(email_templates.insert().values(id=customized_id,version=3,
            subject=LEGACY_DEFAULT_INVITATION_SUBJECT,body=customized_body,sender='research@example.org',
            sender_name='Researcher',active=True,created_by='admin',created_at=now(),
            template_kind='INVITATION',reply_to='reply@example.org',researcher_name='Feng Zhu',
            university_affiliation='Harvard Business School'))
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==19))
    db.initialize();db.initialize()
    with db.transaction() as c:
        still_custom=c.execute(select(email_templates).where(email_templates.c.id==customized_id)).mappings().one()
        current=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().one()
        assert current['id']==customized_id and current['body']==customized_body
        assert still_custom['active']


def test_v20_promotes_clean_professor_template_without_rewriting_invitation_history(db):
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import (PREVIOUS_PROFESSOR_INVITATION_BODY,DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,
        LEGACY_DEFAULT_INVITATION_BODY,LEGACY_DEFAULT_INVITATION_SUBJECT)
    assert PREVIOUS_PROFESSOR_INVITATION_BODY.startswith('Dear {{recipient_name}},')
    assert DEFAULT_INVITATION_BODY.startswith('Hi there,')
    assert not DEFAULT_INVITATION_BODY.startswith('{{label}}')
    candidate(db,'v20-template-preservation',email='template@v20.example.org',
        website='https://v20.example.org',name='Template Preservation Co')
    with db.transaction() as c:
        c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True)).values(active=False))
        version=(c.scalar(select(func.max(email_templates.c.version)).where(
            email_templates.c.template_kind=='INVITATION')) or 0)+1
        c.execute(email_templates.insert().values(id='v20-legacy-template',version=version,
            subject=LEGACY_DEFAULT_INVITATION_SUBJECT,body=LEGACY_DEFAULT_INVITATION_BODY,
            sender='sender@example.org',sender_name='Researcher',active=True,created_by='test',
            created_at=now(),template_kind='INVITATION',reply_to='reply@example.org',
            researcher_name='Feng Zhu',university_affiliation='Harvard Business School'))
    batch=invite(db,['v20-template-preservation'],'v20-template-preservation-key')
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
    assert active['subject']==DEFAULT_INVITATION_SUBJECT
    assert active['body']==PREVIOUS_PROFESSOR_INVITATION_BODY
    assert active['body'].startswith('Dear {{recipient_name}},')
    assert '{{label}}' not in active['body']


def test_v21_activates_company_greeting_without_touching_ai_or_invitation_history(db):
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import PREVIOUS_PROFESSOR_INVITATION_BODY
    from uuid import uuid4
    ident='v21-preserve-'+uuid4().hex
    candidate(db,ident,email='contact@v21.example.org',website='https://v21.example.org',
        name='V21 Company',personalization=False)
    prior_body='Dear Historical Representative,\n\nOriginal saved invitation body.'
    with db.transaction() as c:
        previous=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().first()
        if previous:c.execute(email_templates.update().where(email_templates.c.id==previous['id']).values(active=False))
        old_version=(c.scalar(select(func.max(email_templates.c.version)).where(
            email_templates.c.template_kind=='INVITATION')) or 0)+1
        old_id='prior-v21-'+uuid4().hex
        c.execute(email_templates.insert().values(id=old_id,version=old_version,
            subject=DEFAULT_INVITATION_SUBJECT,body=PREVIOUS_PROFESSOR_INVITATION_BODY,
            sender='sender@example.org',sender_name='Researcher',active=True,created_by='test',
            created_at=now(),template_kind='INVITATION',reply_to='reply@example.org',
            researcher_name='Feng Zhu',university_affiliation='Harvard Business School'))
        batch_id='batch-v21-'+uuid4().hex
        c.execute(batches.insert().values(id=batch_id,request_key='v21-existing-request-'+uuid4().hex,
            selection_hash='v21-existing-selection',created_at=now(),pilot_review_status='NOT_REQUIRED'))
        c.execute(invitations.insert().values(id='inv-v21-'+uuid4().hex,candidate_id=ident,batch_id=batch_id,
            reference='GEO-V21-'+uuid4().hex,recipient='historical@example.org',website='https://v21.example.org',
            company_name='V21 Company',subject='Historical subject',body=prior_body,form_url='https://forms.example/v21',
            template_version='invitation-template-v6',personalization='{"preserved":"yes"}',generated_at=now()))
        candidate_before=c.execute(select(candidates.c.personalization,candidates.c.personalization_status,
            candidates.c.personalization_quality_errors).where(candidates.c.id==ident)).one()
        invitation_before=c.execute(select(invitations.c.id,invitations.c.subject,invitations.c.body,
            invitations.c.template_version,invitations.c.personalization).where(invitations.c.candidate_id==ident)).one()
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==21))
    db.initialize();db.initialize()
    with db.transaction() as c:
        old=c.execute(select(email_templates).where(email_templates.c.id==old_id)).mappings().one()
        active=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().one()
        candidate_after=c.execute(select(candidates.c.personalization,candidates.c.personalization_status,
            candidates.c.personalization_quality_errors).where(candidates.c.id==ident)).one()
        invitation_after=c.execute(select(invitations.c.id,invitations.c.subject,invitations.c.body,
            invitations.c.template_version,invitations.c.personalization).where(invitations.c.candidate_id==ident)).one()
        assert c.scalar(select(func.count()).select_from(email_templates).where(
            email_templates.c.template_kind=='INVITATION',email_templates.c.body==DEFAULT_INVITATION_BODY))==1
    assert old['active'] is False and old['body']==PREVIOUS_PROFESSOR_INVITATION_BODY
    assert active['subject']==DEFAULT_INVITATION_SUBJECT and active['body']==DEFAULT_INVITATION_BODY
    assert active['version']==old_version+1
    assert tuple(candidate_before)==tuple(candidate_after)
    assert tuple(invitation_before)==tuple(invitation_after)
    assert candidate_before[0]=='{}' and candidate_before[1]=='INCOMPLETE'


def test_bulk_export_subject_matches_professor_approved_subject():
    from outreach_v2.template import BULK_SUBJECT,DEFAULT_INVITATION_SUBJECT
    assert BULK_SUBJECT==DEFAULT_INVITATION_SUBJECT


def test_fixed_professor_invitation_subject_is_accepted_and_other_static_subjects_are_rejected():
    from outreach_v2.template import (DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,
        validate_invitation_template)
    assert DEFAULT_INVITATION_SUBJECT=='Invitation to participate in a study on AI search visibility'
    validate_invitation_template(DEFAULT_INVITATION_SUBJECT,DEFAULT_INVITATION_BODY,
        sender='research@example.org',sender_name='Research Team',reply_to='research@example.org',
        researcher_name='Feng Zhu',university_affiliation='Harvard Business School')
    with pytest.raises(ValueError,match='professor-approved subject'):
        validate_invitation_template('Generic invitation',DEFAULT_INVITATION_BODY,
            sender='research@example.org',sender_name='Research Team',reply_to='research@example.org',
            researcher_name='Feng Zhu',university_affiliation='Harvard Business School')


def test_professor_invitation_body_matches_approved_copy_and_both_signatures():
    from outreach_v2.template import DEFAULT_INVITATION_BODY
    expected=(
        'Hi there,\n\n'
        'We are researchers at Harvard Business School and Northeastern University conducting a study on how businesses are discovered through AI-powered search and recommendations, including ChatGPT, Gemini, and Claude. We would like to invite {{company_name}} to participate in this study.\n\n'
        'As part of the study, participating companies will receive practical, research-based recommendations tailored to their public websites. These may include guidance on improving site structure and navigation, strengthening content and messaging, enhancing the user experience, addressing accessibility or technical issues, and identifying opportunities to improve engagement and conversions.\n\n'
        'Participation is voluntary. You do not need to provide any data or information beyond the brief participation form. Our study will rely on your publicly available website.\n\n'
        'Participating in the study does not require you to follow or implement any of the recommendations. After receiving our recommendations, you can decide whether to modify your website based on them. If you do make any changes based on the recommendations, please let us know so we can track changes in search outcomes.\n\n'
        'If you are interested in participating, please have someone authorized to approve research participation on behalf of your company complete our brief participation form using the invitation reference code below. The form takes approximately 1–2 minutes to complete.\n\n'
        'Participation form: {{form_url}}\n\nInvitation reference: {{reference}}\n\n'
        'Thank you for considering participation in our study.\n\nBest regards,\n\n'
        'Feng Zhu\nHarry E. Figgie, Jr. Professor of Business Administration\nHarvard Business School\n\n'
        'Guohou (Jack) Shan\nAssistant Professor, Supply Chain & Information Management\n'
        'D’Amore-McKim School of Business, Northeastern University\nVisiting Scholar, Harvard Business School')
    assert DEFAULT_INVITATION_BODY==expected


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
        assert c.exec_driver_sql('SELECT count(*) FROM schema_migrations').scalar_one()==21
        assert c.exec_driver_sql('SELECT count(*) FROM invitations').scalar_one()==1
        invitation_columns={row[1] for row in c.exec_driver_sql('pragma table_info(invitations)')}
        batch_columns={row[1] for row in c.exec_driver_sql('pragma table_info(batches)')}
        assert {'manual_sent_at','manual_sent_by','manual_send_note','manual_send_corrected_at','manual_send_corrected_by','provider_message_id'}<=invitation_columns
        assert {'discarded_at','discarded_by','discard_reason','first_downloaded_at','last_downloaded_at','last_downloaded_by','download_count'}<=batch_columns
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

def test_scheduled_worker_endpoint_auth_limits_and_postgres_lock(db,monkeypatch):
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    token='test-worker-token-'+('x'*32)
    monkeypatch.setenv('OUTREACH_WORKER_TOKEN',token)
    with db.worker_lock() as acquired:assert acquired is False
    offline=TestClient(create_app(db))
    assert offline.post('/api/internal/worker-tick',headers={'Authorization':'Bearer '+token},json={}).status_code==503
    assert offline.post('/api/internal/personalization-batch-tick',headers={'Authorization':'Bearer '+token},json={}).status_code==503
    db.postgres=True
    locked=True
    @contextmanager
    def lock():yield locked
    monkeypatch.setattr(db,'worker_lock',lock)
    observed=[]
    monkeypatch.setattr('outreach_v2.worker.tick',lambda database,**kwargs:observed.append((database,kwargs)) or {'worker_run_id':'run-test','invocation_status':'COMPLETED','status':'COMPLETED','processed_stages':0,'errors':[]})
    client=TestClient(create_app(db))
    assert client.post('/api/internal/worker-tick',json={}).status_code==401
    headers={'Authorization':'Bearer '+token}
    assert client.post('/api/internal/worker-tick',headers=headers,content=b' '*1025).status_code==413
    assert client.post('/api/internal/worker-tick',headers=headers,json={'max_jobs':11}).status_code==400
    assert client.post('/api/internal/worker-tick',headers=headers,json={'max_jobs':'1'}).status_code==400
    assert client.post('/api/internal/worker-tick',headers=headers,json={'unexpected':True}).status_code==400
    assert client.post('/api/internal/worker-tick',headers=headers,json={'max_jobs':1}).status_code==400
    response=client.post('/api/internal/worker-tick',headers=headers,json={'max_jobs':0,'response_reference':'GEO-exact-reference'})
    assert response.status_code==200 and response.json()['worker_run_id']=='run-test'
    assert observed[-1]==(db,{'max_jobs':0,'response_id':None,'response_reference':'GEO-exact-reference','job_id':None,'idempotency_key':None,'stage':None,'force_report_regeneration':False})
    response=client.post('/api/internal/worker-tick',headers=headers,json={'max_jobs':1,'job_id':'job-exact','idempotency_key':'outreach-v2:inv-exact','stage':'REPORT'})
    assert response.status_code==200
    assert observed[-1][1]['job_id']=='job-exact' and observed[-1][1]['idempotency_key']=='outreach-v2:inv-exact' and observed[-1][1]['stage']=='REPORT'
    locked=False
    assert client.post('/api/internal/worker-tick',headers=headers,json={'max_jobs':1,'job_id':'job-exact','idempotency_key':'outreach-v2:inv-exact','stage':'REPORT'}).status_code==409


def test_neon_historical_recovery_tick_is_campaign_scoped_authenticated_and_idempotent(db,monkeypatch):
    import hashlib,json
    from fastapi.testclient import TestClient
    from sqlalchemy import select
    from outreach_v2 import app as app_module
    from outreach_v2.app import create_app
    from outreach_v2.db import events,personalization_authorizations,personalization_campaigns
    import outreach_v2.personalization_batch as batch

    campaign_id='screened-v2-a429c6055896ef7a'
    authorization_id='personalization-auth-3deb7a626ac14f67bd7d31a060c6e4e6'
    ids=['scheduler-member-a','scheduler-member-b']
    manifest_sha=hashlib.sha256(json.dumps(ids,separators=(',',':')).encode()).hexdigest()
    monkeypatch.setattr(app_module,'HISTORICAL_CAMPAIGN_ID',campaign_id)
    monkeypatch.setattr(app_module,'HISTORICAL_AUTHORIZATION_ID',authorization_id)
    monkeypatch.setattr(app_module,'HISTORICAL_EXECUTION_MANIFEST_SHA256',manifest_sha)
    monkeypatch.setenv('OUTREACH_HISTORICAL_CAMPAIGN_SCHEDULER_TOKEN','scoped-test-token-'+'x'*32)
    with db.transaction() as c:
        c.execute(personalization_authorizations.insert().values(id=authorization_id,
            candidate_ids=dump(ids),candidate_ids_sha256=manifest_sha,total_budget_usd='OPEN_ENDED',
            status='RUNNING',created_by='test-admin',approved_by='test-admin',approved_at=now(),
            created_at=now(),campaign_id=campaign_id))
        c.execute(personalization_campaigns.insert().values(id=campaign_id,source_job_id='test-screen',
            source_run_version='test-v1',source_manifest_sha256='source-hash',source_candidate_ids=dump(ids),
            execution_candidate_ids=dump(ids),execution_candidate_ids_sha256=manifest_sha,
            source_candidate_count=2,company_count=2,hotel_count=0,criteria_json='{}',status='RUNNING',
            created_by='test-admin',created_at=now(),approved_by='test-admin',approved_at=now(),
            authorization_id=authorization_id))
    db.postgres=True
    monkeypatch.setattr(batch,'_manifest',lambda _grant,_connection:ids)
    monkeypatch.setattr(db,'personalization_batch_active',lambda:False)
    launches=[]
    monkeypatch.setattr(batch,'launch',lambda database,ident:launches.append((database,ident)) or True)

    client=TestClient(create_app(db))
    endpoint='/api/internal/historical-screening-recovery-tick'
    token='Bearer '+'scoped-test-token-'+'x'*32
    valid_body={'trigger_name':'outreach-historical-screening-recovery',
        'invocation_id':'neon-invocation-1234567890','scheduled_at':'2026-11-13T05:00:00Z',
        'campaign_id':campaign_id,'authorization_id':authorization_id,'manifest_sha256':manifest_sha}
    assert client.post(endpoint,json=valid_body).status_code==401
    headers={'Authorization':token,'X-Neon-Trigger-Invocation-Id':valid_body['invocation_id']}
    bad_manifest={**valid_body,'manifest_sha256':'wrong'}
    assert client.post(endpoint,headers=headers,json=bad_manifest).status_code==400
    first=client.post(endpoint,headers=headers,json=valid_body)
    assert first.status_code==200,first.text
    assert first.json()['status']=='RECOVERY_LAUNCHED'
    duplicate=client.post(endpoint,headers=headers,json=valid_body)
    assert duplicate.status_code==200 and duplicate.json()['status']=='DUPLICATE_TICK'
    assert launches==[(db,authorization_id)]
    with db.transaction() as c:
        rows=c.execute(select(events.c.detail).where(events.c.entity_id==campaign_id,
            events.c.event=='PERSONALIZATION_BATCH_SCHEDULER_TICK')).scalars().all()
    assert len(rows)==1
    assert json.loads(rows[0])['invocation_id']==valid_body['invocation_id']
    assert json.loads(rows[0])['status']=='RECOVERY_LAUNCHED'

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
            'email':'yuxuan.chen.1031@outlook.com','response_id':'google-verified-intake',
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
        assert job['stage']=='RESEARCH' and job['status']=='QUEUED'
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
    with db.transaction() as c:
        report=dict(c.execute(select(reports).where(reports.c.job_id==leased['id'])).mappings().one())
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

def test_template_preview_renders_current_template_with_existing_owner_invitation_without_writes(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
    ident='geoairesume-owner-test-v1'
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','chen.yuxuan9@northeastern.edu')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','Yuxuan Chen')
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id='preview-existing-active-template',version=1,
            subject=DEFAULT_INVITATION_SUBJECT,body=DEFAULT_INVITATION_BODY,
            sender='chen.yuxuan9@northeastern.edu',sender_name='Yuxuan Chen',active=True,
            created_by='test',created_at=now(),template_kind='INVITATION',
            reply_to='chen.yuxuan9@northeastern.edu',researcher_name='Yuxuan Chen',
            university_affiliation='Northeastern University'))
    candidate(db,ident=ident,email=OWNER_TEST_FIXTURES[ident]['recipient'],
        website=OWNER_TEST_FIXTURES[ident]['website'],name='GeoAIResume',fixture=True)
    saved_batch=invite(db,[ident],key='template-preview-existing-sample-key')
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.batch_id==saved_batch['id'])).mappings().one()
        before={table.name:c.scalar(select(func.count()).select_from(table)) for table in (batches,invitations,events)}
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    from outreach_v2 import service
    assert service.saved_owner_fixture_invitation(db,ident)['reference']==saved['reference']
    assert service.detail(db,ident)['name']=='GeoAIResume'
    samples=client.get('/api/admin/email-templates/preview-samples',headers=headers)
    assert samples.status_code==200, samples.text
    assert samples.json()['selected_sample_id']==ident
    assert samples.json()['samples'][0]['recipient']==saved['recipient']
    assert samples.json()['samples'][0]['reference']==saved['reference']
    templates=client.get('/api/admin/email-templates',headers=headers).json()
    active=next((row for row in templates['rows'] if row['template_kind']=='INVITATION' and row['active']),None)
    assert active, templates['rows']
    preview=client.post(f"/api/admin/email-templates/{active['id']}/preview",headers=headers,json={
        'sample_id':ident,'subject':DEFAULT_INVITATION_SUBJECT,
        'body':DEFAULT_INVITATION_BODY.replace('Hi there,','Hi there,\n\nA local draft edit.')})
    assert preview.status_code==200
    result=preview.json()
    assert result['status']=='REVIEW_PREVIEW_NOT_SENT' and result['sent'] is False
    assert result['persisted_invitation'] is False
    assert result['sample']['recipient']==saved['recipient']
    assert result['sample']['company_name']=='GeoAIResume'
    assert result['sample']['reference']==saved['reference']
    assert result['sample']['form_url']==saved['form_url']
    assert result['subject']==saved['subject']
    assert result['body'].startswith('Hi there,\n\nA local draft edit.')
    assert 'recipient_name' not in result['sample']
    assert saved['form_url'] in result['body'] and saved['reference'] in result['body']
    assert client.post(f"/api/admin/email-templates/{active['id']}/preview",headers=headers,json={
        'sample_id':'arbitrary-production-company','subject':DEFAULT_INVITATION_SUBJECT,
        'body':DEFAULT_INVITATION_BODY}).status_code==422
    with db.transaction() as c:
        after={table.name:c.scalar(select(func.count()).select_from(table)) for table in (batches,invitations,events)}
        unchanged=c.execute(select(invitations).where(invitations.c.id==saved['id'])).mappings().one()
    assert after==before
    assert (unchanged['id'],unchanged['reference'],unchanged['subject'],unchanged['body'])==(
        saved['id'],saved['reference'],saved['subject'],saved['body'])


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
    assert client.post(f"/api/admin/email-templates/{saved.json()['id']}/activate",headers=headers,json={}).status_code==200
    candidate(db,ident='questionnaire-check',email='check@external-example.org',website='https://check.external-example.org',
        name='Questionnaire Check',fixture=False)
    package=invite(db,['questionnaire-check'],key='questionnaire-versioned-package-123')
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.candidate_id=='questionnaire-check')).mappings().one()
    assert saved['questionnaire_id']==second.json()['id']
    assert 'entry.123456' in saved['form_url'] and form.split('/viewform')[0] in saved['form_url']

def test_versioned_invitation_template_is_validated_used_and_keeps_shared_bulk_subject(db,monkeypatch):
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
        'body':('Hello {{company_name}}. {{business_summary}} {{distinctive_detail}} '
            '{{research_relevance}} Questionnaire: {{form_url}} Reference: {{reference}} '
            'Please answer the research interest and research authorization questions separately. '
            '{{researcher_name}}, {{university_affiliation}}. Reply to {{reply_to}}.'),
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
    preview=client.post(f"/api/admin/email-templates/{second.json()['id']}/preview",headers=headers,json={'company_name':'Preview Company'})
    assert preview.status_code==200 and preview.json()['status']=='REVIEW_PREVIEW_NOT_SENT'
    assert preview.json()['reference']=='PREVIEW-NOT-SENDABLE' and preview.json()['sent'] is False
    versions_response=client.get('/api/admin/email-templates').json()
    assert any(s['kind']=='INVITATION' and s['email']=='researcher@northeastern.edu' for s in versions_response['authorized_senders'])
    versions=versions_response['rows']
    invitation_versions=[row for row in versions if row['template_kind']=='INVITATION']
    assert len(invitation_versions)==2 and invitation_versions[0]['active'] is True and invitation_versions[1]['active'] is False
    assert invitation_versions[0]['body']==template['body']
    assert all(row['sender']=='researcher@northeastern.edu' and row['reply_to']=='reply@northeastern.edu' for row in invitation_versions)
    candidate(db,ident='templated',email='contact@templated.org',website='https://templated.example',
        name='Templated Company',fixture=False)
    batch=invite(db,['templated'],key='versioned-template-stable-request')
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.candidate_id=='templated')).mappings().one()
    assert saved['template_version']==f"invitation-template-v{second.json()['version']}"
    assert saved['subject']=='Templated Company research invitation'
    assert saved['sender_email']=='researcher@northeastern.edu' and saved['reply_to']=='reply@northeastern.edu'
    assert 'Templated Company' in saved['body'] and 'research interest and research authorization questions separately' in saved['body']
    package=zipfile.ZipFile(io.BytesIO(batch['package']))
    rows=list(csv.DictReader(io.StringIO(package.read('invitations.csv').decode('utf-8-sig'))))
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


def test_sender_configuration_defaults_saves_and_survives_new_session(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import invitations
    monkeypatch.setenv('OUTREACH_ADMIN_EMAIL','session.admin@example.org')
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','')
    monkeypatch.setenv('OUTREACH_REPLY_TO','reply@example.org')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Yuxuan Chen')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Northeastern University')
    client=TestClient(create_app(db))
    login=client.post('/api/auth/login',json={'email':'session.admin@example.org','password':'local-only-test-password'})
    assert login.status_code==200
    headers={'X-CSRF-Token':login.json()['csrf']}
    listing=client.get('/api/admin/email-templates',headers=headers).json()
    assert listing['sender_configuration']['email']=='session.admin@example.org'
    from outreach_v2.app import _default_sender_name
    assert listing['sender_configuration']['full_name']==_default_sender_name('session.admin@example.org')
    active=next((row for row in listing['rows'] if row['template_kind']=='INVITATION' and row['active']),None)
    snapshot=((active or listing['defaults']['INVITATION'])['subject'],(active or listing['defaults']['INVITATION'])['body'])
    before=client.get('/api/admin/email-templates',headers=headers).json()['rows']
    saved=client.post('/api/admin/email-templates',headers=headers,json={'kind':'INVITATION','sender_only':True,
        'sender':'session.admin@example.org','sender_name':'Yuxuan Chen'})
    assert saved.status_code==200 and saved.json()['delivery_authorized'] is False
    after=client.get('/api/admin/email-templates',headers=headers).json()
    assert after['sender_configuration']['email']=='session.admin@example.org'
    assert after['sender_configuration']['full_name']=='Yuxuan Chen'
    assert after['rows']==before
    if active:assert next(item for item in before if item['id']==active['id'])['active'] is True
    re_client=TestClient(create_app(db))
    re_login=re_client.post('/api/auth/login',json={'email':'session.admin@example.org','password':'local-only-test-password'})
    persisted=re_client.get('/api/admin/email-templates')
    assert persisted.status_code==200
    config=persisted.json()['sender_configuration']
    assert config['email']=='session.admin@example.org' and config['full_name']=='Yuxuan Chen'
    with db.transaction() as c:assert c.scalar(select(func.count()).select_from(invitations))==0

def test_each_admin_default_sender_is_snapshotted_into_generation(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import admin_users
    monkeypatch.setenv('OUTREACH_ADMIN_EMAIL','first.admin@example.org')
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('first-local-password'))
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Researcher Full Name')
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    with db.transaction() as c:
        c.execute(admin_users.insert().values(id='sender-admin-2',email='second.admin@example.org',
            password_hash=PasswordHasher().hash('second-local-password'),role='ADMIN',status='ACTIVE',
            created_by='isolated-test',created_at=now()))
        c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True)).values(sender=None,sender_name=None))
    candidate(db,'sender-one','one@business.org','https://one.business.org/','One Business',fixture=False)
    candidate(db,'sender-two','two@business.org','https://two.business.org/','Two Business',fixture=False)
    app=create_app(db);accounts=[('first.admin@example.org','first-local-password','sender-one'),
        ('second.admin@example.org','second-local-password','sender-two')]
    for index,(email,password,candidate_id) in enumerate(accounts,1):
        client=TestClient(app);login=client.post('/api/auth/login',json={'email':email,'password':password})
        assert login.status_code==200
        headers={'X-CSRF-Token':login.json()['csrf']}
        listed=client.get('/api/admin/email-templates')
        assert listed.status_code==200,listed.text
        shown=listed.json()['sender_configuration']
        from outreach_v2.app import _default_sender_name
        assert shown['email']==email and shown['full_name']==_default_sender_name(email)
        selection={'ids':[candidate_id]};preview=preview_generation(db,selection)
        queued=client.post('/api/batches',headers={**headers,'Idempotency-Key':f'admin-default-sender-key-{index:02}'},
            json={**selection,'preview_sha256':preview['preview_sha256']})
        assert queued.status_code==200
        result=process_invitation_chunk(db,chunk_size=10,batch_id=queued.json()['batch_id'])
        assert result['status']=='COMPLETED'
        with db.transaction() as c:
            saved=c.execute(select(invitations).where(invitations.c.batch_id==queued.json()['batch_id'])).mappings().one()
            assert saved['sender_email']==email
            assert saved['sender_name']==_default_sender_name(email)

def test_sender_configuration_isolated_per_admin_across_refresh_and_login(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import admin_users
    monkeypatch.setenv('OUTREACH_ADMIN_EMAIL','first.admin@example.org')
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('first-local-password'))
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','')
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    with db.transaction() as c:
        c.execute(admin_users.insert().values(id='sender-admin-2',email='second.admin@example.org',
            password_hash=PasswordHasher().hash('second-local-password'),role='ADMIN',status='ACTIVE',
            created_by='isolated-test',created_at=now()))
    app=create_app(db)
    first=TestClient(app);one=first.post('/api/auth/login',json={'email':'first.admin@example.org','password':'first-local-password'})
    assert one.status_code==200;h1={'X-CSRF-Token':one.json()['csrf']}
    default1=first.get('/api/admin/email-templates').json()['sender_configuration']
    assert default1['email']=='first.admin@example.org'
    saved1=first.post('/api/admin/email-templates',headers=h1,json={'kind':'INVITATION','sender_only':True,
        'sender':'first.admin@example.org','sender_name':'First Admin'});assert saved1.status_code==200,saved1.text
    assert first.get('/api/admin/email-templates').json()['sender_configuration']=={
        'email':'first.admin@example.org','full_name':'First Admin','delivery_authorized':False}
    first.get('/');assert first.get('/api/admin/email-templates').json()['sender_configuration']['full_name']=='First Admin'
    first.post('/api/auth/logout',headers=h1)
    first_login=first.post('/api/auth/login',json={'email':'first.admin@example.org','password':'first-local-password'})
    h1={'X-CSRF-Token':first_login.json()['csrf']}
    assert first.get('/api/admin/email-templates').json()['sender_configuration']['full_name']=='First Admin'
    second=TestClient(app);two=second.post('/api/auth/login',json={'email':'second.admin@example.org','password':'second-local-password'})
    assert two.status_code==200;h2={'X-CSRF-Token':two.json()['csrf']}
    default2=second.get('/api/admin/email-templates').json()['sender_configuration']
    assert default2['email']=='second.admin@example.org' and default2['email']!=default1['email']
    saved2=second.post('/api/admin/email-templates',headers=h2,json={'kind':'INVITATION','sender_only':True,
        'sender':'second.admin@example.org','sender_name':'Second Admin'});assert saved2.status_code==200,saved2.text
    assert second.get('/api/admin/email-templates').json()['sender_configuration']['full_name']=='Second Admin'
    second.post('/api/auth/logout',headers=h2)
    two=second.post('/api/auth/login',json={'email':'second.admin@example.org','password':'second-local-password'})
    assert second.get('/api/admin/email-templates').json()['sender_configuration']['full_name']=='Second Admin'
    assert first.get('/api/admin/email-templates').json()['sender_configuration']['full_name']=='First Admin'
    assert not saved1.json().get('version') and not saved2.json().get('version')

def test_generic_three_token_template_is_editable_and_saves_with_required_fields(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setenv('OUTREACH_REPLY_TO','reply@example.org')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Researcher Name')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','University')
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id='generic-template',version=1,subject=DEFAULT_INVITATION_SUBJECT,
            body=DEFAULT_INVITATION_BODY,sender='chen.yuxuan9@northeastern.edu',sender_name='Yuxuan Chen',active=True,
            created_by='test',created_at=now(),template_kind='INVITATION'))
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    data=client.get('/api/admin/email-templates').json();active=next(x for x in data['rows'] if x['active'] and x['template_kind']=='INVITATION')
    from outreach_v2.template import GENERIC_INVITATION_BODY_SEQUENCE
    import re
    tokens=tuple(re.findall(r'\{\{([a-z][a-z0-9_]*)\}\}',active['body']))
    assert tokens==GENERIC_INVITATION_BODY_SEQUENCE
    saved=client.post('/api/admin/email-templates',headers=headers,json={'kind':'INVITATION',
        'subject':active['subject'],'body':'Hi there,\n\nA small saved edit.\n\n'+active['body'].split('Hi there,',1)[1],
        'sender':data['sender_configuration']['email'],
        'sender_name':data['sender_configuration']['full_name'],'reply_to':active['reply_to'] or 'reply@example.org',
        'researcher_name':active['researcher_name'] or 'Researcher Name',
        'university_affiliation':active['university_affiliation'] or 'University'})
    assert saved.status_code==200,saved.text

def test_saved_admin_sender_identity_is_used_for_new_invitation_snapshot(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import invitations
    monkeypatch.setenv('OUTREACH_ADMIN_EMAIL','sender.owner@example.org')
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('sender-local-password'))
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER','')
    monkeypatch.setenv('OUTREACH_INVITATION_SENDER_NAME','')
    monkeypatch.setenv('OUTREACH_REPLY_TO','reply@example.org')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','University')
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    candidate(db,'saved-sender-candidate','one@business.org','https://one.business.org/','Saved Sender Business',fixture=False)
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'sender.owner@example.org','password':'sender-local-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    saved=client.post('/api/admin/email-templates',headers=headers,json={'kind':'INVITATION','sender_only':True,
        'sender':'sender.owner@example.org','sender_name':'Saved Sender Name'})
    assert saved.status_code==200,saved.text
    selection={'ids':['saved-sender-candidate']};review=preview_generation(db,selection)
    queued=client.post('/api/batches',headers={**headers,'Idempotency-Key':'saved-admin-sender-snapshot-key'},
        json={**selection,'preview_sha256':review['preview_sha256']})
    assert queued.status_code==200,queued.text
    result=process_invitation_chunk(db,chunk_size=10,batch_id=queued.json()['batch_id'])
    assert result['status']=='COMPLETED'
    with db.transaction() as c:
        row=c.execute(select(invitations).where(invitations.c.batch_id==queued.json()['batch_id'])).mappings().one()
        assert row['sender_email']=='sender.owner@example.org' and row['sender_name']=='Saved Sender Name'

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
        'body':('Hello {{company_name}}. {{business_summary}} {{distinctive_detail}} {{research_relevance}} '
            'Questionnaire {{form_url}} Reference {{reference}}. Research interest and research authorization questions. '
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
    assert rendered['body'].startswith('Hello Preview Business.')
    assert 'G Shan <g.shan@northeastern.edu>' not in rendered['body']
    assert 'ADMIN identity only' in rendered['delivery_status']
    assert 'G Shan' in rendered['body'] and 'Yuxuan Chen' not in rendered['body']
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','gshan@hbs.edu')
    verified=client.get('/api/admin/email-templates').json()['authorized_senders']
    assert next(item for item in verified if item['email']=='gshan@hbs.edu')['delivery_authorized'] is True

def test_email_template_composer_uses_shared_full_width_email_and_removes_advanced_panel():
    from pathlib import Path
    root=Path(__file__).parents[2]/'src/outreach_v2/static'
    app=(root/'app.js').read_text()
    css=(root/'style.css').read_text()
    assert 'Advanced settings' not in app and 'template-advanced' not in app
    assert "fields.subjectDisplay.textContent=result.subject" in app
    assert "renderQuestionnaireLink(body,result.body,result.sample?.form_url)" in app
    assert 'template-full-width' in app and '.template-full-width{max-width:none;padding:20px 24px}' in css
    assert '.email-document{width:100%;max-width:none' in css
    assert '.rendered-body{width:100%;max-width:none' in css
    assert "const keys=[...new Set(expectedTokens)]" in app
    assert "['company_name','company_name','form_url','reference']" in app
    assert "personalizedValues.recipient_name" in app  # only for explicitly opened historical versions
    assert "recipient_name:values.recipient_name" not in app

def test_fixed_professor_template_allows_email_only_sender_identity():
    from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,validate_invitation_template
    validate_invitation_template(DEFAULT_INVITATION_SUBJECT,DEFAULT_INVITATION_BODY,
        sender='g.shan@northeastern.edu',sender_name='',reply_to='reply@northeastern.edu',
        researcher_name='Research team',university_affiliation='Northeastern University')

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
    assert 'Example Business' in preview['body'], preview['body']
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

def test_generic_template_approval_does_not_require_obsolete_personalization_quality(db,monkeypatch):
    """Generic invitation approval validates saved template output, not unrelated AI quality."""
    candidate(db,ident='generic-approval-quality-fail',email='review@generic-approval.org',
        website='https://generic-approval.org',name='Generic Approval',fixture=False,personalization=False)
    batch=invite(db,['generic-approval-quality-fail'],key='generic-approval-quality-fail-key')
    client,headers=_invitation_api_client(db,monkeypatch)
    review=client.get(f"/api/batches/{batch['id']}/review")
    assert review.status_code==200
    payload={'package_sha256':review.json()['package_sha256'],'confirm_reviewed':True}
    wrong=client.post(f"/api/batches/{batch['id']}/approve",headers=headers,
        json={**payload,'package_sha256':'0'*64})
    assert wrong.status_code==422 and 'current complete package SHA-256' in wrong.json()['error']
    with db.transaction() as c:
        assert c.scalar(select(batches.c.pilot_review_status).where(batches.c.id==batch['id']))=='PENDING_REVIEW'
    approved=client.post(f"/api/batches/{batch['id']}/approve",headers=headers,json=payload)
    assert approved.status_code==200,approved.text
    assert approved.json()['package_sha256']==review.json()['package_sha256'] and approved.json()['sent'] is False
    saved=client.get(f"/api/batches/{batch['id']}/review").json()['invitations'][0]
    assert saved['personalization_quality_status']=='FAIL'
    body=client.get(f"/api/invitations/{saved['id']}/content?part=body").json()['content']
    assert body.startswith('Hi there,')
    assert client.post(f"/api/batches/{batch['id']}/approve",headers=headers,json=payload).status_code==422


def _assert_large_invitation_approval_is_batched(db,monkeypatch):
    from sqlalchemy import event
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Yuxuan Chen')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Northeastern University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','chen.yuxuan9@northeastern.edu')
    candidate(db,ident='large-approval-candidate',email='review@large-approval.org',
        website='https://large-approval.org',name='Large Approval',fixture=False,personalization=False)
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
        if statement.lstrip().lower().startswith('select'):
            statements.append(statement.lower())
    event.listen(db.engine,'before_cursor_execute',capture)
    try:
        response=client.post(f"/api/batches/{batch['id']}/approve",headers=headers,json={
            'package_sha256':review['package_sha256'],'confirm_reviewed':True})
    finally:
        event.remove(db.engine,'before_cursor_execute',capture)
    assert response.status_code==200,response.text
    candidate_reads=[statement for statement in statements if 'candidates' in statement]
    assert len(candidate_reads)==1 and 'invitations' in candidate_reads[0]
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


def test_invitation_lifecycle_end_to_end_selection_generation_review_export_consent_and_regeneration(db,monkeypatch):
    """Exercise the complete invitation state machine with a disposable SQLite fixture."""
    from outreach_v2.db import submissions
    from outreach_v2.invitation_generation import enqueue,process_one,progress
    from outreach_v2.consent import process as process_form_response
    candidate(db,'audit-flow-one','info@one.audit-flow.org','https://one.audit-flow.org','Lifecycle Audit One',fixture=False,personalization=False)
    candidate(db,'audit-flow-two','info@two.audit-flow.org','https://two.audit-flow.org','Lifecycle Audit Two',fixture=False,personalization=False)
    candidate(db,'audit-flow-excluded','info@blocked.audit-flow.org','https://blocked.audit-flow.org','Lifecycle Audit Excluded',fixture=False,suppressed=True)
    candidate(db,'audit-flow-regenerate','info@regen.audit-flow.org','https://regen.audit-flow.org','Lifecycle Audit Regenerate',fixture=False,personalization=False)
    with db.transaction() as c:
        for ident in ('audit-flow-one','audit-flow-two','audit-flow-excluded','audit-flow-regenerate'):
            row=c.execute(select(candidates.c.website,contacts.c.email).select_from(candidates.join(
                contacts,contacts.c.candidate_id==candidates.c.id)).where(candidates.c.id==ident)).one()
            c.execute(contacts.update().where(contacts.c.candidate_id==ident).values(
                source_url=row.website+'/contact',purpose='GENERAL_BUSINESS',
                evidence=f'Contact our team at {row.email} for general business inquiries.'))
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','chen.yuxuan9@northeastern.edu')
    client,headers=_invitation_api_client(db,monkeypatch)

    # Candidate search + cross-page Select All selection is represented by a filter, not downloaded IDs.
    candidates_page=client.get('/api/candidates?q=Lifecycle%20Audit&page=1&page_size=2')
    assert candidates_page.status_code==200 and candidates_page.json()['total']==4
    selection={'all_matching':True,'filters':{'q':'Lifecycle Audit'}}
    review=client.post('/api/batches/preview',headers=headers,json=selection)
    assert review.status_code==200 and review.json()['selected_total']==4
    assert review.json()['valid_recipient_count']==3 and review.json()['excluded_count']==1,review.json()['excluded']
    request_body={**selection,'preview_sha256':review.json()['preview_sha256']}
    queued=client.post('/api/batches',headers={**headers,'Idempotency-Key':'audit-flow-main-request-key'},json=request_body)
    assert queued.status_code==200 and queued.json()['generation_status']=='QUEUED'
    batch_id=queued.json()['batch_id']
    assert process_one(db,batch_id=batch_id,chunk_size=25)['status']=='COMPLETED_WITH_EXCLUSIONS'
    progress_api=client.get(f'/api/batches/{batch_id}/generation')
    assert progress_api.status_code==200 and progress_api.json()['completed_items']==3
    generation=progress(db,batch_id)
    assert generation['status']=='COMPLETED_WITH_EXCLUSIONS' and generation['completed_items']==3
    detail=client.get(f'/api/batches/{batch_id}/review?page=1&page_size=50')
    assert detail.status_code==200 and detail.json()['invitation_total']==3
    package_sha=detail.json()['package_sha256']
    item=detail.json()['invitations'][0]
    subject=client.get(f"/api/invitations/{item['id']}/content?part=subject")
    body=client.get(f"/api/invitations/{item['id']}/content?part=body")
    assert subject.status_code==200 and body.status_code==200
    assert body.json()['content'].startswith('Hi there,')
    bad=client.post(f'/api/batches/{batch_id}/approve',headers=headers,json={
        'package_sha256':'0'*64,'confirm_reviewed':True})
    assert bad.status_code==422 and 'current complete package SHA-256' in bad.json()['error']
    approved=client.post(f'/api/batches/{batch_id}/approve',headers=headers,json={
        'package_sha256':package_sha,'confirm_reviewed':True})
    assert approved.status_code==200 and approved.json()['sent'] is False
    downloaded=client.get(f'/api/batches/{batch_id}/download')
    assert downloaded.status_code==200
    assert hashlib.sha256(downloaded.content).hexdigest()==package_sha
    with zipfile.ZipFile(io.BytesIO(downloaded.content)) as archive:
        assert archive.testzip() is None
        manifest=json.loads(archive.read('manifest.json'))
        assert manifest['count']==3
        assert {'Invitation_Template.docx','Part_01.xlsx'}<=set(archive.namelist())
        assert not {'invitations.csv','personalized-previews.docx'}&set(archive.namelist())

    # Persist one explicit manual-send confirmation and reject a duplicate confirmation.
    marked=client.post(f'/api/batches/{batch_id}/mark-sent',headers=headers,json={
        'invitation_ids':[item['id']],'confirm_sent':True,'note':'isolated lifecycle test'})
    assert marked.status_code==200 and marked.json()['status']=='PARTIALLY_SENT'
    duplicate=client.post(f'/api/batches/{batch_id}/mark-sent',headers=headers,json={
        'invitation_ids':[item['id']],'confirm_sent':True})
    assert duplicate.status_code==200 and duplicate.json()['idempotent_replay'] is True

    # Google-verified historical YES/YES and explicit NO rows update only their referenced invitations.
    yes_row=response(db,id='audit-flow-one')
    yes_status=process_form_response(db,yes_row,verified_identity=verified_form(yes_row))
    no_row=response(db,interest='NO',authorization='NO',id='audit-flow-two')
    no_status=process_form_response(db,no_row,verified_identity=verified_form(no_row))
    assert yes_status=='AUTHORIZED' and no_status=='DECLINED'
    with db.transaction() as c:
        assert c.scalar(select(invitations.c.consent_status).where(invitations.c.candidate_id=='audit-flow-one'))=='AUTHORIZED'
        assert c.scalar(select(invitations.c.consent_status).where(invitations.c.candidate_id=='audit-flow-two'))=='DECLINED'
        assert c.scalar(select(func.count()).select_from(submissions))==2
        assert c.scalar(select(func.count()).select_from(jobs))==1

    # Refresh is a fresh server read and the state remains durable.
    refreshed=client.get('/api/batches?page=1&page_size=20')
    persisted=next(row for row in refreshed.json()['rows'] if row['id']==batch_id)
    assert persisted['pilot_review_status']=='APPROVED' and persisted['download_count']==1
    assert persisted['invitation_counts']['INVITATION_MANUALLY_SENT']==1

    # An unsent draft can be soft-discarded then regenerated as a new version; old rows remain.
    regen_selection={'ids':['audit-flow-regenerate']}
    regen_preview=client.post('/api/batches/preview',headers=headers,json=regen_selection).json()
    first=enqueue(db,{**regen_selection,'preview_sha256':regen_preview['preview_sha256']},'audit-flow-regenerate-first-key')
    assert process_one(db,batch_id=first['batch_id'])['status']=='COMPLETED'
    discarded=client.post(f"/api/batches/{first['batch_id']}/discard",headers=headers,json={
        'confirm_discard':True,'reason':'isolated lifecycle test'})
    assert discarded.status_code==200 and discarded.json()['status']=='DISCARDED'
    regen_preview=client.post('/api/batches/preview',headers=headers,json=regen_selection).json()
    second=enqueue(db,{**regen_selection,'preview_sha256':regen_preview['preview_sha256']},'audit-flow-regenerate-second-key')
    assert second['batch_id']!=first['batch_id']
    assert process_one(db,batch_id=second['batch_id'])['status']=='COMPLETED'
    with db.transaction() as c:
        saved=c.execute(select(batches.c.id,batches.c.discarded_at,batches.c.pilot_review_status).where(
            batches.c.id.in_([first['batch_id'],second['batch_id']]))).all()
        retained=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.candidate_id=='audit-flow-regenerate'))
        assert {(row.id,bool(row.discarded_at)) for row in saved}=={(first['batch_id'],True),(second['batch_id'],False)}
        assert retained==3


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

def test_migration_preserves_hotels_and_resume(db,tmp_path):
    source=tmp_path/'hotel.db'
    with sqlite3.connect(source) as c:
        c.execute('create table candidates(candidate_id text primary key,company_name text,website text,location text)')
        c.executemany('insert into candidates values(?,?,?,?)',[('h1','Hotel One','https://chain.example','Boston'),('h2','Hotel Two','https://chain.example','Chicago')])
        c.execute('create table hotel_contact_channels(candidate_id text,email text,source_url text)')
        c.execute("insert into hotel_contact_channels values('h2','chicago@chain.org','https://chain.example/chicago')")
    m=Migrator(db,batch_size=1);m.sqlite(source,'hotel');before=m.report();Migrator(db,batch_size=1).sqlite(source,'hotel')
    assert count(db,candidates)==2 and count(db,contacts)==1
    assert before['counts_reconcile']
    with db.transaction() as c:assert c.scalar(select(contacts.c.candidate_id))=='h2'
    with sqlite3.connect(source) as c:assert c.execute('select count(*) from candidates').fetchone()[0]==2

def test_operational_destination_cannot_be_imported(db):
    with pytest.raises(ValueError,match='operational database'):Migrator(db).sqlite(Path(db.engine.url.database))

def test_lean_snapshot_import_keeps_archive_refs_without_duplicate_payloads(tmp_path):
    source_path=tmp_path/'reconciled.db';archive_path=tmp_path/'protected-archive.db';manifest_path=tmp_path/'archive-manifest.json'
    source=Database('sqlite:///'+str(source_path));source.initialize()
    raw='{"name":"Example","website":"https://example.test"}';checksum=sha(raw)
    p={'data_classification':'OBSERVED','business_description':'Example business description.',
       'company_strength':'The homepage describes its service.','source_urls':['https://example.test'],
       'retrieved_at':now(),'recommendations':[{'title':'Page title','problem':'No page title.','suggestion':'Add a clear title.',
       'source_urls':['https://example.test'],'observed_at':now()}]}
    with source.transaction() as c:
        c.execute(candidates.insert().values(id='company-1',kind='company',name='Example',website='https://example.test',
            domain='example.test',industry='Software',location='Boston',description=p['business_description'],website_status='VERIFIED',
            qualification='ELIGIBLE',geography='UNKNOWN',suppressed=False,source='source.db',personalization=dump(p),
            personalization_status='READY',fixture=False,created_at=now(),updated_at=now()))
        c.execute(contacts.insert().values(id='contact-1',candidate_id='company-1',kind='EMAIL',email='hello@businessmail.org',
            source_url='https://example.test/contact',evidence='Published contact page',verification='VERIFIED',
            purpose='business',suppressed=False,raw=raw))
        c.execute(sources.insert().values(id='source-1',path='source.db',relation='candidates',fingerprint='f',expected=1,
            processed=1,status='COMPLETE',updated_at=now()))
        c.execute(source_rows.insert().values(id='archive-row-1',source_id='source-1',source_key='company-1',candidate_id='company-1',
            disposition='PRESERVED',reason='',checksum=checksum,raw=pack(raw)))
        c.execute(source_memberships.insert().values(id='membership-1',source_id='source-1',offset=0,count=1,payload=b'archived'))
    with source.engine.connect() as c:c.exec_driver_sql('PRAGMA wal_checkpoint(TRUNCATE)')
    source.engine.dispose();shutil.copy2(source_path,archive_path);archive_path.chmod(0o600)
    digest=hashlib.sha256(archive_path.read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps({'source_snapshot':str(archive_path),'bytes':archive_path.stat().st_size,
        'sha256':digest,'sqlite_integrity_check':'ok'}))
    target=Database('sqlite:///'+str(tmp_path/'target.db'));target.initialize()
    result=Migrator(target).lean_operational_snapshot(archive_path,archive_manifest=manifest_path,
        expected={'candidates':{'company':1},'contacts':1,'isolated_rows':0,'source_memberships':1})
    with target.transaction() as c:
        imported=c.execute(select(candidates).where(candidates.c.id=='company-1')).mappings().one()
        contact=c.execute(select(contacts).where(contacts.c.id=='contact-1')).mappings().one()
        assert c.scalar(select(func.count()).select_from(source_rows))==0
        assert c.scalar(select(func.count()).select_from(source_memberships))==0
        assert c.scalar(select(func.count()).select_from(sources))==1
    assert imported['source_ref']=='source_row:archive-row-1' and imported['source_checksum']==checksum
    assert contact['source_ref']=='source_row:archive-row-1' and contact['raw'] is None
    assert result['candidates']=={'company':1} and result['contacts']==1
    assert result['source_archive_rows_preserved_outside_v2']==1 and result['v2_source_rows']==0

def c_count(db, relation):
    return count(db, relation)

def test_semantic_personalization_is_disabled_by_default_and_performs_no_fetch_or_write(db, monkeypatch):
    from outreach_v2.personalization import backfill
    from outreach_v2.db import personalization_runs
    candidate(db,ident='real-backfill',email='hello@businessmail.org',website='https://example.com',name='Example',
        personalization=False,fixture=False)
    called=[]
    result=backfill(db,limit=1,fetcher=lambda url: called.append(url),time_budget_seconds=10)
    with db.transaction() as c:
        row=c.execute(select(candidates).where(candidates.c.id=='real-backfill')).mappings().one()
    assert result['status']=='DISABLED' and result['attempted']==0
    assert called==[]
    assert row['personalization_status']=='INCOMPLETE' and row['personalization']=='{}'
    assert c_count(db,personalization_runs)==0
    with pytest.raises(ValueError,match='1–5'):
        backfill(db,limit=101,fetcher=lambda url: called.append(url))


def test_semantic_backfill_fails_closed_without_exact_authorized_cohort(db, monkeypatch):
    from outreach_v2.db import personalization_runs, personalization_attempts
    from outreach_v2.personalization import backfill
    candidate(db,ident='unapproved-a',email='a@businessmail.org',website='https://a.example',name='A',personalization=False,fixture=False)
    candidate(db,ident='unapproved-b',email='b@businessmail.org',website='https://b.example',name='B',personalization=False,fixture=False)
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_ENABLED','true')
    called=[]
    result=backfill(db,limit=5,fetcher=lambda url:called.append(url))
    assert result['status']=='BLOCKED_CONFIGURATION' and result['attempted']==0
    assert called==[]
    assert count(db,personalization_runs)==0 and count(db,personalization_attempts)==0


@pytest.mark.parametrize('kind',['company','hotel'])
def test_semantic_business_analysis_requires_verified_email_before_paid_call_for_company_and_hotel(db,monkeypatch,kind):
    from outreach_v2.personalization import backfill
    from outreach_v2.db import personalization_attempts
    candidate(db,ident='contactless-'+kind,email=None,website='https://www.example.test/',name='Example Company',
        personalization=False,fixture=False)
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='contactless-'+kind).values(kind=kind))
        c.execute(contacts.delete().where(contacts.c.candidate_id=='contactless-'+kind))
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD','0.20')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD','0.25')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD','0.05')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_CANDIDATES_PER_RUN','1')
    class Backend:
        calls=0
        def analyze_once(self,*args,**kwargs):
            self.calls+=1
            raise AssertionError('contact-ineligible candidate reached provider')
    backend=Backend()
    result=backfill(db,limit=1,fetcher=lambda url:None,authorized_candidate_ids=['contactless-'+kind],
        backend_factory=lambda:backend,token_count=lambda _:1000,time_budget_seconds=30)
    assert result['attempted']==0 and backend.calls==0, result
    with db.transaction() as c:
        row=c.execute(select(candidates).where(candidates.c.id=='contactless-'+kind)).mappings().one()
        attempts=c.scalar(select(func.count()).select_from(personalization_attempts).where(
            personalization_attempts.c.candidate_id=='contactless-'+kind))
    assert row['personalization_attempts']==0 and attempts==0
    # Invitation readiness remains independently gated on a usable contact.
    assert list_candidates(db,{'q':'Example Company'})['eligible_matching']==0


def test_semantic_backfill_never_expands_explicit_cohort_across_repeated_runs(db, monkeypatch):
    from outreach_v2.db import personalization_runs, personalization_attempts
    from outreach_v2.personalization import backfill
    candidate(db,ident='approved-a',email='a@businessmail.org',website='https://a.example',name='A',personalization=False,fixture=False)
    candidate(db,ident='outside-b',email='b@businessmail.org',website='https://b.example',name='B',personalization=False,fixture=False)
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD','0.25')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD','0.25')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD','0.05')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_CANDIDATES_PER_RUN','5')
    visited=[]
    def denied(url):
        visited.append(url)
        raise ValueError('robots disallowed')
    class Backend:
        calls=0
        def analyze_once(self,*args,**kwargs):
            self.calls+=1
            raise AssertionError('evidence failure must not call the model')
    backend=Backend()
    factory_calls=[]
    def backend_factory():
        factory_calls.append(True)
        return backend
    for expected_attempts in (1,0):
        result=backfill(db,limit=5,fetcher=denied,authorized_candidate_ids=['approved-a'],
            backend_factory=backend_factory,token_count=lambda _:1000,time_budget_seconds=30)
        assert result['attempted']==expected_attempts
    assert visited and set(visited)=={'https://a.example'}
    assert backend.calls==0 and len(factory_calls)==2
    with db.transaction() as c:
        rows=c.execute(select(candidates.c.id,candidates.c.personalization_attempts)).all()
    assert {row.id for row in rows}=={'approved-a','outside-b'}
    assert next(row.personalization_attempts for row in rows if row.id=='outside-b')==0
    assert count(db,personalization_runs)==2 and count(db,personalization_attempts)==0


def test_semantic_backfill_rejects_budget_above_authorized_pilot_cap(db, monkeypatch):
    from outreach_v2.personalization import backfill
    candidate(db,ident='over-budget',email='budget@businessmail.org',website='https://budget.example',name='Budget',personalization=False,fixture=False)
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD','0.26')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD','0.25')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD','0.05')
    result=backfill(db,limit=1,authorized_candidate_ids=['over-budget'],backend_factory=lambda:pytest.fail('backend must not be constructed'))
    assert result['status']=='BLOCKED_CONFIGURATION' and result['attempted']==0
    from outreach_v2.db import personalization_runs,personalization_attempts
    assert count(db,personalization_runs)==0 and count(db,personalization_attempts)==0


def test_semantic_backfill_stops_before_call_when_run_budget_is_too_small(db, monkeypatch):
    from outreach_v2.db import personalization_attempts
    from outreach_v2.personalization import backfill
    from test_semantic_openai_adapter import profile
    import outreach_v2.personalization as module
    candidate(db,ident='budget-stop',email='hello@example.test',website='https://www.example.test/',
        name='Example Company',personalization=False,fixture=False)
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MODEL','gpt-5.4-mini-2026-03-17')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD','0.01')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD','0.25')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD','0.05')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_CANDIDATES_PER_RUN','1')
    monkeypatch.setattr(module,'_sample',lambda *args,**kwargs:profile())
    class Backend:
        calls=0
        def analyze_once(self,*args,**kwargs): self.calls+=1; raise AssertionError('network call is prohibited in this test')
    backend=Backend()
    result=backfill(db,limit=1,fetcher=lambda url:None,authorized_candidate_ids=['budget-stop'],backend_factory=lambda:backend,token_count=lambda _:1000)
    assert result['status']=='BUDGET_STOPPED' and result['budget_stopped'] is True
    assert backend.calls==0 and count(db,personalization_attempts)==0

def test_approved_one_candidate_budget_is_scoped_without_spending_legacy_unknown_reserve(db, monkeypatch):
    from outreach_v2.db import personalization_attempts,personalization_runs
    from outreach_v2.personalization import backfill
    from outreach_v2.semantic_openai import MODEL,build_preflight
    from test_semantic_openai_adapter import profile,response
    import outreach_v2.personalization as module

    candidate(db,ident='approved-budget-pilot',email='hello@example.test',
        website='https://www.example.test/',name='Example Company',personalization=False,fixture=False)
    candidate(db,ident='semolina-unknown',name='Semolina Kitchen + Bar',personalization=False,fixture=False)
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='historical-unknown-run',started_at=now(),
            status='ATTENTION_REQUIRED',candidate_limit=1,run_budget_usd='0.25',
            cumulative_budget_usd='0.25',reserved_usd='0.02985',actual_cost_usd='0'))
        c.execute(personalization_attempts.insert().values(id='historical-unknown-attempt',
            candidate_id='semolina-unknown',run_id='historical-unknown-run',evidence_fingerprint='old-fingerprint',
            operation_id='initial',model=MODEL,status='UNKNOWN_SPEND',reserved_usd='0.02985',
            actual_cost_usd='0',usage='{}',created_at=now()))
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MODEL',MODEL)
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD','0.05')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD','0.25')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD','0.05')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_CANDIDATES_PER_RUN','1')
    monkeypatch.setattr(module,'_sample',lambda *args,**kwargs:profile())
    class Backend:
        calls=0
        def analyze_once(self,*args,**kwargs):
            self.calls+=1
            return {'structured_output':response(),'provider':'OPENAI','model':MODEL,
                'request_id':'offline-regression-response','usage':{'input_tokens':1000,'output_tokens':100},
                'estimated_cost_usd':0.0012,'preflight':{},'rejected_claims':[]}
    backend=Backend()
    preflight,_=build_preflight(profile(),token_count=lambda _:1000)
    assert preflight.worst_case_cost_usd < 0.05
    assert 0.02985+preflight.worst_case_cost_usd > 0.05
    assert 0.02985+preflight.worst_case_cost_usd < 0.25

    result=backfill(db,limit=1,fetcher=lambda url:None,authorized_candidate_ids=['approved-budget-pilot'],
        approved_candidate_budget_usd='0.05',backend_factory=lambda:backend,token_count=lambda _:1000)
    assert backend.calls==1
    assert result['status']!='BUDGET_STOPPED' and result['attempted']==1
    with db.transaction() as c:
        pilot=c.execute(select(personalization_attempts).where(
            personalization_attempts.c.candidate_id=='approved-budget-pilot')).mappings().one()
        historical=c.execute(select(personalization_attempts).where(
            personalization_attempts.c.id=='historical-unknown-attempt')).mappings().one()
    assert pilot['status']=='COMPLETED' and pilot['request_id']=='offline-regression-response'
    assert historical['status']=='UNKNOWN_SPEND' and historical['reserved_usd']=='0.02985'

def test_personalization_expands_to_three_grounded_same_site_pages():
    from outreach_v2.personalization import _evidence_urls
    html='''<a href="/about">About</a><a href="/services">Services</a>
        <a href="/products">Products</a><a href="/faq">FAQ</a>
        <a href="https://external.example/about">About</a>'''
    urls=_evidence_urls('https://example.test/',html)
    assert len(urls)==3
    assert all(url.startswith('https://example.test/') for url in urls)
    assert not any('external.example' in url for url in urls)

def test_evidence_url_selection_prioritizes_about_contact_and_mission_within_page_cap():
    from outreach_v2.personalization import _evidence_urls
    html='''<a href="/events">Events</a><a href="/contact">Contact</a>
        <a href="/about">About</a><a href="/mission">Our Mission</a>
        <a href="https://other.example/community">Community</a>'''
    urls=_evidence_urls('https://example.test/',html)
    assert len(urls)==3
    assert set(urls)=={'https://example.test/about','https://example.test/contact','https://example.test/mission'}

def test_paid_semantic_pipeline_is_sequential_versioned_and_replays_saved_response(db, monkeypatch):
    from outreach_v2.db import personalization_attempts, personalization_versions, personalization_runs
    from outreach_v2.personalization import backfill
    from test_semantic_openai_adapter import profile, response
    import outreach_v2.personalization as module
    candidate(db,ident='example-ai',email='hello@example.test',website='https://www.example.test/',
        name='Example Company',personalization=False,fixture=False)
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MODEL','gpt-5.4-mini-2026-03-17')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD','0.20')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD','0.25')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD','0.05')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_CANDIDATES_PER_RUN','1')
    monkeypatch.setattr(module,'_sample',lambda *args,**kwargs:profile())
    import outreach_v2.semantic_openai as semantic_module
    real_build=semantic_module.build_automated_personalization
    transforms={'count':0}
    def fail_once(raw, selection, *, stamp):
        transforms['count']+=1
        if transforms['count']==1: raise ValueError('local transformation failure')
        return real_build(raw,selection,stamp=stamp)
    monkeypatch.setattr(semantic_module,'build_automated_personalization',fail_once)
    class Backend:
        calls=0
        def analyze_once(self,evidence,*,token_count=None):
            self.calls+=1
            raw={'id':'req-test','model':'gpt-5.4-mini-2026-03-17','status':'completed',
                'usage':{'input_tokens':1000,'output_tokens':400,
                    'output_tokens_details':{'reasoning_tokens':0}},
                'output_text':json.dumps(response())}
            return {'provider':'openai','model':'gpt-5.4-mini-2026-03-17','request_id':'req-test',
                'status':'completed','usage':{'input_tokens':1000,'output_tokens':400,'reasoning_tokens':0},
                'estimated_cost_usd':0.00255,'preflight':{'worst_case_usd':0.03825},
                'structured_output':response(),'rejected_claims':[],'raw_response':raw}
    backend=Backend(); counter=lambda _text:1000
    first=backfill(db,limit=1,fetcher=lambda url:None,authorized_candidate_ids=['example-ai'],backend_factory=lambda:backend,token_count=counter,time_budget_seconds=30)
    assert first['attempted']==1 and backend.calls==1
    with db.transaction() as c:
        attempt=c.execute(select(personalization_attempts)).mappings().one()
        row=c.execute(select(candidates).where(candidates.c.id=='example-ai')).mappings().one()
        assert attempt['status']=='COMPLETED' and attempt['provider_response']
        assert row['personalization_outcome']=='PERMANENT_EVIDENCE'
        assert row['personalization_retry_after'] is not None
    # This is the actual authorized-batch path: a future local retry timestamp
    # may be bypassed only to replay the exact known-cost provider artifact.
    second=backfill(db,limit=1,fetcher=lambda url:None,authorized_candidate_ids=['example-ai'],
        retry_candidate_ids=['example-ai'],backend_factory=lambda:backend,token_count=counter,time_budget_seconds=30)
    with db.transaction() as c:
        row=c.execute(select(candidates).where(candidates.c.id=='example-ai')).mappings().one()
        versions=c.execute(select(personalization_versions).where(personalization_versions.c.candidate_id=='example-ai')).mappings().all()
        assert c.scalar(select(func.count()).select_from(personalization_attempts))==1
        assert c.scalar(select(func.count()).select_from(personalization_runs))==2
    assert second['replayed']==1 and second['completed']==1 and backend.calls==1
    assert row['personalization_status']=='READY'
    assert row['personalization_analysis_version']=='semantic-openai-v1' and row['personalization_version']==1
    assert len(versions)==2 and versions[0]['analysis_version']=='LEGACY_SNAPSHOT'
    assert versions[1]['request_id']=='req-test'
    assert count(db,invitations)==0


def test_failed_saved_response_replay_is_marked_rejected_and_not_retried(db, monkeypatch):
    from outreach_v2.db import personalization_attempts
    from outreach_v2.personalization import backfill
    from outreach_v2.personalization_batch import eligibility
    from test_semantic_openai_adapter import profile, response
    import outreach_v2.personalization as module
    import outreach_v2.semantic_openai as semantic_module

    ident='known-response-replay-fails'
    candidate(db,ident=ident,email='hello@example.test',website='https://www.example.test/',
        name='Example Company',personalization=False,fixture=False)
    for key,value in {
        'OUTREACH_AI_PERSONALIZATION_ENABLED':'true',
        'OUTREACH_AI_PERSONALIZATION_MODEL':'gpt-5.4-mini-2026-03-17',
        'OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD':'0.20',
        'OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD':'0.25',
        'OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD':'0.05',
        'OUTREACH_AI_PERSONALIZATION_MAX_CANDIDATES_PER_RUN':'1',
    }.items():
        monkeypatch.setenv(key,value)
    monkeypatch.setattr(module,'_sample',lambda *args,**kwargs:profile())
    real_build=semantic_module.build_automated_personalization
    transform={'calls':0}
    def fail_once(raw,selection,*,stamp):
        transform['calls']+=1
        if transform['calls']==1:
            raise ValueError('local transformation failure')
        return real_build(raw,selection,stamp=stamp)
    monkeypatch.setattr(semantic_module,'build_automated_personalization',fail_once)

    class Backend:
        calls=0
        def analyze_once(self,evidence,*,token_count=None):
            self.calls+=1
            raw={'id':'req-replay-fails','model':'gpt-5.4-mini-2026-03-17','status':'completed',
                'usage':{'input_tokens':1000,'output_tokens':400,'output_tokens_details':{'reasoning_tokens':0}},
                'output_text':json.dumps(response())}
            return {'provider':'openai','model':'gpt-5.4-mini-2026-03-17','request_id':'req-replay-fails',
                'status':'completed','usage':{'input_tokens':1000,'output_tokens':400,'reasoning_tokens':0},
                'estimated_cost_usd':0.00255,'preflight':{'worst_case_usd':0.03825},
                'structured_output':response(),'rejected_claims':[],'raw_response':raw}

    backend=Backend()
    first=backfill(db,limit=1,fetcher=lambda url:None,authorized_candidate_ids=[ident],
        backend_factory=lambda:backend,token_count=lambda _text:1000,time_budget_seconds=30)
    assert first['attempted']==1 and backend.calls==1
    monkeypatch.setattr(semantic_module,'build_automated_personalization',real_build)
    def quality_reject_saved_copy(raw,selection,*,stamp):
        personalization,audit=real_build(raw,selection,stamp=stamp)
        personalization['recipient_copy']['business_summary']='too short'
        return personalization,audit
    monkeypatch.setattr(semantic_module,'build_automated_personalization',quality_reject_saved_copy)

    second=backfill(db,limit=1,fetcher=lambda url:None,authorized_candidate_ids=[ident],
        retry_candidate_ids=[ident],backend_factory=lambda:backend,
        token_count=lambda _text:1000,time_budget_seconds=30)
    with db.transaction() as c:
        row=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().one()
        attempts=c.execute(select(personalization_attempts)).mappings().all()
        eligible_ids=c.execute(select(candidates.c.id).where(eligibility([ident]))).scalars().all()
    assert second['attempted']==1 and second['incomplete']==1
    assert backend.calls==1 and len(attempts)==1
    assert row['personalization_outcome']=='KNOWN_RESPONSE_REPLAY_REJECTED'
    assert eligible_ids==[]


def test_robots_server_error_is_classified_as_transient(monkeypatch):
    import httpx
    import outreach_v2.personalization as personalization
    request=httpx.Request('GET','https://example.test/robots.txt')
    response=httpx.Response(503,request=request)
    class Client:
        def __init__(self,*args,**kwargs):pass
        def __enter__(self):return self
        def __exit__(self,*args):pass
        def get(self,url):return response
    monkeypatch.setattr(personalization,'public_url',lambda url:None)
    monkeypatch.setattr(personalization.httpx,'Client',Client)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        personalization.fetch_page('https://example.test/')
    assert personalization._failure_kind(raised.value)=='TRANSIENT_HTTP'


def test_fetch_follows_bounded_public_robots_and_same_site_page_redirects(monkeypatch):
    from contextlib import nullcontext
    import httpx
    import outreach_v2.personalization as personalization
    calls=[]
    def response(status,url,headers=None,content=b'',content_type='text/plain'):
        request=httpx.Request('GET',url)
        return httpx.Response(status,request=request,headers={
            'content-type':content_type,**(headers or {})},content=content)
    replies={
        'https://example.test/robots.txt':response(301,'https://example.test/robots.txt',
            {'location':'https://www.example.test/robots.txt'}),
        'https://www.example.test/robots.txt':response(200,'https://www.example.test/robots.txt',
            content=b'User-agent: GEOResearchOutreach\nDisallow: /blocked'),
        'https://example.test/':response(301,'https://example.test/',
            {'location':'https://www.example.test/'}),
        'https://www.example.test/':response(200,'https://www.example.test/',
            content=b'<html><p>First-party page text</p></html>',content_type='text/html'),
    }
    class Client:
        def __init__(self,*args,**kwargs):
            assert kwargs.get('follow_redirects') is False
            assert kwargs.get('trust_env') is False
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def get(self,url):
            calls.append(('robots',url)); return replies[url]
        def stream(self,method,url):
            calls.append(('page',url)); return nullcontext(replies[url])
    checked=[]
    monkeypatch.setattr(personalization,'public_url',lambda url:checked.append(url))
    monkeypatch.setattr(personalization.httpx,'Client',Client)
    final,html,_=personalization.fetch_page('https://example.test/')
    assert final=='https://www.example.test/' and 'First-party' in html
    assert calls==[('robots','https://example.test/robots.txt'),
                   ('robots','https://www.example.test/robots.txt'),
                   ('page','https://example.test/'),('robots','https://www.example.test/robots.txt'),
                   ('page','https://www.example.test/')]
    assert 'https://www.example.test/robots.txt' in checked


def test_fetch_fails_closed_on_robots_redirect_loop(monkeypatch):
    import httpx
    import outreach_v2.personalization as personalization
    request=httpx.Request('GET','https://example.test/robots.txt')
    response=httpx.Response(302,request=request,headers={'location':'https://example.test/robots.txt'})
    class Client:
        requests=0
        def __init__(self,*args,**kwargs): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def get(self,url):
            self.requests+=1; return response
    clients=[]
    def factory(*args,**kwargs):
        client=Client(*args,**kwargs); clients.append(client); return client
    monkeypatch.setattr(personalization,'public_url',lambda url:None)
    monkeypatch.setattr(personalization.httpx,'Client',factory)
    with pytest.raises(ValueError,match='robots redirect loop'):
        personalization.fetch_page('https://example.test/')
    assert clients[0].requests==1


def test_fetch_resolves_each_same_site_redirect_before_request(monkeypatch):
    from contextlib import nullcontext
    import httpx
    import outreach_v2.personalization as personalization
    requests=[]
    def response(status,url,headers=None):
        return httpx.Response(status,request=httpx.Request('GET',url),headers=headers or {})
    class Client:
        def __init__(self,*args,**kwargs): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def get(self,url): return response(404,url)
        def stream(self,method,url):
            requests.append(url)
            return nullcontext(response(301,url,{'location':'https://example.test/next'}))
    def resolve(url):
        if url.endswith('/next'):
            raise ValueError('Website resolves to a non-public address')
    monkeypatch.setattr(personalization,'public_url',resolve)
    monkeypatch.setattr(personalization.httpx,'Client',Client)
    with pytest.raises(ValueError,match='non-public address'):
        personalization.fetch_page('https://example.test/')
    assert requests==['https://example.test/']

def test_postgres_text_keeps_embedded_nul_visible():
    assert postgres_text('before\x00after')=='before\ufffdafter'
    assert postgres_text(None) is None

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

def test_invitation_content_preserves_legitimate_braces_and_flags_only_template_placeholders():
    from copy import deepcopy
    from outreach_v2.personalization import observe
    from outreach_v2.template import DEFAULT_INVITATION_BODY, render
    p=observe('https://geo-ai-resume.vercel.app/', '''<html><head><title>GeoAIResume</title></head><body><main>
      <h1>Resume builder</h1><p>GeoAIResume offers online tools that help job seekers build and organize professional resumes for job applications. A sample option is {availability: open} for people updating a resume.</p>
      </main></body></html>''',now(),name='GeoAIResume')
    original=deepcopy(p)
    record={'id':'geoairesume-owner-test-v1','fixture':True,'name':'GeoAIResume','website':'https://geo-ai-resume.vercel.app/'}
    _,fixture_body=render('GeoAIResume','https://geo-ai-resume.vercel.app/',p,'https://forms.example/form','GEO-EXAMPLE',record=record)
    _,preview_body=render('GeoAIResume','https://geo-ai-resume.vercel.app/',p,'https://forms.example/form','GEO-PREVIEW')
    # Test-only safety markings are injected outside the reusable template and
    # only into owner-controlled fixtures.
    assert record['fixture'] is True
    assert DEFAULT_INVITATION_BODY.startswith('Hi there,')
    assert '{{label}}' not in DEFAULT_INVITATION_BODY
    assert fixture_body.startswith('OWNER-CONTROLLED STAGING TEST - NOT PRODUCTION OUTREACH')
    assert 'OWNER-CONTROLLED STAGING TEST' not in preview_body
    assert '{{label}}' not in fixture_body and '{{label}}' not in preview_body
    assert '{availability: open}' not in preview_body
    assert '{availability: open}' in p['evidence_profile']['facts'][0]['evidence_excerpt']
    assert p==original
    with pytest.raises(ValueError,match=r'Unresolved invitation variable: \{\{company_name\}\}'):
        render_template('Invitation for {{company_name}}',{})

def test_generic_invitation_batch_ignores_analysis_quality_and_is_idempotent(db):
    candidate(db,'valid','yuxuan.chen.1031@outlook.com')
    candidate(db,'invalid','invalid@geo-ai-resume.vercel.app')
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='invalid').values(
            personalization=dump({'data_classification':'OBSERVED','company_strength':'observed',
                'source_urls':['https://geo-ai-resume.vercel.app'],'retrieved_at':now(),
                'recommendations':[{'problem':'observed','suggestion':'suggested',
                    'source_urls':['https://geo-ai-resume.vercel.app'],'observed_at':now()}]})))
    key='mixed-valid-invalid-invitation-request'
    batch=reviewed_generate(db,{'ids':['valid','invalid']},key)
    manifest=json.loads(zipfile.ZipFile(io.BytesIO(batch['package'])).read('manifest.json'))
    assert manifest['count']==2
    assert {item['company_id'] for item in manifest['invitations']}=={'valid','invalid'}
    assert manifest['excluded']==json.loads(batch['excluded'])
    assert manifest['excluded']==[]
    retry=reviewed_generate(db,{'ids':['valid','invalid']},key)
    assert retry['id']==batch['id'] and retry['package']==batch['package']
    assert count(db,batches)==1 and count(db,invitations)==2
    reference_by_id={item['company_id']:item['invitation_reference'] for item in manifest['invitations']}
    with db.transaction() as c:
        assert c.scalar(select(invitations.c.reference).where(invitations.c.candidate_id=='valid'))==reference_by_id['valid']

def test_historical_ready_personalization_is_rechecked_at_export_even_with_stale_pass_flag(db):
    candidate(db,'historical-ready')
    poor={'data_classification':'OBSERVED','business_description':'The bounded sample contains factual business and service information.',
        'company_strength':'The bounded sample contains factual business and service information.',
        'source_urls':['https://geo-ai-resume.vercel.app'],'retrieved_at':now(),
        'recommendations':[{'title':'Generic','problem':'No meaningful issue was observed.','suggestion':'Improve your website for AI visibility.',
            'evidence_excerpt':'No evidence.','source_urls':['https://geo-ai-resume.vercel.app'],'observed_at':now()}]}
    with db.transaction() as c:c.execute(candidates.update().where(candidates.c.id=='historical-ready').values(
        personalization=dump(poor),personalization_status='READY',personalization_quality_status='PASS',personalization_quality_errors='[]'))
    with db.transaction() as c:
        before=c.scalar(select(candidates.c.personalization).where(candidates.c.id=='historical-ready'))
    generated=reviewed_generate(db,{'ids':['historical-ready']},'historical-ready-quality-recheck-key')
    assert generated['pilot_review_status']=='PENDING_REVIEW'
    assert count(db,batches)==1 and count(db,invitations)==1
    with db.transaction() as c:
        assert c.scalar(select(candidates.c.personalization).where(candidates.c.id=='historical-ready'))==before

def test_all_invalid_invitation_batch_rolls_back_without_partial_records(db):
    candidate(db,'invalid-only',personalization=False)
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='invalid-only').values(qualification='NOT_QUALIFIED'))
    with pytest.raises(ValueError,match='No eligible invitations'):
        reviewed_generate(db,{'ids':['invalid-only']},'all-invalid-invitation-request')
    assert count(db,batches)==0 and count(db,invitations)==0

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
    ('support@businessmail.org','PURPOSE_SPECIFIC','For general inquiries, contact support@businessmail.org.',0),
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
    ('info@businessmail.org','info@businessmail.org','info@businessmail.org','https://business.example/',0),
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
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={'email':'chen.yuxuan9@northeastern.edu','password':'timeout-test-password'})
    assert login.status_code==200
    headers={'X-CSRF-Token':login.json()['csrf'],'Idempotency-Key':key}
    calls={'n':0};real_enqueue=invitation_generation.enqueue
    def commit_then_drop_response(database,payload,request_key):
        import asyncio
        with pytest.raises(RuntimeError, match='no running event loop'):
            asyncio.get_running_loop()
        result=real_enqueue(database,payload,request_key);calls['n']+=1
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

def test_exported_unsent_invitation_correction_is_versioned_and_preserves_original(db):
    from outreach_v2.db import invitation_corrections
    from outreach_v2.service import create_invitation_correction,approve_invitation_correction
    from sqlalchemy import update
    candidate(db,'correction-candidate','owner@businessmail.org',website='https://example.org',name='Example Company',fixture=False)
    batch=invite(db,['correction-candidate'],key='versioned-correction-source-key')
    with db.transaction() as c:
        original=c.execute(select(invitations).where(invitations.c.candidate_id=='correction-candidate')).mappings().one()
        c.execute(batches.update().where(batches.c.id==batch['id']).values(send_status='NOT_SENT'))
        c.execute(invitations.update().where(invitations.c.id==original['id']).values(send_status='NOT_SENT'))
    with pytest.raises(ValueError,match='attestation'):
        create_invitation_correction(db,original['id'],'admin@businessmail.org',attest_not_sent=False)
    draft=create_invitation_correction(db,original['id'],'admin@businessmail.org',attest_not_sent=True)
    approved=approve_invitation_correction(db,draft['id'],'reviewer@businessmail.org',draft['sha256'])
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.id==original['id'])).mappings().one()
        correction=c.execute(select(invitation_corrections).where(invitation_corrections.c.id==draft['id'])).mappings().one()
    assert saved['body']==original['body'] and saved['reference']==original['reference']
    assert draft['status']=='PENDING_REVIEW' and correction['status']=='APPROVED' and correction['version']==2
    assert correction['proposed_sha256']==draft['sha256'] and correction['source_sha256']
    with zipfile.ZipFile(io.BytesIO(approved['package'])) as package:
        assert 'correction-version.json' in package.namelist() and 'invitation-mail-merge.docx' in package.namelist()
        version=json.loads(package.read('correction-version.json'))
        assert version['invitation_reference']==original['reference'] and version['corrected_sha256']==draft['sha256']
    assert count(db,invitation_corrections)==1

def test_authenticated_admin_generates_consistent_isolated_mixed_candidate_package(db,monkeypatch):
    from copy import deepcopy
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from openpyxl import load_workbook
    from outreach_v2.app import create_app
    candidate(db,'package-valid','yuxuan.chen.1031@outlook.com',name='Brace Company',website='https://geo-ai-resume.vercel.app')
    candidate(db,'package-invalid','invalid@ordinary.org',name='Incomplete Company',website='https://ordinary.example',fixture=False)
    source_excerpt='The setup guide shows {"mode": "public"} and {field: value} as examples of a visitor-controlled resume visibility setting.'
    valid_personalization={'analysis_version':'structured-evidence-v2','data_classification':'OBSERVED',
        'business_description':'Brace Company offers an online resume service for job seekers.',
        'company_strength':'The setup guide documents how visitors can configure public resume visibility.',
        'recipient_copy':{'business_summary':'Brace Company offers an online resume service for job seekers.',
            'distinctive_detail':'Its setup guide explains how visitors configure public resume visibility.',
            'research_relevance':'The guide makes this site useful for examining whether AI-powered search carries a product setting through to a clear description of the service.',
            'supported_observation':'','support':{'business_summary':['description'],'distinctive_detail':['setting'],'research_relevance':['setting']}},
        'evidence_profile':{'pages':[{'url':'https://geo-ai-resume.vercel.app'}],
            'facts':[{'id':'description','statement':'Brace Company offers an online resume service for job seekers.',
                'evidence_excerpt':'Brace Company offers an online resume service for job seekers.',
                'source_urls':['https://geo-ai-resume.vercel.app'],'assertion_type':'FIRST_PARTY_PAGE_CLAIM','attribution':'COMPANY_STATED'},
                {'id':'setting','statement':'The setup guide shows a public visibility setting.',
                 'evidence_excerpt':source_excerpt,'source_urls':['https://geo-ai-resume.vercel.app'],
                 'assertion_type':'FIRST_PARTY_PAGE_CLAIM','attribution':'COMPANY_STATED'}],
            'relationships':[]},
        'claim_support':{'business_description':['description'],'company_strength':['setting']},
        'evidence':{'visible_text_excerpt':source_excerpt},'source_urls':['https://geo-ai-resume.vercel.app'],
        'retrieved_at':now(),'recommendations':[],
        'assessment':{'geo_observation':'NOT_ESTABLISHED'}}
    from outreach_v2.quality import quality_reasons
    assert quality_reasons(valid_personalization)==[]
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='package-valid').values(personalization=dump(valid_personalization)))
        c.execute(candidates.update().where(candidates.c.id=='package-invalid').values(personalization=dump({
            'data_classification':'OBSERVED','company_strength':'Observed only.','source_urls':['https://ordinary.example'],
            'retrieved_at':now(),'recommendations':[{'title':'One observed item','problem':'Observed problem.',
                'suggestion':'Possible correction.','source_urls':['https://ordinary.example'],'observed_at':now()}]}),
            qualification='NOT_QUALIFIED'))
    before={t.name:count(db,t) for t in (invitations,batches,submissions,jobs)}
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db))
    assert client.post('/api/batches/preview',json={'ids':['package-valid']}).status_code==401
    login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    assert login.status_code==200 and login.json()['role']=='ADMIN'
    selection={'ids':['package-valid','package-invalid']}
    assert client.post('/api/batches/preview',json=selection).status_code==403
    preview=client.post('/api/batches/preview',headers={'X-CSRF-Token':login.json()['csrf']},json=selection)
    assert preview.status_code==200 and preview.json()['selected_total']==2
    assert preview.json()['valid_recipient_count']==1 and preview.json()['excluded_count']==1
    assert count(db,invitations)==before['invitations'] and count(db,batches)==before['batches']
    response=client.post('/api/batches',headers={'X-CSRF-Token':login.json()['csrf'],'Idempotency-Key':'isolated-api-package-key-123'},
        json={**selection,'preview_sha256':preview.json()['preview_sha256']})
    assert response.status_code==200, response.text
    prepared=response.json();batch_id=prepared['batch_id']
    assert prepared['review_status']=='GENERATING' and prepared['download_available'] is False
    assert client.get(f'/api/batches/{batch_id}/download').status_code==403
    assert client.get(f'/api/batches/{batch_id}/review').status_code==422
    generated=process_invitation_chunk(db,chunk_size=25)
    assert generated['status']=='COMPLETED_WITH_EXCLUSIONS' and generated['invitation_count']==1
    review=client.get(f'/api/batches/{batch_id}/review').json()
    assert review['status']=='PENDING_REVIEW' and len(review['invitations'])==1
    assert review['excluded'][0]['candidate_id']=='package-invalid'
    assert client.post(f'/api/batches/{batch_id}/approve',headers={'X-CSRF-Token':login.json()['csrf']},
        json={'package_sha256':'0'*64,'confirm_reviewed':True}).status_code==422
    approved=client.post(f'/api/batches/{batch_id}/approve',headers={'X-CSRF-Token':login.json()['csrf']},
        json={'package_sha256':review['package_sha256'],'confirm_reviewed':True})
    assert approved.status_code==200 and approved.json()['sent'] is False
    package=zipfile.ZipFile(io.BytesIO(client.get(f'/api/batches/{batch_id}/download').content));manifest=json.loads(package.read('manifest.json'))
    assert manifest['count']==1 and manifest['excluded'][0]['candidate_id']=='package-invalid'
    assert manifest['excluded'][0]['reasons']==['Candidate not qualified']
    csv_rows=list(csv.DictReader(io.StringIO(package.read('invitations.csv').decode('utf-8-sig'))))
    workbook=load_workbook(io.BytesIO(package.read('invitations.xlsx')))
    assert list(csv_rows[0])==[cell.value for cell in workbook.active[1]]
    assert [value or None for value in csv_rows[0].values()]==[cell.value for cell in workbook.active[2]]
    assert csv_rows[0]['company_name']=='Brace Company'
    assert '{"mode": "public"}' not in csv_rows[0]['email_body'] and '{field: value}' not in csv_rows[0]['email_body']
    assert manifest['invitations'][0]['invitation_id']==csv_rows[0]['invitation_id']
    assert manifest['invitations'][0]['invitation_reference']==csv_rows[0]['invitation_reference']
    from docx import Document
    preview=Document(io.BytesIO(package.read('personalized-previews.docx')))
    preview_text='\n'.join(p.text for p in preview.paragraphs)
    assert '{"mode": "public"}' not in preview_text and csv_rows[0]['invitation_reference'] in preview_text
    saved=json.loads(db.engine.connect().exec_driver_sql(
        "SELECT personalization FROM invitations WHERE candidate_id='package-valid'").scalar_one())
    assert source_excerpt in saved['evidence_profile']['facts'][1]['evidence_excerpt']
    merge=zipfile.ZipFile(io.BytesIO(package.read('invitation-mail-merge.docx')))
    assert 'word/document.xml' in merge.namelist()
    assert manifest['excluded']==json.loads(package.read('manifest.json'))['excluded']
    after={t.name:count(db,t) for t in (invitations,batches,submissions,jobs)}
    assert after=={'invitations':1,'batches':1,'submissions':0,'jobs':0}
    assert all(after[t.name]-before[t.name] == (1 if t in (invitations,batches) else 0) for t in (invitations,batches,submissions,jobs))

def test_scoped_one_candidate_authorization_create_approve_and_run_requires_persisted_approval(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import personalization_authorizations,personalization_attempts
    candidate(db,ident='manifest-pilot',name='Eligible Pilot',fixture=False,personalization=False)
    candidate(db,ident='manifest-no-contact',name='Contactless Pilot',fixture=False,personalization=False)
    with db.transaction() as c:
        c.execute(contacts.delete().where(contacts.c.candidate_id=='manifest-no-contact'))
        # The persisted 100-ID authorization is the exact saved manifest; it
        # This flow uses the active candidate selection directly.
        manifest=['manifest-pilot','manifest-no-contact']+[f'manifest-member-{i:03}' for i in range(98)]
        manifest_encoded=dump(manifest)
        manifest_hash=hashlib.sha256(json.dumps(manifest,separators=(',',':')).encode()).hexdigest()
        c.execute(personalization_authorizations.insert().values(id='pending-five',candidate_ids=manifest_encoded,
            candidate_ids_sha256=manifest_hash,total_budget_usd='5.00',status='PENDING',created_by='owner@businessmail.org',created_at=now()))
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    assert TestClient(create_app(db)).post('/api/admin/personalization/run',json={'candidate_ids':['manifest-pilot']}).status_code==401
    assert client.post('/api/admin/personalization/authorizations',json={
        'candidate_ids':['manifest-pilot'],'total_budget_usd':'0.05'}).status_code==403
    listed=client.get('/api/admin/personalization/eligible-pilot-candidates')
    assert listed.status_code==200 and [x['id'] for x in listed.json()['rows']]==['manifest-pilot']
    # The former direct execution path is explicitly closed.
    assert client.post('/api/admin/personalization/run',headers=headers,json={'candidate_ids':['manifest-pilot']}).status_code==422
    pending=client.post('/api/admin/personalization/authorizations',headers=headers,json={
        'candidate_ids':['manifest-pilot'],'total_budget_usd':'0.05'})
    assert pending.status_code==200 and pending.json()['candidate_count']==1 and pending.json()['status']=='PENDING'
    contactless_grant=client.post('/api/admin/personalization/authorizations',headers=headers,json={
        'candidate_ids':['manifest-no-contact'],'total_budget_usd':'0.05'})
    assert contactless_grant.status_code==422 and 'eligible' in contactless_grant.json()['error'].lower()
    grant_id=pending.json()['id']
    with db.transaction() as c:
        row=c.execute(select(personalization_authorizations).where(personalization_authorizations.c.id==grant_id)).mappings().one()
        five=c.execute(select(personalization_authorizations).where(personalization_authorizations.c.id=='pending-five')).mappings().one()
    assert row['candidate_ids']=='["manifest-pilot"]' and row['candidate_ids_sha256']==pending.json()['candidate_ids_sha256']
    assert row['created_by']=='chen.yuxuan9@northeastern.edu' and row['status']=='PENDING'
    assert five['status']=='PENDING' and five['total_budget_usd']=='5.00' and len(json.loads(five['candidate_ids']))==100
    # Pending authorization cannot execute.
    assert client.post(f'/api/admin/personalization/authorizations/{grant_id}/run',headers=headers,json={}).status_code==404
    too_large=client.post('/api/admin/personalization/authorizations',headers=headers,json={
        'candidate_ids':['manifest-pilot'],'total_budget_usd':'0.0501'})
    assert too_large.status_code==422
    wrong_scope=client.post('/api/admin/personalization/authorizations',headers=headers,json={
        'candidate_ids':['manifest-pilot']*100,'total_budget_usd':'0.05'})
    assert wrong_scope.status_code==422
    approved=client.post(f'/api/admin/personalization/authorizations/{grant_id}/approve',headers=headers,json={'confirm_budget':True})
    assert approved.status_code==200 and approved.json()['status']=='APPROVED'
    def fake_backfill(_db,**kwargs):
        assert kwargs['limit']==1 and kwargs['authorized_candidate_ids']==['manifest-pilot']
        assert kwargs['approved_candidate_budget_usd']=='0.05'
        assert kwargs['approved_cumulative_budget_usd'] is None
        return {'status':'COMPLETED','attempted':1,'completed':1,'actual_cost_usd':'0.02'}
    import outreach_v2.personalization as personalization
    monkeypatch.setattr(personalization,'backfill',fake_backfill)
    result=client.post(f'/api/admin/personalization/authorizations/{grant_id}/run',headers=headers,json={})
    assert result.status_code==200 and result.json()['attempted']==1 and result.json()['invitations_created']==0
    assert count(db,personalization_attempts)==0 and count(db,invitations)==0
    with db.transaction() as c:
        approved_row=c.execute(select(personalization_authorizations).where(personalization_authorizations.c.id==grant_id)).mappings().one()
    assert approved_row['approved_by']=='chen.yuxuan9@northeastern.edu' and approved_row['approved_at']


def test_exact_replacement_manifest_authorization_is_admin_scoped_and_idempotent(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import personalization_authorizations,personalization_attempts,events
    import outreach_v2.personalization_batch as batch
    ids=[f'replacement-test-{i:02d}' for i in range(50)]
    digest=hashlib.sha256(json.dumps(ids,separators=(',',':')).encode()).hexdigest()
    event_id='replacement-test-manifest-event'
    monkeypatch.setattr(batch,'REPLACEMENT_MANIFEST_SHA256',digest)
    monkeypatch.setattr(batch,'REPLACEMENT_MANIFEST_EVENT_ID',event_id)
    for i,ident in enumerate(ids):
        candidate(db,ident=ident,name=f'Replacement Business {i:02d}',
            website=f'https://replacement-{i:02d}.example',fixture=False,personalization=False)
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id.in_(ids[40:])).values(kind='hotel'))
        c.execute(events.insert().values(id=event_id,entity_id='replacement-test-cohort',
            event='PERSONALIZATION_REPLACEMENT_COHORT_MANIFEST_CREATED',detail=dump({
                'candidate_ids':ids,'candidate_count':50,'manifest_sha256':digest,
                'kind_breakdown':{'company':40,'hotel':10}}),created_at=now()))
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setattr(batch,'launch',lambda _db,_ident:False)
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    preview=TestClient(create_app(db)).get('/api/admin/personalization/replacement-cohort')
    assert preview.status_code==401
    assert count(db,personalization_authorizations)==0
    preview=client.get('/api/admin/personalization/replacement-cohort',headers=headers)
    assert preview.status_code==200 and preview.json()['eligible_count']==50
    assert preview.json()['manifest_sha256']==digest
    assert preview.json()['total_budget_cap_usd']=='2.50'
    body={'candidate_ids_sha256':digest,'eligible_count':50,'confirm_budget':True}
    assert client.post('/api/admin/personalization/replacement-batch/start',json=body).status_code==403
    started=client.post('/api/admin/personalization/replacement-batch/start',headers=headers,json=body)
    assert started.status_code==200 and started.json()['status']=='RUNNING'
    assert started.json()['authorization_status']=='RUNNING'
    assert started.json()['candidate_count']==50 and started.json()['total_budget_cap_usd']=='2.50'
    # A repeat start is idempotent: it reuses the exact persisted grant.
    again=client.post('/api/admin/personalization/replacement-batch/start',headers=headers,json=body)
    assert again.status_code==200 and again.json()['authorization_id']==started.json()['authorization_id']
    assert count(db,personalization_authorizations)==1
    assert count(db,personalization_attempts)==0 and count(db,invitations)==0
    with db.transaction() as c:
        grant=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id==started.json()['authorization_id'])).mappings().one()
        audit=c.execute(select(events.c.event,events.c.detail).where(
            events.c.entity_id==grant['id'])).all()
    assert grant['candidate_ids']==dump(ids) and grant['candidate_ids_sha256']==digest
    assert grant['total_budget_usd']=='2.50' and grant['created_by']=='chen.yuxuan9@northeastern.edu'
    assert grant['approved_by']=='chen.yuxuan9@northeastern.edu' and grant['approved_at']
    assert {row.event for row in audit}>={'PERSONALIZATION_BUDGET_AUTHORIZATION_REQUESTED',
        'PERSONALIZATION_BUDGET_AUTHORIZATION_APPROVED','PERSONALIZATION_BATCH_STARTED'}


def test_one_candidate_grant_rejects_unknown_spend_and_semolina(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import personalization_attempts,personalization_runs,personalization_authorizations
    candidate(db,ident='unknown-spend-pilot',name='Unknown Spend Candidate',fixture=False,personalization=False)
    candidate(db,ident='osm:0049f46cc4ea2f170b9628b0',name='Semolina Kitchen + Bar',fixture=False,personalization=False)
    with db.transaction() as c:
        manifest=['unknown-spend-pilot','osm:0049f46cc4ea2f170b9628b0']+[f'manifest-member-{i:03}' for i in range(98)]
        manifest_hash=hashlib.sha256(json.dumps(manifest,separators=(',',':')).encode()).hexdigest()
        c.execute(personalization_authorizations.insert().values(id='pending-five',candidate_ids=dump(manifest),
            candidate_ids_sha256=manifest_hash,total_budget_usd='5.00',status='PENDING',
            created_by='owner@businessmail.org',created_at=now()))
        c.execute(personalization_runs.insert().values(id='prior-run',started_at=now(),status='ATTENTION_REQUIRED',candidate_limit=1,
            run_budget_usd='0.05',cumulative_budget_usd='0.25',reserved_usd='0.05',actual_cost_usd='0',detail='{}'))
        c.execute(personalization_attempts.insert().values(id='unknown-attempt',candidate_id='unknown-spend-pilot',run_id='prior-run',
            evidence_fingerprint='fp',operation_id='old',model='gpt-5.4-mini-2026-03-17',status='UNKNOWN_SPEND',
            reserved_usd='0.05',created_at=now()))
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    eligible=client.get('/api/admin/personalization/eligible-pilot-candidates').json()['rows']
    assert not eligible
    for ident in ['unknown-spend-pilot','osm:0049f46cc4ea2f170b9628b0']:
        response=client.post('/api/admin/personalization/authorizations',headers=headers,json={
            'candidate_ids':[ident],'total_budget_usd':'0.05'})
        assert response.status_code==422
    assert count(db,personalization_authorizations)==1 and count(db,personalization_attempts)==1
    with db.transaction() as c:
        saved=c.execute(select(personalization_authorizations).where(personalization_authorizations.c.id=='pending-five')).mappings().one()
    assert saved['status']=='PENDING' and saved['total_budget_usd']=='5.00'


def test_gpt_personalization_batch_preview_requires_one_explicit_saved_grant_approval(db,monkeypatch):
    from argon2 import PasswordHasher
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.db import personalization_authorizations,events,personalization_attempts
    import outreach_v2.personalization_batch as batch
    candidate(db,ident='batch-eligible',name='Batch Eligible',fixture=False,personalization=False)
    manifest=['batch-eligible']+[f'batch-member-{i:03}' for i in range(99)]
    digest=hashlib.sha256(json.dumps(manifest,separators=(',',':')).encode()).hexdigest()
    with db.transaction() as c:
        c.execute(personalization_authorizations.insert().values(id='pending-batch',candidate_ids=dump(manifest),
            candidate_ids_sha256=digest,total_budget_usd='5.00',status='PENDING',
            created_by='owner@businessmail.org',created_at=now()))
    monkeypatch.setenv('OUTREACH_ADMIN_PASSWORD_HASH',PasswordHasher().hash('local-only-test-password'))
    monkeypatch.setenv('OUTREACH_COOKIE_SECURE','false')
    monkeypatch.setattr(batch,'launch',lambda _db,_ident:False)
    client=TestClient(create_app(db));login=client.post('/api/auth/login',json={
        'email':'chen.yuxuan9@northeastern.edu','password':'local-only-test-password'})
    headers={'X-CSRF-Token':login.json()['csrf']}
    preview=client.get('/api/admin/personalization/batch',headers=headers)
    assert preview.status_code==200
    data=preview.json()
    assert data['authorization_id']=='pending-batch' and data['authorization_status']=='PENDING'
    assert data['candidate_count']==100 and data['eligible_count']==1
    assert data['estimated_max_cost_usd']=='0.05' and data['total_budget_cap_usd']=='5.00'
    with db.transaction() as c:
        before=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id=='pending-batch')).mappings().one()
    assert before['status']=='PENDING' and before['approved_at'] is None
    stale=client.post('/api/admin/personalization/batch/start',headers=headers,json={
        'authorization_id':'pending-batch','candidate_ids_sha256':digest,'eligible_count':2,'confirm_budget':True})
    assert stale.status_code==422
    with db.transaction() as c:
        still_pending=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id=='pending-batch')).mappings().one()
    assert still_pending['status']=='PENDING' and still_pending['approved_at'] is None
    started=client.post('/api/admin/personalization/batch/start',headers=headers,json={
        'authorization_id':'pending-batch','candidate_ids_sha256':digest,'eligible_count':1,'confirm_budget':True})
    assert started.status_code==200 and started.json()['status']=='RUNNING'
    with db.transaction() as c:
        saved=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id=='pending-batch')).mappings().one()
        audit=c.execute(select(events.c.event).where(events.c.entity_id=='pending-batch')).scalars().all()
    assert saved['status']=='RUNNING' and saved['approved_by']=='chen.yuxuan9@northeastern.edu' and saved['approved_at']
    assert 'PERSONALIZATION_BUDGET_AUTHORIZATION_APPROVED' in audit
    assert 'PERSONALIZATION_BATCH_STARTED' in audit
    assert count(db,personalization_attempts)==0
    paused=client.post('/api/admin/personalization/batch/pending-batch/pause',headers=headers,json={})
    assert paused.status_code==200 and paused.json()['status']=='PAUSED'
    resumed=client.post('/api/admin/personalization/batch/pending-batch/resume',headers=headers,json={})
    assert resumed.status_code==200 and resumed.json()['status']=='RUNNING'
    assert count(db,personalization_attempts)==0
    with db.transaction() as c:
        c.execute(personalization_authorizations.update().where(
            personalization_authorizations.c.id=='pending-batch').values(status='ATTENTION_REQUIRED'))
        c.execute(events.insert().values(id='batch-no-progress',entity_id='pending-batch',
            event='PERSONALIZATION_BATCH_NO_PROGRESS',detail=dump({'blocker':
                'The selected candidates produced no attempt or completion; inspect the durable checkpoint before resuming.',
                'last_batch':{'candidate_ids_sha256':digest,'attempted':0,'completed':0,
                    'budget_stopped':False,'run_id':'zero-attempt'}}),created_at=now()))
    with db.transaction() as c:
        saved=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id=='pending-batch')).mappings().one()
        status=batch.progress(db,saved,manifest)
    assert status['recoverable_no_progress'] is True
    recovered=client.post('/api/admin/personalization/batch/pending-batch/resume',headers=headers,json={})
    assert recovered.status_code==200 and recovered.json()['status']=='RUNNING'
    with db.transaction() as c:
        audit=c.execute(select(events.c.event).where(events.c.entity_id=='pending-batch')).scalars().all()
        saved=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id=='pending-batch')).mappings().one()
    assert saved['status']=='RUNNING' and 'PERSONALIZATION_BATCH_RECOVERED_AFTER_SELECTOR_FIX' in audit
    assert count(db,personalization_attempts)==0


def test_batch_runner_processes_one_bounded_chunk_and_preserves_unknown_spend(db,monkeypatch):
    from datetime import datetime,timedelta,timezone
    from outreach_v2.db import personalization_authorizations,personalization_runs,personalization_attempts
    import outreach_v2.personalization as personalization
    import outreach_v2.personalization_batch as batch
    candidate(db,ident='transient-retry',name='Transient Retry',fixture=False,personalization=False)
    candidate(db,ident='unknown-never',name='Unknown Never',fixture=False,personalization=False)
    manifest=['transient-retry','unknown-never']+[f'batch-member-{i:03}' for i in range(98)]
    digest=hashlib.sha256(json.dumps(manifest,separators=(',',':')).encode()).hexdigest()
    with db.transaction() as c:
        c.execute(personalization_authorizations.insert().values(id='running-batch',candidate_ids=dump(manifest),
            candidate_ids_sha256=digest,total_budget_usd='5.00',status='RUNNING',created_by='admin@businessmail.org',
            approved_by='admin@businessmail.org',approved_at=now(),created_at=now()))
        c.execute(personalization_runs.insert().values(id='batch-history',started_at=now(),status='ATTENTION_REQUIRED',
            candidate_limit=1,run_budget_usd='0.05',cumulative_budget_usd='0.25',reserved_usd='0.05',actual_cost_usd='0',detail='{}'))
        c.execute(personalization_attempts.insert().values(id='unknown-never-attempt',candidate_id='unknown-never',
            run_id='batch-history',evidence_fingerprint='unknown-fp',operation_id='initial',
            model='gpt-5.4-mini-2026-03-17',status='UNKNOWN_SPEND',reserved_usd='0.05',actual_cost_usd='0',
            usage='{}',created_at=now()))
    calls=[]
    def fake_backfill(_db,*,authorized_candidate_ids,**kwargs):
        calls.append(list(authorized_candidate_ids))
        assert authorized_candidate_ids==['transient-retry']
        with db.transaction() as c:
            c.execute(candidates.update().where(candidates.c.id=='transient-retry').values(
                personalization_status='INCOMPLETE',personalization_outcome='TRANSIENT_HTTP',
                personalization_attempts=1,
                personalization_retry_after=(datetime.now(timezone.utc)+timedelta(minutes=15)).isoformat()))
        return {'status':'COMPLETED','attempted':1,'completed':1 if len(calls)>1 else 0,
            'incomplete':0 if len(calls)>1 else 1,'budget_stopped':False,'run_id':f'run-{len(calls)}',
            'actual_cost_usd':'0.01','unresolved_reserved_usd':'0'}
    monkeypatch.setattr(personalization,'backfill',fake_backfill)
    batch._run(db,'running-batch')
    assert len(calls)==1 and calls==[['transient-retry']]
    with db.transaction() as c:
        auth_row=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id=='running-batch')).mappings().one()
        untouched=c.execute(select(candidates).where(candidates.c.id=='unknown-never')).mappings().one()
        unknown=c.execute(select(personalization_attempts).where(
            personalization_attempts.c.id=='unknown-never-attempt')).mappings().one()
    assert auth_row['status']=='RUNNING'
    assert untouched['personalization_status']=='INCOMPLETE'
    assert unknown['status']=='UNKNOWN_SPEND' and unknown['reserved_usd']=='0.05'


def test_batch_retry_window_allows_known_validation_replay_but_not_unknown_or_future_transient(db):
    from outreach_v2.db import personalization_attempts,personalization_runs
    from outreach_v2.personalization_batch import eligibility
    candidate(db,ident='known-replay',name='Known Replay',fixture=False,personalization=False)
    candidate(db,ident='unknown-replay',name='Unknown Replay',fixture=False,personalization=False)
    candidate(db,ident='transient-backoff',name='Transient Backoff',fixture=False,personalization=False)
    future='2099-01-01T00:00:00+00:00'
    with db.transaction() as c:
        for ident,outcome in [('known-replay','PROVIDER_EVIDENCE_REFERENCE_VALIDATION'),
                              ('unknown-replay','PROVIDER_EVIDENCE_REFERENCE_VALIDATION'),
                              ('transient-backoff','TRANSIENT_HTTP')]:
            c.execute(candidates.update().where(candidates.c.id==ident).values(
                personalization_retry_after=future,personalization_outcome=outcome,
                personalization_attempts=1))
        c.execute(personalization_runs.insert().values(id='known-attempt-run',started_at=now(),status='COMPLETED',
            candidate_limit=1,run_budget_usd='0.05',cumulative_budget_usd='5.00',reserved_usd='0.05',
            actual_cost_usd='0.01',detail='{}'))
        common={'run_id':'known-attempt-run','evidence_fingerprint':'evidence-fp','operation_id':'initial',
            'model':'gpt-5.4-mini-2026-03-17','reserved_usd':'0.05','actual_cost_usd':'0.01',
            'provider_response':'{"diagnostic_version":1,"provider_response":{"status":"completed"}}',
            'created_at':now()}
        c.execute(personalization_attempts.insert().values(id='known-attempt',candidate_id='known-replay',
            status='VALIDATION_FAILED',**common))
        c.execute(personalization_attempts.insert().values(id='unknown-attempt',candidate_id='unknown-replay',
            status='UNKNOWN_SPEND',**common))
    manifest=['known-replay','unknown-replay','transient-backoff']+[f'manifest-{i}' for i in range(97)]
    with db.transaction() as c:
        eligible_ids=c.execute(select(candidates.c.id).where(eligibility(manifest))).scalars().all()
    assert eligible_ids==['known-replay']
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id=='known-replay').values(
            personalization_outcome='KNOWN_RESPONSE_REPLAY_REJECTED'))
        after_rejected_replay=c.execute(select(candidates.c.id).where(eligibility(manifest))).scalars().all()
    assert after_rejected_replay==[]


def test_batch_eligibility_includes_legacy_ready_records_without_semantic_version(db):
    from outreach_v2.personalization_batch import eligibility
    ident='legacy-ready-no-gpt-version'
    candidate(db,ident=ident,name='Legacy Ready',fixture=False,personalization=True)
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            personalization_status='READY',personalization_analysis_version=None))
        eligible_ids=c.execute(select(candidates.c.id).where(eligibility([ident]))).scalars().all()
    assert eligible_ids==[ident]


def test_batch_eligibility_includes_legacy_ready_records_with_historical_fail_version(db):
    from outreach_v2.personalization_batch import eligibility
    ident='legacy-ready-historical-fail-version'
    candidate(db,ident=ident,name='Legacy Ready Fail Version',fixture=False,personalization=True)
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            personalization_status='READY',personalization_analysis_version='FAIL'))
        eligible_ids=c.execute(select(candidates.c.id).where(eligibility([ident]))).scalars().all()
    assert eligible_ids==[ident]


def test_batch_retry_override_is_limited_to_no_attempt_v1_recommendation_deferrals(db):
    from outreach_v2.db import personalization_attempts, personalization_runs
    from outreach_v2.personalization_batch import eligibility
    exact='legacy-no-v1-recommendation'
    paid='legacy-no-v1-recommendation-has-attempt'
    other='different-permanent-evidence-error'
    redirect='redirect-no-provider-attempt'
    redirect_attempted='redirect-has-provider-attempt'
    for ident in (exact,paid,other,redirect,redirect_attempted):
        candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    future='2099-01-01T00:00:00+00:00'
    message='No V1 recommendation is supported by this bounded same-site sample; preserve existing data and defer'
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='legacy-deferral-run',started_at=now(),status='COMPLETED',
            candidate_limit=1,run_budget_usd='0.05',cumulative_budget_usd='5.00',reserved_usd='0',
            actual_cost_usd='0',detail='{}'))
        for ident,error in ((exact,message),(paid,message),(other,'A different evidence failure')):
            c.execute(candidates.update().where(candidates.c.id==ident).values(
                personalization_error=error,personalization_outcome='PERMANENT_EVIDENCE',
                personalization_retry_after=future,personalization_attempts=0))
        for ident in (redirect,redirect_attempted):
            c.execute(candidates.update().where(candidates.c.id==ident).values(
                personalization_error='HTTP 301',personalization_outcome='PERMANENT_EVIDENCE',
                personalization_retry_after=future,personalization_attempts=0))
        c.execute(personalization_attempts.insert().values(id='legacy-old-attempt',candidate_id=paid,
            run_id='legacy-deferral-run',evidence_fingerprint='old',operation_id='old-op',
            model='gpt-5.4-mini-2026-03-17',status='VALIDATION_FAILED',reserved_usd='0.05',
            actual_cost_usd='0.01',provider_response='{}',created_at=now()))
        c.execute(personalization_attempts.insert().values(id='redirect-old-attempt',candidate_id=redirect_attempted,
            run_id='legacy-deferral-run',evidence_fingerprint='old',operation_id='old-op',
            model='gpt-5.4-mini-2026-03-17',status='COMPLETED',reserved_usd='0.05',
            actual_cost_usd='0.01',provider_response='{}',created_at=now()))
        manifest=[exact,paid,other,redirect,redirect_attempted]+[f'unused-{i}' for i in range(95)]
        eligible_ids=c.execute(select(candidates.c.id).where(eligibility(manifest))).scalars().all()
    assert set(eligible_ids)=={exact,redirect}


def test_one_time_first_party_evidence_refresh_only_selects_no_attempt_exact_failures(db):
    from outreach_v2.db import events, personalization_attempts, personalization_runs
    from outreach_v2.personalization_batch import eligibility
    from outreach_v2.personalization import _eligible_query
    exact_errors={
        'description':'A grounded business description cannot yet be established from the sampled same-site pages',
        'visible':'No visible first-party business claims were available in the permitted page sample'}
    allowed=list(exact_errors)
    cases=allowed+['attempted','refreshed','different-error','identity','unknown','no-auto']
    for ident in cases:
        candidate(db,ident='refresh-'+ident,name=ident,fixture=False,personalization=False)
    future='2099-01-01T00:00:00+00:00'
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='refresh-run',started_at=now(),status='COMPLETED',
            candidate_limit=5,run_budget_usd='0.25',cumulative_budget_usd='5.00',reserved_usd='0.05',
            actual_cost_usd='0',detail='{}'))
        for ident in allowed:
            c.execute(candidates.update().where(candidates.c.id=='refresh-'+ident).values(
                personalization_outcome='PERMANENT_EVIDENCE',personalization_error=exact_errors[ident],
                personalization_retry_after=future,personalization_attempts=1))
        for ident,error,outcome in (
                ('attempted',exact_errors['description'],'PERMANENT_EVIDENCE'),
                ('refreshed',exact_errors['description'],'PERMANENT_EVIDENCE'),
                ('different-error','Model changed the target business identity','KNOWN_RESPONSE_REPLAY_REJECTED'),
                ('identity','Model changed the target business identity','KNOWN_RESPONSE_REPLAY_REJECTED'),
                ('unknown',exact_errors['visible'],'PERMANENT_EVIDENCE'),
                ('no-auto',exact_errors['description'],'NO_AUTOMATIC_RETRY')):
            c.execute(candidates.update().where(candidates.c.id=='refresh-'+ident).values(
                personalization_outcome=outcome,personalization_error=error,
                personalization_retry_after=future,personalization_attempts=1))
        c.execute(personalization_attempts.insert().values(id='attempt-refresh-attempted',
            candidate_id='refresh-attempted',run_id='refresh-run',evidence_fingerprint='old',
            operation_id='paid-op',model='gpt-5.4-mini-2026-03-17',status='COMPLETED',
            reserved_usd='0.05',actual_cost_usd='0.01',provider_response='{}',created_at=now()))
        c.execute(personalization_attempts.insert().values(id='attempt-refresh-unknown',
            candidate_id='refresh-unknown',run_id='refresh-run',evidence_fingerprint='old',
            operation_id='unknown-op',model='gpt-5.4-mini-2026-03-17',status='UNKNOWN_SPEND',
            reserved_usd='0.05',actual_cost_usd='0',provider_response=None,created_at=now()))
        c.execute(events.insert().values(id='refresh-used-event',entity_id='refresh-refreshed',
            event='PERSONALIZATION_FIRST_PARTY_EVIDENCE_REFRESH_V1',detail='{}',created_at=now()))
        manifest=['refresh-'+ident for ident in cases]+[f'manifest-{i}' for i in range(100-len(cases))]
        selected=c.execute(select(candidates.c.id).where(eligibility(manifest))).scalars().all()
        inner=c.execute(select(candidates.c.id).where(_eligible_query(now(),retry_candidate_ids=[
            'refresh-'+ident for ident in cases]))).scalars().all()
    assert set(selected)=={'refresh-description','refresh-visible'}
    assert set(inner)=={'refresh-description','refresh-visible'}


def test_known_response_replay_rejection_does_not_reenter_batch_without_new_repair(db):
    from outreach_v2.db import personalization_attempts, personalization_runs
    from outreach_v2.personalization_batch import eligibility
    from outreach_v2.personalization import _eligible_query
    allowed='known-local-validation-rejection'
    prior_repair='known-local-validation-prior-repair'
    v2_replay='known-local-validation-v2-replay'
    v3_exhausted='known-local-validation-v3-exhausted'
    v4_terminal='known-local-validation-v4-terminal'
    identity='known-identity-mismatch'
    transient='transient-local-validation-rejection'
    for ident in (allowed,prior_repair,v2_replay,v3_exhausted,v4_terminal,identity,transient):
        candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    future='2099-01-01T00:00:00+00:00'
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='local-replay-run',started_at=now(),status='COMPLETED',
            candidate_limit=1,run_budget_usd='0.05',cumulative_budget_usd='5.00',reserved_usd='0.10',
            actual_cost_usd='0.02',detail='{}'))
        for ident,error,outcome in ((allowed,'No concise, cited first-party service statement is available','KNOWN_RESPONSE_REPLAY_REJECTED'),
                            (prior_repair,'No concise, cited first-party service statement is available','KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR'),
                            (v2_replay,'No concise, cited first-party service statement is available','KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR_V2'),
                            (v3_exhausted,'No concise, cited first-party service statement is available','KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR_V3'),
                            (v4_terminal,'No concise, cited first-party service statement is available','KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR_V4'),
                            (identity,'Model changed the target business identity','KNOWN_RESPONSE_REPLAY_REJECTED'),
                            (transient,'No concise, cited first-party service statement is available','TRANSIENT_HTTP')):
            c.execute(candidates.update().where(candidates.c.id==ident).values(
                personalization_outcome=outcome,personalization_error=error,
                personalization_retry_after=future,personalization_attempts=1))
            c.execute(personalization_attempts.insert().values(id='attempt-'+ident,candidate_id=ident,
                run_id='local-replay-run',evidence_fingerprint='fp',operation_id='op-'+ident,
                model='gpt-5.4-mini-2026-03-17',status='COMPLETED',reserved_usd='0.05',
                actual_cost_usd='0.01',provider_response='{}',created_at=now()))
        manifest=[allowed,prior_repair,v2_replay,v3_exhausted,v4_terminal,identity,transient]+[f'unused-{i}' for i in range(93)]
        eligible_ids=c.execute(select(candidates.c.id).where(eligibility(manifest))).scalars().all()
        inner_ids=c.execute(select(candidates.c.id).where(_eligible_query(
            now(),retry_candidate_ids=manifest))).scalars().all()
    # V3 is exhausted under the current validator contract. Both selector
    # layers admit only candidates that have not already failed that contract.
    assert set(eligible_ids)=={allowed,prior_repair,v2_replay}
    assert set(inner_ids)==set(eligible_ids)


def test_exhausted_offline_replay_reopens_only_for_new_contract_once(db,monkeypatch):
    from outreach_v2.db import personalization_attempts, personalization_runs, events
    from outreach_v2.personalization_batch import eligibility
    from outreach_v2.personalization import _eligible_query
    import outreach_v2.replay_policy as replay_policy
    ident='hot-metal-exhausted-replay'
    candidate(db,ident=ident,name='Hot Metal Transfers',fixture=False,personalization=False)
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='hot-metal-replay-run',started_at=now(),status='COMPLETED',
            candidate_limit=1,run_budget_usd='0.05',cumulative_budget_usd='5.00',reserved_usd='0.01',
            actual_cost_usd='0.01',detail='{}'))
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            personalization_outcome='KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR_V3',
            personalization_error='No concise, cited first-party service statement is available',
            personalization_retry_after='2099-01-01T00:00:00+00:00',personalization_attempts=3))
        c.execute(personalization_attempts.insert().values(id='hot-metal-paid-attempt',candidate_id=ident,
            run_id='hot-metal-replay-run',evidence_fingerprint='saved-evidence-fingerprint',
            operation_id='hot-metal-original-operation',model='gpt-5.4-mini-2026-03-17',status='COMPLETED',
            reserved_usd='0.05',actual_cost_usd='0.01',provider_response='{"raw_response":{}}',created_at=now()))
    manifest=[ident]+[f'hot-metal-unused-{i}' for i in range(99)]

    def selected():
        with db.transaction() as c:
            outer=set(c.execute(select(candidates.c.id).where(eligibility(manifest))).scalars())
            inner=set(c.execute(select(candidates.c.id).where(
                _eligible_query(now(),retry_candidate_ids=manifest))).scalars())
        assert outer==inner
        return outer

    assert selected()==set()

    # An explicit contract ID change is the only way to reopen the legacy V3
    # row; once that contract fails, the durable event prevents another replay.
    monkeypatch.setattr(replay_policy,'OFFLINE_REPLAY_CONTRACT_ID','service-statement-citation-v4')
    assert selected()=={ident}
    with db.transaction() as c:
        c.execute(events.insert().values(id='hot-metal-v4-rejected',entity_id=ident,
            event='PERSONALIZATION_OFFLINE_REPLAY_REJECTED',
            detail='{"evidence_fingerprint":"new-evidence-fingerprint","validator_contract":"service-statement-citation-v4"}',
            created_at=now()))
    assert selected()==set()


def test_backfill_admits_v1_classifier_replay_selected_by_batch_without_unresolved_spend(db):
    from outreach_v2.db import personalization_attempts, personalization_runs
    from outreach_v2.personalization import _eligible_query
    replay='v1-classifier-backfill-replay'
    unresolved='v1-classifier-backfill-unresolved'
    for ident in (replay, unresolved):
        candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='v1-classifier-backfill-run',started_at=now(),
            status='COMPLETED',candidate_limit=2,run_budget_usd='0.10',cumulative_budget_usd='5.00',
            reserved_usd='0.10',actual_cost_usd='0.02',detail='{}'))
        for ident in (replay, unresolved):
            c.execute(candidates.update().where(candidates.c.id==ident).values(
                personalization_outcome='KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR',
                personalization_error='No concise, cited first-party service statement is available',
                personalization_retry_after='2099-01-01T00:00:00+00:00',personalization_attempts=1))
            c.execute(personalization_attempts.insert().values(id='attempt-'+ident,candidate_id=ident,
                run_id='v1-classifier-backfill-run',evidence_fingerprint='prior-fp',operation_id='prior-op-'+ident,
                model='gpt-5.4-mini-2026-03-17',status='COMPLETED',reserved_usd='0.05',
                actual_cost_usd='0.01',provider_response='{"raw_response":{}}',created_at=now()))
        c.execute(personalization_attempts.insert().values(id='unknown-v1-attempt',candidate_id=unresolved,
            run_id='v1-classifier-backfill-run',evidence_fingerprint='unknown-fp',operation_id='unknown-op',
            model='gpt-5.4-mini-2026-03-17',status='UNKNOWN_SPEND',reserved_usd='0.05',
            actual_cost_usd='0',provider_response=None,created_at=now()))
        ids=[replay,unresolved]
        claimed=c.execute(select(candidates.c.id).where(_eligible_query(
            now(),retry_candidate_ids=ids))).scalars().all()
    assert claimed==[replay]


def test_service_classifier_repair_admits_only_known_cost_saved_response(db):
    from outreach_v2.db import personalization_attempts, personalization_runs
    from outreach_v2.personalization_batch import eligibility
    repaired='known-service-classifier-repair'
    unknown='unknown-service-classifier-repair'
    for ident in (repaired,unknown):
        candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='service-repair-run',started_at=now(),status='COMPLETED',
            candidate_limit=2,run_budget_usd='0.10',cumulative_budget_usd='5.00',reserved_usd='0.05',
            actual_cost_usd='0.01',detail='{}'))
        for ident in (repaired,unknown):
            c.execute(candidates.update().where(candidates.c.id==ident).values(
                personalization_status='INCOMPLETE',personalization_analysis_version='FAIL',
                personalization_quality_status='FAIL',personalization_outcome='KNOWN_RESPONSE_REPLAY_REJECTED',
                personalization_error='No concise, cited first-party service statement is available',
                personalization_retry_after='2099-01-01T00:00:00+00:00',personalization_attempts=1))
        c.execute(personalization_attempts.insert().values(id='known-service-attempt',candidate_id=repaired,
            run_id='service-repair-run',evidence_fingerprint='old-fp',operation_id='initial',
            model='gpt-5.4-mini-2026-03-17',status='COMPLETED',reserved_usd='0.05',
            actual_cost_usd='0.01',provider_response='{"preflight":{"prompt_sha256":"known"}}',created_at=now()))
        c.execute(personalization_attempts.insert().values(id='unknown-service-attempt',candidate_id=unknown,
            run_id='service-repair-run',evidence_fingerprint='unknown-fp',operation_id='initial',
            model='gpt-5.4-mini-2026-03-17',status='UNKNOWN_SPEND',reserved_usd='0.05',
            actual_cost_usd='0',provider_response=None,created_at=now()))
        ids=[repaired,unknown]+[f'service-repair-unused-{i}' for i in range(98)]
        selected=c.execute(select(candidates.c.id).where(eligibility(ids))).scalars().all()
    assert selected==[repaired]


def test_cited_business_claim_repairs_restore_only_known_cost_service_and_description_replays(db):
    from outreach_v2.db import personalization_attempts, personalization_runs
    from outreach_v2.personalization_batch import eligibility
    service='known-v3-service-repair'
    description='known-cited-description-repair'
    unresolved='unresolved-v3-service-repair'
    for ident in (service,description,unresolved):
        candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='v3-cited-claim-run',started_at=now(),status='COMPLETED',
            candidate_limit=3,run_budget_usd='0.15',cumulative_budget_usd='5.00',reserved_usd='0.10',
            actual_cost_usd='0.02',detail='{}'))
        failures=(
            (service,'KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR_V3',
             'No concise, cited first-party service statement is available'),
            (description,'KNOWN_RESPONSE_REPLAY_REJECTED',
             'No model-cited, first-party target-business description is available'),
            (unresolved,'KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR_V3',
             'No concise, cited first-party service statement is available'),
        )
        for ident,outcome,error in failures:
            c.execute(candidates.update().where(candidates.c.id==ident).values(
                personalization_status='INCOMPLETE',personalization_analysis_version='FAIL',
                personalization_quality_status='FAIL',personalization_outcome=outcome,
                personalization_error=error,personalization_retry_after='2099-01-01T00:00:00+00:00',
                personalization_attempts=2))
            c.execute(personalization_attempts.insert().values(id='saved-'+ident,candidate_id=ident,
                run_id='v3-cited-claim-run',evidence_fingerprint='saved-fp',operation_id='saved-op-'+ident,
                model='gpt-5.4-mini-2026-03-17',status='COMPLETED',reserved_usd='0.05',
                actual_cost_usd='0.01',provider_response='{"raw_response":{}}',created_at=now()))
        c.execute(personalization_attempts.insert().values(id='unknown-v3-cited-claim',candidate_id=unresolved,
            run_id='v3-cited-claim-run',evidence_fingerprint='unknown-fp',operation_id='unknown-op',
            model='gpt-5.4-mini-2026-03-17',status='UNKNOWN_SPEND',reserved_usd='0.05',
            actual_cost_usd='0',provider_response=None,created_at=now()))
        manifest=[service,description,unresolved]+[f'v3-cited-unused-{i}' for i in range(97)]
        selected=set(c.execute(select(candidates.c.id).where(eligibility(manifest))).scalars())
    # Service V3 is exhausted under the current citation contract; the
    # separate description-citation repair remains eligible once.
    assert selected=={description}


def test_personalization_claim_selection_recovers_explicit_offering_and_cited_description_without_weakening_gates():
    from outreach_v2.personalization import observe
    from outreach_v2.semantic_openai import select_evidence, build_automated_personalization, _direct_offering_fact
    url='https://example.test/'
    name='Hop Farm Brewing Company'
    observed=observe(url,
        '<title>Hop Farm Brewing Company</title><h1>Hop Farm Brewing Company</h1>'
        '<p>Hop Farm Brewing Company is a neighborhood brewery in Pittsburgh.</p>'
        '<p>Our private party packages offer options for small gatherings.</p>',
        '2026-11-12T00:00:00+00:00',name=name)
    selection=select_evidence(observed,company_name=name,website=url)
    description=next(x for x in selection.facts if x['id']=='p0_s0')
    offering=next(x for x in selection.facts if x['id']=='p0_s1')
    assert description['classification']=='TARGET_BUSINESS'
    assert offering['classification']=='TARGET_BUSINESS'  # provenance label is not weakened
    assert _direct_offering_fact(offering,name)
    assert not _direct_offering_fact({**offering,'exact_excerpt':'We are proud of the team and our welcoming community.'},name)
    assert not _direct_offering_fact({**offering,'classification':'CUSTOMER_OR_TESTIMONIAL'},name)
    raw={
        'version':'structured-company-analysis-v1',
        'entity_identity':{'name':name,'website':url,'identity_status':'IDENTIFIED','evidence_ids':['p0_s1']},
        'products_services':[{'summary':'Private party packages for small gatherings.','evidence_ids':['p0_s1'],'attribution':'COMPANY_STATED'}],
        'target_audiences':[],'capabilities_characteristics':[],
        'proposed_claims':[
            {'id':'c1','text':'Hop Farm Brewing Company provides private party packages for small gatherings.','evidence_ids':['p0_s1'],
             'attribution':'COMPANY_STATED','role':'BUSINESS_DESCRIPTION'},
            {'id':'c2','text':'The company offers private party packages for small gatherings.','evidence_ids':['p0_s1'],
             'attribution':'COMPANY_STATED','role':'COMPANY_CHARACTERISTIC'},
            {'id':'c3','text':'Its public descriptions provide a case for examining how AI search connects a local business with its offerings.',
             'evidence_ids':['p0_s0','p0_s1'],'attribution':'ANALYTICAL_INTERPRETATION','role':'RESEARCH_RELEVANCE'},
        ],
        'evidence_limitations':[],'observed_relationships':[],'potential_geo_implications':[],
        'unsupported_or_unresolved_claims':[],'recommendation_decision':'ABSTAIN',
    }
    # The identity references an offering fact, while the BUSINESS_DESCRIPTION
    # claim cites that same fact. Its exact name and website remain mandatory.
    raw['entity_identity']['evidence_ids']=['p0_s1']
    result,_audit=build_automated_personalization(raw,selection,stamp='2026-11-12T00:00:00+00:00')
    assert result['recipient_copy']['business_summary']==raw['proposed_claims'][0]['text']
    assert result['recipient_copy']['distinctive_detail']=='Private party packages for small gatherings.'
    assert result['claim_support']['company_strength']==['p0_s1']


def test_direct_offering_selection_covers_first_party_hospitality_retail_and_service_copy():
    from outreach_v2.semantic_openai import _direct_offering_fact
    examples=(
        ('Hotel 1868','Hotel 1868 describes contemporary accommodations and thoughtful amenities at its hotel.'),
        ('Hop Farm Brewing Company','Our private party packages offer options for small gatherings.'),
        ('Shashlik Uzn1','Our diverse menu features kebabs and Uzbek dishes.'),
        ("Walter's Mirror",'Our services include antique mirror fabrication and resilvering.'),
        ('Nejad Oriental Rugs',"Nejad's collection includes Persian area rugs."),
        ('Field Day','Field Day membership includes private office space and meeting rooms.'),
        ("Mary Pat's Provisions",'Mary Pat’s Provisions serves breakfast and lunch.'),
    )
    for name,text in examples:
        assert _direct_offering_fact({'classification':'TARGET_BUSINESS','text':text,
            'exact_excerpt':text,'source_url':'https://first-party.example/','attribution':'COMPANY_STATED'},name),name


def test_personalization_description_fallback_requires_claim_overlap_with_identity_refs():
    from outreach_v2.semantic_openai import EvidenceSelection, build_automated_personalization
    name='DogLeggs'; url='https://dogleggs.example/'
    facts=(
        {'id':'identity_offer','text':'DogLeggs makes canine support products.','exact_excerpt':'DogLeggs makes canine support products.',
         'source_content':'DogLeggs makes canine support products.','source_url':url,'source_title':'Products','section':'Products',
         'attribution':'COMPANY_STATED','classification':'PRODUCT_OR_SERVICE','assertion_type':'FIRST_PARTY_PAGE_CLAIM','field':''},
    )
    selection=EvidenceSelection(name,url,({'url':url,'type':'products','title':'Products','heading_count':0,'link_count':0,'truncated':False},),
        facts,{'identity_offer':'PRODUCT_OR_SERVICE'},{},{},())
    raw={
        'version':'structured-company-analysis-v1',
        'entity_identity':{'name':name,'website':url,'identity_status':'IDENTIFIED','evidence_ids':['identity_offer']},
        'products_services':[{'summary':'Canine support products.','evidence_ids':['identity_offer'],'attribution':'COMPANY_STATED'}],
        'target_audiences':[],'capabilities_characteristics':[],
        'proposed_claims':[
            {'id':'c1','text':'DogLeggs sells canine support products for pets.','evidence_ids':['identity_offer'],
             'attribution':'COMPANY_STATED','role':'BUSINESS_DESCRIPTION'},
            {'id':'c2','text':'The cited product details let researchers assess how AI search describes the business.',
             'evidence_ids':['identity_offer'],'attribution':'ANALYTICAL_INTERPRETATION','role':'RESEARCH_RELEVANCE'},
        ],
        'evidence_limitations':[],'observed_relationships':[],'potential_geo_implications':[],
        'unsupported_or_unresolved_claims':[],'recommendation_decision':'ABSTAIN',
    }
    result,_=build_automated_personalization(raw,selection,stamp='2026-11-12T00:00:00+00:00')
    assert result['recipient_copy']['business_summary']==raw['proposed_claims'][0]['text']
    assert result['recipient_copy']['support']['business_summary']==['identity_offer']


def test_bounded_runner_releases_local_launch_guard_for_next_scheduler_tick(db,monkeypatch):
    import threading,time
    import outreach_v2.personalization_batch as batch
    runs=[]
    completed=threading.Event()
    def one_tick(_db,ident):
        runs.append(ident)
        completed.set()
    monkeypatch.setattr(batch,'_run_locked',one_tick)
    assert batch.launch(db,'recoverable-runner') is True
    assert completed.wait(2)
    deadline=time.monotonic()+2
    while batch.is_active('recoverable-runner') and time.monotonic()<deadline:
        time.sleep(.01)
    assert batch.is_active('recoverable-runner') is False
    completed.clear()
    assert batch.launch(db,'recoverable-runner') is True
    assert completed.wait(2)
    deadline=time.monotonic()+2
    while batch.is_active('recoverable-runner') and time.monotonic()<deadline:
        time.sleep(.01)
    assert runs==['recoverable-runner','recoverable-runner']
    assert batch.is_active('recoverable-runner') is False


def test_campaign_runner_continues_after_a_failed_candidate_in_bounded_chunks(db,monkeypatch):
    import hashlib,json
    from sqlalchemy import and_
    from outreach_v2.db import personalization_authorizations
    import outreach_v2.personalization as personalization
    import outreach_v2.personalization_batch as batch

    ids=[candidate(db,ident=f'auto-candidate-{i}',name=f'Auto Candidate {i}',
        personalization=False,fixture=False) for i in range(6)]
    digest=hashlib.sha256(json.dumps(ids,separators=(',',':')).encode()).hexdigest()
    with db.transaction() as c:
        c.execute(personalization_authorizations.insert().values(id='auto-continuation',
            candidate_ids=dump(ids),candidate_ids_sha256=digest,total_budget_usd='5.00',
            status='RUNNING',created_by='admin@businessmail.org',approved_by='admin@businessmail.org',
            approved_at=now(),created_at=now()))

    monkeypatch.setattr(batch,'_manifest',lambda _grant,_connection:ids)
    monkeypatch.setattr(batch,'manifest_budget',lambda _ids:batch.MAX_TOTAL_BUDGET_USD)
    monkeypatch.setattr(batch,'eligibility',lambda cohort_ids:
        and_(candidates.c.id.in_(cohort_ids),candidates.c.personalization_analysis_version.is_(None)))
    monkeypatch.setattr(batch,'_retry_wait',lambda _db,_ids:None)
    monkeypatch.setattr(batch,'progress',lambda _db,_grant,_ids:{
        'processed':6,'candidate_count':6,'unresolved_reserved_usd':'0'})

    calls=[]
    def process_chunk(_db,**kwargs):
        chunk=list(kwargs['authorized_candidate_ids']);calls.append(chunk)
        with db.transaction() as c:
            for ident in chunk:
                failed=ident==ids[0]
                c.execute(candidates.update().where(candidates.c.id==ident).values(
                    personalization_analysis_version='semantic-openai-v1',
                    personalization_quality_status='FAIL' if failed else 'PASS',
                    personalization_outcome='SEMANTIC_QUALITY_REJECTED' if failed else 'SEMANTIC_READY'))
        return {'run_id':f'run-{len(calls)}','attempted':len(chunk),'completed':len(chunk),
            'incomplete':0,'status':'COMPLETED','actual_cost_usd':'0.10',
            'unresolved_reserved_usd':'0'}
    monkeypatch.setattr(personalization,'backfill',process_chunk)

    batch._run(db,'auto-continuation')
    with db.transaction() as c:
        grant=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id=='auto-continuation')).mappings().one()
    assert [len(chunk) for chunk in calls]==[5,1]
    assert [ident for chunk in calls for ident in chunk]==ids
    assert grant['status']=='COMPLETED'


def test_batch_runner_schedules_after_offline_replay_chunk(db,monkeypatch):
    from outreach_v2.db import personalization_authorizations,events
    import outreach_v2.personalization as personalization
    import outreach_v2.personalization_batch as batch
    from outreach_v2.replay_policy import OFFLINE_REPLAY_CONTRACT_ID
    candidate(db,ident='stuck-replay',name='Stuck Replay',fixture=False,personalization=False)
    manifest=['stuck-replay']+[f'stuck-member-{i:03}' for i in range(99)]
    digest=hashlib.sha256(json.dumps(manifest,separators=(',',':')).encode()).hexdigest()
    with db.transaction() as c:
        c.execute(personalization_authorizations.insert().values(id='stuck-batch',candidate_ids=dump(manifest),
            candidate_ids_sha256=digest,total_budget_usd='5.00',status='RUNNING',created_by='admin@businessmail.org',
            approved_by='admin@businessmail.org',approved_at=now(),created_at=now()))
    calls=[]
    def no_progress(*_args,**kwargs):
        calls.append(list(kwargs['authorized_candidate_ids']))
        with db.transaction() as c:
            c.execute(candidates.update().where(candidates.c.id=='stuck-replay').values(
                personalization_status='INCOMPLETE',
                personalization_outcome='KNOWN_RESPONSE_REPLAY_REJECTED_AFTER_CLASSIFIER_REPAIR_V3',
                personalization_error='No concise, cited first-party service statement is available',
                personalization_retry_after='2099-01-01T00:00:00+00:00'))
            c.execute(events.insert().values(id='stuck-replay-contract-failure',entity_id='stuck-replay',
                event='PERSONALIZATION_OFFLINE_REPLAY_REJECTED',
                detail=json.dumps({'validator_contract':OFFLINE_REPLAY_CONTRACT_ID,
                    'evidence_fingerprint':'same-evidence','error':'service statement absent'}),created_at=now()))
        return {'run_id':'offline-run','attempted':len(kwargs['authorized_candidate_ids']),'completed':0,
            'incomplete':len(kwargs['authorized_candidate_ids']),'replayed':len(kwargs['authorized_candidate_ids']),
            'actual_cost_usd':'0','unresolved_reserved_usd':'0','status':'COMPLETED'}
    monkeypatch.setattr(personalization,'backfill',no_progress)
    batch._run(db,'stuck-batch')
    with db.transaction() as c:
        grant=c.execute(select(personalization_authorizations).where(
            personalization_authorizations.c.id=='stuck-batch')).mappings().one()
        event_names=c.execute(select(events.c.event).where(events.c.entity_id=='stuck-batch')).scalars().all()
    assert calls==[['stuck-replay']]
    assert grant['status']=='ATTENTION_REQUIRED'
    assert 'PERSONALIZATION_BATCH_HEARTBEAT' in event_names
    assert 'PERSONALIZATION_BATCH_FINISHED' in event_names


def test_inner_retry_selector_matches_narrow_legacy_and_offline_replay_overrides(db):
    from outreach_v2.db import personalization_attempts, personalization_runs
    from outreach_v2.personalization import _eligible_query
    old='inner-legacy-no-recommendation'
    replay='inner-known-response-replay'
    redirect='inner-http-redirect-repair'
    transient='inner-known-cost-service-replay'
    terminal='inner-no-automatic-retry'
    for ident in (old,replay,redirect,transient,terminal):
        candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='inner-narrow-run',started_at=now(),status='COMPLETED',
            candidate_limit=2,run_budget_usd='0.10',cumulative_budget_usd='5.00',reserved_usd='0.05',
            actual_cost_usd='0.01',detail='{}'))
        c.execute(candidates.update().where(candidates.c.id==old).values(
            personalization_error='No V1 recommendation is supported by this bounded same-site sample; preserve existing data and defer',
            personalization_outcome='PERMANENT_EVIDENCE',personalization_retry_after='2099-01-01T00:00:00+00:00'))
        c.execute(candidates.update().where(candidates.c.id==replay).values(
            personalization_error='Model abstained while returning GEO hypotheses; inconsistent response',
            personalization_outcome='KNOWN_RESPONSE_REPLAY_REJECTED',personalization_retry_after='2099-01-01T00:00:00+00:00'))
        c.execute(candidates.update().where(candidates.c.id==redirect).values(
            personalization_error='HTTP 308',personalization_outcome='PERMANENT_EVIDENCE',
            personalization_retry_after='2099-01-01T00:00:00+00:00'))
        c.execute(candidates.update().where(candidates.c.id==transient).values(
            personalization_error='No concise, cited first-party service statement is available',
            personalization_outcome='TRANSIENT_HTTP',personalization_retry_after='2099-01-01T00:00:00+00:00'))
        c.execute(candidates.update().where(candidates.c.id==terminal).values(
            personalization_outcome='NO_AUTOMATIC_RETRY'))
        c.execute(personalization_attempts.insert().values(id='inner-known-response',candidate_id=replay,
            run_id='inner-narrow-run',evidence_fingerprint='fp',operation_id='op',
            model='gpt-5.4-mini-2026-03-17',status='COMPLETED',reserved_usd='0.05',
            actual_cost_usd='0.01',provider_response='{}',created_at=now()))
        c.execute(personalization_attempts.insert().values(id='inner-transient-known-response',candidate_id=transient,
            run_id='inner-narrow-run',evidence_fingerprint='fp2',operation_id='op2',
            model='gpt-5.4-mini-2026-03-17',status='COMPLETED',reserved_usd='0.05',
            actual_cost_usd='0.01',provider_response='{}',created_at=now()))
        selected=c.execute(select(candidates.c.id).where(_eligible_query(
            now(),retry_candidate_ids=[old,replay,redirect,transient,terminal]))).scalars().all()
    # A TRANSIENT_HTTP row follows the ordinary cooldown policy and is not
    # admitted as a saved-response validation replay.
    assert set(selected)=={old,replay,redirect}


def test_changed_evidence_for_a_paid_operation_never_issues_second_provider_call(db,monkeypatch):
    from outreach_v2.db import personalization_attempts,personalization_runs
    from outreach_v2.personalization import backfill
    from test_semantic_openai_adapter import profile
    import outreach_v2.personalization as module
    ident='paid-evidence-changed'
    candidate(db,ident=ident,name='Example Company',website='https://www.example.test/',
        fixture=False,personalization=False)
    for key,value in {
        'OUTREACH_AI_PERSONALIZATION_ENABLED':'true',
        'OUTREACH_AI_PERSONALIZATION_MODEL':'gpt-5.4-mini-2026-03-17',
        'OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD':'0.20',
        'OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD':'0.25',
        'OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD':'0.05',
        'OUTREACH_AI_PERSONALIZATION_MAX_CANDIDATES_PER_RUN':'1',
    }.items(): monkeypatch.setenv(key,value)
    future='2099-01-01T00:00:00+00:00'
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='changed-evidence-run',started_at=now(),status='COMPLETED',
            candidate_limit=1,run_budget_usd='0.05',cumulative_budget_usd='0.25',reserved_usd='0.05',
            actual_cost_usd='0.01',detail='{}'))
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            personalization_outcome='KNOWN_RESPONSE_REPLAY_REJECTED',
            personalization_error='No concise, cited first-party service statement is available',
            personalization_retry_after=future,personalization_attempts=1))
        c.execute(personalization_attempts.insert().values(id='already-paid',candidate_id=ident,
            run_id='changed-evidence-run',evidence_fingerprint='old-fingerprint',operation_id='initial',
            model='gpt-5.4-mini-2026-03-17',status='COMPLETED',reserved_usd='0.05',
            actual_cost_usd='0.01',provider_response='{}',created_at=now()))
    def changed_profile():
        observed=profile()
        observed['evidence_profile']['facts'][0]['statement']+=' New sentence on the first-party site.'
        return observed
    monkeypatch.setattr(module,'_sample',lambda *args,**kwargs:changed_profile())
    class Backend:
        calls=0
        def analyze_once(self,*args,**kwargs):
            self.calls+=1
            raise AssertionError('a candidate with a prior paid operation may not make another provider request')
    backend=Backend()
    result=backfill(db,limit=1,fetcher=lambda _url:None,authorized_candidate_ids=[ident],
        retry_candidate_ids=[ident],backend_factory=lambda:backend,token_count=lambda _text:1000,time_budget_seconds=30)
    with db.transaction() as c:
        row=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().one()
        attempts=c.execute(select(personalization_attempts).where(personalization_attempts.c.candidate_id==ident)).mappings().all()
    assert backend.calls==0 and len(attempts)==1, result
    assert result['skipped_existing_attempt']==1, result
    assert row['personalization_outcome']=='NO_AUTOMATIC_RETRY'
    with db.transaction() as c:
        eligible_ids=c.execute(select(candidates.c.id).where(
            __import__('outreach_v2.personalization_batch',fromlist=['eligibility']).eligibility([ident]))).scalars().all()
    assert ident not in eligible_ids


def test_known_quality_failure_with_saved_paid_response_is_replay_eligible(db):
    from outreach_v2.db import personalization_attempts,personalization_runs
    from outreach_v2.personalization_batch import eligibility
    ident='known-quality-failure'
    candidate(db,ident=ident,name='Known Quality Failure',fixture=False,personalization=False)
    future='2099-01-01T00:00:00+00:00'
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='known-quality-run',started_at=now(),status='COMPLETED',
            candidate_limit=1,run_budget_usd='0.05',cumulative_budget_usd='5.00',reserved_usd='0.05',
            actual_cost_usd='0.01',detail='{}'))
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            personalization_outcome='SEMANTIC_QUALITY_REJECTED',
            personalization_retry_after=future,personalization_attempts=1))
        c.execute(personalization_attempts.insert().values(id='paid-quality-response',
            candidate_id=ident,run_id='known-quality-run',evidence_fingerprint='quality-fp',
            operation_id='paid-operation',model='gpt-5.4-mini-2026-03-17',status='COMPLETED',
            reserved_usd='0.05',actual_cost_usd='0.01',
            provider_response='{"diagnostic_version":1,"provider_response":{"status":"completed"}}',
            created_at=now()))
        eligible_ids=c.execute(select(candidates.c.id).where(eligibility([ident]))).scalars().all()
    assert eligible_ids==[ident]


def test_inner_claim_selector_allows_known_cost_quality_response_replay(db):
    from outreach_v2.db import personalization_attempts,personalization_runs
    from outreach_v2.personalization import _eligible_query
    ident='inner-known-quality-replay'
    candidate(db,ident=ident,name='Inner Known Quality Replay',fixture=False,personalization=False)
    future='2099-01-01T00:00:00+00:00'
    with db.transaction() as c:
        c.execute(personalization_runs.insert().values(id='inner-quality-run',started_at=now(),status='COMPLETED',
            candidate_limit=1,run_budget_usd='0.05',cumulative_budget_usd='5.00',reserved_usd='0.05',
            actual_cost_usd='0.01',detail='{}'))
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            personalization_analysis_version='semantic-openai-v1',personalization_quality_status='FAIL',
            personalization_outcome='SEMANTIC_QUALITY_REJECTED',personalization_retry_after=future,
            personalization_attempts=1))
        c.execute(personalization_attempts.insert().values(id='inner-paid-quality-response',
            candidate_id=ident,run_id='inner-quality-run',evidence_fingerprint='inner-quality-fp',
            operation_id='inner-paid-operation',model='gpt-5.4-mini-2026-03-17',status='COMPLETED',
            reserved_usd='0.05',actual_cost_usd='0.01',
            provider_response='{"diagnostic_version":1,"provider_response":{"status":"completed"}}',
            created_at=now()))
        eligible_ids=c.execute(select(candidates.c.id).where(_eligible_query(
            now(),selected_ids=[ident],retry_candidate_ids=[ident]))).scalars().all()
    assert eligible_ids==[ident]


def test_inner_claim_selector_accepts_legacy_ready_only_when_in_authorized_batch_slice(db):
    from outreach_v2.personalization import _eligible_query
    ident='inner-legacy-ready-batch-slice'
    outside='inner-legacy-ready-outside-slice'
    candidate(db,ident=ident,name='Inner Legacy Ready',fixture=False,personalization=True)
    candidate(db,ident=outside,name='Outside Batch Slice',fixture=False,personalization=True)
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id.in_([ident,outside])).values(
            personalization_status='READY',personalization_analysis_version='FAIL'))
        selected=c.execute(select(candidates.c.id).where(_eligible_query(
            now(),retry_candidate_ids=[ident]))).scalars().all()
    assert selected==[ident]


def test_shared_public_evidence_contact_gate_applies_to_paid_personalization_selectors(db):
    from outreach_v2.db import contacts as contact_table
    from outreach_v2.personalization_batch import eligibility
    from outreach_v2.personalization import _eligible_query
    valid='contact-gate-valid'
    multiple='contact-gate-multiple'
    pending='contact-gate-pending'
    unknown='contact-gate-unknown'
    future='contact-gate-future-verified'
    missing='contact-gate-missing'
    invalid='contact-gate-invalid'
    rejected='contact-gate-rejected'
    contact_suppressed='contact-gate-suppressed'
    for ident in (valid,multiple,pending,unknown,future,missing,invalid,rejected,contact_suppressed):
        candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    with db.transaction() as c:
        c.execute(contact_table.insert().values(id='second-contact-multiple',candidate_id=multiple,
            kind='EMAIL',email='second@geo-ai-resume.vercel.app',source_url='https://geo-ai-resume.vercel.app/contact',
            evidence='For general business inquiries, contact second@geo-ai-resume.vercel.app',
            verification='VERIFIED',purpose='general business',suppressed=False,verified_at=now()))
        c.execute(contact_table.update().where(contact_table.c.candidate_id==pending).values(
            verification='PENDING',verified_at=None))
        c.execute(contact_table.update().where(contact_table.c.candidate_id==unknown).values(
            verification='UNKNOWN',verified_at=None))
        c.execute(contact_table.update().where(contact_table.c.candidate_id==future).values(
            verified_at='2025-01-01T00:00:00+00:00'))
        c.execute(contact_table.delete().where(contact_table.c.candidate_id==missing))
        c.execute(contact_table.update().where(contact_table.c.candidate_id==invalid).values(
            verification='INVALID'))
        c.execute(contact_table.update().where(contact_table.c.candidate_id==rejected).values(
            verification='REJECTED'))
        c.execute(contact_table.update().where(contact_table.c.candidate_id==contact_suppressed).values(
            verification='UNKNOWN',suppressed=True))
        ids=[valid,multiple,pending,unknown,future,missing,invalid,rejected,contact_suppressed]
        batch_selected=set(c.execute(select(candidates.c.id).where(eligibility(ids))).scalars())
        direct_selected=set(c.execute(select(candidates.c.id).where(_eligible_query(
            now(),retry_candidate_ids=ids))).scalars())
        from sqlalchemy import exists
        from outreach_v2.service import invitation_contacts, email_contacts, authorized_contact_emails
        invitation_selected=set(c.execute(select(candidates.c.id).where(
            exists(select(contact_table.c.id).where(invitation_contacts())))).scalars())
        shared_selected=set(c.execute(select(candidates.c.id).where(
            exists(select(contact_table.c.id).where(email_contacts())))).scalars())
        recipient_options={}
        for row in c.execute(select(candidates).where(candidates.c.id.in_(ids))).mappings():
            contact_rows=c.execute(select(contact_table).where(contact_table.c.candidate_id==row['id'])).mappings().all()
            recipient_options[row['id']]=authorized_contact_emails(c,dict(row),contact_rows=contact_rows,suppressed_emails=set())
    assert batch_selected=={valid,multiple,pending,unknown,future}
    assert direct_selected==batch_selected
    assert invitation_selected==batch_selected
    assert shared_selected==batch_selected
    assert {ident for ident,options in recipient_options.items() if options}==batch_selected
    assert len(recipient_options[multiple])==2


def test_schema_org_contact_email_is_shared_eligibility_for_bank_and_blank_purpose(db):
    from sqlalchemy import exists
    from outreach_v2.db import contacts as contact_table
    from outreach_v2.personalization_batch import eligibility
    from outreach_v2.personalization import _eligible_query
    from outreach_v2.service import (invitation_contacts,email_contacts,authorized_contact_emails,
        contact_readiness_counts)
    bank='bank-schema-org-marketing-purpose'
    blank='bank-schema-org-blank-purpose'
    restricted='bank-schema-org-restricted-address'
    url_value='bank-schema-org-url-not-email'
    for ident,email,name in (
        (bank,'informationemail@1stsummit.bank','1ST SUMMIT BANK'),
        (blank,'office@structured-example.org','Structured Example'),
        (restricted,'support@structured-example.org','Restricted Example'),
        (url_value,'unused@url-example.org','URL Value Example'),
    ):
        candidate(db,ident=ident,email=email,website='https://'+email.split('@')[1],name=name,
            fixture=False,personalization=False)
    evidence_by_id={
        bank:('{"@type": "Organization", "name": "1st Summit Bank", '
              '"description": "Experience the Difference", "url": '
              '"https://www.1stsummit.bank/", "email": "informationemail@1stsummit.bank"}'),
        blank:('{"url":"https://structured-example.org/",'
               '"email":"office@structured-example.org","telephone":"000-000-0000",'
               '"sameAs":[],"@context":"http://schema.org","@type":"Organization"}'),
        restricted:('{"@type":"Organization","email":"support@structured-example.org"}'),
        url_value:('{"@type":"Organization","email":"https://url-example.org/contact"}'),
    }
    with db.transaction() as c:
        for ident in (bank,blank,restricted):
            c.execute(contact_table.update().where(contact_table.c.candidate_id==ident).values(
                source_url='https://www.'+('1stsummit.bank' if ident==bank else 'structured-example.org')+'/contact-us/',
                evidence=evidence_by_id[ident],verification='UNKNOWN',verified_at=None,
                purpose='Experience the Difference' if ident==bank else None))
        c.execute(contact_table.update().where(contact_table.c.candidate_id==url_value).values(
            email='https://url-example.org/contact',source_url='https://www.url-example.org/contact',
            evidence=evidence_by_id[url_value],verification='UNKNOWN',verified_at=None,purpose=None))
        ids=[bank,blank,restricted,url_value]
        batch_selected=set(c.execute(select(candidates.c.id).where(eligibility(ids))).scalars())
        direct_selected=set(c.execute(select(candidates.c.id).where(_eligible_query(
            now(),retry_candidate_ids=ids))).scalars())
        invitation_selected=set(c.execute(select(candidates.c.id).where(
            exists(select(contact_table.c.id).where(invitation_contacts())))).scalars())
        email_selected=set(c.execute(select(candidates.c.id).where(
            exists(select(contact_table.c.id).where(email_contacts())))).scalars())
        options={}
        for row in c.execute(select(candidates).where(candidates.c.id.in_(ids))).mappings():
            rows=c.execute(select(contact_table).where(contact_table.c.candidate_id==row['id'])).mappings().all()
            options[row['id']]=authorized_contact_emails(c,dict(row),contact_rows=rows,suppressed_emails=set())
    assert (batch_selected,direct_selected,invitation_selected,email_selected)==(
        {bank,blank},{bank,blank},{bank,blank},{bank,blank})
    assert {ident for ident,value in options.items() if value}=={bank,blank}
    assert options[bank]=={'informationemail@1stsummit.bank'}
    assert options[blank]=={'office@structured-example.org'}
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id.in_(ids)).values(
            personalization_quality_status='PASS',personalization_analysis_version='semantic-openai-v1',
            personalization_version=1))
    listed=list_candidates(db,{'primary_status':'PENDING'})
    listed_by_id={row['id']:row for row in listed['rows'] if row['id'] in ids}
    readiness={ident:row['contact_readiness'] for ident,row in listed_by_id.items()}
    assert listed_by_id[bank]['primary_status']=='PENDING' and listed_by_id[bank]['eligible'] is True
    assert listed_by_id[blank]['primary_status']=='PENDING' and listed_by_id[blank]['eligible'] is True
    assert readiness[bank]=='READY' and readiness[blank]=='READY'
    assert readiness.get(restricted)!='READY' and readiness.get(url_value)!='READY'
    counts=contact_readiness_counts(db)
    assert counts['eligible_for_invitation_drafting']==2
    assert counts['no_eligible_contact']==2


def test_schema_org_python_and_sql_predicates_agree_on_route_restriction_and_suppression(db):
    from sqlalchemy import exists
    from outreach_v2.db import contacts as contact_table, suppressions as suppression_table
    from outreach_v2.service import contact_is_authorized, invitation_contacts
    cases={
        'schema-marketing':('informationemail@structured-example.org','https://structured-example.org','https://www.structured-example.org/contact-us/',
            '{"@type":"Organization","description":"Experience the Difference","email":"informationemail@structured-example.org"}',
            'Experience the Difference',False),
        'legacy-kind-contact-and-directions':('info@1620winery.com','https://1620winery.com','https://1620winery.com/contact-and-directions/',
            '55 Cordage Park Circle, Plymouth MA info@1620winery.com',
            '55 Cordage Park Circle, Plymouth MA info@1620winery.com',False),
        'schema-blank':('office@blank-example.org','https://blank-example.org','https://www.blank-example.org/contact/',
            '{"email":"office@blank-example.org","sameAs":[],"@context":"http://schema.org","@type":"Organization"}',None,False),
        'schema-homepage-only':('info@homepage-example.org','https://homepage-example.org','https://www.homepage-example.org/',
            '{"@type":"Organization","email":"info@homepage-example.org"}',None,False),
        'schema-offsite':('office@offsite-example.org','https://offsite-example.org','https://unrelated.example/contact-us/',
            '{"@type":"Organization","email":"office@offsite-example.org"}',None,False),
        'schema-restricted-local':('support@restricted-example.org','https://restricted-example.org','https://www.restricted-example.org/contact-us/',
            '{"@type":"Organization","email":"support@restricted-example.org"}',None,False),
        'schema-restricted-context':('office@restricted-context.example.org','https://restricted-context.example.org','https://www.restricted-context.example.org/contact-us/',
            '{"@type":"Organization","description":"For customer support, email office@restricted-context.example.org",'
            '"email":"office@restricted-context.example.org"}',None,False),
        'schema-suppressed':('office@suppressed-example.org','https://suppressed-example.org','https://www.suppressed-example.org/contact-us/',
            '{"@type":"Organization","email":"office@suppressed-example.org"}',None,True),
        'schema-invalid-url':('https://www.invalid-email.example/contact/','https://invalid-email.example','https://www.invalid-email.example/contact/',
            '{"@type":"Organization","email":"https://www.invalid-email.example/contact/"}',None,False),
    }
    for ident,(email,website,_source,_evidence,_purpose,_suppressed) in cases.items():
        candidate(db,ident=ident,email=email,website=website,name=ident,fixture=False,personalization=False)
    with db.transaction() as c:
        for ident,(email,_website,source,evidence,purpose,suppressed) in cases.items():
            c.execute(contact_table.update().where(contact_table.c.candidate_id==ident).values(
                source_url=source,evidence=evidence,purpose=purpose,verification='UNKNOWN',
                verified_at=None,suppressed=False,
                kind='GENERAL_BUSINESS_EMAIL' if ident=='legacy-kind-contact-and-directions' else 'EMAIL'))
            if suppressed:
                c.execute(suppression_table.insert().values(email=email,reason='test suppression',recorded_at=now()))
        rows={row['id']:dict(row) for row in c.execute(select(candidates).where(
            candidates.c.id.in_(cases))).mappings()}
        contacts_by_id={ident:dict(c.execute(select(contact_table).where(
            contact_table.c.candidate_id==ident)).mappings().one()) for ident in cases}
        suppressed_emails={email for email,_website,_source,_evidence,_purpose,suppressed in cases.values() if suppressed}
        python_selected={ident for ident in cases if contact_is_authorized(rows[ident],contacts_by_id[ident],
            suppressed=contacts_by_id[ident]['email'] in suppressed_emails)}
        sql_selected=set(c.execute(select(candidates.c.id).where(
            candidates.c.id.in_(cases),exists(select(contact_table.c.id).where(invitation_contacts())))).scalars())
    assert python_selected==sql_selected=={'schema-marketing','legacy-kind-contact-and-directions','schema-blank'}


def test_contact_and_directions_generic_address_requires_exact_publication_and_no_restriction(db):
    from outreach_v2.service import contact_is_authorized
    from outreach_v2.contact_purpose import classify_public_contact_purpose,GENERAL_LABEL,UNCLASSIFIED_LABEL,SPECIFIC_LABEL
    email='info@1620winery.com';source='https://1620winery.com/contact-and-directions/'
    assert classify_public_contact_purpose(email,'55 Cordage Park Circle, Plymouth MA '+email,
        '55 Cordage Park Circle, Plymouth MA '+email,source)==GENERAL_LABEL
    assert classify_public_contact_purpose(email,'55 Cordage Park Circle','55 Cordage Park Circle',source)==UNCLASSIFIED_LABEL
    restricted='55 Cordage Park Circle '+email+' For event reservations only.'
    assert classify_public_contact_purpose(email,restricted,restricted,source)==SPECIFIC_LABEL
    ident='1620-win-bar-regression'
    candidate(db,ident,email,'https://1620winery.com','1620 Winery Wine Bar',fixture=False,personalization=True)
    with db.transaction() as c:
        c.execute(contacts.update().where(contacts.c.candidate_id==ident).values(
            kind='GENERAL_BUSINESS_EMAIL',verification='PENDING',verified_at=None,
            purpose='55 Cordage Park Circle, Plymouth MA '+email,source_url=source,
            evidence='55 Cordage Park Circle, Plymouth MA '+email,suppressed=False))
        row=dict(c.execute(select(candidates).where(candidates.c.id==ident)).mappings().one())
        contact=dict(c.execute(select(contacts).where(contacts.c.candidate_id==ident)).mappings().one())
        assert contact_is_authorized(row,contact)
        from sqlalchemy import exists
        from outreach_v2.service import invitation_contacts
        assert c.scalar(select(func.count()).select_from(candidates).where(
            candidates.c.id==ident,exists(select(contacts.c.id).where(invitation_contacts()))))==1


def test_contact_readiness_is_independent_of_existing_exported_or_discarded_invitation(db):
    ident='contact-readiness-invitation-independent'
    candidate(db,ident,email='info@lifecycle-contact.org',website='https://lifecycle-contact.org',
        name='Lifecycle Contact',fixture=False,personalization=True)
    generated=invite(db,[ident],'contact-readiness-lifecycle-invitation')
    with db.transaction() as c:
        c.execute(batches.update().where(batches.c.id==generated['id']).values(
            exported_at=now(),discarded_at=now(),discarded_by='unit-test-admin'))
        row=next(item for item in list_candidates(db,{'q':'Lifecycle Contact'})['rows'] if item['id']==ident)
    assert row['primary_status']=='PENDING'
    assert row['contact_readiness']=='READY'
    assert row['invitation_record_exists'] is True
    assert row['eligible'] is True  # an unsent archived draft does not block regeneration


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
                send_status='EXPORTED',exported_at=now()))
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


def test_v16_migration_removes_legacy_candidate_unique_constraint_and_preserves_invitation(db):
    ident='regen-migration-preserve'
    candidate(db,ident,email='preserve@regen.org',website='https://regen-preserve.org',name='Migration Preserve')
    original=invite(db,[ident],'regen-migration-original-request')
    original_inv=next(row for row in invitation_rows(db) if row['batch_id']==original['id'])
    column_names=[column.name for column in invitations.c]
    quoted=', '.join(f'"{name}"' for name in column_names)
    with db.engine.connect() as c:
        c.exec_driver_sql('PRAGMA foreign_keys=OFF');c.commit()
        c.exec_driver_sql('PRAGMA legacy_alter_table=ON');c.commit()
        with c.begin():
            c.exec_driver_sql('''CREATE TABLE invitations_legacy_unique (
                id VARCHAR NOT NULL PRIMARY KEY,
                candidate_id VARCHAR NOT NULL UNIQUE REFERENCES candidates(id),
                batch_id VARCHAR NOT NULL REFERENCES batches(id),
                reference VARCHAR NOT NULL UNIQUE, recipient VARCHAR NOT NULL,
                website TEXT NOT NULL, company_name TEXT NOT NULL, subject TEXT, body TEXT,
                form_url TEXT, template_version TEXT, questionnaire_id TEXT, personalization TEXT,
                generated_at TEXT, exported_at TEXT, send_status TEXT, consent_status TEXT,
                authority TEXT, researcher_name TEXT, university_affiliation TEXT, reply_to TEXT,
                sender_email TEXT, sender_name TEXT, manual_sent_at TEXT, manual_sent_by TEXT,
                manual_send_note TEXT, manual_send_corrected_at TEXT, manual_send_corrected_by TEXT,
                provider_message_id TEXT)''')
            c.exec_driver_sql(f'INSERT INTO invitations_legacy_unique ({quoted}) SELECT {quoted} FROM invitations')
            c.exec_driver_sql('DROP TABLE invitations')
            c.exec_driver_sql('ALTER TABLE invitations_legacy_unique RENAME TO invitations')
            c.exec_driver_sql('DELETE FROM schema_migrations WHERE version=16')
        c.exec_driver_sql('PRAGMA legacy_alter_table=OFF');c.commit()
        c.exec_driver_sql('PRAGMA foreign_keys=ON');c.commit()
    db.initialize()
    with db.engine.connect() as c:
        assert c.exec_driver_sql('SELECT id FROM invitations').scalar_one()==original_inv['id']
        assert c.exec_driver_sql('PRAGMA foreign_key_check').all()==[]
        indexes=c.exec_driver_sql("PRAGMA index_list('invitations')").all()
        assert any(row[1]=='ix_invitations_candidate_id' and row[2]==0 for row in indexes)
        assert all(not (row[2] and any(col[2]=='candidate_id' for col in c.exec_driver_sql(
            f'PRAGMA index_info("{row[1]}")'))) for row in indexes)
    preview=preview_generation(db,{'ids':[ident]})
    second=generate(db,{'ids':[ident],'preview_sha256':preview['preview_sha256']},'regen-migration-second-request')
    assert second['id']!=original['id']
    assert len([row for row in invitation_rows(db) if row['candidate_id']==ident])==2


def invitation_rows(db):
    with db.transaction() as c:
        return [dict(row) for row in c.execute(select(invitations)).mappings()]


def test_dashboard_contact_readiness_uses_shared_gate_not_verified_status(db):
    from outreach_v2.service import contact_readiness_counts
    ident='dashboard-unknown-public-email'
    candidate(db,ident=ident,name='Dashboard Unknown Public Email',fixture=False,personalization=True)
    with db.transaction() as c:
        c.execute(contacts.update().where(contacts.c.candidate_id==ident).values(
            verification='UNKNOWN',verified_at=None))
    listed=list_candidates(db,{'primary_status':'PENDING'})
    row=next(item for item in listed['rows'] if item['id']==ident)
    counts=contact_readiness_counts(db)
    assert row['primary_status']=='PENDING' and row['eligible'] is True
    assert row['contact_readiness']=='READY'
    assert counts['eligible_for_invitation_drafting']==1 and counts['no_eligible_contact']==0
    assert 'contact_verified' not in counts and 'contact_pending_verification' not in counts


def test_backfill_skips_contact_ineligible_candidate_without_provider_call(db,monkeypatch):
    from outreach_v2.db import contacts as contact_table
    from outreach_v2.personalization import backfill
    ident='contact-gate-no-paid-call'
    candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    with db.transaction() as c:c.execute(contact_table.delete().where(contact_table.c.candidate_id==ident))
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_RUN_BUDGET_USD','0.05')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_CUMULATIVE_BUDGET_USD','5.00')
    monkeypatch.setenv('OUTREACH_AI_PERSONALIZATION_MAX_COST_PER_CANDIDATE_USD','0.05')
    class Backend:
        def analyze_once(self,*args,**kwargs):raise AssertionError('contact-ineligible candidate reached provider')
    result=backfill(db,limit=1,authorized_candidate_ids=[ident],backend_factory=Backend)
    assert result['attempted']==0 and result.get('completed',0)==0
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(personalization_attempts).where(
            personalization_attempts.c.candidate_id==ident))==0


def test_bounded_contact_recovery_rechecks_saved_evidence_and_preserves_history(db):
    from outreach_v2.db import events as event_table
    from outreach_v2.service import contact_readiness_counts,recover_saved_first_party_contacts
    ident='stored-contact-recovery'
    candidate(db,ident=ident,name=ident,fixture=False,personalization=True)
    with db.transaction() as c:
        contact=c.execute(select(contacts).where(contacts.c.candidate_id==ident)).mappings().one()
        c.execute(contacts.update().where(contacts.c.id==contact['id']).values(
            verification='UNKNOWN',verified_at=None,source_ref='source_row:'+('a'*64),source_checksum='b'*64,
            raw=dump({'legacy':'preserved'})))
    page='https://geo-ai-resume.vercel.app/contact'
    html='<main>For general business inquiries, contact yuxuan.chen.1031@outlook.com</main>'
    calls=[]
    def fetch(url):calls.append(url);return page,html,False
    result=recover_saved_first_party_contacts(db,limit=1,fetcher=fetch)
    assert result['recovered']==1 and result['pending']==0
    assert calls==['https://geo-ai-resume.vercel.app']
    with db.transaction() as c:
        updated=c.execute(select(contacts).where(contacts.c.candidate_id==ident)).mappings().one()
        event=c.execute(select(event_table).where(event_table.c.entity_id==ident,
            event_table.c.event=='FIRST_PARTY_CONTACT_RECOVERED')).mappings().one()
    raw=json.loads(updated['raw'])
    assert updated['verification']=='VERIFIED' and updated['source_checksum']==hashlib.sha256(html.encode()).hexdigest()
    assert raw['legacy']=='preserved' and raw['contact_reverification_history'][0]['prior_source_checksum']=='b'*64
    assert event['detail'] and 'email_sha256' in event['detail']
    counts=contact_readiness_counts(db)
    assert counts['scope_count']==1 and counts['eligible_for_invitation_drafting']==1
    assert counts['no_eligible_contact']==0


def test_contact_recovery_never_marks_unavailable_page_verified(db):
    from outreach_v2.service import recover_saved_first_party_contacts
    ident='stored-contact-page-unavailable'
    candidate(db,ident=ident,name=ident,fixture=False,personalization=True)
    with db.transaction() as c:
        c.execute(contacts.update().where(contacts.c.candidate_id==ident).values(
            verification='UNKNOWN',verified_at=None,source_ref='source_row:'+('c'*64),source_checksum='d'*64))
    def unavailable(_url):raise ValueError('Website robots policy could not be checked')
    result=recover_saved_first_party_contacts(db,limit=1,fetcher=unavailable)
    assert result['recovered']==0 and result['pending']==1
    with db.transaction() as c:
        saved=c.execute(select(contacts).where(contacts.c.candidate_id==ident)).mappings().one()
    assert saved['verification']=='UNKNOWN' and saved['verified_at'] is None


def test_contact_deferral_is_audited_once_without_changing_manifest_membership(db):
    from outreach_v2.db import events as event_table
    from outreach_v2.personalization_batch import _record_contact_deferrals
    ident='contact-deferred-member'
    candidate(db,ident=ident,name=ident,fixture=False,personalization=False)
    with db.transaction() as c:c.execute(contacts.delete().where(contacts.c.candidate_id==ident))
    before_count=count(db,candidates)
    _record_contact_deferrals(db,'contact-deferred-auth',[ident])
    _record_contact_deferrals(db,'contact-deferred-auth',[ident])
    with db.transaction() as c:
        saved=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().one()
        events_for_candidate=c.execute(select(event_table).where(event_table.c.id==
            f'contact-deferred:contact-deferred-auth:{ident}')).mappings().all()
    assert count(db,candidates)==before_count and saved['personalization_analysis_version'] is None
    assert len(events_for_candidate)==1
    assert json.loads(events_for_candidate[0]['detail'])=={
        'authorization_id':'contact-deferred-auth','paid_personalization_started':False,
        'reason':'CONTACT_MISSING','manifest_membership_preserved':True}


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
        assert invitation['exported_at'] is None
    client, headers = _invitation_api_client(db, monkeypatch)
    pending = client.get('/api/batches?page=1&page_size=20').json()
    pending_batch = next(row for row in pending['rows'] if row['id'] == batch['id'])
    assert pending_batch['pilot_review_status'] == 'PENDING_REVIEW'
    assert pending_batch['download_available'] is False
    blocked = client.get(f"/api/batches/{batch['id']}/download")
    assert blocked.status_code == 403
    with db.transaction() as c:
        assert c.scalar(select(batches.c.download_count).where(batches.c.id == batch['id'])) == 0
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
        assert saved_batch['download_count'] == 1 and saved_batch['first_downloaded_at']
        assert saved_batch['last_downloaded_by']=='chen.yuxuan9@northeastern.edu'
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id == batch['id'],
            events.c.event == 'INVITATION_PACKAGE_DOWNLOADED')) == 1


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


def _seed_batch_listing_data(db, sizes, prefix='compact-ui'):
    """Insert lightweight local-only rows for batch sizes 1, 5, 15, and 156."""
    result=[];stamp=now()
    with db.transaction() as c:
        for batch_index,size in enumerate(sizes):
            batch_id=f'{prefix}-batch-{batch_index}'
            c.execute(batches.insert().values(id=batch_id,request_key=f'{prefix}-request-{batch_index}',
                selection_hash=f'{prefix}-selection-{batch_index}',created_at=stamp,package=b'local-test-package',
                pilot_review_status='APPROVED' if batch_index==0 else 'PENDING_REVIEW',excluded='[]'))
            ids=[]
            for item_index in range(size):
                ident=f'{prefix}-candidate-{batch_index}-{item_index}'
                invitation_id=f'{prefix}-invitation-{batch_index}-{item_index}'
                ids.append(invitation_id)
                c.execute(candidates.insert().values(id=ident,kind='company',name=f'Local Company {batch_index}-{item_index}',
                    website=f'https://company-{batch_index}-{item_index}.example',domain='example',created_at=stamp,updated_at=stamp,
                    personalization=dump({'recipient_copy':{'business_summary':'Local fixture summary',
                        'distinctive_detail':'Local fixture detail','research_relevance':'Local fixture relevance'}}),
                    personalization_quality_status='PASS',personalization_quality_errors='[]'))
                c.execute(invitations.insert().values(id=invitation_id,candidate_id=ident,batch_id=batch_id,
                    reference=f'{prefix}-reference-{batch_index}-{item_index}',recipient=f'contact{batch_index}-{item_index}@example.test',
                    website=f'https://company-{batch_index}-{item_index}.example',company_name=f'Local Company {batch_index}-{item_index}',
                    subject=f'Local subject {item_index}',body=f'Local full email body {item_index}',
                    personalization=dump({'recipient_copy':{'business_summary':'Local fixture summary',
                        'distinctive_detail':'Local fixture detail','research_relevance':'Local fixture relevance'}}),
                    generated_at=stamp,send_status='DRAFT_GENERATED',sender_email='chen.yuxuan9@northeastern.edu'))
            result.append((batch_id,size,ids))
    return result


def test_compact_batch_api_paginates_1_5_15_156_and_defers_email_content(db,monkeypatch):
    from time import perf_counter
    from sqlalchemy import event
    monkeypatch.setenv('OUTREACH_VERIFIED_INVITATION_SENDERS','chen.yuxuan9@northeastern.edu')
    seeded=_seed_batch_listing_data(db,[1,5,15,156])
    client,headers=_invitation_api_client(db,monkeypatch)
    statements=[]
    def capture(_conn,_cursor,statement,_params,_context,_executemany):statements.append(statement)
    event.listen(db.engine,'before_cursor_execute',capture)
    started=perf_counter()
    try:listing=client.get('/api/batches?page=1&page_size=20')
    finally:
        elapsed=(perf_counter()-started)*1000
        event.remove(db.engine,'before_cursor_execute',capture)
    assert listing.status_code==200
    payload=listing.json();assert payload['total']==4 and payload['has_more'] is False
    by_id={row['id']:row for row in payload['rows']}
    assert {row['invitation_count'] for row in by_id.values()}=={1,5,15,156}
    assert all('package' not in row and 'excluded' not in row and 'body' not in row for row in payload['rows'])
    assert len(statements)<=6
    print(f'compact batch summary: {len(statements)} SQL statements, {elapsed:.1f} ms, 4 batch rows')

    large=next(batch_id for batch_id,size,_ in seeded if size==156)
    first=client.get(f'/api/batches/{large}/invitations?page=1&page_size=50').json()
    fourth=client.get(f'/api/batches/{large}/invitations?page=4&page_size=50').json()
    assert len(first['rows'])==50 and first['has_more'] is True and first['total']==156
    assert len(fourth['rows'])==6 and fourth['has_more'] is False
    assert all('subject' not in item and 'body' not in item for item in first['rows'])
    assert all(item['recipient'] and item['personalization']['recipient_copy']['business_summary']=='Local fixture summary'
        for item in first['rows'])
    invitation_id=first['rows'][0]['id']
    subject=client.get(f'/api/invitations/{invitation_id}/content?part=subject').json()
    body=client.get(f'/api/invitations/{invitation_id}/content?part=body').json()
    assert subject['content'].startswith('Local subject') and body['content'].startswith('Local full email body')
    assert client.get(f'/api/invitations/{invitation_id}/content?part=all').status_code==422
    assert client.get(f'/api/batches/{large}/review?page=1&page_size=1').json()['invitations'][0].get('body') is None
    assert client.get('/api/batches?page=1&page_size=101').status_code==422
    assert client.get(f'/api/batches/{large}/invitations?page=1&page_size=101').status_code==422
    assert client.get(f'/api/batches/{large}/invitations?page=1&page_size=50').json()==first


def test_compact_batch_routes_require_authorized_session(db):
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    client=TestClient(create_app(db))
    assert client.get('/api/batches').status_code==401
    assert client.get('/api/batches/unknown/invitations').status_code==401
    assert client.get('/api/invitations/unknown/content?part=body').status_code==401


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


def test_postgres_v16_drops_legacy_candidate_unique_constraint(isolated_postgres_db,monkeypatch):
    from uuid import uuid4
    from sqlalchemy import inspect
    from outreach_v2.db import schema_migrations
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db;ident='pg-regen-migration-'+uuid4().hex[:10]
    candidate(db,ident,f'{ident}@migration.org',f'https://{ident}.org','Postgres Migration Preserve',
        fixture=False,personalization=True)
    original=invite(db,[ident],f'pg-regen-migration-first-{uuid4().hex[:10]}-key')
    with db.engine.begin() as c:
        c.exec_driver_sql('ALTER TABLE outreach_v2.invitations ADD CONSTRAINT invitations_legacy_candidate_unique UNIQUE (candidate_id)')
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==16))
    db.initialize()
    constraints=inspect(db.engine).get_unique_constraints('invitations',schema='outreach_v2')
    assert not any(item.get('column_names')==['candidate_id'] for item in constraints)
    indexes=inspect(db.engine).get_indexes('invitations',schema='outreach_v2')
    assert any(item.get('column_names')==['candidate_id'] and not item.get('unique') for item in indexes)
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.candidate_id==ident,invitations.c.batch_id==original['id']))==1
    preview=preview_generation(db,{'ids':[ident]})
    second=generate(db,{'ids':[ident],'preview_sha256':preview['preview_sha256']},
        f'pg-regen-migration-second-{uuid4().hex[:10]}-key')
    assert second['id']!=original['id']
    assert len([row for row in invitation_rows(db) if row['candidate_id']==ident])==2


def test_postgres_unsent_draft_regeneration_and_confirmed_send_gate(isolated_postgres_db,monkeypatch):
    from uuid import uuid4
    from outreach_v2.service import detail
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db;token=uuid4().hex[:12];ident='pg-regen-'+token
    email=f'regen-{token}@postgres-regen.org';site=f'https://{ident}.org'
    candidate(db,ident,email,site,'Postgres Regeneration',fixture=False,personalization=True)
    first=invite(db,[ident],f'pg-regen-first-{token}-request')
    first_inv=next(row for row in invitation_rows(db) if row['batch_id']==first['id'])
    with db.transaction() as c:
        c.execute(invitations.update().where(invitations.c.id==first_inv['id']).values(send_status='SENT'))
        c.execute(batches.update().where(batches.c.id==first['id']).values(
            send_status='EXPORTED',first_downloaded_at=now(),download_count=1))
    preview=preview_generation(db,{'ids':[ident]})
    assert preview['valid_recipient_count']==1 and preview['excluded_count']==0
    assert detail(db,ident)['eligible'] is True
    second=generate(db,{'ids':[ident],'preview_sha256':preview['preview_sha256']},
        f'pg-regen-second-{token}-request')
    assert second['id']!=first['id']
    assert len([row for row in invitation_rows(db) if row['candidate_id']==ident])==2
    second_inv=next(row for row in invitation_rows(db) if row['batch_id']==second['id'])
    with db.transaction() as c:
        c.execute(invitations.update().where(invitations.c.id==second_inv['id']).values(
            send_status='MANUALLY_CONFIRMED_SENT',manual_sent_at=now(),manual_sent_by='pg-admin@example.org'))
    blocked=preview_generation(db,{'ids':[ident]})
    assert blocked['valid_recipient_count']==0
    assert any('confirmed invitation was already sent' in reason.lower()
        for reason in blocked['excluded'][0]['reasons'])
    assert detail(db,ident)['eligible'] is False


def test_postgres_v18_template_migration_preserves_old_draft_and_uses_professor_copy_for_new_draft(isolated_postgres_db,monkeypatch):
    from uuid import uuid4
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import (PREVIOUS_PROFESSOR_INVITATION_BODY,LEGACY_DEFAULT_INVITATION_BODY,
        LEGACY_DEFAULT_INVITATION_SUBJECT)
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db;ident='pg-v18-template-'+uuid4().hex[:10]
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id='pg-v18-legacy-'+uuid4().hex,version=1,
            subject=LEGACY_DEFAULT_INVITATION_SUBJECT,body=LEGACY_DEFAULT_INVITATION_BODY,
            sender='researcher@example.org',sender_name='Postgres Test Researcher',active=True,
            created_by='postgres-test',created_at=now(),template_kind='INVITATION',
            reply_to='researcher@example.org',researcher_name='Postgres Test Researcher',
            university_affiliation='Test University'))
    candidate(db,ident,email=f'contact@{ident}.example.org',website=f'https://{ident}.example.org',name='Template Migration Co')
    old_batch=invite(db,[ident],f'pg-v18-old-{uuid4().hex[:12]}-key')
    with db.transaction() as c:
        old=c.execute(select(invitations).where(invitations.c.candidate_id==ident)).mappings().one()
        old_snapshot=(old['id'],old['batch_id'],old['template_version'],old['subject'],old['body'],old['form_url'])
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==18))
    db.initialize()
    with db.transaction() as c:
        unchanged=c.execute(select(invitations).where(invitations.c.id==old_snapshot[0])).mappings().one()
        assert (unchanged['id'],unchanged['batch_id'],unchanged['template_version'],unchanged['subject'],
            unchanged['body'],unchanged['form_url'])==old_snapshot
        active=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().one()
        assert active['body']==PREVIOUS_PROFESSOR_INVITATION_BODY
    assert old_batch['id']==old_snapshot[1]
    new_batch=invite(db,[ident],f'pg-v18-new-{uuid4().hex[:12]}-key')
    with db.transaction() as c:
        drafts=c.execute(select(invitations).where(invitations.c.candidate_id==ident)).mappings().all()
    assert new_batch['id']!=old_batch['id'] and len(drafts)==2
    old_body=next(row for row in drafts if row['batch_id']==old_batch['id'])['body']
    new_body=next(row for row in drafts if row['batch_id']==new_batch['id'])['body']
    assert 'We are inviting Template Migration Co to participate' in old_body
    assert 'Harvard Business School and Northeastern University' not in old_body
    assert 'Harvard Business School and Northeastern University' in new_body
    assert '{{' not in new_body


def test_postgres_v19_activates_known_legacy_variant_without_rewriting_draft(isolated_postgres_db):
    from uuid import uuid4
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import (PREVIOUS_PROFESSOR_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,
        LEGACY_DEFAULT_INVITATION_BODY,LEGACY_DEFAULT_INVITATION_SUBJECT)
    db=isolated_postgres_db;tag=uuid4().hex[:10]
    legacy_body=' '.join(LEGACY_DEFAULT_INVITATION_BODY.replace(
        '\nBest regards\n','\nBest regards,\n').split())
    with db.transaction() as c:
        # Keep reruns deterministic if a prior interrupted test left templates.
        c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True)).values(active=False))
        c.execute(email_templates.insert().values(id='pg-v19-legacy-'+tag,version=1,
            subject=LEGACY_DEFAULT_INVITATION_SUBJECT,body=legacy_body,
            sender='research@example.org',sender_name='Researcher',active=True,
            created_by='postgres-test',created_at=now(),template_kind='INVITATION',
            reply_to='research@example.org',researcher_name='Feng Zhu',
            university_affiliation='Harvard Business School'))
        expected_version=(c.scalar(select(func.max(email_templates.c.version)).where(
            email_templates.c.template_kind=='INVITATION')) or 0)+1
    candidate(db,'pg-v19-template-'+tag,email=f'contact-{tag}@template.example.org',
        website=f'https://{tag}.template.example.org',name='Template Migration Co')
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
    assert active['subject']==DEFAULT_INVITATION_SUBJECT and active['body']==PREVIOUS_PROFESSOR_INVITATION_BODY
    assert active['version']==expected_version


def test_postgres_v20_promotes_clean_template_and_preserves_invitation_snapshot(isolated_postgres_db):
    from uuid import uuid4
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import (PREVIOUS_PROFESSOR_INVITATION_BODY,DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,
        LEGACY_DEFAULT_INVITATION_BODY,LEGACY_DEFAULT_INVITATION_SUBJECT)
    db=isolated_postgres_db;tag=uuid4().hex[:10]
    assert DEFAULT_INVITATION_BODY.startswith('Hi there,')
    with db.transaction() as c:
        c.execute(email_templates.update().where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True)).values(active=False))
        version=(c.scalar(select(func.max(email_templates.c.version)).where(
            email_templates.c.template_kind=='INVITATION')) or 0)+1
        c.execute(email_templates.insert().values(id='pg-v20-legacy-'+tag,version=version,
            subject=LEGACY_DEFAULT_INVITATION_SUBJECT,body=LEGACY_DEFAULT_INVITATION_BODY,
            sender='sender@example.org',sender_name='Researcher',active=True,created_by='postgres-test',
            created_at=now(),template_kind='INVITATION',reply_to='reply@example.org',
            researcher_name='Feng Zhu',university_affiliation='Harvard Business School'))
    candidate(db,'pg-v20-template-'+tag,email=f'contact-{tag}@template.example.org',
        website=f'https://{tag}.template.example.org',name='Template Preservation Co')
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
    assert active['subject']==DEFAULT_INVITATION_SUBJECT and active['body']==PREVIOUS_PROFESSOR_INVITATION_BODY
    assert active['body'].startswith('Dear {{recipient_name}},') and '{{label}}' not in active['body']


def test_postgres_v21_activates_company_greeting_without_rewriting_snapshots(isolated_postgres_db):
    from uuid import uuid4
    from outreach_v2.db import schema_migrations
    from outreach_v2.template import (PREVIOUS_PROFESSOR_INVITATION_BODY,
        DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT)
    db=isolated_postgres_db;tag=uuid4().hex[:10];ident='pg-v21-'+tag
    candidate(db,ident,email=f'contact-{tag}@v21.example.org',website=f'https://{tag}.v21.example.org',
        name='V21 Company',personalization=False)
    old_body='Dear Historical Representative,\n\nOriginal saved invitation body.'
    old_id='pg-prior-v21-'+tag;batch_id='pg-batch-v21-'+tag
    with db.transaction() as c:
        current=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().first()
        if current:c.execute(email_templates.update().where(email_templates.c.id==current['id']).values(active=False))
        old_version=(c.scalar(select(func.max(email_templates.c.version)).where(
            email_templates.c.template_kind=='INVITATION')) or 0)+1
        c.execute(email_templates.insert().values(id=old_id,version=old_version,
            subject=DEFAULT_INVITATION_SUBJECT,body=PREVIOUS_PROFESSOR_INVITATION_BODY,
            sender='sender@example.org',sender_name='Researcher',active=True,created_by='postgres-test',
            created_at=now(),template_kind='INVITATION',reply_to='reply@example.org',
            researcher_name='Feng Zhu',university_affiliation='Harvard Business School'))
        c.execute(batches.insert().values(id=batch_id,request_key='pg-v21-key-'+tag,
            selection_hash='pg-v21-selection-'+tag,created_at=now(),pilot_review_status='NOT_REQUIRED'))
        c.execute(invitations.insert().values(id='pg-inv-v21-'+tag,candidate_id=ident,batch_id=batch_id,
            reference='GEO-PG-V21-'+tag,recipient=f'historical-{tag}@example.org',website=f'https://{tag}.v21.example.org',
            company_name='V21 Company',subject='Historical subject',body=old_body,form_url='https://forms.example/v21',
            template_version='invitation-template-v6',personalization='{"kept":true}',generated_at=now()))
        candidate_before=c.execute(select(candidates.c.personalization,candidates.c.personalization_status,
            candidates.c.personalization_quality_errors).where(candidates.c.id==ident)).one()
        invitation_before=c.execute(select(invitations.c.id,invitations.c.subject,invitations.c.body,
            invitations.c.template_version,invitations.c.personalization).where(invitations.c.candidate_id==ident)).one()
        c.execute(schema_migrations.delete().where(schema_migrations.c.version==21))
    db.initialize();db.initialize()
    with db.transaction() as c:
        old=c.execute(select(email_templates).where(email_templates.c.id==old_id)).mappings().one()
        active=c.execute(select(email_templates).where(email_templates.c.template_kind=='INVITATION',
            email_templates.c.active.is_(True))).mappings().one()
        candidate_after=c.execute(select(candidates.c.personalization,candidates.c.personalization_status,
            candidates.c.personalization_quality_errors).where(candidates.c.id==ident)).one()
        invitation_after=c.execute(select(invitations.c.id,invitations.c.subject,invitations.c.body,
            invitations.c.template_version,invitations.c.personalization).where(invitations.c.candidate_id==ident)).one()
    assert old['active'] is False and old['body']==PREVIOUS_PROFESSOR_INVITATION_BODY
    assert active['subject']==DEFAULT_INVITATION_SUBJECT and active['body']==DEFAULT_INVITATION_BODY
    assert active['version']==old_version+1
    assert tuple(candidate_before)==tuple(candidate_after)
    assert tuple(invitation_before)==tuple(invitation_after)


def test_postgres_current_form_response_import_keeps_unmatched_no_unlinked_and_yes_blocked(isolated_postgres_db,monkeypatch):
    from outreach_agent.google_forms_integration import CURRENT_INTEREST_HEADER
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db
    candidate(db,'pg-pr43-form-target',email='contact@form-target.example.org',
        website='https://form-target.example.org',name='Form Target')
    candidate(db,'pg-pr43-form-unrelated',email='contact@form-unrelated.example.org',
        website='https://form-unrelated.example.org',name='Form Unrelated')
    candidate(db,'pg-pr43-form-history',email='contact@form-history.example.org',
        website='https://form-history.example.org',name='Form History')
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
        'Your job title':'Owner','Your business email address':'person@form-target.example.org'}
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


def test_postgres_web_service_runner_resumes_queue_and_ignores_completed_discarded_batches(isolated_postgres_db,monkeypatch):
    import time
    from uuid import uuid4
    from fastapi.testclient import TestClient
    from outreach_v2.app import create_app
    from outreach_v2.invitation_generation import enqueue as enqueue_generation,progress
    from outreach_v2.invitation_generation_runner import run_once
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_POLL_SECONDS','5')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db;tag=uuid4().hex[:12];ident=f'pg-autopoller-{tag}'
    candidate(db,ident,f'{tag}@autopoller.org',f'https://{ident}.org','Postgres Auto Poller',
        fixture=False,personalization=True)
    selection={'ids':[ident]};preview=preview_generation(db,selection)
    queued=enqueue_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        f'pg-autopoller-{tag}-request')
    # The Web Service lifespan starts the poller; no second batch or external
    # tick is needed to resume this already-persisted request.
    with TestClient(create_app(db)) as client:
        assert client.get('/health').status_code==200
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            state=progress(db,queued['batch_id'])
            if state['display_status']=='COMPLETED':break
            time.sleep(0.05)
    state=progress(db,queued['batch_id'])
    assert state['status']=='COMPLETED' and state['generated_items']==1
    assert state['invitation_count']==1 and state['pending_items']==0
    assert run_once(db) is None
    with db.transaction() as c:
        c.execute(batches.update().where(batches.c.id==queued['batch_id']).values(
                discarded_at=now(),discarded_by='local-integration-test',
                discard_reason='Runner must not revisit a terminal batch'))
        invitation_count=c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.batch_id==queued['batch_id']))
    assert run_once(db) is None
    assert progress(db,queued['batch_id'])['invitation_count']==invitation_count==1
    with db.transaction() as c:
        send_states=c.execute(select(invitations.c.send_status).where(
            invitations.c.batch_id==queued['batch_id'])).scalars().all()
    assert send_states==['DRAFT_GENERATED']


def test_postgres_runner_continues_after_four_chunk_tick_for_223_items(isolated_postgres_db,monkeypatch,caplog):
    import asyncio
    import logging
    from uuid import uuid4
    from outreach_v2.db import invitation_generation_batches,invitation_generation_items,schema_migrations
    from outreach_v2.invitation_generation import enqueue as enqueue_generation,progress
    from outreach_v2.invitation_generation_runner import poll_loop,run_once
    from outreach_v2.template import (PREVIOUS_PROFESSOR_INVITATION_BODY,LEGACY_DEFAULT_INVITATION_BODY,
        LEGACY_DEFAULT_INVITATION_SUBJECT)

    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_CHUNKS_PER_TICK','4')
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_CHUNK_SIZE','25')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db;tag=uuid4().hex[:10]
    with db.transaction() as c:
        # The PostgreSQL fixture shares its disposable schema among tests; make
        # this migration scenario's active-template state deterministic.
        c.execute(email_templates.delete())
        c.execute(email_templates.insert().values(id='pg-over-100-legacy-'+tag,version=1,
            subject=LEGACY_DEFAULT_INVITATION_SUBJECT,body=LEGACY_DEFAULT_INVITATION_BODY,
            sender='researcher@example.org',sender_name='Postgres Test Researcher',active=True,
            created_by='postgres-test',created_at=now(),template_kind='INVITATION',
            reply_to='researcher@example.org',researcher_name='Postgres Test Researcher',
            university_affiliation='Test University'))
    ids=[f'pg-over-100-{tag}-{index}' for index in range(223)]
    for index,ident in enumerate(ids):
        domain=f'over-100-{tag}-{index}.org'
        candidate(db,ident,f'contact-{index}@{domain}',f'https://{domain}',
            f'Over 100 Runner {index}',fixture=False,personalization=True)
    selection={'ids':ids};preview=preview_generation(db,selection)
    assert preview['valid_recipient_count']==223,preview['excluded'][:3]
    queued=enqueue_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        f'pg-over-100-{tag}-request')

    # Four 25-item chunks are the intentional per-tick bound. Persisted work
    # must remain claimable so the in-process poller drains subsequent ticks.
    with caplog.at_level(logging.INFO,'outreach_v2.invitation_generation_runner'):
        first=run_once(db)
        assert first and first['processed_chunks']==4
        intermediate=progress(db,queued['batch_id'])
        assert intermediate['status']=='PROCESSING'
        assert intermediate['generated_items']==100 and intermediate['pending_items']==123
        with db.transaction() as c:
            first_snapshot={row['id']:(row['candidate_id'],row['reference'],row['recipient'],row['subject'],
                row['body'],row['form_url'],row['generated_at']) for row in c.execute(
                    select(invitations).where(invitations.c.batch_id==queued['batch_id'])).mappings()}
        assert len(first_snapshot)==100
        with db.transaction() as c:
            frozen_snapshot=c.execute(select(invitation_generation_batches.c.selection_snapshot).where(
                invitation_generation_batches.c.batch_id==queued['batch_id'])).scalar_one()
            c.execute(schema_migrations.delete().where(schema_migrations.c.version==18))
        # Apply v18 while this same immutable batch is partially complete.
        # Migration activates the approved template for future batches only.
        db.initialize();db.initialize()
        with db.transaction() as c:
            assert c.execute(select(invitation_generation_batches.c.selection_snapshot).where(
                invitation_generation_batches.c.batch_id==queued['batch_id'])).scalar_one()==frozen_snapshot
            assert c.execute(select(email_templates.c.body).where(email_templates.c.active.is_(True),
                email_templates.c.template_kind=='INVITATION')).scalar_one()==PREVIOUS_PROFESSOR_INVITATION_BODY
            assert {row['id']:(row['candidate_id'],row['reference'],row['recipient'],row['subject'],
                row['body'],row['form_url'],row['generated_at']) for row in c.execute(
                    select(invitations).where(invitations.c.batch_id==queued['batch_id'])).mappings()}==first_snapshot

        # Simulate a service interruption and deployment at the persisted
        # 100-item checkpoint. The same batch must resume from its DB snapshot.
        import os
        database_url=os.environ['OUTREACH_TEST_POSTGRES_URL']
        db.engine.dispose()
        restarted=Database(database_url);restarted.initialize()

        async def continue_polling():
            stop=asyncio.Event()
            task=asyncio.create_task(poll_loop(restarted,stop,interval=0.01))
            deadline=asyncio.get_running_loop().time()+30
            try:
                while asyncio.get_running_loop().time()<deadline:
                    state=progress(restarted,queued['batch_id'])
                    if state['display_status']=='COMPLETED':return state
                    await asyncio.sleep(0.02)
                raise AssertionError('runner did not drain the remaining durable items')
            finally:
                stop.set()
                await asyncio.wait_for(task,timeout=3)

        state=asyncio.run(continue_polling())

    assert state['status']=='COMPLETED' and state['generated_items']==223
    assert state['pending_items']==0 and state['failed_items']==0 and state['skipped_items']==0
    assert state['invitation_count']==223
    with restarted.transaction() as c:
        statuses=c.execute(select(invitation_generation_items.c.status).where(
            invitation_generation_items.c.batch_id==queued['batch_id'])).scalars().all()
        generated=c.execute(select(invitations).where(
            invitations.c.batch_id==queued['batch_id'])).mappings().all()
        invitation_candidates=[row['candidate_id'] for row in generated]
    assert statuses.count('GENERATED')==223 and len(statuses)==223
    assert len(invitation_candidates)==223 and len(set(invitation_candidates))==223
    completed_snapshot={row['id']:(row['candidate_id'],row['reference'],row['recipient'],row['subject'],
        row['body'],row['form_url'],row['generated_at']) for row in generated}
    assert all(completed_snapshot[ident]==value for ident,value in first_snapshot.items())
    assert all(row['template_version']=='invitation-template-v1' for row in generated)
    assert all('We are inviting ' in row['body'] for row in generated)
    assert all('Harvard Business School and Northeastern University' not in row['body'] for row in generated)
    assert run_once(restarted) is None
    assert progress(restarted,queued['batch_id'])['invitation_count']==223

    # A fresh post-migration batch snapshots and renders the professor-approved
    # version; it does not alter the original batch's 223 frozen drafts.
    fresh_id=f'pg-over-100-new-template-{tag}'
    candidate(restarted,fresh_id,f'fresh@{fresh_id}.org',f'https://{fresh_id}.org',
        'New Template Candidate',fixture=False,personalization=True)
    fresh_selection={'ids':[fresh_id]};fresh_preview=preview_generation(restarted,fresh_selection)
    fresh_batch=enqueue_generation(restarted,{**fresh_selection,'preview_sha256':fresh_preview['preview_sha256']},
        f'pg-over-100-new-template-{tag}-request')
    run_once(restarted)
    fresh_invitation=next(row for row in invitation_rows(restarted) if row['batch_id']==fresh_batch['batch_id'])
    assert 'Harvard Business School and Northeastern University' in fresh_invitation['body']
    assert fresh_invitation['subject']=='Invitation to participate in a study on AI search visibility'
    assert 'Feng Zhu\nHarry E. Figgie, Jr. Professor of Business Administration\nHarvard Business School' in fresh_invitation['body']
    assert ('Guohou (Jack) Shan\nAssistant Professor, Supply Chain & Information Management\n'
        'D’Amore-McKim School of Business, Northeastern University\nVisiting Scholar, Harvard Business School'
        in fresh_invitation['body'])
    assert progress(restarted,queued['batch_id'])['invitation_count']==223
    with restarted.transaction() as c:
        c.execute(email_templates.delete())
    assert 'processed_chunks=4' in caplog.text
    assert 'processed_chunks=1' in caplog.text
    assert caplog.text.count('processed_chunks=4')>=2
    restarted.engine.dispose()


def test_postgres_concurrent_runner_instances_claim_each_generation_item_once(isolated_postgres_db,monkeypatch):
    import os
    from threading import Barrier
    from uuid import uuid4
    from outreach_v2.db import invitation_generation_items
    from outreach_v2.invitation_generation import enqueue as enqueue_generation,progress
    from outreach_v2.invitation_generation_runner import run_once
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db;tag=uuid4().hex[:12]
    ids=[f'pg-dupe-runner-{tag}-{index}' for index in range(2)]
    for index,ident in enumerate(ids):
        candidate(db,ident,f'{tag}-{index}@duperunner.org',f'https://{ident}.org',f'Concurrent Runner {index}',
            fixture=False,personalization=True)
    selection={'ids':ids};preview=preview_generation(db,selection)
    queued=enqueue_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        f'pg-dupe-runner-{tag}-request')
    second=Database(os.environ['OUTREACH_TEST_POSTGRES_URL'])
    second.initialize();barrier=Barrier(2)
    def tick(database):
        barrier.wait(timeout=5)
        return run_once(database)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(tick,(db,second)))
    finally:
        second.engine.dispose()
    state=progress(db,queued['batch_id'])
    assert state['status']=='COMPLETED' and state['generated_items']==2
    with db.transaction() as c:
        rows=c.execute(select(invitation_generation_items.c.status).where(
            invitation_generation_items.c.batch_id==queued['batch_id'])).scalars().all()
        invitation_count=c.scalar(select(func.count()).select_from(invitations).where(
            invitations.c.batch_id==queued['batch_id']))
    assert rows==['GENERATED','GENERATED'] and invitation_count==2
    assert sum(bool(result and result.get('processed_chunks')) for result in results)==1


def test_postgres_runner_restart_resumes_checkpoint_and_generates_new_unsent_version(isolated_postgres_db,monkeypatch):
    import os
    from uuid import uuid4
    from outreach_v2.invitation_generation import enqueue as enqueue_generation,progress
    from outreach_v2.invitation_generation_runner import run_once
    monkeypatch.setenv('OUTREACH_INVITATION_GENERATION_ENABLED','true')
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    db=isolated_postgres_db;tag=uuid4().hex[:12]
    ids=[f'pg-restart-runner-{tag}-{index}' for index in range(2)]
    for index,ident in enumerate(ids):
        candidate(db,ident,f'{tag}-{index}@restart-runner.org',f'https://{ident}.org',f'Restart Runner {index}',
            fixture=False,personalization=True)
    selection={'ids':ids};preview=preview_generation(db,selection)
    queued=enqueue_generation(db,{**selection,'preview_sha256':preview['preview_sha256']},
        f'pg-restart-runner-{tag}-request')
    partial=process_invitation_chunk(db,chunk_size=1)
    assert partial['status']=='PROCESSING' and partial['completed_items']==1
    url=os.environ['OUTREACH_TEST_POSTGRES_URL'];db.engine.dispose()
    restarted=Database(url);restarted.initialize()
    resumed=run_once(restarted)
    state=progress(restarted,queued['batch_id'])
    assert resumed and state['status']=='COMPLETED' and state['generated_items']==2
    assert state['invitation_count']==2
    # PR #39 permits a new unsent draft version; the runner must process that
    # new durable batch without revisiting the completed one.
    repeat_selection={'ids':[ids[0]]};repeat_preview=preview_generation(restarted,repeat_selection)
    regenerated=enqueue_generation(restarted,{**repeat_selection,'preview_sha256':repeat_preview['preview_sha256']},
        f'pg-restart-regeneration-{tag}-request')
    assert run_once(restarted)['processed_chunks']>=1
    assert progress(restarted,regenerated['batch_id'])['status']=='COMPLETED'
    with restarted.transaction() as c:
        total=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.candidate_id==ids[0]))
        send_states=c.execute(select(invitations.c.send_status).where(
            invitations.c.candidate_id==ids[0])).scalars().all()
    assert total==2 and send_states==['DRAFT_GENERATED','DRAFT_GENERATED']
    restarted.engine.dispose()


def test_postgres_historical_1620_contact_route_and_legacy_kind_are_eligible(isolated_postgres_db,monkeypatch):
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Postgres Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','researcher@example.org')
    from uuid import uuid4
    from sqlalchemy import exists
    from outreach_v2.service import (contact_is_authorized,contact_readiness_counts,
        authorized_contact_emails,invitation_contacts)
    db=isolated_postgres_db
    token=uuid4().hex[:10]
    ident='pg-1620-'+token
    email=f'info-{token}@1620winery.com'
    counts_before=contact_readiness_counts(db)
    candidate(db,ident,email,'https://1620winery.com','1620 Winery Wine Bar',fixture=False,personalization=True)
    with db.transaction() as c:
        c.execute(contacts.update().where(contacts.c.candidate_id==ident).values(
            kind='GENERAL_BUSINESS_EMAIL',verification='PENDING',verified_at=None,
            purpose=f'55 Cordage Park Circle, Plymouth MA {email}',
            source_url='https://1620winery.com/contact-and-directions/',
            evidence=f'55 Cordage Park Circle, Plymouth MA {email}',suppressed=False))
        row=dict(c.execute(select(candidates).where(candidates.c.id==ident)).mappings().one())
        contact=dict(c.execute(select(contacts).where(contacts.c.candidate_id==ident)).mappings().one())
        assert contact_is_authorized(row,contact) is True
        selected=c.scalar(select(exists(select(contacts.c.id).where(
            contacts.c.candidate_id==ident,invitation_contacts()))))
        assert selected is True
        assert authorized_contact_emails(c,row,contact_rows=[contact],suppressed_emails=set())=={email}
    counts=contact_readiness_counts(db)
    assert counts['eligible_for_invitation_drafting']==counts_before['eligible_for_invitation_drafting']+1
    assert counts['scope_count']==counts_before['scope_count']+1
    assert counts['no_eligible_contact']==counts_before['no_eligible_contact']
    # A pre-existing unsent/exported/discarded draft is a separate lifecycle
    # state; it must not remove the business email or change participation.
    generated=invite(db,[ident],'pg-1620-'+uuid4().hex)
    with db.transaction() as c:
        c.execute(batches.update().where(batches.c.id==generated['id']).values(
            exported_at=now(),discarded_at=now(),discarded_by='postgres-regression-admin'))
    projected=next(item for item in list_candidates(db,{'q':'1620 Winery Wine Bar'})['rows'] if item['id']==ident)
    assert projected['primary_status']=='PENDING'
    assert projected['contact_readiness']=='READY'
    assert projected['invitation_record_exists'] is True
    assert projected['eligible'] is True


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
            send_status='READY_TO_SEND',exported_at=now()))
        c.execute(batches.update().where(batches.c.id==first['id']).values(
            send_status='READY_TO_SEND',exported_at=now(),pilot_review_status='APPROVED'))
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


def test_postgres_dashboard_counts_grouped_lifecycle_alias_and_generic_readiness(isolated_postgres_db,monkeypatch):
    from outreach_v2.service import candidate_filter_predicates,list_candidates,preview_generation
    import uuid
    monkeypatch.setenv('OUTREACH_RESEARCHER_NAME','Dashboard Test Researcher')
    monkeypatch.setenv('OUTREACH_UNIVERSITY_AFFILIATION','Dashboard Test University')
    monkeypatch.setenv('OUTREACH_REPLY_TO','dashboard-test@example.org')
    db=isolated_postgres_db
    suffix=uuid.uuid4().hex
    ready_id='pg-dashboard-generic-ready-'+suffix
    drafted_id='pg-dashboard-existing-draft-'+suffix
    candidate(db,ident=ready_id,email=f'general-{suffix}@pg-dashboard.org',
        website=f'https://pg-dashboard-{suffix}.org',name='Dashboard Generic Ready',personalization=False)
    candidate(db,ident=drafted_id,email=f'general-draft-{suffix}@pg-dashboard.org',
        website=f'https://pg-dashboard-draft-{suffix}.org',name='Dashboard Existing Draft')
    invite(db,[drafted_id],key='pg-dashboard-existing-draft-'+suffix)
    with db.transaction() as c:
        generic_count=c.scalar(select(func.count()).select_from(candidates).where(
            *candidate_filter_predicates({'primary_status':'PENDING'})))
    client,_=_invitation_api_client(db,monkeypatch)
    response=client.get('/api/dashboard')
    assert response.status_code==200
    assert response.json()['ready_to_invite']==generic_count
    assert response.json()['invitations_pending_review']>=1
    filters={'q':suffix,'primary_status':'PENDING'}
    pending=list_candidates(db,filters,page_size=100)
    review=preview_generation(db,{'all_matching':True,'filters':filters})
    assert pending['total']==pending['eligible_matching']==2
    assert review['selected_total']==pending['total']
    assert review['valid_recipient_count']==pending['total'] and review['excluded_count']==0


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


def _add_incomplete_business(db,ident,email,website,name):
    candidate(db,ident=ident,email=email,website=website,name=name,personalization=False,fixture=False)
    with db.transaction() as c:
        c.execute(candidates.update().where(candidates.c.id==ident).values(
            website_status='UNASSESSED',qualification='UNASSESSED'))
        c.execute(contacts.update().where(contacts.c.candidate_id==ident).values(
            kind='LEGACY_CHANNEL',purpose='UNCLASSIFIED',verification='UNKNOWN',verified_at=None))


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
        assert stored['download_count']==1
        events_for_batch=c.execute(select(events.c.event,events.c.detail).where(
            events.c.entity_id==batch['id']).order_by(events.c.created_at)).all()
    approval_events=[json.loads(row.detail) for row in events_for_batch if row.event=='INVITATION_BATCH_APPROVED']
    download_events=[json.loads(row.detail) for row in events_for_batch if row.event=='INVITATION_PACKAGE_DOWNLOADED']
    assert len(approval_events)==1 and approval_events[0]['sha256']==legacy_sha
    assert len(download_events)==1 and download_events[0]['package_sha256']==legacy_sha
    assert download_events[0]['compatibility_split'] is True
    assert download_events[0]['downloaded_package_sha256']==hashlib.sha256(downloaded.content).hexdigest()
