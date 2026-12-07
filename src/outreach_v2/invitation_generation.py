"""Durable, chunked invitation generation. This module prepares review packages only."""
from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, or_, func, bindparam

from . import service
from .db import (batches, candidates, contacts, email_templates, events, invitation_generation_batches,
                 invitation_generation_items, invitations, questionnaires, now, worker_runs)
from .migrate import dump, parse, sha
from .package import build_package
from .template import BULK_SUBJECT, render
from outreach_agent.google_forms_integration import prefilled_form_url

DEFAULT_CHUNK_SIZE = 250
MAX_BATCH_ATTEMPTS = 8
HEARTBEAT_STALE_AFTER = timedelta(minutes=2)
WORKER_LEASE = timedelta(minutes=3)
ACTIVE_STATUSES = ('QUEUED', 'PROCESSING', 'RETRY_PENDING', 'FINALIZING')


def worker_limits():
    """Bound durable generation work per scheduled request; never accept unbounded config."""
    import os
    try:
        chunks=int(os.environ.get('OUTREACH_INVITATION_GENERATION_CHUNKS_PER_TICK','4'))
        size=int(os.environ.get('OUTREACH_INVITATION_GENERATION_CHUNK_SIZE',str(DEFAULT_CHUNK_SIZE)))
    except (TypeError,ValueError) as exc:
        raise ValueError('Invitation generation worker limits must be integers') from exc
    if not 1<=chunks<=4 or not 1<=size<=1000:
        raise ValueError('Invitation generation worker limits exceed safe bounds')
    return chunks,size


def _fingerprint(row):
    fields = ('id', 'kind', 'name', 'website', 'domain', 'industry', 'location', 'suppressed',
              'website_status', 'qualification', 'fixture')
    return sha(dump({key: row.get(key) for key in fields}))


