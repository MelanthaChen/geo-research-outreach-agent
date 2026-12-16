"""Real authenticated transports. Missing configuration is an explicit block."""
from __future__ import annotations
import os,json,base64
from collections import Counter,defaultdict
from dataclasses import dataclass
from datetime import datetime,timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo
import httpx
from .consent import CURRENT_FORM_HEADERS,REQUIRED_HEADERS
from outreach_agent.google_forms_integration import FORM_ID,RESPONSE_SPREADSHEET_ID,CURRENT_AUTHORIZATION_HEADER

class ConfigurationBlocked(RuntimeError):pass
class OutcomeUncertain(RuntimeError):pass

SHEETS_SCOPE='https://www.googleapis.com/auth/spreadsheets.readonly'
FORMS_BODY_SCOPE='https://www.googleapis.com/auth/forms.body.readonly'
FORMS_RESPONSES_SCOPE='https://www.googleapis.com/auth/forms.responses.readonly'
# The six responses present before the owner-controlled integration test.
# Keep them as historical source data; they are not new operational consent.
HISTORICAL_RESPONSE_CUTOFF=datetime.fromisoformat('2026-10-27T22:15:44.227143+00:00')
HEADER_ALIASES={'Your Role / Position':'Job Title of the Authorized Company Representative'}

def canonical_header(header):
    value=str(header or '').strip()
    return HEADER_ALIASES.get(value,value)

def _utc_datetime(value):
    if not value:return None
    try:parsed=datetime.fromisoformat(str(value).replace('Z','+00:00'))
    except ValueError:return None
    if parsed.tzinfo is None:parsed=parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

def _sheet_timestamp_key(value,time_zone):
    parsed=_utc_datetime(value)
    if parsed is None:
        for pattern in ('%m/%d/%Y %H:%M:%S','%m/%d/%Y %H:%M'):
            try:
                parsed=datetime.strptime(str(value).strip(),pattern).replace(tzinfo=ZoneInfo(time_zone)).astimezone(timezone.utc)
                break
            except ValueError:continue
    return parsed.replace(microsecond=0) if parsed else None

def _response_timestamp_key(response):
    parsed=_utc_datetime(response.get('lastSubmittedTime') or response.get('createTime'))
    return parsed.replace(microsecond=0) if parsed else None

def _sheet_row(headers,values):
    """Merge aliases and duplicate headers without allowing blanks to win.

    Conflicting duplicate values blank the canonical field so consent and
    scope checks fail closed for that row.
    """
    grouped=defaultdict(list)
    for header,value in zip(headers,values):
        canonical=canonical_header(header);text=str(value or '').strip()
        if text:grouped[canonical].append(text)
        else:grouped.setdefault(canonical,[])
    return {header:(items[0] if len(set(items))==1 and items else '') for header,items in grouped.items()}

@dataclass(frozen=True)
class VerifiedFormResponse:
    answers:dict
    identity:dict

@dataclass(frozen=True)
class UnverifiedFormResponse:
    answers:dict
    response_id:str

class SheetRead(list):
    def __init__(self,rows,identity_status='UNAVAILABLE',identity_error=None):
        super().__init__(rows);self.identity_status=identity_status;self.identity_error=identity_error

def _answer_value(answer):
    for group in ('textAnswers','choiceAnswers'):
        values=(answer.get(group) or {}).get('answers') or []
        if values:return ', '.join(str(v.get('value','')) for v in values if v.get('value') is not None)
    return ''

