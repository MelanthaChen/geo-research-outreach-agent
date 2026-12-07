"""Frozen manual-invitation-v1/evidence-2, extracted without legacy state gates."""
from __future__ import annotations
import json, re
import os
from urllib.parse import urlparse
VERSION = 'manual-invitation-v1/evidence-2'
DEFAULT_INVITATION_SUBJECT='Invitation to participate in a study on AI search visibility'
BULK_SUBJECT = DEFAULT_INVITATION_SUBJECT
EMAIL = re.compile(r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$')
_TEMPLATE_VARIABLE = re.compile(r'\{\{([a-z][a-z0-9_]*)\}\}')
INVITATION_TEMPLATE_FIELDS = frozenset({'company_name','form_url','reference','researcher_name',
    'university_affiliation','reply_to','sender_name'})
CURRENT_INVITATION_BODY_FIELDS = INVITATION_TEMPLATE_FIELDS
REPORT_TEMPLATE_FIELDS = frozenset({'company_name','recipient','report_name','researcher_name','university_affiliation','reply_to','sender_name'})
DEFAULT_INVITATION_BODY=(
    'Hi there,\n\n'
    'We are conducting a university study about how businesses are represented in AI-powered search. '
    'The study uses publicly available website information and does not change or monitor your website.\n\n'
    'Please review the research description and answer the explicit research authorization question in the questionnaire.\n\n'
    'Click here {{form_url}}\nInvitation reference: {{reference}}\n\n'
    'Best regards,\n{{researcher_name}}\n{{university_affiliation}}')

def _uses_current_invitation_contract(subject, body):
    variables=_TEMPLATE_VARIABLE.findall(body or '')
    return (set(variables).issubset(CURRENT_INVITATION_BODY_FIELDS)
        and variables.count('company_name')<=1
        and variables.count('form_url')==1
        and variables.count('reference')==1)

def validate_invitation_template(subject, body, *, sender, sender_name, reply_to, researcher_name, university_affiliation):
    for label,value,limit in (('subject',subject,200),('body',body,20000)):
        if not isinstance(value,str) or not value.strip() or len(value)>limit:
            raise ValueError('Invitation '+label+' is empty or exceeds limits')
        residue=re.sub(r'\{\{[a-z][a-z0-9_]*\}\}','',value)
        if '{{' in residue or '}}' in residue:raise ValueError('Invitation template contains malformed variables')
        if set(_TEMPLATE_VARIABLE.findall(value))-INVITATION_TEMPLATE_FIELDS:
            raise ValueError('Invitation template contains unsupported variables')
    subject_variables=_TEMPLATE_VARIABLE.findall(subject)
    if 'company_name' not in subject_variables and subject.strip()!=DEFAULT_INVITATION_SUBJECT:
        raise ValueError('Invitation subject must include the company name variable or match the professor-approved subject')
    variables=_TEMPLATE_VARIABLE.findall(body)
    link_label_ok=body.count('Click here')==1 or body.count('Participation form:')==1
    if (not _uses_current_invitation_contract(subject,body) or not link_label_ok
            or variables.count('form_url')!=1 or variables.count('reference')!=1):
        raise ValueError('Invitation must use the current questionnaire/reference template contract')
    if not EMAIL.fullmatch(str(sender or '').strip()) or not EMAIL.fullmatch(str(reply_to or '').strip()):
        raise ValueError('A valid invitation sender and reply-to address are required')
    if len(str(sender_name or '').strip())>120:raise ValueError('Sender display name must not exceed 120 characters')
    if not str(researcher_name or '').strip() or not str(university_affiliation or '').strip():
        raise ValueError('Researcher identity and university affiliation are required')

def render_template(template, values):
    variables=_TEMPLATE_VARIABLE.findall(template)
    missing=sorted(set(variables)-set(values))
    if missing:raise ValueError('Unresolved invitation variable: {{'+missing[0]+'}}')
    for name in variables:template=template.replace('{{'+name+'}}',str(values[name]))
    return template

def render_invitation_body(template,values):
    rendered=render_template(template,values)
    url=str(values.get('form_url') or '')
    if url:
        rendered=rendered.replace(f'Click here: {url}','Click here')
        rendered=rendered.replace(f'Click here {url}','Click here')
    return rendered

def validate_report_template(subject, body, *, sender='', reply_to='', sender_name=''):
    for label,value,limit in (('subject',subject,200),('body',body,20000)):
        if not isinstance(value,str) or not value.strip() or len(value)>limit:
            raise ValueError('Report '+label+' is empty or exceeds limits')
        residue=re.sub(r'\{\{[a-z][a-z0-9_]*\}\}','',value)
        if '{{' in residue or '}}' in residue:
            raise ValueError('Report template contains malformed variables')
        if set(_TEMPLATE_VARIABLE.findall(value))-REPORT_TEMPLATE_FIELDS:
            raise ValueError('Report template contains unsupported variables')
    if sender and not EMAIL.fullmatch(str(sender).strip()):
        raise ValueError('Report sender address is invalid')
    if reply_to and not EMAIL.fullmatch(str(reply_to).strip()):
        raise ValueError('Report reply-to address is invalid')
    if sender_name and len(str(sender_name))>120:
        raise ValueError('Report sender display name is too long')

def host(url):
    try:
        p=urlparse(url or '')
        return (p.hostname or '').lower().removeprefix('www.') if p.scheme in {'http','https'} else ''
    except ValueError: return ''

def same_site(a,b):
    return bool(host(a)) and host(a)==host(b)

def render(name, form_url, reference, template_config=None):
    template_config=template_config or {}
    subject_template=template_config.get('subject') or DEFAULT_INVITATION_SUBJECT
    body_template=template_config.get('body') or DEFAULT_INVITATION_BODY
    researcher=(template_config.get('researcher_name') or os.getenv('OUTREACH_RESEARCHER_NAME') or '').strip()
    affiliation=(template_config.get('university_affiliation') or os.getenv('OUTREACH_UNIVERSITY_AFFILIATION') or '').strip()
    reply_to=(template_config.get('reply_to') or os.getenv('OUTREACH_REPLY_TO') or '').strip()
    sender=(template_config.get('sender') or os.getenv('OUTREACH_INVITATION_SENDER') or reply_to).strip()
    sender_name=(template_config.get('sender_name') or os.getenv('OUTREACH_INVITATION_SENDER_NAME') or researcher).strip()
    if not researcher or not affiliation or not EMAIL.fullmatch(reply_to) or not EMAIL.fullmatch(sender):
        raise ValueError('Researcher identity, university affiliation, sender, and valid reply-to address must be configured')
    validate_invitation_template(subject_template,body_template,sender=sender,sender_name=sender_name,
        reply_to=reply_to,researcher_name=researcher,university_affiliation=affiliation)
    values={'company_name':str(name),'form_url':str(form_url),'reference':str(reference),
        'researcher_name':researcher,'university_affiliation':affiliation,'reply_to':reply_to,'sender_name':sender_name}
    return render_template(subject_template,values),render_invitation_body(body_template,values)