def enqueue(db, selection, request_key, sender_identity=None):
    """Validate the reviewed preview and durably snapshot the eligible candidates."""
    if not isinstance(request_key, str) or not 16 <= len(request_key) <= 128:
        raise ValueError('A stable request key is required')
    if not isinstance(selection, dict) or set(selection) - {'ids', 'filters', 'all_matching', 'recipient_choices', 'preview_sha256', 'recipients_per_file', 'sender_email'}:
        raise ValueError('Invalid selection')
    if not selection.get('preview_sha256'):
        raise ValueError('Review the current recipient preview before generating a batch')
    selection_core = {k: v for k, v in selection.items() if k != 'preview_sha256'}
    selection_hash = sha(dump(selection_core))
    with db.transaction(serialized=True) as c:
        prior = c.execute(select(batches).where(batches.c.request_key == request_key)).mappings().first()
        if prior:
            if prior['selection_hash'] != selection_hash:
                raise ValueError('Request key belongs to a different selection')
            state = c.execute(select(invitation_generation_batches).where(
                invitation_generation_batches.c.batch_id == prior['id'])).mappings().first()
            return {'batch_id': prior['id'], 'generation_status': state['status'] if state else 'COMPLETED',
                    'total_items': state['total_items'] if state else 0,
                    'completed_items': state['completed_items'] if state else 0,
                    'invitation_count': c.scalar(select(func.count()).select_from(invitations).where(
                        invitations.c.batch_id == prior['id'])),
                    'idempotent_replay': True}

        context = {}
        review_selection={k:v for k,v in selection.items() if k not in {'recipients_per_file','sender_email'}}
        review = service._preview_in_transaction(c, review_selection, context=context)
        if review['preview_sha256'] != selection['preview_sha256']:
            raise ValueError('Recipient eligibility changed after review; refresh the preview before generating')
        recipients_per_file=selection_core.get('recipients_per_file',250)
        if type(recipients_per_file) is not int or not 1<=recipients_per_file<=10000:
            raise ValueError('Recipients per Excel file must be an integer from 1 to 10000')
        eligible = context.get('eligible', [])
        if not eligible:
            raise ValueError('No eligible invitations: ' + dump(review['excluded']) + '; no invitations were created')

        questionnaire = context.get('questionnaire')
        template = context.get('invitation_template')
        if template:template=dict(template)
        else:
            from .template import DEFAULT_INVITATION_BODY,DEFAULT_INVITATION_SUBJECT
            import os
            template={'subject':DEFAULT_INVITATION_SUBJECT,'body':DEFAULT_INVITATION_BODY,
                'reply_to':os.environ.get('OUTREACH_REPLY_TO',''),
                'researcher_name':os.environ.get('OUTREACH_RESEARCHER_NAME',''),
                'university_affiliation':os.environ.get('OUTREACH_UNIVERSITY_AFFILIATION','')}
        import os
        fallback_email=(sender_identity or {}).get('email') or os.environ.get('OUTREACH_INVITATION_SENDER') or os.environ.get('OUTREACH_REPLY_TO')
        fallback_name=(sender_identity or {}).get('full_name') or os.environ.get('OUTREACH_RESEARCHER_NAME','')
        if not template.get('sender'):template['sender']=fallback_email
        if not template.get('sender_name'):template['sender_name']=fallback_name
        if sender_identity:
            selected_email=str(sender_identity.get('email') or '').strip()
            selected_name=str(sender_identity.get('sender_name') or sender_identity.get('full_name') or '').strip()
            selected_reply_to=str(sender_identity.get('reply_to') or selected_email).strip()
            if not selected_email or not selected_name or not selected_reply_to:
                raise ValueError('Selected sender metadata is incomplete')
            template['sender']=selected_email
            template['sender_name']=selected_name
            template['reply_to']=selected_reply_to
        batch_id = 'batch-' + uuid.uuid4().hex
        stamp = now()
        snapshot = {
            'selection_hash': selection_hash,
            'questionnaire': dict(questionnaire) if questionnaire else None,
            'template': template,
            'bulk_subject': BULK_SUBJECT,
            'recipients_per_file': recipients_per_file,
            'selection': selection_core,
        }
        c.execute(batches.insert().values(id=batch_id, request_key=request_key, selection_hash=selection_hash,
            created_at=stamp, bulk_subject=BULK_SUBJECT, pilot_review_status='GENERATING',
            excluded=dump(review['excluded'])))
        c.execute(invitation_generation_batches.insert().values(batch_id=batch_id, status='QUEUED',
            selection_snapshot=dump(snapshot), excluded_snapshot=dump(review['excluded']),
            total_items=len(eligible), completed_items=0, attempts=0, created_at=stamp, updated_at=stamp))
        items = []
        choices = selection_core.get('recipient_choices') or {}
        for ordinal, (row, recipient) in enumerate(eligible):
            items.append({'id': f'{batch_id}-item-{ordinal:04d}', 'batch_id': batch_id, 'ordinal': ordinal,
                'candidate_id': row['id'], 'candidate_snapshot': dump({
                    'fingerprint': _fingerprint(row), 'recipient_choice': choices.get(row['id'])}),
                'recipient': recipient, 'status': 'PENDING', 'created_at': stamp})
            if len(items) == 100:
                c.execute(invitation_generation_items.insert(), items)
                items.clear()
        if items:
            c.execute(invitation_generation_items.insert(), items)
        c.execute(events.insert().values(id=uuid.uuid4().hex, entity_id=batch_id,
            event='INVITATION_BATCH_QUEUED', detail=dump({'selected_total': review['selected_total'],
                'eligible_total': len(eligible), 'excluded_total': review['excluded_count'],
                'preview_sha256': review['preview_sha256'], 'chunk_size': DEFAULT_CHUNK_SIZE}), created_at=stamp))
        return {'batch_id': batch_id, 'generation_status': 'QUEUED', 'total_items': len(eligible),
                'completed_items': 0, 'invitation_count': None, 'idempotent_replay': False}