def verified_form_rows(form,responses,sheet_headers,*,sheet_rows=(),sheet_timezone='UTC',submitted_after=None):
    """Convert Forms responses to consent rows, preserving unverified submissions for review."""
    collection=(form.get('settings') or {}).get('emailCollectionType')
    from .consent import REQUIRED_HEADERS
    titles={}
    for item in form.get('items') or []:
        question=((item.get('questionItem') or {}).get('question') or {})
        qid=question.get('questionId');title=str(item.get('title') or '').strip()
        if qid and title:titles[qid]=canonical_header(title)
    required_questions=REQUIRED_HEADERS-{'Timestamp'}
    current_questions=CURRENT_FORM_HEADERS-{'Timestamp'}
    title_values=set(titles.values());header_values={canonical_header(h) for h in sheet_headers}
    legacy_contract=required_questions.issubset(title_values) and REQUIRED_HEADERS.issubset(header_values)
    current_contract=current_questions.issubset(title_values) and CURRENT_FORM_HEADERS.issubset(header_values)
    if not (legacy_contract or current_contract):
        raise ConfigurationBlocked('Google Form questions and response-sheet headers match neither the historical nor current authorization contract')
    historical_interest_headers={canonical_header('Is your company interested in participating in this research?'),
        canonical_header('Would you like to participate in this research study?')}
    sheet_interest_by_timestamp={}
    for sheet_row in sheet_rows:
        key=_sheet_timestamp_key(sheet_row.get('Timestamp'),sheet_timezone)
        if key and key not in sheet_interest_by_timestamp:
            sheet_interest_by_timestamp[key]=next((str(value or '').strip() for name,value in sheet_row.items()
                if canonical_header(name) in historical_interest_headers and str(value or '').strip()),'')
    output=[]
    for response in responses:
        submitted=_utc_datetime(response.get('lastSubmittedTime') or response.get('createTime'))
        if not submitted or submitted<=HISTORICAL_RESPONSE_CUTOFF:continue
        if submitted_after is not None:
            created=_utc_datetime(response.get('createTime'))
            if not created or created<=submitted_after:
                continue
        respondent=str(response.get('respondentEmail') or '').strip().lower()
        row={}
        for qid,answer in (response.get('answers') or {}).items():
            title=titles.get(qid)
            if not title:continue
            value=_answer_value(answer)
            if title not in row or not row[title]:row[title]=value
            elif value and row[title]!=value:row[title]=''
        row['Timestamp']=str(response.get('lastSubmittedTime') or response.get('createTime') or '')
        # The Form API no longer exposes a deleted question's title. Recover a
        # nonblank historical answer from its timestamp-matched response-sheet
        # row so old responses retain their original two-question semantics.
        archived_interest=sheet_interest_by_timestamp.get(_response_timestamp_key(response),'')
        if archived_interest:
            row['Is your company interested in participating in this research?']=archived_interest
        if current_contract:
            row.setdefault(CURRENT_AUTHORIZATION_HEADER,'')
        if not row.get('Invitation Reference'):continue
        if respondent and collection=='VERIFIED':
            output.append(VerifiedFormResponse(row,{'provider':'GOOGLE_FORMS_VERIFIED','email':respondent,
                'response_id':str(response.get('responseId') or ''),'email_collection_type':'VERIFIED'}))
        else:
            output.append(UnverifiedFormResponse(row,str(response.get('responseId') or '')))
    return output

