import hashlib
import io
import json
import zipfile

from sqlalchemy import select,func

from outreach_v2.db import Database,batches,candidates,email_templates,events,invitations,now
from outreach_v2.package import build_package
from outreach_v2.template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT,render
from scripts.maintenance_correct_invitation_batches import correct_batches


def _fixture(db):
    ident='batch-maintenance-test';candidate_id='candidate-maintenance-test'
    body='Hello Example Team,\n\nPlease complete the form: https://forms.example/view?entry.177=GEO-1\n\nThank you.'
    url='https://forms.example/view?entry.177=GEO-1'
    identity={'sender':'sender@example.org','sender_name':'Sender','reply_to':'sender@example.org',
        'researcher_name':'Researcher','university_affiliation':'University'}
    template={'version':1,'subject':DEFAULT_INVITATION_SUBJECT,'body':DEFAULT_INVITATION_BODY,'sender':'sender@example.org',
        'reply_to':'sender@example.org','sender_name':'Sender','researcher_name':'Researcher','university_affiliation':'University'}
    with db.transaction() as c:
        c.execute(candidates.insert().values(id=candidate_id,kind='company',name='Example',website='https://example.org',
            domain='example.org',website_status='VERIFIED',qualification='ELIGIBLE',suppressed=False,fixture=False,
            created_at=now(),updated_at=now()))
        c.execute(email_templates.insert().values(id='template-1',version=1,subject=template['subject'],body=template['body'],
            sender=template['sender'],active=True,created_by='test',created_at=now(),template_kind='INVITATION',
            reply_to=template['reply_to'],sender_name=template['sender_name'],researcher_name=template['researcher_name'],
            university_affiliation=template['university_affiliation']))
        c.execute(batches.insert().values(id=ident,request_key='maintenance-test-key',selection_hash='hash',created_at=now(),
            send_status='UNVERIFIED',excluded='[]',bulk_subject=template['subject'],pilot_review_status='APPROVED',
            pilot_review_sha256='pending',pilot_reviewed_by='approver@example.org',pilot_reviewed_at=now()))
    subject,body=render('Example',url,'GEO-1',template_config=template)
    row={'id':'inv-maintenance-test','candidate_id':candidate_id,'batch_id':ident,'reference':'GEO-1',
        'recipient':'owner@example.org','website':'https://example.org','company_name':'Example','subject':subject,'body':body,
        'form_url':url,'template_version':'invitation-template-v1','questionnaire_id':'questionnaire-1',
        'generated_at':now(),'send_status':'UNVERIFIED','consent_status':'NOT_RECEIVED',
        'authority':'{}','sender_email':identity['sender'],'sender_name':identity['sender_name'],'reply_to':identity['reply_to'],
        'researcher_name':identity['researcher_name'],'university_affiliation':identity['university_affiliation'],'sending_group':1}
    old_package=build_package([row],[],'Bulk subject',recipients_per_file=250)
    with db.transaction() as c:
        c.execute(invitations.insert().values(**row))
        c.execute(batches.update().where(batches.c.id==ident).values(package=old_package,
            pilot_review_sha256=hashlib.sha256(old_package).hexdigest()))
    return ident,row,old_package


def test_one_time_batch_correction_archives_and_is_idempotent(tmp_path):
    db=Database('sqlite:///'+str(tmp_path/'db.sqlite'));db.initialize()
    batch_id,row,old_package=_fixture(db);archive=tmp_path/'secure-backup'
    preview=correct_batches(db,archive,batch_ids=[batch_id],expected_counts={batch_id:1})
    assert preview['applied'] is False and preview['batches'][batch_id]['invitation_count']==1
    result=correct_batches(db,archive,batch_ids=[batch_id],expected_counts={batch_id:1},apply=True)
    assert result['applied'] is True
    with db.transaction() as c:
        corrected=c.execute(select(invitations).where(invitations.c.id==row['id'])).mappings().one()
        batch=c.execute(select(batches).where(batches.c.id==batch_id)).mappings().one()
        event=json.loads(c.execute(select(events.c.detail).where(events.c.entity_id==batch_id,
            events.c.event=='INVITATION_BATCH_COPY_CORRECTION_PREPARED')).scalar())
    assert corrected['id']==row['id'] and corrected['reference']==row['reference']
    assert corrected['recipient']==row['recipient'] and corrected['form_url']==row['form_url']
    assert corrected['sending_group']==row['sending_group'] and corrected['body'].startswith('Hi there,')
    assert 'Click here' in corrected['body'] and row['form_url'] not in corrected['body']
    assert batch['pilot_review_status']=='PENDING_REVIEW' and batch['pilot_review_sha256'] is None
    archived=archive/batch_id/'original_package.zip'
    assert archived.read_bytes()==old_package and event['previous_package_sha256']==hashlib.sha256(old_package).hexdigest()
    assert event['previous_approval_sha256']==hashlib.sha256(old_package).hexdigest()
    with zipfile.ZipFile(io.BytesIO(batch['package'])) as package:
        assert package.testzip() is None
        assert {'Invitation_Template.docx','Part_01.xlsx','manifest.json','READ-ME.txt'}==set(package.namelist())
        with zipfile.ZipFile(io.BytesIO(package.read('Invitation_Template.docx'))) as docx:
            assert b'HYPERLINK' in docx.read('word/document.xml')
    rerun=correct_batches(db,archive,batch_ids=[batch_id],expected_counts={batch_id:1},apply=True)
    assert rerun['already_applied'] is True
    with db.transaction() as c:
        assert c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==batch_id))==1
        assert c.scalar(select(func.count()).select_from(events).where(events.c.entity_id==batch_id,
            events.c.event=='INVITATION_BATCH_COPY_CORRECTION_PREPARED'))==1