def _invitation_row(c, row, recipient, template, questionnaire, saved_contact):
    fields = parse(questionnaire['field_map']) if questionnaire else {}
    form_url = questionnaire['form_url'] if questionnaire else None
    entry_id = fields.get('invitation_reference_entry_id') if questionnaire else None
    invitation_id = 'inv-' + uuid.uuid4().hex
    reference = 'GEO-' + secrets.token_hex(16).upper()
    url = prefilled_form_url(reference, form_url=form_url, entry_id=entry_id)
    subject, body = render(row['name'], url, reference, template_config=template)
    if not saved_contact or (saved_contact.get('email') or '').strip().casefold() != recipient.strip().casefold():
        raise ValueError('Selected recipient contact disappeared while preparing the draft')
    authority = {'method': 'PUBLIC_FIRST_PARTY_EVIDENCE', 'website': row['website'],
        'contact_verification': saved_contact.get('verification') or 'UNKNOWN',
        'contact_verification_current': service.contact_verification_is_fresh(saved_contact),
        'contact_source_url': saved_contact.get('source_url'),
        'contact_source_checksum': saved_contact.get('source_checksum')}
    if row['fixture']:
        fixture = service.OWNER_TEST_FIXTURES.get(row['id'])
        if (not fixture or not service.owner_test_recipient_authorized(c, row, recipient,
                saved_contacts=[saved_contact] if saved_contact else None)):
            raise ValueError('Owner recipient binding mismatch')
        authority = {'method': 'OWNER_BINDING', 'website': row['website'],
            'recipient': fixture['recipient'], 'representative': fixture['recipient']}
    env = __import__('os').environ
    return dict(id=invitation_id, candidate_id=row['id'], batch_id=None, reference=reference,
        recipient=recipient, website=row['website'], company_name=row['name'], subject=subject, body=body,
        form_url=url, template_version=(f"invitation-template-v{template['version']}" if template and template.get('version') else service.VERSION),
        questionnaire_id=questionnaire['id'] if questionnaire else None,
        researcher_name=(template['researcher_name'] if template else env.get('OUTREACH_RESEARCHER_NAME')),
        university_affiliation=(template['university_affiliation'] if template else env.get('OUTREACH_UNIVERSITY_AFFILIATION')),
        reply_to=(template['reply_to'] if template else env.get('OUTREACH_REPLY_TO')),
        sender_name=(template.get('sender_name') if template else (env.get('OUTREACH_INVITATION_SENDER_NAME') or env.get('OUTREACH_RESEARCHER_NAME'))),
        sender_email=(template['sender'] if template else (env.get('OUTREACH_INVITATION_SENDER') or env.get('OUTREACH_REPLY_TO'))),
        generated_at=now(), send_status='DRAFT_GENERATED',
        consent_status='NOT_RECEIVED', authority=dump(authority))