class Sheets:
    def read(self,*,response_id=None,response_reference=None,submitted_after=None):
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        encoded=os.environ.get('GEO_RESEARCH_SERVICE_ACCOUNT_JSON_B64')
        path=os.environ.get('GOOGLE_APPLICATION_CREDENTIALS')
        scopes=[SHEETS_SCOPE,FORMS_BODY_SCOPE,FORMS_RESPONSES_SCOPE]
        if encoded:
            credentials=service_account.Credentials.from_service_account_info(json.loads(base64.b64decode(encoded)),scopes=scopes)
        elif path:
            credentials=service_account.Credentials.from_service_account_file(path,scopes=scopes)
        else:raise ConfigurationBlocked('Authenticated Google Sheets service account is not configured')
        session=AuthorizedSession(credentials)
        meta=session.get(f'https://sheets.googleapis.com/v4/spreadsheets/{RESPONSE_SPREADSHEET_ID}',params={'fields':'properties.timeZone'},timeout=30)
        if meta.status_code!=200:raise ConfigurationBlocked(f'Google Sheets metadata returned HTTP {meta.status_code}')
        sheet_timezone=str((meta.json().get('properties') or {}).get('timeZone') or 'UTC')
        range_name=os.environ.get('GEO_RESEARCH_SHEETS_RANGE','Form Responses 1!A:Z')
        response=session.get(f'https://sheets.googleapis.com/v4/spreadsheets/{RESPONSE_SPREADSHEET_ID}/values/{quote(range_name,safe="")}',timeout=30)
        if response.status_code!=200:raise ConfigurationBlocked(f'Google Sheets returned HTTP {response.status_code}')
        rows=response.json().get('values') or []
        if not rows:raise ConfigurationBlocked('Live response Sheet has no header row')
        canonical_headers=[canonical_header(h) for h in rows[0]]
        header_set=set(canonical_headers)
        if not (REQUIRED_HEADERS.issubset(header_set) or CURRENT_FORM_HEADERS.issubset(header_set)):
            raise ConfigurationBlocked('Live Sheet headers do not match the legacy or current participation contract')
        all_sheet_rows=[_sheet_row(rows[0],row) for row in rows[1:]]
        # The Sheet's business-email question is self-reported. Only Forms API
        # respondentEmail plus the VERIFIED collection setting can establish
        # independent control of the account that submitted a response.
        try:
            form_response=session.get(f'https://forms.googleapis.com/v1/forms/{FORM_ID}',params={'fields':'formId,settings.emailCollectionType,items.title,items.questionItem.question.questionId'},timeout=30)
            if form_response.status_code!=200:raise ConfigurationBlocked(f'Google Forms API unavailable (HTTP {form_response.status_code})')
            form=form_response.json()
            verified=(form.get('settings') or {}).get('emailCollectionType')=='VERIFIED'
            responses=[];page_token=None
            while True:
                fields='responses(responseId,createTime,lastSubmittedTime,respondentEmail,answers),nextPageToken' if verified else 'responses(responseId,createTime,lastSubmittedTime,answers),nextPageToken'
                params={'pageSize':500,'fields':fields}
                if page_token:params['pageToken']=page_token
                result=session.get(f'https://forms.googleapis.com/v1/forms/{FORM_ID}/responses',params=params,timeout=30)
                if result.status_code!=200:raise ConfigurationBlocked(f'Google Forms response access unavailable (HTTP {result.status_code})')
                payload=result.json();responses.extend(payload.get('responses') or [])
                page_token=payload.get('nextPageToken')
                if not page_token:break
            form_questions={canonical_header(str(item.get('title') or '').strip()) for item in form.get('items') or []}
            required_questions=REQUIRED_HEADERS-{'Timestamp'}
            current_questions=CURRENT_FORM_HEADERS-{'Timestamp'}
            historical_contract=required_questions.issubset(form_questions) and REQUIRED_HEADERS.issubset(header_set)
            current_contract=current_questions.issubset(form_questions) and CURRENT_FORM_HEADERS.issubset(header_set)
            if historical_contract or current_contract:
                form_rows=verified_form_rows(form,responses,rows[0],sheet_rows=all_sheet_rows,sheet_timezone=sheet_timezone,submitted_after=submitted_after)
                if response_id:
                    form_rows=[r for r in form_rows if (isinstance(r,VerifiedFormResponse) and r.identity.get('response_id')==response_id)
                        or (isinstance(r,UnverifiedFormResponse) and r.response_id==response_id)]
                if response_reference:
                    form_rows=[r for r in form_rows if str((r.answers if isinstance(r,(VerifiedFormResponse,UnverifiedFormResponse)) else r).get('Invitation Reference') or '').strip()==response_reference]
                if (response_id or response_reference) and len(form_rows)!=1:
                    raise ConfigurationBlocked('Exact Google Forms response selector must resolve to exactly one response')
                has_unverified=any(isinstance(r,UnverifiedFormResponse) for r in form_rows)
                reason='Respondent identity is unavailable; submission was retained for ADMIN review' if has_unverified else None
                return SheetRead(form_rows,'UNVERIFIED' if has_unverified else 'VERIFIED',reason)
            if submitted_after is not None:
                raise ConfigurationBlocked('Future business consent ingestion requires a supported Forms API form contract')
            api_counts=Counter(key for item in responses if (key:=_response_timestamp_key(item)) and key>HISTORICAL_RESPONSE_CUTOFF)
            sheet_keys=[_sheet_timestamp_key(item.get('Timestamp'),sheet_timezone) for item in all_sheet_rows]
            sheet_counts=Counter(key for key in sheet_keys if key)
            fresh_rows=[item for item,key in zip(all_sheet_rows,sheet_keys)
                        if key and key>HISTORICAL_RESPONSE_CUTOFF and api_counts[key]==1 and sheet_counts[key]==1]
            if response_id:
                raise ConfigurationBlocked('An exact Forms response ID cannot be selected from the response sheet without a matching response')
            if response_reference:
                fresh_rows=[item for item in fresh_rows if str(item.get('Invitation Reference') or '').strip()==response_reference]
                if len(fresh_rows)!=1:raise ConfigurationBlocked('Exact invitation reference did not resolve to exactly one response row')
            return SheetRead(fresh_rows,'UNAVAILABLE','Google Form email collection is not VERIFIED')
        except ConfigurationBlocked as exc:
            if response_id or response_reference or submitted_after is not None:raise
            # Continue processing already-authorized owner fixtures and record
            # ordinary responses as blocked identity, while surfacing the missing
            # verification capability in worker health.
            fresh_rows=[item for item in all_sheet_rows
                        if (key:=_sheet_timestamp_key(item.get('Timestamp'),sheet_timezone)) and key>HISTORICAL_RESPONSE_CUTOFF]
            return SheetRead(fresh_rows,'UNAVAILABLE',str(exc))

