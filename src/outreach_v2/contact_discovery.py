"""Disabled-by-default, durable deterministic contact discovery.

This workflow is separate from invitations and research. A
finding is preserved independently; only a newly discovered, source-backed
general business email can be inserted as a new contact. Historical contacts
are never overwritten by recovery.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import json
import logging
import os
import re
import socket
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .contact_purpose import GENERAL_LABEL, classify_public_contact_purpose
from .db import (candidates, contacts, contact_discovery_campaigns as campaigns,
    contact_discovery_domains as domains, contact_discovery_findings as findings,
    contact_discovery_items as items, events, invitations, submissions, suppressions, now)
from .migrate import dump
from .service import (EMAIL, contact_block_reasons_for, contact_is_authorized, exact_email_in_evidence,
    has_confirmed_sent_invitation, invitation_contacts, invitation_readiness_expression,
    same_site)

log=logging.getLogger(__name__)
EMAIL_RE=re.compile(r"(?<![\w.+-])([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})(?![\w-])",re.I)
CONTACT_PATH_RE=re.compile(r"(?:^|/)(?:contact(?:us|[-_][a-z0-9-]+)?|about|locations?)(?:/|$)",re.I)
TERMINAL={'EMAIL_FOUND','NO_PUBLIC_EMAIL_FOUND','CONTACT_FORM_ONLY','ACCESS_BLOCKED','ROBOTS_DENIED',
    'RATE_LIMITED','FETCH_FAILED','EXTRACTION_FAILED','PURPOSE_REJECTED','EVIDENCE_REJECTED',
    'INVITATION_INELIGIBLE','MANUAL_REVIEW_REQUIRED'}
ACTIVE={'QUEUED','PROCESSING','RETRY_PENDING'}
MAX_BODY_BYTES=512_000
MAX_PAGE_BYTES=512_000
MAX_REDIRECTS_PER_PAGE=5
MAX_PAGES_PER_CANDIDATE=4
MAX_BROWSER_REQUESTS_PER_PAGE=24
LEASE_SECONDS=300


def enabled():
    return os.environ.get('OUTREACH_CONTACT_DISCOVERY_ENABLED','false').strip().casefold() in {'1','true','yes','on'}


def browser_enabled():
    return enabled() and os.environ.get('OUTREACH_CONTACT_DISCOVERY_BROWSER_ENABLED','false').strip().casefold() in {'1','true','yes','on'}


def _stamp(value=None):return (value or datetime.now(timezone.utc)).isoformat()


def _candidate_ineligible(c):
    prohibited_consent=exists(select(invitations.c.id).where(
        invitations.c.candidate_id==c.c.id,invitations.c.consent_status.in_(['DECLINED','AUTHORIZED'])))
    declined_response=exists(select(submissions.c.id).select_from(
        submissions.join(invitations,submissions.c.invitation_id==invitations.c.id)).where(
            invitations.c.candidate_id==c.c.id,submissions.c.status=='DECLINED'))
    return or_(c.c.suppressed.is_(True),c.c.fixture.is_(True),has_confirmed_sent_invitation(c.c.id),
        prohibited_consent,declined_response)


def _scope_query(scope):
    if scope not in {'A','B','C'}:raise ValueError('Scope must be A, B, or C')
    contact_exists=exists(select(contacts.c.id).where(contacts.c.candidate_id==candidates.c.id))
    stored_email=exists(select(contacts.c.id).where(contacts.c.candidate_id==candidates.c.id,
        contacts.c.email.is_not(None),func.trim(contacts.c.email)!=''))
    known_page=exists(select(contacts.c.id).where(contacts.c.candidate_id==candidates.c.id,
        or_(func.upper(func.coalesce(contacts.c.kind,''))=='CONTACT_PAGE',
            contacts.c.url.regexp_match(r'(?i)https?://[^/]+/(?:[^?#]*(?:contact|about|location)[^?#]*)'),
            contacts.c.source_url.regexp_match(r'(?i)https?://[^/]+/(?:[^?#]*(?:contact|about|location)[^?#]*)'))))
    ready_contact=exists(select(contacts.c.id).where(invitation_contacts()))
    if scope=='A':selection=and_(known_page,~stored_email)
    elif scope=='B':selection=and_(~known_page,~stored_email)
    else:selection=and_(contact_exists,stored_email)
    return select(candidates).where(candidates.c.kind.in_(['company','hotel']),
        candidates.c.website.is_not(None),func.trim(candidates.c.website)!='',
        candidates.c.website_status=='VERIFIED',candidates.c.qualification.in_(['ELIGIBLE','QUALIFIED']),
        ~_candidate_ineligible(candidates),selection,~ready_contact if scope=='C' else True)


def preview(db):
    """Read-only scope counts and explicit bounded-cost pilot envelope."""
    browser=browser_enabled()
    result={}
    with db.transaction() as c:
        for scope in ('A','B','C'):
            result[scope]=int(c.scalar(select(func.count()).select_from(_scope_query(scope).subquery())) or 0)
        active=c.execute(select(campaigns.c.id,campaigns.c.status,campaigns.c.scope,campaigns.c.created_at)
            .where(campaigns.c.status.in_(['RUNNING','PAUSED'])).order_by(campaigns.c.created_at.desc()).limit(20)).mappings().all()
    return {'enabled':enabled(),'browser_enabled':browser,'scopes':result,'max_candidate_limit':5000,'max_concurrency':5,
        'minimum_domain_delay_seconds':2,'max_pages_per_candidate':MAX_PAGES_PER_CANDIDATE,
        'pilot':{'scope':'A','candidate_limit':100,'max_page_requests':800,
            'robots_requests_upper_bound':800,'total_http_requests_upper_bound':11600 if browser else 1600,
            'max_concurrency':2,'minimum_domain_delay_seconds':3,'provider_cost_usd':'0.00'},
        'active_campaigns':[dict(row) for row in active]}


def _rows(db,scope,limit):
    with db.transaction() as c:
        return [dict(row) for row in c.execute(_scope_query(scope).order_by(candidates.c.id).limit(limit)).mappings().all()]


def start_campaign(db,*,scope,candidate_limit,concurrency,domain_delay_seconds,actor,allow_sqlite=False):
    if not enabled():raise PermissionError('Contact discovery is disabled by deployment configuration')
    if not db.postgres and not allow_sqlite:raise PermissionError('Contact discovery requires PostgreSQL advisory locking')
    scope=str(scope or '').upper()
    if scope not in {'A','B','C'}:raise ValueError('Select exactly one collection scope: A, B, or C')
    if not isinstance(candidate_limit,int) or not 1<=candidate_limit<=5000:raise ValueError('Candidate limit must be between 1 and 5000')
    if not isinstance(concurrency,int) or not 1<=concurrency<=5:raise ValueError('Concurrency must be between 1 and 5')
    if not isinstance(domain_delay_seconds,int) or not 2<=domain_delay_seconds<=120:raise ValueError('Per-domain delay must be between 2 and 120 seconds')
    selected=_rows(db,scope,candidate_limit)
    if not selected:raise ValueError('This scope has no currently eligible candidates')
    stamp=now();ident='contact-discovery-'+uuid.uuid4().hex
    with db.transaction(serialized=True) as c:
        # Re-check the entire bounded manifest before persisting; no website is
        # fetched until this explicit campaign has been started.
        current={row.id for row in c.execute(_scope_query(scope).where(candidates.c.id.in_([r['id'] for r in selected]))).all()}
        if current!={row['id'] for row in selected}:raise ValueError('Candidate eligibility changed; refresh the scope preview')
        c.execute(campaigns.insert().values(id=ident,scope=scope,status='RUNNING',candidate_limit=candidate_limit,
            concurrency=concurrency,domain_delay_seconds=domain_delay_seconds,retry_limit=3,created_by=actor,
            created_at=stamp,started_at=stamp,updated_at=stamp,last_checkpoint_at=stamp))
        for ordinal,row in enumerate(selected,1):
            c.execute(items.insert().values(id=uuid.uuid4().hex,campaign_id=ident,candidate_id=row['id'],
                ordinal=ordinal,status='QUEUED',attempts=0,updated_at=stamp,request_count=0))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event='CONTACT_DISCOVERY_CAMPAIGN_STARTED',
            detail=dump({'scope':scope,'candidate_count':len(selected),'candidate_limit':candidate_limit,
                'concurrency':concurrency,'domain_delay_seconds':domain_delay_seconds,'actor':actor}),created_at=stamp))
    return campaign_status(db,ident)


def _allowed_status_transition(db,ident,action,actor):
    transitions={'pause':('RUNNING','PAUSED'),'resume':('PAUSED','RUNNING'),'cancel':(('RUNNING','PAUSED'),'CANCELLED')}
    expected,new=transitions[action]
    with db.transaction(serialized=True) as c:
        row=c.execute(select(campaigns).where(campaigns.c.id==ident)).mappings().first()
        if not row:raise LookupError('Contact discovery campaign not found')
        allowed=expected if isinstance(expected,tuple) else (expected,)
        if row['status'] not in allowed:raise ValueError(f"Cannot {action} a campaign in {row['status']} state")
        stamp=now()
        c.execute(campaigns.update().where(campaigns.c.id==ident).values(status=new,updated_at=stamp,last_checkpoint_at=stamp))
        if action=='cancel':
            c.execute(items.update().where(items.c.campaign_id==ident,items.c.status.in_(['QUEUED','RETRY_PENDING'])).values(
                status='CANCELLED',updated_at=stamp,error_code='CANCELLED_BY_ADMIN'))
            c.execute(items.update().where(items.c.campaign_id==ident,items.c.status=='PROCESSING').values(
                status='CANCELLED',updated_at=stamp,error_code='CANCELLED_BY_ADMIN',lease_token=None,lease_until=None))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=ident,event=f'CONTACT_DISCOVERY_CAMPAIGN_{action.upper()}D',
            detail=dump({'actor':actor}),created_at=stamp))
    return campaign_status(db,ident)


def pause_campaign(db,ident,actor):return _allowed_status_transition(db,ident,'pause',actor)
def resume_campaign(db,ident,actor):return _allowed_status_transition(db,ident,'resume',actor)
def cancel_campaign(db,ident,actor):return _allowed_status_transition(db,ident,'cancel',actor)


def _counts(connection,ident):
    rows=connection.execute(select(items.c.status,func.count()).where(items.c.campaign_id==ident).group_by(items.c.status)).all()
    result={key:int(value) for key,value in rows}
    return result


def campaign_status(db,ident):
    with db.transaction() as c:
        row=c.execute(select(campaigns).where(campaigns.c.id==ident)).mappings().first()
        if not row:raise LookupError('Contact discovery campaign not found')
        counts=_counts(c,ident)
        findings_count=c.scalar(select(func.count()).select_from(select(findings.c.candidate_id,findings.c.email).where(
            findings.c.campaign_id==ident).distinct().subquery())) or 0
        persisted=c.scalar(select(func.count()).select_from(findings).where(findings.c.campaign_id==ident,findings.c.review_status.in_(['PERSISTED','REVALIDATED']))) or 0
        revalidated=c.scalar(select(func.count()).select_from(findings).where(findings.c.campaign_id==ident,findings.c.review_status=='REVALIDATED')) or 0
        manual=c.scalar(select(func.count(func.distinct(items.c.candidate_id))).select_from(
            items.outerjoin(findings,findings.c.item_id==items.c.id)).where(items.c.campaign_id==ident,
                or_(items.c.status=='MANUAL_REVIEW_REQUIRED',findings.c.review_status=='MANUAL_REVIEW_REQUIRED'))) or 0
        attempted=c.scalar(select(func.count()).select_from(items).where(items.c.campaign_id==ident,items.c.attempts>0)) or 0
        requests=c.scalar(select(func.coalesce(func.sum(items.c.request_count),0)).where(items.c.campaign_id==ident)) or 0
        ready_expression=invitation_readiness_expression()
        ready_ids=select(findings.c.candidate_id).where(findings.c.campaign_id==ident,findings.c.review_status=='PERSISTED').distinct()
        newly_ready=c.scalar(select(func.count(func.distinct(candidates.c.id))).where(
            candidates.c.id.in_(ready_ids),ready_expression)) or 0
        return {**dict(row),'counts':counts,'attempted':int(attempted),
            'remaining':counts.get('QUEUED',0)+counts.get('RETRY_PENDING',0)+counts.get('PROCESSING',0),
            'emails_discovered':int(findings_count),'new_contacts_persisted':int(persisted-revalidated),
            'existing_contacts_revalidated':int(revalidated),
            'manual_review_required':int(manual),'attempted_candidates':int(attempted),'actual_http_requests':int(requests),
            'newly_invitation_ready_candidates':int(newly_ready),'provider_api_spend_usd':'0.00'}


def list_campaigns(db,limit=50):
    if not 1<=limit<=100:raise ValueError('Campaign history page size must be 1..100')
    with db.transaction() as c:ids=c.execute(select(campaigns.c.id).order_by(campaigns.c.created_at.desc()).limit(limit)).scalars().all()
    return {'rows':[campaign_status(db,ident) for ident in ids]}


def campaign_items(db,ident,*,page=1,page_size=50,status=None,finding_status=None):
    if not 1<=page_size<=100 or page<1:raise ValueError('Page must be positive and page size 1..100')
    with db.transaction() as c:
        if not c.scalar(select(campaigns.c.id).where(campaigns.c.id==ident)):raise LookupError('Contact discovery campaign not found')
        query=select(items.c.id,items.c.candidate_id,items.c.ordinal,items.c.status,items.c.attempts,
            items.c.last_attempt_at,items.c.updated_at,items.c.error_code,items.c.error_detail,
            candidates.c.name,candidates.c.website,candidates.c.domain).join(candidates,items.c.candidate_id==candidates.c.id).where(items.c.campaign_id==ident)
        if status:query=query.where(items.c.status==status)
        if finding_status:query=query.where(exists(select(findings.c.id).where(
            findings.c.item_id==items.c.id,findings.c.review_status==finding_status)))
        total=c.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows=c.execute(query.order_by(items.c.ordinal).limit(page_size).offset((page-1)*page_size)).mappings().all()
        output=[]
        for row in rows:
            data=dict(row);data['findings']=[dict(x) for x in c.execute(select(findings.c.email,findings.c.source_url,
                findings.c.source_domain,findings.c.evidence,findings.c.context,findings.c.extraction_method,
                findings.c.purpose_classification,findings.c.contact_kind,findings.c.verification_result,
                findings.c.rejection_reason,findings.c.review_status).where(findings.c.item_id==data['id']).order_by(findings.c.discovered_at)).mappings()]
            output.append(data)
        return {'page':page,'page_size':page_size,'total':int(total),'rows':output}


def public_url(url):
    p = urlparse(url)
    if p.scheme not in {'https', 'http'} or not p.hostname or p.username or p.password:
        raise ValueError('Invalid public website URL')
    addresses = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(r[4][0]).is_global for r in addresses):
        raise ValueError('Website resolves to a non-public address')


def fetch_page(url, *, request_observer=None, max_redirects=MAX_REDIRECTS_PER_PAGE):
    if not isinstance(max_redirects,int) or not 0<=max_redirects<=MAX_REDIRECTS_PER_PAGE:
        raise ValueError('Invalid page redirect bound')
    with httpx.Client(timeout=5, follow_redirects=False, trust_env=False,
                       headers={'User-Agent': 'GEOResearchOutreach/2.0 (bounded invitation evidence)'}) as client:
        from urllib.robotparser import RobotFileParser
        def robots_allows(target):
            public_url(target)
            parsed = urlparse(target)
            origin = f'{parsed.scheme}://{parsed.netloc}'
            robots_url = origin + '/robots.txt'
            visited_robots = set()
            for redirect_count in range(max_redirects + 1):
                if robots_url in visited_robots:
                    raise ValueError('Website robots redirect loop detected')
                visited_robots.add(robots_url)
                public_url(robots_url)
                if request_observer:request_observer(robots_url)
                robots = client.get(robots_url)
                if robots.is_redirect:
                    location = robots.headers.get('location')
                    if not location or redirect_count == max_redirects:
                        raise ValueError('Website robots policy could not be checked')
                    robots_url = urljoin(robots_url, location)
                    public_url(robots_url)
                    continue
                break
            if robots.status_code == 200:
                rules = RobotFileParser()
                rules.parse(robots.text.splitlines())
                if not rules.can_fetch('GEOResearchOutreach', target):
                    raise ValueError('Website robots rules disallow this page')
            elif robots.status_code not in {404, 410}:
                # Never follow robots redirects or treat an unknown policy as
                # permission; retain HTTP errors for bounded transient retry.
                robots.raise_for_status()
                raise ValueError('Website robots policy could not be checked')
        target = url
        visited = set()
        for hop in range(max_redirects + 1):
            if target in visited:
                raise ValueError('Website redirect loop detected')
            visited.add(target)
            if not same_site(url, target):
                raise ValueError('Redirect leaves the verified website')
            robots_allows(target)
            public_url(target)
            if request_observer:request_observer(target)
            with client.stream('GET', target) as response:
                if response.is_redirect:
                    new = urljoin(target, response.headers.get('location', ''))
                    if not same_site(url, new):
                        raise ValueError('Redirect leaves the verified website')
                    public_url(new)
                    if hop == max_redirects:
                        raise ValueError('Website redirect limit exceeded')
                    target = new
                    continue
                response.raise_for_status()
                if not same_site(url, str(response.url)):
                    raise ValueError('Final response leaves the verified website')
                if 'text/html' not in response.headers.get('content-type', ''):
                    raise ValueError('Website did not return HTML')
                chunks, size, truncated = [], 0, False
                for chunk in response.iter_bytes():
                    remaining = MAX_PAGE_BYTES - size
                    if remaining <= 0:
                        truncated = True
                        break
                    if len(chunk) > remaining:
                        chunks.append(chunk[:remaining])
                        size += remaining
                        truncated = True
                        break
                    chunks.append(chunk)
                    size += len(chunk)
                return target, b''.join(chunks).decode(response.encoding or 'utf-8', errors='replace'), truncated
        raise ValueError('Website redirect limit exceeded')



def _public_address(url):
    parsed=urlparse(url)
    if parsed.scheme not in {'https','http'} or not parsed.hostname or parsed.username or parsed.password:raise ValueError('UNSAFE_URL')
    try:addresses=socket.getaddrinfo(parsed.hostname,parsed.port or (443 if parsed.scheme=='https' else 80),type=socket.SOCK_STREAM)
    except OSError as exc:raise ValueError('DNS_FAILURE') from exc
    if not addresses or any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):raise ValueError('NON_PUBLIC_ADDRESS')


def _robots_policy(url,fetcher=None,request_observer=None):
    parsed=urlparse(url);robots_url=f'{parsed.scheme}://{parsed.netloc}/robots.txt'
    _public_address(robots_url)
    try:
        if fetcher is not None:
            response=fetcher(robots_url)
        else:
            if request_observer:request_observer(robots_url)
            response=httpx.get(robots_url,timeout=8,follow_redirects=False,trust_env=False,
                headers={'User-Agent':'GEOResearchOutreach-ContactDiscovery/1.0'})
    except httpx.HTTPError as exc:raise RuntimeError('FETCH_FAILED:robots-policy-request-failed') from exc
    if response.status_code in {401,403}:raise PermissionError('ROBOTS_DENIED:robots-policy-access-denied')
    if response.status_code==429:raise TimeoutError('RATE_LIMITED:robots-policy-rate-limited')
    if response.status_code in {404,410}:return None
    if response.is_redirect:raise PermissionError('ACCESS_BLOCKED:robots-policy-redirect-not-followed')
    if response.status_code>=400:raise RuntimeError(f'FETCH_FAILED:robots-policy-http-{response.status_code}')
    policy=RobotFileParser();policy.set_url(robots_url);policy.parse(response.text.splitlines())
    if not policy.can_fetch('GEOResearchOutreach-ContactDiscovery/1.0',url):raise PermissionError('ROBOTS_DENIED:robots-disallows-url')
    return policy


def _render_javascript_page(url,website,request_observer):
    """Optional same-site browser rendering, requiring explicit operator opt-in."""
    from playwright.sync_api import sync_playwright
    policies={};request_count=[0];blocked=[]
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(headless=True,args=['--disable-dev-shm-usage'])
        context=browser.new_context(user_agent='GEOResearchOutreach-ContactDiscovery/1.0',java_script_enabled=True)
        page=context.new_page()
        def route_request(route):
            request=route.request;target=request.url
            if request.resource_type in {'image','media','font'}:
                route.abort();return
            if request_count[0]>=MAX_BROWSER_REQUESTS_PER_PAGE:
                blocked.append('EXTRACTION_FAILED:browser-request-cap');route.abort();return
            if not same_site(website,target):
                blocked.append('ACCESS_BLOCKED:browser-resource-outside-verified-site');route.abort();return
            try:_public_address(target)
            except ValueError:
                blocked.append('ACCESS_BLOCKED:browser-resource-not-public');route.abort();return
            origin=f'{urlparse(target).scheme}://{urlparse(target).netloc}'
            if origin not in policies:
                try:policies[origin]=_robots_policy(target,request_observer=request_observer)
                except PermissionError as exc:blocked.append(str(exc));route.abort();return
                except Exception as exc:blocked.append(f'FETCH_FAILED:browser-robots-{type(exc).__name__}');route.abort();return
            policy=policies[origin]
            if policy and not policy.can_fetch('GEOResearchOutreach-ContactDiscovery/1.0',target):
                blocked.append('ROBOTS_DENIED:browser-resource-disallowed');route.abort();return
            try:request_observer(target)
            except Exception as exc:blocked.append(str(exc));route.abort();return
            request_count[0]+=1
            route.continue_()
        page.route('**/*',route_request)
        try:
            page.goto(url,wait_until='domcontentloaded',timeout=15000)
            page.wait_for_timeout(800)
            markup=page.content()
            final=page.url
        finally:
            context.close();browser.close()
    if len(markup.encode('utf-8'))>MAX_BODY_BYTES:raise ValueError('EXTRACTION_FAILED:rendered-page-exceeds-size-limit')
    if not same_site(website,final):raise PermissionError('ACCESS_BLOCKED:browser-redirect-outside-verified-site')
    if blocked and not markup:raise PermissionError(blocked[0])
    return final,markup,False,request_count[0],blocked


def _fetch(url,website,fetcher,*,request_observer=None,use_default_fetcher=False):
    _public_address(url)
    if not same_site(website,url):raise PermissionError('ACCESS_BLOCKED:source-url-outside-verified-site')
    try:
        if use_default_fetcher:
            final,markup,truncated=fetcher(url,request_observer=request_observer,max_redirects=1)
        else:
            if request_observer:request_observer(url)
            final,markup,truncated=fetcher(url)
    except httpx.HTTPStatusError as exc:
        code=exc.response.status_code
        if code in {401,403}:raise PermissionError(f'ACCESS_BLOCKED:http-{code}') from exc
        if code==429:raise TimeoutError('RATE_LIMITED:http-429') from exc
        raise RuntimeError(f'FETCH_FAILED:http-{code}') from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f'FETCH_FAILED:{type(exc).__name__}') from exc
    except ValueError as exc:
        message=str(exc).casefold()
        if 'robots' in message or 'disallow' in message:raise PermissionError('ROBOTS_DENIED:robots-policy') from exc
        if 'redirect leaves' in message or 'non-public' in message or 'website resolves' in message:raise PermissionError('ACCESS_BLOCKED:unsafe-redirect-or-host') from exc
        raise RuntimeError(f'FETCH_FAILED:{type(exc).__name__}') from exc
    except Exception as exc:
        raise RuntimeError(f'FETCH_FAILED:{type(exc).__name__}') from exc
    if truncated:raise ValueError('EXTRACTION_FAILED:page-exceeds-size-limit')
    if not same_site(website,final):raise PermissionError('ACCESS_BLOCKED:redirect-outside-verified-site')
    return final,markup


def _visible(soup):
    clean=BeautifulSoup(str(soup),'html.parser')
    for node in clean(['script','style','template','noscript','svg','iframe','object','embed','head']):
        node.decompose()
    for node in list(clean.find_all(True)):
        style=(node.get('style') or '').replace(' ','').casefold()
        if 'hidden' in node.attrs or node.get('aria-hidden')=='true' or 'display:none' in style or 'visibility:hidden' in style:node.decompose()
    return clean,' '.join(clean.stripped_strings)


def _jsonld(soup):
    def walk(value):
        if isinstance(value,dict):
            types=value.get('@type',[]);types=[types] if isinstance(types,str) else types
            allowed={'organization','localbusiness','contactpoint','hotel','store','financialservice','bankbranch','bankorcreditunion'}
            if {str(t).casefold() for t in types}&allowed:
                email=value.get('email')
                if isinstance(email,str):yield email, json.dumps(value,ensure_ascii=False,separators=(',',':'))
            for child in value.values():yield from walk(child)
        elif isinstance(value,list):
            for child in value:yield from walk(child)
    for node in soup.select('script[type="application/ld+json"]'):
        try:payload=json.loads(node.string or node.get_text())
        except (ValueError,TypeError):continue
        yield from walk(payload)


def _extract(markup,url):
    soup=BeautifulSoup(markup,'html.parser');visible_soup,text=_visible(soup)
    by_email={}
    def add(email,method,evidence,context=''):
        email=html.unescape(email or '').strip().strip('.,;:<>[]()"\'').casefold()
        if EMAIL.fullmatch(email):
            entry=by_email.setdefault(email,{'email':email,'method':method,'evidence':evidence[:1200],'context':context[:800]})
            # Favor the richest exact evidence/context, while retaining source fidelity.
            if len(evidence)>len(entry['evidence']):entry.update(method=method,evidence=evidence[:1200],context=context[:800])
    for match in EMAIL_RE.finditer(text):
        start,end=match.span(1);add(match.group(1),'VISIBLE_HTML',text[max(0,start-160):min(len(text),end+160)],text[max(0,start-240):min(len(text),end+240)])
    for link in soup.select('a[href]'):
        href=html.unescape(link.get('href','')).strip()
        if href.casefold().startswith('mailto:'):
            email=href[7:].split('?',1)[0].strip();label=' '.join(link.stripped_strings)
            add(email,'MAILTO',f'mailto:{email} visible link text: {label}',label)
    for email,fragment in _jsonld(soup):add(email,'PUBLIC_JSON_LD',fragment,fragment)
    return list(by_email.values()),visible_soup,text,soup


def _page_urls(candidate,scope,contact_rows):
    website=candidate['website'];urls=[]
    for contact in contact_rows:
        for field in ('url','source_url'):
            value=contact.get(field)
            if value and same_site(website,value) and value not in urls:urls.append(value)
    if website not in urls:urls.append(website)
    return urls[:MAX_PAGES_PER_CANDIDATE]


def _find_contact_links(soup,page_url,website):
    urls=[]
    for link in soup.select('a[href]'):
        target=urljoin(page_url,link.get('href','')).split('#',1)[0]
        if not same_site(website,target):continue
        if not CONTACT_PATH_RE.search(urlparse(target).path or '/') and not re.search(r'contact|about|location',' '.join(link.stripped_strings),re.I):continue
        if target not in urls:urls.append(target)
    return urls


def _discovery_result(candidate,contact_rows,*,fetcher=None,request_pacer=None):
    use_default_fetcher=fetcher is None
    fetcher=fetcher or fetch_page
    page_urls=_page_urls(candidate,'A',contact_rows)
    if not page_urls:page_urls=[candidate['website']]
    all_found=[];requests=0;form_detected=False;errors=[];js_hint=False;js_urls=[]
    visited=set()
    while page_urls and len(visited)<MAX_PAGES_PER_CANDIDATE:
        url=page_urls.pop(0)
        if url in visited:continue
        visited.add(url)
        page_requests=[0]
        def observe(request_url):
            if request_pacer:request_pacer(request_url)
            page_requests[0]+=1
        try:
            final,markup=_fetch(url,candidate['website'],fetcher,request_observer=observe,
                use_default_fetcher=use_default_fetcher);requests+=page_requests[0]
        except Exception as exc:requests+=page_requests[0];errors.append(str(exc));continue
        try:emails,visible_soup,text,raw_soup=_extract(markup,final)
        except Exception:errors.append('EXTRACTION_FAILED:parser-error');continue
        page_checksum=hashlib.sha256(markup.encode('utf-8')).hexdigest()
        for item in emails:
            item=dict(item);item['source_checksum']=page_checksum;all_found.append((item,final))
        if visible_soup.find('form') and (visible_soup.find('textarea') or visible_soup.find('input')):form_detected=True
        scripts=raw_soup.find_all('script',src=True)
        if scripts and len(text.strip())<80:js_hint=True;js_urls.append(final)
        if len(visited)<MAX_PAGES_PER_CANDIDATE:
            for link in _find_contact_links(raw_soup,final,candidate['website']):
                if link not in visited and link not in page_urls:page_urls.append(link)
    unique={}
    for item,source_url in all_found:unique.setdefault((item['email'],source_url),(item,source_url))
    if unique:return {'outcome':'EMAIL_FOUND','findings':[_judge_finding(candidate,item,url) for item,url in unique.values()],'requests':requests,'errors':errors}
    if js_hint and browser_enabled():
        for url in js_urls:
            browser_requests=[0]
            def browser_observe(request_url):
                if request_pacer:request_pacer(request_url)
                browser_requests[0]+=1
            try:
                final,markup,_truncated,observed,blocked=_render_javascript_page(url,candidate['website'],browser_observe)
                requests+=max(observed,browser_requests[0])
                rendered,_visible_soup,_visible_text,_raw_soup=_extract(markup,final)
                page_checksum=hashlib.sha256(markup.encode('utf-8')).hexdigest()
                for item in rendered:
                    item=dict(item);item['source_checksum']=page_checksum;all_found.append((item,final))
                if blocked:errors.extend(blocked)
            except Exception as exc:
                requests+=browser_requests[0];errors.append(f'MANUAL_REVIEW_REQUIRED:browser-rendering-{type(exc).__name__}')
        unique={}
        for item,source_url in all_found:unique.setdefault((item['email'],source_url),(item,source_url))
        if unique:return {'outcome':'EMAIL_FOUND','findings':[_judge_finding(candidate,item,url) for item,url in unique.values()],'requests':requests,'errors':errors}
    if any(err.startswith('ROBOTS_DENIED:') for err in errors):return {'outcome':'ROBOTS_DENIED','findings':[],'requests':requests,'errors':errors}
    if any(err.startswith('ACCESS_BLOCKED:') for err in errors):return {'outcome':'ACCESS_BLOCKED','findings':[],'requests':requests,'errors':errors}
    if any(err.startswith('RATE_LIMITED:') for err in errors):return {'outcome':'RATE_LIMITED','findings':[],'requests':requests,'errors':errors}
    if any(err.startswith('MANUAL_REVIEW_REQUIRED:') for err in errors):return {'outcome':'MANUAL_REVIEW_REQUIRED','findings':[],'requests':requests,'errors':errors}
    if errors and requests==0:return {'outcome':'FETCH_FAILED','findings':[],'requests':requests,'errors':errors}
    if errors and requests<len(visited):return {'outcome':'FETCH_FAILED','findings':[],'requests':requests,'errors':errors}
    if js_hint:return {'outcome':'MANUAL_REVIEW_REQUIRED','findings':[],'requests':requests,'errors':['JavaScript-rendered contact content was not rendered by the static HTTP worker']}
    if form_detected:return {'outcome':'CONTACT_FORM_ONLY','findings':[],'requests':requests,'errors':[]}
    return {'outcome':'NO_PUBLIC_EMAIL_FOUND','findings':[],'requests':requests,'errors':[]}


def _judge_finding(candidate,item,source_url):
    email=item['email'];evidence=item['evidence'];context=item.get('context') or evidence
    try:domain=urlparse(source_url).hostname or ''
    except Exception:domain=''
    purpose=classify_public_contact_purpose(email,evidence,context,source_url)
    contact={'email':email,'evidence':evidence,'source_url':source_url,'verification':'UNKNOWN','suppressed':False}
    evidence_reasons=contact_block_reasons_for(contact,candidate)
    authorized=contact_is_authorized(candidate,contact)
    contact_kind='GENERAL_BUSINESS_EMAIL' if purpose==GENERAL_LABEL else 'EMAIL'
    rejection=('EVIDENCE_REJECTED' if evidence_reasons else
        'INVITATION_INELIGIBLE' if not authorized else None)
    return {'email':email,'source_url':source_url,'source_domain':domain,'evidence':evidence,
        'source_checksum':item.get('source_checksum'),
        'context':context,'extraction_method':item['method'],'purpose_classification':purpose,
        'contact_kind':contact_kind,'verification_result':'VERIFIED_PUBLIC_FIRST_PARTY' if not rejection else 'NOT_AUTHORIZED',
        'rejection_reason':rejection}


def _persist_findings(db,campaign,item,candidate,result,*,reprocessing=False):
    stamp=now();persisted=0;manual=0
    with db.transaction(serialized=True) as c:
        allowed_statuses={'RUNNING','PAUSED'}|({'COMPLETED'} if reprocessing else set())
        if c.scalar(select(campaigns.c.status).where(campaigns.c.id==campaign)) not in allowed_statuses:
            raise ValueError('Campaign was cancelled; result was not persisted')
        fresh=c.execute(select(candidates).where(candidates.c.id==candidate['id'])).mappings().first()
        if (not fresh or fresh['fixture'] or fresh['suppressed'] or fresh['website_status']!='VERIFIED'
            or fresh['qualification'] not in {'ELIGIBLE','QUALIFIED'}
            or c.scalar(select(_candidate_ineligible(candidates)).where(candidates.c.id==candidate['id']))):
            raise ValueError('Candidate eligibility changed while discovery was running')
        if c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email).in_([x['email'] for x in result['findings']]))):
            # The item is saved with source evidence, but suppressed addresses
            # are rejected and never copied into active contacts.
            for finding in result['findings']:
                if c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==finding['email'])):
                    finding['rejection_reason']='EVIDENCE_REJECTED';finding['verification_result']='SUPPRESSED'
        for finding in result['findings']:
            prior_finding=c.execute(select(findings).where(findings.c.campaign_id==campaign,
                findings.c.candidate_id==candidate['id'],func.lower(findings.c.email)==finding['email'],
                findings.c.source_url==finding['source_url'])).mappings().first()
            if prior_finding:
                rejudging=(reprocessing and prior_finding['review_status'] in {'REJECTED','MANUAL_REVIEW_REQUIRED'}
                    and prior_finding['rejection_reason'] in {'PURPOSE_REJECTED','MANUAL_REVIEW_REQUIRED'})
                if not rejudging:
                    if prior_finding['review_status'] in {'PERSISTED','REVALIDATED'}:persisted+=1
                    elif prior_finding['review_status']=='MANUAL_REVIEW_REQUIRED':manual+=1
                    continue
            if finding['rejection_reason']:
                status='REJECTED' if finding['rejection_reason'] in {
                    'PURPOSE_REJECTED','EVIDENCE_REJECTED','INVITATION_INELIGIBLE'} else 'MANUAL_REVIEW_REQUIRED'
            else:
                existing=c.execute(select(contacts).where(contacts.c.candidate_id==candidate['id'],
                    func.lower(contacts.c.email)==finding['email'])).mappings().first()
                globally=c.scalar(select(suppressions.c.email).where(func.lower(suppressions.c.email)==finding['email']))
                if globally or (existing and (existing['suppressed'] or existing['verification'] in {'REJECTED','SUPPRESSED','INVALID'})):
                    status='REJECTED';finding['rejection_reason']='EVIDENCE_REJECTED';finding['verification_result']='SUPPRESSED_OR_BLOCKED'
                elif existing:
                    if existing['suppressed'] or existing['verification'] in {'REJECTED','SUPPRESSED','INVALID'}:
                        status='REJECTED';finding['rejection_reason']='Existing contact has an explicit blocked status'
                    else:
                        # Revalidate only when the exact stored address is now
                        # visible on the same official site with supported
                        # general-business context. Preserve every prior value.
                        try:history=json.loads(existing.get('raw') or '{}')
                        except (TypeError,ValueError):history={'legacy_raw':existing.get('raw')}
                        if not isinstance(history,dict):history={'legacy_raw':history}
                        snapshots=history.setdefault('contact_reverification_history',[])
                        snapshots.append({'at':stamp,'prior_kind':existing.get('kind'),'prior_purpose':existing.get('purpose'),
                            'prior_verification':existing.get('verification'),'prior_source_url':existing.get('source_url'),
                            'prior_evidence':existing.get('evidence'),'prior_source_checksum':existing.get('source_checksum'),
                            'prior_source_ref':existing.get('source_ref')})
                        history['last_reverification']={'at':stamp,'source_url':finding['source_url'],
                            'source_checksum':finding.get('source_checksum'),'method':finding['extraction_method']}
                        contact_kind=finding['contact_kind']
                        purpose=finding['purpose_classification']
                        reason='Live same-site evidence confirms the exact address meets invitation contact eligibility; prior record preserved in reverification history.'
                        c.execute(contacts.update().where(contacts.c.id==existing['id']).values(kind=contact_kind,
                            source_url=finding['source_url'],evidence=finding['evidence'],verification='VERIFIED',
                            purpose=purpose,verified_at=stamp,verification_reason=reason,authorization_reason=reason,
                            source_ref='contact-discovery:'+finding['extraction_method'],source_checksum=finding.get('source_checksum'),
                            raw=dump(history)))
                        finding['contact_id']=existing['id'];status='REVALIDATED';persisted+=1
                else:
                    contact_id='contact-'+uuid.uuid4().hex
                    checksum=hashlib.sha256(finding['evidence'].encode()).hexdigest()
                    reason='Deterministic public email discovery; exact first-party evidence and invitation contact eligibility rules passed.'
                    c.execute(contacts.insert().values(id=contact_id,candidate_id=candidate['id'],kind=finding['contact_kind'],
                        email=finding['email'],source_url=finding['source_url'],evidence=finding['evidence'],verification='VERIFIED',
                        purpose=finding['purpose_classification'],suppressed=False,verified_at=stamp,verification_reason=reason,
                        authorization_reason=reason,source_ref='contact-discovery:'+finding['extraction_method'],source_checksum=finding.get('source_checksum') or checksum,
                        raw=dump({'method':finding['extraction_method'],'context':finding['context'],'source_domain':finding['source_domain']})))
                    finding['contact_id']=contact_id;status='PERSISTED';persisted+=1
            if status=='REVALIDATED':
                c.execute(events.insert().values(id='contact-revalidated:'+hashlib.sha256((campaign+':'+item['id']+':'+finding['email']).encode()).hexdigest()[:32],
                    entity_id=candidate['id'],event='CONTACT_DISCOVERY_CONTACT_REVALIDATED',
                    detail=dump({'campaign_id':campaign,'item_id':item['id'],'contact_id':finding.get('contact_id'),
                        'source_url':finding['source_url'],'source_checksum':finding.get('source_checksum'),
                        'email_sha256':hashlib.sha256(finding['email'].encode()).hexdigest()}),created_at=stamp))
            ident='contact-finding-'+hashlib.sha256((campaign+':'+candidate['id']+':'+finding['email']+':'+finding['source_url']).encode()).hexdigest()[:32]
            values={**finding,'id':ident,'campaign_id':campaign,'item_id':item['id'],'candidate_id':candidate['id'],
                'discovered_at':prior_finding['discovered_at'] if prior_finding else stamp,'review_status':status}
            if prior_finding:
                values['id']=prior_finding['id']
                c.execute(findings.update().where(findings.c.id==prior_finding['id']).values(
                    **{key:value for key,value in values.items() if key!='id'}))
            else:
                insert=(pg_insert if db.postgres else sqlite_insert)(findings).values(**values)
                insert=insert.on_conflict_do_nothing(constraint='uq_contact_discovery_finding_source') if db.postgres else insert.on_conflict_do_nothing(index_elements=['campaign_id','candidate_id','email','source_url'])
                c.execute(insert)
            if status=='MANUAL_REVIEW_REQUIRED':manual+=1
        return {'persisted':persisted,'manual':manual}


def reprocess_saved_findings(db,campaign_id):
    """Rejudge rejected purpose/manual findings from their saved evidence only."""
    with db.transaction() as c:
        campaign=c.execute(select(campaigns).where(campaigns.c.id==campaign_id)).mappings().first()
        if not campaign or campaign['status']=='CANCELLED':
            return {'processed':0,'persisted':0,'manual':0,'rejected':0,'fetches':0}
        saved=c.execute(select(findings).where(findings.c.campaign_id==campaign_id,
            findings.c.review_status.in_(['REJECTED','MANUAL_REVIEW_REQUIRED']),
            findings.c.rejection_reason.in_(['PURPOSE_REJECTED','MANUAL_REVIEW_REQUIRED']))
            .order_by(findings.c.candidate_id,findings.c.email,findings.c.source_url)).mappings().all()
    processed=0;persisted=0;manual=0;rejected=0;affected_items=set()
    for prior in saved:
        with db.transaction() as c:
            item=c.execute(select(items).where(items.c.id==prior['item_id'])).mappings().first()
            candidate=c.execute(select(candidates).where(candidates.c.id==prior['candidate_id'])).mappings().first()
        if not item or not candidate or item['status'] in ACTIVE or item['status']=='CANCELLED':continue
        finding=_judge_finding(candidate,{
            'email':prior['email'],'evidence':prior['evidence'],'context':prior.get('context'),
            'method':prior['extraction_method'],'source_checksum':prior.get('source_checksum')},prior['source_url'])
        summary=_persist_findings(db,campaign_id,item,candidate,{'findings':[finding]},reprocessing=True)
        processed+=1;persisted+=summary['persisted'];manual+=summary['manual'];affected_items.add(item['id'])
        with db.transaction() as c:
            updated=c.execute(select(findings.c.review_status).where(findings.c.id==prior['id'])).scalar_one()
            if updated=='REJECTED':rejected+=1
    stamp=now()
    with db.transaction(serialized=True) as c:
        for item_id in affected_items:
            statuses=set(c.execute(select(findings.c.review_status).where(findings.c.item_id==item_id)).scalars())
            status=('EMAIL_FOUND' if statuses & {'PERSISTED','REVALIDATED'} else
                'MANUAL_REVIEW_REQUIRED' if 'MANUAL_REVIEW_REQUIRED' in statuses else 'EVIDENCE_REJECTED')
            c.execute(items.update().where(items.c.id==item_id,items.c.status.not_in(ACTIVE),items.c.status!='CANCELLED')
                .values(status=status,error_code=None,error_detail='',updated_at=stamp))
    return {'processed':processed,'persisted':persisted,'manual':manual,'rejected':rejected,'fetches':0}


def _item_finish(db,item_id,status,*,error=None,request_count=0,retry_after=None):
    stamp=now()
    with db.transaction(serialized=True) as c:
        item=c.execute(select(items).where(items.c.id==item_id)).mappings().first()
        if not item or item['status']=='CANCELLED':return
        c.execute(items.update().where(items.c.id==item_id).values(status=status,updated_at=stamp,last_attempt_at=stamp,
            lease_token=None,lease_until=None,error_code=status if error else None,error_detail=(error or '')[:500],
            request_count=int(item.get('request_count') or 0)+request_count,next_attempt_at=retry_after))
        c.execute(campaigns.update().where(campaigns.c.id==item['campaign_id']).values(updated_at=stamp,last_checkpoint_at=stamp))
        c.execute(events.insert().values(id=uuid.uuid4().hex,entity_id=item_id,event=f'CONTACT_DISCOVERY_ITEM_{status}',
            detail=dump({'attempt':int(item.get('attempts') or 0),'error':(error or '')[:250]}),created_at=stamp))


def _claim(db,campaign_id):
    stamp=datetime.now(timezone.utc);token=uuid.uuid4().hex
    with db.transaction(serialized=True) as c:
        campaign=c.execute(select(campaigns).where(campaigns.c.id==campaign_id)).mappings().first()
        if not campaign or campaign['status']!='RUNNING':return None
        # Recover interrupted PROCESSING leases and honor persisted retry delay.
        cutoff=_stamp(stamp-timedelta(seconds=LEASE_SECONDS))
        c.execute(items.update().where(items.c.campaign_id==campaign_id,items.c.status=='PROCESSING',items.c.lease_until< _stamp(stamp)).values(
            status='RETRY_PENDING',lease_token=None,lease_until=None,updated_at=_stamp(stamp),error_code='WORKER_RESTART_RECOVERY'))
        q=select(items).where(items.c.campaign_id==campaign_id,
            or_(items.c.status=='QUEUED',and_(items.c.status=='RETRY_PENDING',or_(items.c.next_attempt_at.is_(None),items.c.next_attempt_at<=_stamp(stamp)))))
        q=q.order_by(items.c.ordinal).limit(1)
        if db.postgres:q=q.with_for_update(skip_locked=True)
        row=c.execute(q).mappings().first()
        if not row:return None
        data=dict(row);lease=_stamp(stamp+timedelta(seconds=LEASE_SECONDS))
        c.execute(items.update().where(items.c.id==data['id']).values(status='PROCESSING',attempts=int(data['attempts'])+1,
            lease_token=token,lease_until=lease,last_attempt_at=_stamp(stamp),updated_at=_stamp(stamp)))
        return {**data,'attempts':int(data['attempts'])+1,'lease_token':token,'campaign':dict(campaign)}


def _reserve_domain(db,domain,delay):
    stamp=datetime.now(timezone.utc);key=(domain or '').casefold()
    with db.transaction(serialized=True) as c:
        row=c.execute(select(domains).where(domains.c.domain==key)).mappings().first()
        if row and row.get('cooldown_until') and row['cooldown_until']>_stamp(stamp):return False
        if row and row.get('last_request_at'):
            try:
                if datetime.fromisoformat(row['last_request_at'])+timedelta(seconds=delay)>stamp:return False
            except ValueError:pass
        values={'domain':key,'last_request_at':_stamp(stamp),'cooldown_until':None,'updated_at':_stamp(stamp)}
        ins=(pg_insert if db.postgres else sqlite_insert)(domains).values(**values)
        ins=ins.on_conflict_do_update(index_elements=[domains.c.domain],set_={k:ins.excluded[k] for k in values if k!='domain'})
        c.execute(ins)
    return True


def _process_item(db,claimed,*,fetcher=None):
    item_id=claimed['id'];campaign=claimed['campaign'];ident=claimed['candidate_id']
    with db.transaction() as c:
        candidate=c.execute(select(candidates).where(candidates.c.id==ident)).mappings().first()
        contacts_rows=[dict(row) for row in c.execute(select(contacts).where(contacts.c.candidate_id==ident)).mappings().all()]
        prohibited=bool(c.scalar(select(_candidate_ineligible(candidates)).where(candidates.c.id==ident))) if candidate else True
    if not candidate:return _item_finish(db,item_id,'MANUAL_REVIEW_REQUIRED',error='Candidate row no longer exists')
    candidate=dict(candidate)
    if candidate['fixture'] or candidate['suppressed'] or prohibited or candidate['website_status']!='VERIFIED' or candidate['qualification'] not in {'ELIGIBLE','QUALIFIED'}:
        return _item_finish(db,item_id,'MANUAL_REVIEW_REQUIRED',error='Candidate no longer meets safety prerequisites')
    def pace(url):
        host=(urlparse(url).hostname or candidate.get('domain') or '').casefold()
        deadline=time.monotonic()+max(10,campaign['domain_delay_seconds']+1)
        while not _reserve_domain(db,host,campaign['domain_delay_seconds']):
            with db.transaction() as c:
                state=c.scalar(select(campaigns.c.status).where(campaigns.c.id==claimed['campaign_id']))
            if state!='RUNNING':raise PermissionError('MANUAL_REVIEW_REQUIRED:campaign-paused-before-request')
            if time.monotonic()>=deadline:raise TimeoutError('RATE_LIMITED:domain-pacing-window')
            time.sleep(min(.25,max(0,deadline-time.monotonic())))
    try:result=_discovery_result(candidate,contacts_rows,fetcher=fetcher,request_pacer=pace)
    except Exception as exc:
        with db.transaction() as c:state=c.scalar(select(campaigns.c.status).where(campaigns.c.id==claimed['campaign_id']))
        if state=='PAUSED':
            _item_finish(db,item_id,'RETRY_PENDING',error='Campaign paused before the candidate request completed; safe to resume')
            return None
        if state=='CANCELLED':return None
        _item_finish(db,item_id,'EXTRACTION_FAILED',error=f'{type(exc).__name__}:{str(exc)[:240]}',request_count=1);return None
    with db.transaction() as c:current_state=c.scalar(select(campaigns.c.status).where(campaigns.c.id==claimed['campaign_id']))
    if current_state=='CANCELLED':return None
    if current_state=='PAUSED' and not result.get('findings'):
        _item_finish(db,item_id,'RETRY_PENDING',error='Campaign paused; candidate will resume from its durable item checkpoint',request_count=result.get('requests',0))
        return None
    try:
        summary=_persist_findings(db,claimed['campaign_id'],claimed,candidate,result)
    except Exception as exc:
        _item_finish(db,item_id,'MANUAL_REVIEW_REQUIRED',error=f'PERSISTENCE_REVIEW:{type(exc).__name__}',request_count=result.get('requests',0));return None
    outcome=result['outcome'];errors='; '.join(result.get('errors') or [])
    finding_reasons={str(x.get('rejection_reason') or '') for x in result.get('findings',[])}
    if outcome=='EMAIL_FOUND' and result.get('findings') and not summary.get('persisted'):
        if finding_reasons and finding_reasons<={'PURPOSE_REJECTED'}:outcome='PURPOSE_REJECTED'
        elif finding_reasons and finding_reasons<={'EVIDENCE_REJECTED','INVITATION_INELIGIBLE'}:outcome='EVIDENCE_REJECTED'
        elif summary.get('manual'):outcome='MANUAL_REVIEW_REQUIRED'
    retry=outcome in {'RATE_LIMITED','FETCH_FAILED'} and claimed['attempts']<campaign['retry_limit']
    if retry:
        delay=min(3600,30*(2**(claimed['attempts']-1)))
        status='RETRY_PENDING';retry_at=_stamp(datetime.now(timezone.utc)+timedelta(seconds=delay))
    else:status=outcome;retry_at=None
    if outcome=='RATE_LIMITED':
        with db.transaction(serialized=True) as c:c.execute(domains.update().where(domains.c.domain==(candidate.get('domain') or '').casefold()).values(
            cooldown_until=_stamp(datetime.now(timezone.utc)+timedelta(minutes=5)),updated_at=now()))
    _item_finish(db,item_id,status,error=errors or None,request_count=result.get('requests',0),retry_after=retry_at)


def tick(db,*,campaign_id=None,fetcher=None,allow_sqlite=False):
    if not enabled() and not allow_sqlite:return None
    if not db.postgres and not allow_sqlite:return None
    if campaign_id:
        campaign_ids=[campaign_id]
    else:
        with db.transaction() as c:campaign_ids=c.execute(select(campaigns.c.id).where(campaigns.c.status=='RUNNING').order_by(campaigns.c.created_at).limit(10)).scalars().all()
    for ident in campaign_ids:
        with db.transaction() as c:campaign=c.execute(select(campaigns).where(campaigns.c.id==ident)).mappings().first()
        if not campaign or campaign['status']!='RUNNING':continue
        reprocess_saved_findings(db,ident)
        claimed=[]
        for _ in range(campaign['concurrency']):
            item=_claim(db,ident)
            if not item:break
            claimed.append(item)
        if claimed:
            with ThreadPoolExecutor(max_workers=campaign['concurrency']) as pool:
                futures=[pool.submit(_process_item,db,item,fetcher=fetcher) for item in claimed]
                for future in as_completed(futures):
                    try:future.result()
                    except Exception:log.exception('Contact discovery item failed; checkpoint remains recoverable')
        with db.transaction(serialized=True) as c:
            state=c.execute(select(campaigns.c.status).where(campaigns.c.id==ident)).scalar_one_or_none()
            pending=c.scalar(select(func.count()).select_from(items).where(items.c.campaign_id==ident,items.c.status.in_(list(ACTIVE)))) or 0
            due=c.scalar(select(func.count()).select_from(items).where(items.c.campaign_id==ident,or_(items.c.status=='QUEUED',and_(items.c.status=='RETRY_PENDING',or_(items.c.next_attempt_at.is_(None),items.c.next_attempt_at<=now()))))) or 0
            if state=='RUNNING' and not pending:
                c.execute(campaigns.update().where(campaigns.c.id==ident).values(status='COMPLETED',completed_at=now(),updated_at=now(),last_checkpoint_at=now()))
            elif state=='RUNNING':c.execute(campaigns.update().where(campaigns.c.id==ident).values(updated_at=now(),last_checkpoint_at=now()))
        return {'campaign_id':ident,'claimed':len(claimed),'due_remaining':int(due)}
    return None


def run_once(db):
    if not enabled() or not db.postgres:return None
    with db.contact_discovery_lock() as acquired:
        if not acquired:return None
        return tick(db)


async def poll_loop(db,stop,*,interval=15):
    while not stop.is_set():
        try:await asyncio.to_thread(run_once,db)
        except asyncio.CancelledError:raise
        except Exception:log.exception('Contact discovery runner tick failed; saved campaign can resume')
        try:await asyncio.wait_for(stop.wait(),timeout=interval)
        except asyncio.TimeoutError:pass