def process_one(db, *, chunk_size=DEFAULT_CHUNK_SIZE, batch_id=None):
    if type(chunk_size) is not int or not 1 <= chunk_size <= 1000:
        raise ValueError('Invitation generation chunk size must be between 1 and 1000')
    token = uuid.uuid4().hex
    stamp = now()
    finalization=None
    with db.transaction(serialized=True) as c:
        eligibility = [invitation_generation_batches.c.status.in_(ACTIVE_STATUSES),
            invitation_generation_batches.c.recovery_attempts < MAX_BATCH_ATTEMPTS,
            or_(invitation_generation_batches.c.next_attempt_at.is_(None), invitation_generation_batches.c.next_attempt_at <= stamp),
            or_(invitation_generation_batches.c.lease_until.is_(None), invitation_generation_batches.c.lease_until < stamp)]
        if batch_id: eligibility.append(invitation_generation_batches.c.batch_id == batch_id)
        gen = c.execute(select(invitation_generation_batches).where(*eligibility)
            .order_by(invitation_generation_batches.c.created_at).limit(1)).mappings().first()
        if not gen: return None
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id == gen['batch_id']).values(
                status='FINALIZING' if gen['status']=='FINALIZING' else 'PROCESSING', lease_token=token,
                lease_until=(datetime.now(timezone.utc) + WORKER_LEASE).isoformat(),
                attempts=gen['attempts'] + 1, updated_at=stamp, last_heartbeat_at=stamp, error=None))
        pending = c.execute(select(invitation_generation_items).where(
            invitation_generation_items.c.batch_id == gen['batch_id'],
            invitation_generation_items.c.status == 'PENDING').order_by(
                invitation_generation_items.c.ordinal).limit(chunk_size)).mappings().all()
        snapshot = parse(gen['selection_snapshot'])
        config = snapshot['template']
        questionnaire = snapshot['questionnaire']
        rows_by_id = {r['id']: dict(r) for r in c.execute(select(candidates).where(
            candidates.c.id.in_([i['candidate_id'] for i in pending]))).mappings()} if pending else {}
        lookup = service._generation_lookup(c, list(rows_by_id.values())) if rows_by_id else None
        generated = []
        item_updates = []
        for item in pending:
            frozen = parse(item['candidate_snapshot'])
            row = rows_by_id.get(item['candidate_id'])
            reason = None
            if row is None or _fingerprint(row) != frozen['fingerprint']:
                reason = 'Candidate changed after the reviewed selection snapshot'
            else:
                recipient, reasons = service.eligible_recipient(c, row, frozen.get('recipient_choice'), lookup=lookup)
                if recipient != item['recipient'] or reasons:
                    reason = '; '.join(reasons) or 'Authorized recipient changed after review'
                elif item['recipient'].strip().casefold() in lookup['confirmed_sent_recipients']:
                    reason = 'Recipient already has a confirmed sent invitation; duplicate generation is blocked'
            if reason:
                item_updates.append({'_item_id':item['id'],'_status':'SKIPPED',
                    '_invitation_id':None,'_error':reason})
                continue
            try:
                saved_contact = next((contact for contact in lookup['contacts_by_candidate'].get(row['id'], [])
                    if (contact.get('email') or '').strip().casefold() == item['recipient'].strip().casefold()), None)
                invitation = _invitation_row(c, row, item['recipient'], config, questionnaire, saved_contact)
                invitation['batch_id'] = gen['batch_id']
                invitation['sending_group'] = item['ordinal'] // snapshot.get('recipients_per_file',250) + 1
            except (ValueError, TypeError) as exc:
                item_updates.append({'_item_id':item['id'],'_status':'FAILED',
                    '_invitation_id':None,'_error':str(exc)[:500]})
                continue
            item_updates.append({'_item_id':item['id'],'_status':'GENERATED',
                '_invitation_id':invitation['id'],'_error':None})
            generated.append(invitation)
        # Keep all chunk writes in the existing transaction, but send rows to
        # the database as executemany batches instead of one round trip per
        # invitation and per item. A database error still rolls back the whole
        # chunk, leaving its durable snapshot safe to replay.
        if generated:
            c.execute(invitations.insert(), generated)
        if item_updates:
            item_update = invitation_generation_items.update().where(
                invitation_generation_items.c.id == bindparam('_item_id')).values(
                    status=bindparam('_status'), invitation_id=bindparam('_invitation_id'),
                    error=bindparam('_error'))
            c.execute(item_update, item_updates)
        completed = c.scalar(select(invitation_generation_items.c.id).where(
            invitation_generation_items.c.batch_id == gen['batch_id'],
            invitation_generation_items.c.status == 'PENDING').limit(1)) is None
        skipped_failed = c.scalar(select(invitation_generation_items.c.id).where(
            invitation_generation_items.c.batch_id == gen['batch_id'],
            invitation_generation_items.c.status.in_(['SKIPPED', 'FAILED'])).limit(1)) is not None
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id == gen['batch_id'],
            invitation_generation_batches.c.lease_token == token).values(
                status='FINALIZING' if completed else 'PROCESSING', completed_items=gen['completed_items'] + len(pending),
                lease_until=(datetime.now(timezone.utc) + WORKER_LEASE).isoformat() if completed else None,
                lease_token=token if completed else None, updated_at=now(),last_heartbeat_at=now()))
        c.execute(events.insert().values(id=uuid.uuid4().hex, entity_id=gen['batch_id'],
            event='INVITATION_BATCH_CHUNK_COMPLETED', detail=dump({'processed': len(pending),
                'generated': len(generated), 'remaining': max(0, gen['total_items'] - gen['completed_items'] - len(pending))}),
            created_at=now()))
        if not completed:
            return {'batch_id': gen['batch_id'], 'status': 'PROCESSING',
                    'completed_items': gen['completed_items'] + len(pending), 'total_items': gen['total_items']}
        invitations_for_package = [dict(r) for r in c.execute(select(invitations).where(
            invitations.c.batch_id == gen['batch_id']).order_by(invitations.c.sending_group,
                invitations.c.company_name,invitations.c.id)).mappings()]
        excluded = parse(gen['excluded_snapshot'])
        for item in c.execute(select(invitation_generation_items).where(
                invitation_generation_items.c.batch_id == gen['batch_id'],
                invitation_generation_items.c.status.in_(['SKIPPED', 'FAILED'])).order_by(
                    invitation_generation_items.c.ordinal)).mappings():
            excluded.append({'candidate_id': item['candidate_id'], 'reasons': [item['error'] or item['status']]})
        if not invitations_for_package:
            c.execute(invitation_generation_batches.update().where(
                invitation_generation_batches.c.batch_id == gen['batch_id']).values(
                    status='BLOCKED', error='No eligible invitations survived final validation', lease_token=None,
                    lease_until=None, updated_at=now()))
            c.execute(batches.update().where(batches.c.id == gen['batch_id']).values(
                pilot_review_status='BLOCKED_INCOMPLETE', excluded=dump(excluded)))
            return {'batch_id': gen['batch_id'], 'status': 'BLOCKED', 'completed_items': gen['total_items'],
                    'total_items': gen['total_items']}
        finalization=(gen['batch_id'],token,invitations_for_package,excluded,snapshot['bulk_subject'],
                      skipped_failed or bool(excluded),gen['total_items'])
    batch_id,lease_token,package_rows,excluded,bulk_subject,has_exclusions,total_items=finalization

    def package_heartbeat(_processed,_total):
        heartbeat=now()
        with db.transaction() as c:
            changed=c.execute(invitation_generation_batches.update().where(
                invitation_generation_batches.c.batch_id==batch_id,
                invitation_generation_batches.c.status=='FINALIZING',
                invitation_generation_batches.c.lease_token==lease_token).values(
                    last_heartbeat_at=heartbeat,
                    lease_until=(datetime.now(timezone.utc)+WORKER_LEASE).isoformat())).rowcount
            if changed!=1:raise RuntimeError('Invitation package finalization lease was lost')

    package=build_package(package_rows,excluded,bulk_subject,
        recipients_per_file=snapshot.get('recipients_per_file',250),progress_callback=package_heartbeat)
    digest=hashlib.sha256(package).hexdigest()
    final_status='COMPLETED_WITH_EXCLUSIONS' if has_exclusions else 'COMPLETED'
    with db.transaction(serialized=True) as c:
        current=c.execute(select(invitation_generation_batches.c.status,
            invitation_generation_batches.c.lease_token).where(
                invitation_generation_batches.c.batch_id==batch_id)).first()
        if not current or current.status!='FINALIZING' or current.lease_token!=lease_token:
            return {'batch_id':batch_id,'status':current.status if current else 'UNKNOWN',
                    'completed_items':total_items,'total_items':total_items}
        c.execute(batches.update().where(batches.c.id==batch_id).values(
            package=package,excluded=dump(excluded),pilot_review_status='PENDING_REVIEW'))
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==batch_id,
            invitation_generation_batches.c.lease_token==lease_token,
            invitation_generation_batches.c.status=='FINALIZING').values(
                status=final_status,lease_token=None,lease_until=None,updated_at=now(),
                last_heartbeat_at=now(),error=None,selection_snapshot='{}',excluded_snapshot='[]'))
        c.execute(invitation_generation_items.delete().where(
            invitation_generation_items.c.batch_id==batch_id))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=batch_id,event='INVITATION_BATCH_GENERATED',
            detail=dump({'count':len(package_rows),'excluded':service.recipient_exclusion_count(excluded),'package_sha256':digest}),created_at=now()))
    return {'batch_id':batch_id,'status':final_status,'completed_items':total_items,
            'total_items':total_items,'invitation_count':len(package_rows),'package_sha256':digest}