class Engine:
    """Requires the durable job API; never falls back to historical fixture runs."""
    def __init__(self):
        url=os.environ.get('GEO_ENGINE_API_URL','').rstrip('/');token=os.environ.get('GEO_ENGINE_HANDOFF_TOKEN')
        if not url.startswith('https://') or not token:raise ConfigurationBlocked('GEO Engine HTTPS URL and service token are required')
        self.client=httpx.Client(base_url=url,headers={'Authorization':'Bearer '+token},timeout=40)
    def reconcile(self,key):
        # Render may need to cold-start the read-only Engine service. Keep this
        # bounded read above the observed cold-start delay while below the
        # Outreach worker lease, and leave the client's defaults unchanged.
        timeout=httpx.Timeout(120.0,connect=10.0)
        try:
            r=self.client.get('/api/v1/integration/outreach-jobs/'+quote(key,safe=''),timeout=timeout)
        except httpx.TransportError as e:
            raise OutcomeUncertain('Engine reconciliation GET outcome uncertain; no research action initiated') from e
        if r.status_code==404:
            # Separate capability check prevents interpreting an absent route as an absent job.
            try:caps=self.client.get('/api/v1/integration/outreach-capabilities',timeout=timeout)
            except httpx.TransportError as e:
                raise OutcomeUncertain('Engine capability reconciliation GET outcome uncertain; no research action initiated') from e
            if caps.status_code in {401,403}:raise ConfigurationBlocked(f'GEO Engine capabilities GET authorization denied: HTTP {caps.status_code}')
            if caps.status_code!=200:raise ConfigurationBlocked(f'GEO Engine capabilities GET failed: HTTP {caps.status_code}')
            if not caps.json().get('durable_jobs'):raise ConfigurationBlocked('Deployed GEO Engine does not provide durable outreach jobs')
            return None
        if r.status_code in {401,403}:raise ConfigurationBlocked(f'GEO Engine job reconciliation GET authorization denied: HTTP {r.status_code}')
        if r.status_code>=400:raise ConfigurationBlocked(f'GEO Engine job reconciliation GET failed: HTTP {r.status_code}')
        return r.json()
    def advance(self,key):
        try:r=self.client.post('/api/v1/integration/outreach-advance/'+quote(key,safe=''),timeout=httpx.Timeout(600.0, connect=10.0))
        except httpx.TransportError as e:raise OutcomeUncertain('Engine execution response uncertain; reconcile the durable job') from e
        if r.status_code in {401,403}:raise ConfigurationBlocked(f'GEO Engine advance POST authorization denied: HTTP {r.status_code}')
        if r.status_code>=400:raise ConfigurationBlocked(f'GEO Engine advance POST failed: HTTP {r.status_code}')
        return r.json()
    def get_research_result(self,profile_id,profile_version):
        try:
            r=self.client.get('/api/v1/integration/research-results/'+quote(profile_id,safe=''),
                params={'source_profile_version':profile_version},timeout=httpx.Timeout(120.0,connect=10.0))
        except httpx.TransportError as e:
            raise OutcomeUncertain('Engine research-result retrieval outcome uncertain') from e
        if r.status_code in {401,403}:raise ConfigurationBlocked(f'GEO Engine result GET authorization denied: HTTP {r.status_code}')
        if r.status_code>=400:raise ConfigurationBlocked(f'GEO Engine result GET failed: HTTP {r.status_code}')
        return r.json()
    def start_business(self, key, payload):
        """Admit a future consent-bound business; no legacy Engine job is needed."""
        try:
            response=self.client.post('/api/v1/integration/outreach-business-jobs',
                headers={'Idempotency-Key':key},json=payload,timeout=httpx.Timeout(120.0,connect=10.0))
        except httpx.TransportError as exc:
            raise OutcomeUncertain('Business Engine submit outcome uncertain; reconcile the same durable job') from exc
        if response.status_code in {401,403}:
            raise ConfigurationBlocked('Engine did not authorize the business profile, the handoff credential, or this pipeline')
        if response.status_code>=400:
            raise ConfigurationBlocked(f'Business Engine submit was rejected: HTTP {response.status_code}')
        return response.json()

    def start_versioned(self, key, payload):
        """Create only the exact authorized version of an existing Engine job."""
        try:
            response = self.client.post('/api/v1/integration/outreach-versioned-jobs',
                headers={'Idempotency-Key':key},json=payload,timeout=httpx.Timeout(120.0,connect=10.0))
        except httpx.TransportError as exc:
            raise OutcomeUncertain('Versioned Engine submit outcome uncertain; check the same saved job before retrying') from exc
        if response.status_code in {401,403}:
            raise ConfigurationBlocked('Engine did not authorize this exact versioned job or the existing handoff credential')
        if response.status_code == 404:
            raise ConfigurationBlocked('Versioned Engine submit unavailable or the original authorized job is missing')
        if response.status_code >= 400:
            raise ConfigurationBlocked(f'Versioned Engine submit was rejected: HTTP {response.status_code}')
        return response.json()

    def start(self,key,payload):
        existing=self.reconcile(key)
        if existing:return existing
        try:r=self.client.post('/api/v1/integration/outreach-jobs',headers={'Idempotency-Key':key},json=payload)
        except httpx.TransportError as e:raise OutcomeUncertain('Engine start response uncertain; reconcile the stable job key before retrying') from e
        if r.status_code in {401,403}:raise ConfigurationBlocked(f'GEO Engine job start POST authorization denied: HTTP {r.status_code}')
        if r.status_code in {404,422}:raise ConfigurationBlocked(f'GEO Engine job start POST rejected configuration: HTTP {r.status_code}')
        if r.status_code>=400:raise ConfigurationBlocked(f'GEO Engine job start POST failed: HTTP {r.status_code}')
        return r.json()

