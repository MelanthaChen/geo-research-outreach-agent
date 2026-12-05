import pytest
from sqlalchemy import select, func
from outreach_v2.db import (Database, candidates, contacts, invitations, batches,
    email_templates, jobs, now, invitation_generation_batches, invitation_generation_items)
from outreach_v2.service import preview_generation, batch_by_request_key
from outreach_v2.invitation_generation import enqueue, process_pending
from outreach_v2.consent import process
from outreach_agent.google_forms_integration import CURRENT_AUTHORIZATION_HEADER, parse_sheet_row
from outreach_v2.template import DEFAULT_INVITATION_BODY, DEFAULT_INVITATION_SUBJECT

@pytest.fixture
def db(tmp_path, monkeypatch):
    for name,value in {'OUTREACH_RESEARCHER_NAME':'Test Researcher',
        'OUTREACH_UNIVERSITY_AFFILIATION':'Test University',
        'OUTREACH_REPLY_TO':'reply@example.edu'}.items(): monkeypatch.setenv(name,value)
    database=Database('sqlite:///'+str(tmp_path/'consent.db'));database.initialize();return database

def add_candidate(db, ident='single-auth'):
    site='https://'+ident+'.org'; email='owner@'+ident+'.org'
    with db.transaction() as c:
        c.execute(candidates.insert().values(id=ident,kind='company',name='Test Business',website=site,
            domain=ident+'.org',website_status='VERIFIED',qualification='ELIGIBLE',suppressed=False,
            fixture=False,personalization='{}',created_at=now(),updated_at=now()))
        c.execute(contacts.insert().values(id='contact-'+ident,candidate_id=ident,kind='EMAIL',email=email,
            source_url=site,evidence=f'For general business inquiries contact {email}.',verification='VERIFIED',
            purpose='general business',suppressed=False,verified_at=now()))
    return email

def make_invitation(db, ident='single-auth', sender_identity=None):
    selection={'ids':[ident]}; preview=preview_generation(db,selection)
    enqueue(db,{**selection,'preview_sha256':preview['preview_sha256']},'focused-'+ident+'-request',
        sender_identity=sender_identity)
    result=process_pending(db,max_batches=1,chunk_size=10)
    assert result and result[0]['status']=='COMPLETED'
    batch=batch_by_request_key(db,'focused-'+ident+'-request')
    with db.transaction() as c:
        return dict(c.execute(select(invitations).where(invitations.c.batch_id==batch['id'])).mappings().one()),batch

@pytest.mark.parametrize('answer,expected,jobs_count',[
    ('Yes','AUTHORIZED',1),('No','DECLINED',0),('','BLOCKED_CONSENT',0),('Maybe','BLOCKED_CONSENT',0)])
def test_current_questionnaire_authorization_alone_decides_consent(db,answer,expected,jobs_count):
    email=add_candidate(db); inv,_=make_invitation(db)
    row={'Timestamp':'2026-12-04T18:00:00Z','Invitation Reference':inv['reference'],
         CURRENT_AUTHORIZATION_HEADER:answer,'Your full name':'Owner Name','Your job title':'Owner',
         'Your business email address':email}
    identity={'provider':'GOOGLE_FORMS_VERIFIED','email':email,'response_id':'resp-'+(answer or 'missing'),
        'email_collection_type':'VERIFIED'}
    parsed=parse_sheet_row(row)
    assert parsed.research_interest=='NOT_ASKED'
    assert process(db,row,verified_identity=identity)==expected
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.id==inv['id'])).mappings().one()
        assert saved['consent_status']==expected
        assert c.scalar(select(func.count()).select_from(jobs))==jobs_count

def test_deleted_unsent_batch_candidates_can_be_selected_again(db):
    add_candidate(db,'deleted-batch-candidate')
    old_inv,old_batch=make_invitation(db,'deleted-batch-candidate')
    with db.transaction() as c:
        c.execute(invitation_generation_items.delete().where(
            invitation_generation_items.c.batch_id==old_batch['id']))
        c.execute(invitation_generation_batches.delete().where(
            invitation_generation_batches.c.batch_id==old_batch['id']))
        c.execute(invitations.delete().where(invitations.c.id==old_inv['id']))
        c.execute(batches.delete().where(batches.c.id==old_batch['id']))
    preview=preview_generation(db,{'ids':['deleted-batch-candidate']})
    assert preview['valid_recipient_count']==1 and preview['excluded_count']==0
    selection={'ids':['deleted-batch-candidate']}
    enqueue(db,{**selection,'preview_sha256':preview['preview_sha256']},'deleted-batch-regeneration-key')
    completed=process_pending(db,max_batches=1,chunk_size=10)
    assert completed[0]['status']=='COMPLETED'
    with db.transaction() as c:
        saved=c.execute(select(invitations).where(invitations.c.candidate_id=='deleted-batch-candidate')).mappings().all()
    assert len(saved)==1

def test_generated_invitation_uses_saved_sender_and_recipient_link(db):
    email=add_candidate(db,'saved-sender-candidate')
    with db.transaction() as c:
        c.execute(email_templates.insert().values(id='saved-invitation-template',version=1,
            subject=DEFAULT_INVITATION_SUBJECT,body=DEFAULT_INVITATION_BODY,
            sender='saved-sender@example.edu',sender_name='Saved Sender',reply_to='reply@example.edu',
            researcher_name='Test Researcher',university_affiliation='Test University',
            template_kind='INVITATION',active=True,created_by='focused-test',created_at=now()))
    inv,batch=make_invitation(db,'saved-sender-candidate',
        sender_identity={'email':'admin@example.edu','full_name':'Admin Sender'})
    assert inv['sender_email']=='admin@example.edu' and inv['sender_name']=='Admin Sender'
    assert inv['recipient']==email and inv['body'].startswith('Hi there,')
    assert inv['form_url'] in inv['body'] and inv['reference'] in inv['form_url']
    assert inv['reference'] in inv['form_url']
    assert batch['package']