def process_pending(db, *, max_batches=1, chunk_size=DEFAULT_CHUNK_SIZE):
    if type(max_batches) is not int or not 0 <= max_batches <= 4:
        raise ValueError('At most four invitation generation chunks may be processed per scheduler tick')
    results=[]
    for _ in range(max_batches):
        target=None
        try:
            stamp=now()
            with db.transaction() as c:
                target=c.execute(select(invitation_generation_batches.c.batch_id).where(
                    invitation_generation_batches.c.status.in_(ACTIVE_STATUSES),
                    invitation_generation_batches.c.recovery_attempts<MAX_BATCH_ATTEMPTS,
                    or_(invitation_generation_batches.c.next_attempt_at.is_(None),
                        invitation_generation_batches.c.next_attempt_at<=stamp),
                    or_(invitation_generation_batches.c.lease_until.is_(None),
                        invitation_generation_batches.c.lease_until<stamp)).order_by(
                            invitation_generation_batches.c.created_at).limit(1)).scalar_one_or_none()
            if target is None:break
            result=process_one(db,chunk_size=chunk_size,batch_id=target)
        except Exception as exc:
            # Target the exact batch claimed above. An exception in package
            # construction must not strand one batch while marking an older one.
            try:
                with db.transaction(serialized=True) as c:
                    gen=c.execute(select(invitation_generation_batches).where(
                        invitation_generation_batches.c.batch_id==target,
                        invitation_generation_batches.c.status.in_(ACTIVE_STATUSES)).limit(1)).mappings().first() if target else None
                    if gen:
                        if isinstance(exc,(ValueError,TypeError)):
                            diagnostic=str(exc)[:300]
                        elif gen['status']=='FINALIZING':
                            diagnostic=type(exc).__name__+'; saved invitation rows retained for package finalization recovery'
                        else:
                            diagnostic=type(exc).__name__+'; generation chunk rolled back and remains recoverable'
                        attempts=gen['recovery_attempts']+1
                        blocked=attempts>=MAX_BATCH_ATTEMPTS
                        retry=None if blocked else (datetime.now(timezone.utc)+timedelta(seconds=60)).isoformat()
                        c.execute(invitation_generation_batches.update().where(
                            invitation_generation_batches.c.batch_id==gen['batch_id']).values(
                                status='BLOCKED' if blocked else 'RETRY_PENDING',error=diagnostic,
                                next_attempt_at=retry,recovery_attempts=attempts,lease_token=None,lease_until=None,updated_at=now()))
                        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=gen['batch_id'],
                            event='INVITATION_BATCH_CHUNK_BLOCKED' if blocked else 'INVITATION_BATCH_CHUNK_RETRY_PENDING',
                            detail=dump({'error':diagnostic,'attempts':attempts}),created_at=now()))
                        results.append({'batch_id':gen['batch_id'],'status':'BLOCKED' if blocked else 'RETRY_PENDING',
                            'completed_items':gen['completed_items'],'total_items':gen['total_items'],'error':diagnostic})
            except Exception:
                pass
            break
        if result is None:break
        results.append(result)
        if result['status'] not in {'PROCESSING'}:break
    return results