GRAPH_PROPERTY='String {e58879bb-e8b5-4fa4-8fa4-bfaef406c054} Name OutreachDeliveryKey'
class GraphReports:
    """Mailbox-authorized app-only Graph; report delivery only, never invitations.

    Draft IDs and extended properties support reconciliation. A lost create/send
    response is never interpreted as permission to create another message.
    """
    def __init__(self):
        names=['OUTREACH_GRAPH_TENANT_ID','OUTREACH_GRAPH_CLIENT_ID','OUTREACH_GRAPH_CLIENT_SECRET','OUTREACH_REPORT_SENDER']
        if not all(os.environ.get(n) for n in names):raise ConfigurationBlocked('Authorized unattended report sender is not configured')
        tenant,client,secret,self.sender=[os.environ[n] for n in names]
        r=httpx.post(f'https://login.microsoftonline.com/{quote(tenant,safe="")}/oauth2/v2.0/token',data={'client_id':client,'client_secret':secret,'grant_type':'client_credentials','scope':'https://graph.microsoft.com/.default'},timeout=30)
        if r.status_code!=200:raise ConfigurationBlocked('Microsoft application authorization failed')
        self.client=httpx.Client(base_url='https://graph.microsoft.com/v1.0',headers={'Authorization':'Bearer '+r.json()['access_token'],'Prefer':'IdType="ImmutableId"'},timeout=30)
        self.mailbox='/users/'+quote(self.sender,safe='')
        self.subject='Your GEO website research report'
        self.body='Thank you for participating in the GEO research study. Your evidence-based website optimization report is attached. The report describes the observed findings, recommendations and limitations.\n\nBest regards\nGEO Research Outreach'
        self.reply_to=None
    def configure_message(self,subject,body,sender=None,*,reply_to=None,sender_name=None):
        if sender and sender.lower()!=self.sender.lower():
            raise ConfigurationBlocked('Configured report sender does not match the authorized mailbox')
        if not subject.strip() or not body.strip():raise ConfigurationBlocked('Configured report email template is empty')
        self.subject=subject.strip();self.body=body.strip();self.reply_to=reply_to or None
    def reconcile(self,key):
        value=key.replace("'","''")
        r=self.client.get(self.mailbox+'/messages',params={'$filter':f"singleValueExtendedProperties/Any(ep: ep/id eq '{GRAPH_PROPERTY}' and ep/value eq '{value}')",'$select':'id,isDraft,sentDateTime,internetMessageId,toRecipients'})
        if r.status_code in {401,403}:raise ConfigurationBlocked('Report mailbox lacks authorized Mail.ReadWrite/Mail.Send access')
        r.raise_for_status();rows=r.json().get('value',[])
        if len(rows)>1:raise OutcomeUncertain('Multiple provider messages share the delivery key; no resend attempted')
        return rows[0] if rows else None
    def create(self,key,recipient,document):
        existing=self.reconcile(key)
        if existing:return existing
        payload={'subject':self.subject,'body':{'contentType':'Text','content':self.body},
                 'toRecipients':[{'emailAddress':{'address':recipient}}],
                 'singleValueExtendedProperties':[{'id':GRAPH_PROPERTY,'value':key}],
                 'attachments':[{'@odata.type':'#microsoft.graph.fileAttachment','name':'GEO-research-report.docx','contentType':'application/vnd.openxmlformats-officedocument.wordprocessingml.document','contentBytes':base64.b64encode(document).decode()}]}
        if self.reply_to:
            payload['replyTo']=[{'emailAddress':{'address':self.reply_to}}]
        try:r=self.client.post(self.mailbox+'/messages',json=payload)
        except httpx.TransportError as e:raise OutcomeUncertain('Graph draft creation outcome is uncertain') from e
        if r.status_code in {401,403}:raise ConfigurationBlocked('Report mailbox permission denied')
        if r.status_code>=500:raise OutcomeUncertain('Graph draft creation outcome is uncertain')
        r.raise_for_status();return r.json()
    def send(self,message_id):
        try:r=self.client.post(self.mailbox+'/messages/'+quote(message_id,safe='')+'/send')
        except httpx.TransportError as e:raise OutcomeUncertain('Graph send outcome is uncertain; reconcile before any resend') from e
        if r.status_code!=202:
            if r.status_code in {401,403}:raise ConfigurationBlocked('Report sending permission denied')
            raise OutcomeUncertain(f'Graph send response HTTP {r.status_code}; reconcile saved message')
        return {'status':'ACCEPTED','provider_message_id':message_id}
