"""One-time, audited correction for the three unsent invitation batches.

Run with OUTREACH_V2_DATABASE_URL and an archive directory outside this repo.
The default is a read-only preview; pass --apply only after storage headroom is
available. Original packages and approval evidence are archived before the
single database transaction replaces invitation content and packages.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

from sqlalchemy import select, func, text
from openpyxl import load_workbook
from docx import Document

from outreach_v2.db import Database, batches, events, invitations, jobs, submissions, now
from outreach_v2.migrate import dump, parse
from outreach_v2.package import build_package

TARGETS={
    'batch-55635a38a821419bb8a757ced5828d9a':2990,
    'batch-6b05b2d69bc0479fae1dbf798c14ae07':2951,
    'batch-e4ecb1fc2dd94b02beea62458717a714':4676,
}
CORRECTION_ID='manual-unsent-batch-copy-correction-v1'
URL_RE=re.compile(r'https?://[^\s<>]+')


def _digest(value:bytes)->str:return hashlib.sha256(value or b'').hexdigest()


def _storage_status(db,required_bytes=0):
    if not db.postgres:return {'current_bytes':None,'limit_bytes':None,'free_bytes':None,'required_bytes':required_bytes,'sufficient':None}
    with db.transaction() as c:current=int(c.scalar(text('SELECT pg_database_size(current_database())')))
    limit=int(os.environ.get('OUTREACH_STORAGE_LIMIT_BYTES','1000000000'))
    free=max(0,limit-current)
    return {'current_bytes':current,'limit_bytes':limit,'free_bytes':free,'required_bytes':required_bytes,'sufficient':free>=required_bytes}


def _safe_archive_dir(value):
    path=Path(value).expanduser().resolve()
    repo=Path(__file__).resolve().parents[1]
    if path==repo or repo in path.parents:
        raise ValueError('Archive directory must be outside the Git repository')
    path.mkdir(parents=True,exist_ok=True,mode=0o700)
    os.chmod(path,0o700)
    return path


def _correct_body(body,form_url):
    lines=body.splitlines()
    greeting_index=next((i for i,line in enumerate(lines) if line.strip()),None)
    if greeting_index is None:raise ValueError('Invitation body is empty')
    old_greeting=lines[greeting_index].strip()
    if old_greeting!='Hi there,':
        if not (old_greeting.startswith(('Hello ','Hello,','Dear ')) and old_greeting.endswith((',', '!'))):
            raise ValueError('Invitation greeting did not match the expected old salutation')
        lines[greeting_index]='Hi there,'
    corrected='\n'.join(lines)
    if form_url and form_url in corrected:
        if corrected.count(form_url)!=1:raise ValueError('Questionnaire URL must occur exactly once in each invitation body')
        corrected=re.sub(r'Click here\s*:\s*'+re.escape(form_url), 'Click here', corrected, count=1)
        if form_url in corrected: corrected=corrected.replace(form_url,'Click here')
    elif corrected.count('Click here')!=1:
        urls=URL_RE.findall(corrected)
        if len(urls)!=1:raise ValueError('Expected one saved questionnaire URL or one Click here link')
        corrected=corrected.replace(urls[0],'Click here')
    if corrected.count('Click here')!=1:raise ValueError('Corrected body must contain one questionnaire link label')
    if not corrected.splitlines()[greeting_index].strip()=='Hi there,':
        raise ValueError('Universal greeting correction failed')
    return corrected


def _load_snapshot(db,batch_ids,expected_counts):
    with db.transaction() as c:
        found=c.execute(select(batches).where(batches.c.id.in_(batch_ids))).mappings().all()
        batch_map={r['id']:dict(r) for r in found}
        if set(batch_map)!=set(batch_ids):raise ValueError('One or more target batches are missing')
        rows=c.execute(select(invitations).where(invitations.c.batch_id.in_(batch_ids)).order_by(
            invitations.c.batch_id,invitations.c.generated_at,invitations.c.id)).mappings().all()
        counts={ident:sum(r['batch_id']==ident for r in rows) for ident in batch_ids}
        for ident,count in expected_counts.items():
            if counts.get(ident)!=count:raise ValueError(f'{ident} has {counts.get(ident,0)} invitations; expected {count}')
        ids=[r['id'] for r in rows];refs=[r['reference'] for r in rows];recipients=[str(r['recipient']).casefold() for r in rows]
        if len(ids)!=len(set(ids)) or len(refs)!=len(set(refs)) or len(recipients)!=len(set(recipients)):
            raise ValueError('Target invitation IDs, references, and recipients must be unique')
        if any(not r['sending_group'] for r in rows):raise ValueError('Every invitation must belong to a persisted sending group')
        invitation_ids=set(ids)
        activity_ids=set(c.execute(select(submissions.c.invitation_id).where(submissions.c.invitation_id.in_(invitation_ids))).scalars())
        activity_ids.update(c.execute(select(jobs.c.invitation_id).where(jobs.c.invitation_id.in_(invitation_ids))).scalars())
        sent_events=set(c.execute(select(events.c.entity_id).where(events.c.entity_id.in_(invitation_ids),
            events.c.event.in_(['INVITATION_PROVIDER_SEND_ACCEPTED','INVITATION_PROVIDER_DELIVERED']))).scalars())
        batch_send_events=set(c.execute(select(events.c.entity_id).where(events.c.entity_id.in_(batch_ids),
            events.c.event=='OPERATOR_REPORTED_SEND')).scalars())
        for r in rows:
            if (r.get('send_status') in {'MANUALLY_CONFIRMED_SENT','PROVIDER_CONFIRMED_SENT','SENT'}
                or r.get('manual_sent_at') or r.get('manual_sent_by') or r.get('provider_message_id')
                or r['id'] in sent_events):
                raise ValueError(f'Invitation {r["id"]} has confirmed sending evidence')
            if r.get('consent_status')!='NOT_RECEIVED':raise ValueError(f'Invitation {r["id"]} has consent activity')
            if r['id'] in activity_ids:raise ValueError(f'Invitation {r["id"]} has a submission or research job')
        for ident,batch in batch_map.items():
            if batch.get('discarded_at'):raise ValueError(f'{ident} is discarded')
            if (batch.get('send_status')=='OPERATOR_REPORTED' or batch.get('send_recorded_at') or batch.get('send_evidence')
                or ident in batch_send_events):
                raise ValueError(f'{ident} has batch-level send evidence')
            if batch['pilot_review_status']=='APPROVED' and _digest(batch['package'] or b'')!=batch.get('pilot_review_sha256'):
                raise ValueError(f'{ident} approved package hash does not match its saved package')
        return {'batches':batch_map,'invitations':[dict(r) for r in rows],'counts':counts}


def _correct_rows(snapshot):
    updated=[];by_batch={ident:[] for ident in snapshot['batches']}
    for source in snapshot['invitations']:
        inv=dict(source)
        if not inv.get('subject'):raise ValueError(f'Invitation {inv["id"]} has no saved subject')
        corrected=_correct_body(inv['body'],inv['form_url'])
        inv['body']=corrected
        updated.append(inv);by_batch[inv['batch_id']].append(inv)
    return updated,by_batch


def _validate_package(payload,rows):
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if archive.testzip():raise ValueError('Corrected package ZIP CRC validation failed')
        names=archive.namelist();manifest=json.loads(archive.read('manifest.json'))
        groups=sorted({r['sending_group'] for r in rows})
        expected={'Invitation_Template.docx','manifest.json','READ-ME.txt',*[f'Part_{g:02}.xlsx' for g in groups]}
        if set(names)!=expected:raise ValueError('Corrected package members do not match its persisted sending groups')
        exported={}
        for group in groups:
            book=load_workbook(io.BytesIO(archive.read(f'Part_{group:02}.xlsx')),read_only=True,data_only=True)
            sheet=book['Invitations'];items=list(sheet.iter_rows(values_only=True));headers=items[0]
            indices={name:headers.index(name) for name in ('invitation_id','invitation_reference','questionnaire_url')}
            exported[group]=[(r[indices['invitation_id']],r[indices['invitation_reference']],r[indices['questionnaire_url']]) for r in items[1:]]
            book.close()
        expected_by_group={g:{r['id']:r for r in rows if r['sending_group']==g} for g in groups}
        for g,values in exported.items():
            if len(values)!=len(expected_by_group[g]) or len({v[0] for v in values})!=len(values):
                raise ValueError(f'Workbook group {g} has duplicate or missing invitation rows')
            for ident,reference,url in values:
                row=expected_by_group[g].get(ident)
                if not row or row['reference']!=reference or row['form_url']!=url:
                    raise ValueError(f'Workbook group {g} does not match persisted invitation membership')
        ids=[ident for values in exported.values() for ident,_,_ in values]
        if len(ids)!=len(rows) or len(set(ids))!=len(ids) or manifest.get('count')!=len(rows):
            raise ValueError('Package invitation count/uniqueness validation failed')
        template=Document(io.BytesIO(archive.read('Invitation_Template.docx')))
        xml='\n'.join(p._p.xml for p in template.paragraphs)
        if rows and any('Click here' in r['body'] for r in rows) and 'HYPERLINK' not in xml:
            raise ValueError('Word template is missing its dynamic questionnaire hyperlink field')
    return {'invitation_count':len(rows),'groups':{str(g):len(v) for g,v in exported.items()},'members':sorted(expected)}


def _archive_originals(snapshot,archive_dir,actor):
    archive={}
    for ident,batch in snapshot['batches'].items():
        folder=archive_dir/ident;folder.mkdir(mode=0o700,parents=True,exist_ok=True);os.chmod(folder,0o700)
        package=batch['package'] or b'';digest=_digest(package)
        pkg_path=folder/'original_package.zip';meta_path=folder/'original_approval.json'
        metadata={'batch_id':ident,'script_id':CORRECTION_ID,'archived_by':actor,'archived_at':now(),
            'original_package_sha256':digest,'original_package_bytes':len(package),
            'pilot_review_status':batch.get('pilot_review_status'),'pilot_review_sha256':batch.get('pilot_review_sha256'),
            'pilot_reviewed_by':batch.get('pilot_reviewed_by'),'pilot_reviewed_at':batch.get('pilot_reviewed_at'),
            'batch_send_status':batch.get('send_status'),'invitation_count':snapshot['counts'][ident]}
        if pkg_path.exists():
            if pkg_path.read_bytes()!=package:raise ValueError(f'Existing archive for {ident} does not match the current package')
            existing=json.loads(meta_path.read_text()) if meta_path.exists() else {}
            keys=('batch_id','script_id','original_package_sha256','pilot_review_status','pilot_review_sha256','pilot_reviewed_by','pilot_reviewed_at')
            if any(existing.get(k)!=metadata.get(k) for k in keys):raise ValueError(f'Existing archive evidence for {ident} does not match')
            metadata=existing
        else:
            _atomic_write(pkg_path,package)
            _atomic_write(meta_path,(json.dumps(metadata,indent=2,sort_keys=True)+'\n').encode())
        archive[ident]={'path':str(pkg_path),'metadata_path':str(meta_path),'sha256':digest,
            'metadata_sha256':_digest(meta_path.read_bytes())}
    return archive


def _atomic_write(path,data):
    fd,temp=tempfile.mkstemp(dir=path.parent,prefix='.stage-')
    try:
        os.fchmod(fd,0o600)
        with os.fdopen(fd,'wb') as f:f.write(data);f.flush();os.fsync(f.fileno())
        os.replace(temp,path)
    finally:
        if os.path.exists(temp):os.unlink(temp)


def correct_batches(db,archive_dir,*,actor='maintenance-script',batch_ids=None,expected_counts=None,apply=False):
    batch_ids=list(batch_ids or TARGETS)
    expected_counts=dict(expected_counts or {k:TARGETS[k] for k in batch_ids})
    archive_dir=_safe_archive_dir(archive_dir)
    snapshot=_load_snapshot(db,batch_ids,expected_counts)
    corrected,by_batch=_correct_rows(snapshot)
    packages={};validations={}
    for ident,rows in by_batch.items():
        original=snapshot['batches'][ident]
        payload=build_package(rows,json.loads(original.get('excluded') or '[]'),original.get('bulk_subject') or '',
            recipients_per_file=250)
        packages[ident]=payload;validations[ident]=_validate_package(payload,rows)
    package_bytes=sum(map(len,packages.values()))
    storage=_storage_status(db,package_bytes+max(5*1024*1024,package_bytes//10))
    with db.transaction() as c:
        completed={}
        for ident in batch_ids:
            event=c.execute(select(events.c.detail).where(events.c.entity_id==ident,
                events.c.event=='INVITATION_BATCH_COPY_CORRECTION_PREPARED').order_by(events.c.created_at.desc()).limit(1)).scalar()
            if event:
                detail=json.loads(event)
                if detail.get('script_id')==CORRECTION_ID and detail.get('new_package_sha256')==_digest(snapshot['batches'][ident]['package'] or b''):
                    completed[ident]=detail
        if len(completed)==len(batch_ids):
            return {'applied':False,'already_applied':True,'batches':validations}
        if completed:raise ValueError('Only some target batches have a correction event; manual reconciliation is required')
    if not apply:return {'applied':False,'already_applied':False,'batches':validations,'archive_dir':str(archive_dir),'storage':storage}
    if storage['sufficient'] is False:
        raise RuntimeError(f'Insufficient database storage headroom for correction: {storage}')
    archived=_archive_originals(snapshot,archive_dir,actor)
    stamp=now()
    with db.transaction(serialized=True) as c:
        current_batches={r['id']:dict(r) for r in c.execute(select(batches).where(batches.c.id.in_(batch_ids))).mappings()}
        if set(current_batches)!=set(batch_ids):raise ValueError('Target batch set changed before correction')
        current_rows={r['id']:dict(r) for r in c.execute(select(invitations).where(invitations.c.batch_id.in_(batch_ids))).mappings()}
        if set(current_rows)!={r['id'] for r in snapshot['invitations']}:
            raise ValueError('Invitation membership changed after correction preflight')
        for ident,batch in current_batches.items():
            before=snapshot['batches'][ident]
            if _digest(batch['package'] or b'')!=_digest(before['package'] or b''):
                raise ValueError(f'{ident} package changed after correction preflight')
            if batch.get('discarded_at'):raise ValueError(f'{ident} was discarded during correction')
        invitation_ids={r['id'] for r in snapshot['invitations']}
        activity_ids=set(c.execute(select(submissions.c.invitation_id).where(submissions.c.invitation_id.in_(invitation_ids))).scalars())
        activity_ids.update(c.execute(select(jobs.c.invitation_id).where(jobs.c.invitation_id.in_(invitation_ids))).scalars())
        sent_events=set(c.execute(select(events.c.entity_id).where(events.c.entity_id.in_(invitation_ids),
            events.c.event.in_(['INVITATION_PROVIDER_SEND_ACCEPTED','INVITATION_PROVIDER_DELIVERED']))).scalars())
        batch_send_events=set(c.execute(select(events.c.entity_id).where(events.c.entity_id.in_(batch_ids),
            events.c.event=='OPERATOR_REPORTED_SEND')).scalars())
        for ident,batch in current_batches.items():
            if (batch.get('send_status')=='OPERATOR_REPORTED' or batch.get('send_recorded_at') or batch.get('send_evidence')
                or ident in batch_send_events):raise ValueError(f'{ident} acquired batch-level send evidence')
        for old in snapshot['invitations']:
            current=current_rows[old['id']]
            stable=('candidate_id','batch_id','reference','recipient','form_url','sending_group')
            if any(current.get(k)!=old.get(k) for k in stable) or current.get('body')!=old.get('body'):
                raise ValueError(f'Invitation {old["id"]} changed during correction')
            if current.get('send_status') in {'MANUALLY_CONFIRMED_SENT','PROVIDER_CONFIRMED_SENT','SENT'} or current.get('manual_sent_at') or current.get('provider_message_id'):
                raise ValueError(f'Invitation {old["id"]} was sent during correction')
            if current.get('consent_status')!='NOT_RECEIVED':raise ValueError(f'Invitation {old["id"]} received consent during correction')
            if old['id'] in activity_ids:raise ValueError(f'Invitation {old["id"]} has consent/research activity')
            if old['id'] in sent_events:raise ValueError(f'Invitation {old["id"]} acquired send event evidence')
        for inv in corrected:
            c.execute(invitations.update().where(invitations.c.id==inv['id']).values(
                body=inv['body'],template_version=inv['template_version']))
        for ident,batch in current_batches.items():
            old=batch
            new_sha=_digest(packages[ident]);archive=archived[ident]
            evidence={'script_id':CORRECTION_ID,'actor':actor,'created_at':stamp,'invitation_count':validations[ident]['invitation_count'],
                'group_counts':validations[ident]['groups'],'previous_package_sha256':_digest(old['package'] or b''),
                'previous_approval_sha256':old.get('pilot_review_sha256'),'previous_review_status':old.get('pilot_review_status'),
                'previous_reviewed_by':old.get('pilot_reviewed_by'),'previous_reviewed_at':old.get('pilot_reviewed_at'),
                'archived_package_path':archive['path'],'archived_package_sha256':archive['sha256'],
                'archived_approval_evidence_path':archive['metadata_path'],'archived_approval_evidence_sha256':archive['metadata_sha256'],
                'new_package_sha256':new_sha,'fresh_approval_required':True}
            c.execute(batches.update().where(batches.c.id==ident).values(package=packages[ident],pilot_review_status='PENDING_REVIEW',
                pilot_review_sha256=None,pilot_reviewed_by=None,pilot_reviewed_at=None))
            c.execute(events.insert().values(id=os.urandom(16).hex(),entity_id=ident,
                event='INVITATION_BATCH_COPY_CORRECTION_PREPARED',detail=dump(evidence),created_at=stamp))
    return {'applied':True,'already_applied':False,'archive_dir':str(archive_dir),'batches':validations,'storage':storage}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url',default=os.environ.get('OUTREACH_V2_DATABASE_URL') or os.environ.get('OUTREACH_DATABASE_URL'))
    parser.add_argument('--archive-dir',required=True)
    parser.add_argument('--actor',default='authorized-maintenance')
    parser.add_argument('--apply',action='store_true',help='Archive originals and atomically replace saved invitation content/packages')
    args=parser.parse_args()
    if not args.url:parser.error('--url or OUTREACH_V2_DATABASE_URL is required')
    print(json.dumps(correct_batches(Database(args.url),args.archive_dir,actor=args.actor,apply=args.apply),indent=2,sort_keys=True))


if __name__=='__main__':main()