def progress(db, batch_id):
    with db.transaction() as c:
        gen=c.execute(select(invitation_generation_batches).where(
            invitation_generation_batches.c.batch_id==batch_id)).mappings().first()
        batch=c.execute(select(batches).where(batches.c.id==batch_id)).mappings().first()
        if not batch:raise LookupError('Invitation batch not found')
        if not gen:
            return {'batch_id':batch_id,'status':'COMPLETED','completed_items':0,'total_items':0,
                    'completed_count':0,'pending_items':0,'processing_items':0,'generated_items':0,
                    'failed_items':0,'skipped_items':0,'invitation_count':c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==batch_id)),
                    'display_status':'COMPLETED','last_heartbeat_at':None,'last_checkpoint_at':None,'error':None}
        count=c.scalar(select(func.count()).select_from(invitations).where(invitations.c.batch_id==batch_id))
        state_counts={row['item_status']:int(row['item_count']) for row in c.execute(
            select(invitation_generation_items.c.status.label('item_status'),
                func.count().label('item_count')).where(
                invitation_generation_items.c.batch_id==batch_id).group_by(
                    invitation_generation_items.c.status)).mappings()}
        completed={'GENERATED','SKIPPED','FAILED'}
        heartbeat=gen.get('last_heartbeat_at')
        checkpoint=gen.get('updated_at')
        display_status=generation_display_status(dict(gen))
        finalized=gen['status'] in {'COMPLETED','COMPLETED_WITH_EXCLUSIONS'} and batch.get('package') is not None
        return {'batch_id':batch_id,'status':gen['status'],'completed_items':gen['completed_items'],
                'completed_count':gen['completed_items'] if finalized else sum(state_counts.get(key,0) for key in completed),
                'pending_items':state_counts.get('PENDING',0),'processing_items':state_counts.get('PROCESSING',0),
                'generated_items':count if finalized else state_counts.get('GENERATED',0),'failed_items':state_counts.get('FAILED',0),
                'skipped_items':state_counts.get('SKIPPED',0),
                'total_items':gen['total_items'],'invitation_count':count,'error':gen['error'],
                'display_status':display_status,'last_heartbeat_at':heartbeat,'last_checkpoint_at':checkpoint,
                'review_status':batch['pilot_review_status'],'download_available':batch['pilot_review_status']=='APPROVED'}


def generation_display_status(gen):
    """Expose a stable user-facing state without rewriting persisted lifecycle status."""
    status=gen.get('status')
    if status in {'COMPLETED','COMPLETED_WITH_EXCLUSIONS'}:return 'COMPLETED'
    if status in {'BLOCKED','FAILED'}:return 'FAILED'
    if status not in ACTIVE_STATUSES:return status or 'UNKNOWN'
    heartbeat=gen.get('last_heartbeat_at')
    touched=heartbeat or gen.get('updated_at') or gen.get('created_at')
    try:
        touched_at=datetime.fromisoformat(str(touched).replace('Z','+00:00'))
        if touched_at.tzinfo is None:touched_at=touched_at.replace(tzinfo=timezone.utc)
        fresh=(datetime.now(timezone.utc)-touched_at)<=HEARTBEAT_STALE_AFTER
    except (TypeError,ValueError):
        fresh=False
    if heartbeat and fresh:return 'RUNNING'
    if status=='QUEUED' and fresh:return 'QUEUED'
    return 'STALLED'


def has_due_work(db):
    """Return whether a durable generation snapshot is ready for a worker tick."""
    stamp=now()
    with db.transaction() as c:
        return c.execute(select(invitation_generation_batches.c.batch_id).where(
            invitation_generation_batches.c.status.in_(ACTIVE_STATUSES),
            invitation_generation_batches.c.recovery_attempts<MAX_BATCH_ATTEMPTS,
            or_(invitation_generation_batches.c.next_attempt_at.is_(None),
                invitation_generation_batches.c.next_attempt_at<=stamp),
            or_(invitation_generation_batches.c.lease_until.is_(None),
                invitation_generation_batches.c.lease_until<stamp)).limit(1)).first() is not None


def _record_heartbeat(db):
    stamp=now()
    with db.transaction() as c:
        gen=c.execute(select(invitation_generation_batches.c.batch_id).where(
            invitation_generation_batches.c.status.in_(ACTIVE_STATUSES),
            invitation_generation_batches.c.recovery_attempts<MAX_BATCH_ATTEMPTS,
            or_(invitation_generation_batches.c.next_attempt_at.is_(None),
                invitation_generation_batches.c.next_attempt_at<=stamp),
            or_(invitation_generation_batches.c.lease_until.is_(None),
                invitation_generation_batches.c.lease_until<stamp)).order_by(
                    invitation_generation_batches.c.created_at).limit(1)).first()
        if gen:
            c.execute(invitation_generation_batches.update().where(
                invitation_generation_batches.c.batch_id==gen.batch_id).values(last_heartbeat_at=stamp))


def _record_tick_failure(db, error):
    stamp=now()
    with db.transaction() as c:
        gen=c.execute(select(invitation_generation_batches).where(
            invitation_generation_batches.c.status.in_(ACTIVE_STATUSES),
            invitation_generation_batches.c.recovery_attempts<MAX_BATCH_ATTEMPTS,
            or_(invitation_generation_batches.c.next_attempt_at.is_(None),
                invitation_generation_batches.c.next_attempt_at<=stamp),
            or_(invitation_generation_batches.c.lease_until.is_(None),
                invitation_generation_batches.c.lease_until<stamp)).order_by(
                    invitation_generation_batches.c.created_at).limit(1)).mappings().first()
        if not gen:return
        attempts=gen['recovery_attempts']+1
        blocked=attempts>=MAX_BATCH_ATTEMPTS
        retry=None if blocked else (datetime.now(timezone.utc)+timedelta(seconds=60)).isoformat()
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==gen['batch_id']).values(
                status='BLOCKED' if blocked else 'RETRY_PENDING',error=error,
                recovery_attempts=attempts,next_attempt_at=retry,lease_token=None,
                lease_until=None,updated_at=stamp))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=gen['batch_id'],
            event='INVITATION_BATCH_WORKER_ERROR',detail=dump({'error':error,'attempts':attempts}),created_at=stamp))


def resume(db,batch_id):
    """Explicitly resume the same durable snapshot after bounded automatic retries."""
    with db.transaction(serialized=True) as c:
        gen=c.execute(select(invitation_generation_batches).where(
            invitation_generation_batches.c.batch_id==batch_id)).mappings().first()
        if not gen:raise LookupError('Invitation generation batch not found')
        if gen['status']!='BLOCKED':raise ValueError('Only a blocked generation batch can be resumed')
        if gen['lease_token'] or (gen['lease_until'] and gen['lease_until']>now()):
            raise ValueError('Invitation generation batch still has an active worker lease')
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==batch_id).values(
                status='RETRY_PENDING',recovery_attempts=0,next_attempt_at=now(),lease_token=None,
                lease_until=None,error=None,updated_at=now()))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=batch_id,
            event='INVITATION_BATCH_RECOVERY_AUTHORIZED',detail=dump({'prior_recovery_attempts':gen['recovery_attempts'],
                'cumulative_worker_attempts':gen['attempts'],'completed_items':gen['completed_items'],
                'snapshot_sha256':sha(gen['selection_snapshot'])}),created_at=now()))
        return {'batch_id':batch_id,'status':'RETRY_PENDING','completed_items':gen['completed_items'],
                'total_items':gen['total_items'],'preserved_snapshot':True}


def recover_finalization(db,batch_id,actor):
    """Requeue only package assembly after verifying every saved result matches.

    This never reruns recipient validation or creates invitations. It is an
    audited recovery for an interrupted package build whose durable item and
    invitation records are already complete.
    """
    stamp=now()
    with db.transaction(serialized=True) as c:
        gen=c.execute(select(invitation_generation_batches).where(
            invitation_generation_batches.c.batch_id==batch_id)).mappings().first()
        if not gen:raise LookupError('Invitation generation batch not found')
        if gen['status'] not in {'FINALIZING','RETRY_PENDING','BLOCKED'}:
            raise ValueError('Only a stalled finalization can be recovered')
        try:
            lease_until=datetime.fromisoformat(str(gen['lease_until']).replace('Z','+00:00')) if gen['lease_until'] else None
            if lease_until and lease_until.tzinfo is None:lease_until=lease_until.replace(tzinfo=timezone.utc)
        except (TypeError,ValueError):
            lease_until=None
        if gen['lease_token'] and lease_until and lease_until>datetime.now(timezone.utc):
            raise ValueError('Finalization still has an active worker lease; wait for it to expire')
        rows=c.execute(select(invitation_generation_items.c.status,
            invitation_generation_items.c.invitation_id).where(
                invitation_generation_items.c.batch_id==batch_id)).all()
        if len(rows)!=gen['total_items'] or gen['completed_items']!=gen['total_items']:
            raise ValueError('Finalization recovery requires every generation item to be terminal')
        if any(row.status not in {'GENERATED','FAILED','SKIPPED'} for row in rows):
            raise ValueError('Finalization recovery found pending or processing generation items')
        generated_ids=[row.invitation_id for row in rows if row.status=='GENERATED']
        if any(not ident for ident in generated_ids) or len(generated_ids)!=len(set(generated_ids)):
            raise ValueError('Saved generated-item references are incomplete or duplicated')
        persisted_ids=set(c.scalars(select(invitations.c.id).where(
            invitations.c.batch_id==batch_id)).all())
        if set(generated_ids)!=persisted_ids:
            raise ValueError('Saved invitation rows do not match the completed generation results')
        if not persisted_ids:
            raise ValueError('There are no persisted invitations to finalize')
        heartbeat=gen.get('last_heartbeat_at')
        heartbeat_at=None
        if heartbeat:
            try:
                heartbeat_at=datetime.fromisoformat(str(heartbeat).replace('Z','+00:00'))
                if heartbeat_at.tzinfo is None:heartbeat_at=heartbeat_at.replace(tzinfo=timezone.utc)
            except (TypeError,ValueError):
                heartbeat_at=None
        if heartbeat_at and datetime.now(timezone.utc)-heartbeat_at<=HEARTBEAT_STALE_AFTER:
            raise ValueError('Finalization has recent worker progress; wait before recovering')
        c.execute(invitation_generation_batches.update().where(
            invitation_generation_batches.c.batch_id==batch_id).values(
                status='RETRY_PENDING',next_attempt_at=stamp,recovery_attempts=0,
                lease_token=None,lease_until=None,error=None,updated_at=stamp))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=batch_id,
            event='INVITATION_PACKAGE_FINALIZATION_RECOVERY_REQUESTED',
            detail=dump({'actor':actor,'timestamp':stamp,'item_count':len(rows),
                'persisted_invitation_count':len(persisted_ids),'reused_saved_results':True}),created_at=stamp))
        return {'batch_id':batch_id,'status':'RETRY_PENDING','completed_items':gen['completed_items'],
            'total_items':gen['total_items'],'invitation_count':len(persisted_ids),
            'reused_saved_results':True,'runner_will_finalize':True}


def tick(db):
    """One auditable durable worker invocation; handles invitation drafts only."""
    run_id=uuid.uuid4().hex
    with db.transaction() as c:
        c.execute(worker_runs.insert().values(id=run_id,started_at=now(),status='RUNNING',detail='{}'))
    error=None
    try:
        _record_heartbeat(db)
        max_batches,chunk_size=worker_limits()
        results=process_pending(db,max_batches=max_batches,chunk_size=chunk_size)
    except Exception as exc:
        results=[]
        error=(str(exc)[:300] if isinstance(exc,(ValueError,TypeError)) else
               'Invitation generation worker failed; durable batch state remains available for recovery')
        try:_record_tick_failure(db,error)
        except Exception:pass
    needs_attention=bool(error) or any(item.get('status') in {'RETRY_PENDING','BLOCKED'} for item in results)
    result={'worker_run_id':run_id,'status':'ATTENTION_REQUIRED' if needs_attention else 'COMPLETED',
            'processed_chunks':len(results),'invitation_generation':results,
            'error':error,'external_provider_calls':0,'emails_sent':0}
    with db.transaction() as c:
        c.execute(worker_runs.update().where(worker_runs.c.id==run_id).values(
            finished_at=now(),status=result['status'],detail=dump(result)))
    return result
