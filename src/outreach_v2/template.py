"""Frozen manual-invitation-v1/evidence-2, extracted without legacy state gates."""
from __future__ import annotations
import json, re
import os
from urllib.parse import urlparse
VERSION = 'manual-invitation-v1/evidence-2'
DEFAULT_INVITATION_SUBJECT='Invitation to participate in a study on AI search visibility'
BULK_SUBJECT = DEFAULT_INVITATION_SUBJECT
REQUIRED = ('business_description','company_strength','source_urls','retrieved_at','recommendations')
EMAIL = re.compile(r'^[A-Za-z0-9.!#$%&\'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$')
_TEMPLATE_VARIABLE = re.compile(r'\{\{([a-z][a-z0-9_]*)\}\}')
INVITATION_TEMPLATE_FIELDS = frozenset({
    'label','recipient_name','company_name','website','business_summary','distinctive_detail',
    'research_relevance','observation','form_url','reference','researcher_name',
    'university_affiliation','reply_to','sender_name'
})
GENERIC_INVITATION_BODY_FIELDS = frozenset({'company_name','form_url','reference'})
GENERIC_INVITATION_BODY_SEQUENCE = ('company_name','company_name','form_url','reference')
HISTORICAL_INVITATION_BODY_FIELDS = frozenset({
    'recipient_name','company_name','form_url','reference'
})
CURRENT_INVITATION_BODY_FIELDS = frozenset({
    'company_name','form_url','reference','researcher_name',
    'university_affiliation','reply_to','sender_name'
})
LEGACY_INVITATION_BODY_FIELDS=frozenset({'company_name','business_summary','distinctive_detail',
    'research_relevance','form_url','reference','researcher_name','university_affiliation','reply_to'})
REPORT_TEMPLATE_FIELDS = frozenset({'company_name','recipient','report_name','researcher_name','university_affiliation','reply_to','sender_name'})

LEGACY_DEFAULT_INVITATION_SUBJECT='GEO research participation invitation - {{company_name}}'
LEGACY_DEFAULT_INVITATION_BODY=('{{label}}Hello,\n\n'
    'We are inviting {{company_name}} to participate in a university study about how AI-powered search represents businesses and their offerings.\n\n'
    '{{business_summary}} {{distinctive_detail}}\n\n{{research_relevance}}\n\n{{observation}}'
    'The study considers publicly available website information. It does not change or monitor your website, and we have not measured search performance or outcomes.\n\n'
    'Questionnaire: {{form_url}}\nInvitation reference: {{reference}}\n\n'
    'Please answer the research interest and research authorization questions separately. We will begin only after reviewing your responses and confirming that the study applies to your website.\n\n'
    'Best regards\n{{researcher_name}}\n{{university_affiliation}}\nReply to: {{reply_to}}')
PREVIOUS_PROFESSOR_INVITATION_BODY=(
    'Dear {{recipient_name}},\n\n'
    'We are researchers at Harvard Business School and Northeastern University conducting a study on how businesses are discovered through AI-powered search and recommendations, including ChatGPT, Gemini, and Claude. We would like to invite {{company_name}} to participate in this study.\n\n'
    'As part of the study, participating companies will receive practical, research-based recommendations tailored to their public websites. These may include guidance on improving site structure and navigation, strengthening content and messaging, enhancing the user experience, addressing accessibility or technical issues, and identifying opportunities to improve engagement and conversions.\n\n'
    'Participation is voluntary. You do not need to provide any data or information beyond the brief participation form. Our study will rely on your publicly available website.\n\n'
    'Participating in the study does not require you to follow or implement any of the recommendations. After receiving our recommendations, you can decide whether to modify your website based on them. If you do make any changes based on the recommendations, please let us know so we can track changes in search outcomes.\n\n'
    'If you are interested in participating, please have someone authorized to approve research participation on behalf of your company complete our brief participation form using the invitation reference code below. The form takes approximately 1–2 minutes to complete.\n\n'
    'Participation form: {{form_url}}\n\nInvitation reference: {{reference}}\n\n'
    'Thank you for considering participation in our study.\n\nBest regards,\n\n'
    'Feng Zhu\nHarry E. Figgie, Jr. Professor of Business Administration\nHarvard Business School\n\n'
    'Guohou (Jack) Shan\nAssistant Professor, Supply Chain & Information Management\nD’Amore-McKim School of Business, Northeastern University\nVisiting Scholar, Harvard Business School')

DEFAULT_INVITATION_BODY=PREVIOUS_PROFESSOR_INVITATION_BODY.replace(
    'Dear {{recipient_name}},','Hello {{company_name}} Team,',1)

def _uses_current_invitation_contract(subject, body):
    variables=_TEMPLATE_VARIABLE.findall(body or '')
    return (str(subject or '').strip()==DEFAULT_INVITATION_SUBJECT
        and set(variables).issubset(CURRENT_INVITATION_BODY_FIELDS)
        and variables.count('company_name')==1
        and variables.count('form_url')==1
        and variables.count('reference')==1)

def validate_invitation_template(subject, body, *, sender, sender_name, reply_to, researcher_name, university_affiliation):
    """Fail closed on missing identity, unknown substitutions, and generic templates."""
    for label, value, limit in (('subject',subject,200),('body',body,20000)):
        if not isinstance(value,str) or not value.strip() or len(value)>limit:
            raise ValueError('Invitation '+label+' is empty or exceeds limits')
        # Reject malformed or unsupported template syntax before saving a version.
        residue=re.sub(r'\{\{[a-z][a-z0-9_]*\}\}','',value)
        if '{{' in residue or '}}' in residue:
            raise ValueError('Invitation template contains malformed variables')
        variables=set(_TEMPLATE_VARIABLE.findall(value))
        unknown=variables-INVITATION_TEMPLATE_FIELDS
        if unknown:
            raise ValueError('Invitation template contains unsupported variables')
    if ('company_name' not in _TEMPLATE_VARIABLE.findall(subject)
            and subject.strip()!=DEFAULT_INVITATION_SUBJECT):
        raise ValueError('Invitation subject must include the company name variable or match the fixed professor-approved subject')
    body_variables=set(_TEMPLATE_VARIABLE.findall(body))
    body_sequence=tuple(_TEMPLATE_VARIABLE.findall(body))
    generic_contract=(body_sequence==GENERIC_INVITATION_BODY_SEQUENCE
        and body.startswith('Hello {{company_name}} Team,'))
    current_contract=_uses_current_invitation_contract(subject,body)
    historical_contract=HISTORICAL_INVITATION_BODY_FIELDS.issubset(body_variables)
    legacy_contract=LEGACY_INVITATION_BODY_FIELDS.issubset(body_variables)
    if not (current_contract or generic_contract or historical_contract or legacy_contract):
        raise ValueError('Invitation body is missing required personalization or participation variables')
    if generic_contract and subject.strip()!=DEFAULT_INVITATION_SUBJECT:
        raise ValueError('The professor-approved generic invitation must use the fixed approved subject')
    if not EMAIL.fullmatch(str(sender or '').strip()) or not EMAIL.fullmatch(str(reply_to or '').strip()):
        raise ValueError('A valid invitation sender and reply-to address are required')
    resolved_sender_name=str(sender_name or '').strip()
    if (('sender_name' in _TEMPLATE_VARIABLE.findall(subject+body) and not resolved_sender_name)
            or len(resolved_sender_name)>120):
        raise ValueError('A sender display name is required when the template uses it and must not exceed 120 characters')
    if not str(researcher_name or '').strip() or not str(university_affiliation or '').strip():
        raise ValueError('Researcher identity and university affiliation are required')
    literal=re.sub(r'\{\{[a-z][a-z0-9_]*\}\}',' ',body).casefold()
    if (generic_contract or historical_contract) and 'participation form' not in literal:
        raise ValueError('Invitation must include the participation form link')
    if legacy_contract and not generic_contract and not historical_contract and not all(term in literal for term in ('research interest','research authorization','questionnaire')):
        raise ValueError('Legacy invitation must preserve separate consent questions and the questionnaire link')

def is_generic_invitation_template(template):
    """Recognize approved templates that do not need generated personalization."""
    template=template or {}
    body=template.get('body') or DEFAULT_INVITATION_BODY
    subject=template.get('subject') or DEFAULT_INVITATION_SUBJECT
    return (_uses_current_invitation_contract(subject,body)
        or (tuple(_TEMPLATE_VARIABLE.findall(body))==GENERIC_INVITATION_BODY_SEQUENCE
        and body.startswith('Hello {{company_name}} Team,')
        and subject.strip()==DEFAULT_INVITATION_SUBJECT))

def render_template(template, values):
    """Substitute only template-owned variables; inserted company text stays literal."""
    variables=_TEMPLATE_VARIABLE.findall(template)
    missing=sorted(set(variables)-set(values))
    if missing:
        raise ValueError('Unresolved invitation variable: {{'+missing[0]+'}}')
    for name in variables:
        template=template.replace('{{'+name+'}}',str(values[name]))
    return template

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

def validate(personalization, website, record=None):
    if not isinstance(personalization,dict): raise ValueError('Personalization must be an object')
    from .owner_test_fixtures import synthetic_fixture_copy
    if synthetic_fixture_copy(record,personalization):
        return personalization
    if personalization.get('data_classification') != 'OBSERVED':
        raise ValueError('Observed personalization is missing')
    for field in REQUIRED:
        if field == 'recommendations' and personalization.get('analysis_version') == 'structured-evidence-v2':
            if not isinstance(personalization.get(field),list): raise ValueError('Invalid recommendations')
            if not personalization[field] and (personalization.get('assessment') or {}).get('geo_observation') != 'NOT_ESTABLISHED':
                raise ValueError('Empty observations require an explicit NOT_ESTABLISHED assessment')
            continue
        if not personalization.get(field): raise ValueError('Missing V1 field: '+field)
    urls=personalization['source_urls']
    if not isinstance(urls,list) or not all(same_site(website,u) for u in urls):
        raise ValueError('Personalization source belongs to another website')
    if not isinstance(personalization['recommendations'],list): raise ValueError('Invalid recommendations')
    for item in personalization['recommendations'][:2]:
        if not isinstance(item,dict) or not all(item.get(k) for k in ('problem','suggestion','source_urls','observed_at')):
            raise ValueError('Observation lacks problem, recommendation, evidence or timestamp')
        if not isinstance(item['source_urls'],list) or not all(same_site(website,u) for u in item['source_urls']):
            raise ValueError('Observation evidence belongs to another website')
    for finding in personalization.get('findings',[]):
        if 'percentage' in finding:
            n,d,p=finding.get('numerator'),finding.get('denominator'),finding['percentage']
            if not all(isinstance(x,(int,float)) and not isinstance(x,bool) for x in (n,d,p)) or d<=0 or not 0<=n<=d or abs(p-100*n/d)>.11 or not finding.get('source_urls'):
                raise ValueError('Numerical observation lacks a defensible sample')
            if not all(same_site(website,u) for u in finding['source_urls']): raise ValueError('Numerical evidence website mismatch')
    from .quality import quality_reasons
    failures=quality_reasons(personalization)
    if failures: raise ValueError('Personalization quality failed: '+','.join(failures))
    from .quality import quality_decisions
    decisions=quality_decisions(personalization)
    if not decisions['OUTREACH_REVIEW_READY']['passed']:
        raise ValueError('Outreach review quality failed: '+','.join(decisions['OUTREACH_REVIEW_READY']['reasons']))
    return personalization

def render(name, website, p, form_url, reference, record=None, identity=None, template_config=None, recipient_name=None):
    identity=identity or {}
    template_config=template_config or {}
    subject_template=template_config.get('subject') or DEFAULT_INVITATION_SUBJECT
    body_template=template_config.get('body') or DEFAULT_INVITATION_BODY
    generic_contract=is_generic_invitation_template({'subject':subject_template,'body':body_template})
    if generic_contract:
        p=p if isinstance(p,dict) else {}
    else:
        validate(p,website,record=record)
    researcher=(identity.get('researcher_name') or template_config.get('researcher_name') or os.getenv('OUTREACH_RESEARCHER_NAME') or '').strip()
    affiliation=(identity.get('university_affiliation') or template_config.get('university_affiliation') or os.getenv('OUTREACH_UNIVERSITY_AFFILIATION') or '').strip()
    reply_to=(identity.get('reply_to') or template_config.get('reply_to') or os.getenv('OUTREACH_REPLY_TO') or '').strip()
    sender=(identity.get('sender') or template_config.get('sender') or os.getenv('OUTREACH_INVITATION_SENDER') or reply_to).strip()
    sender_name=(identity.get('sender_name') or template_config.get('sender_name') or os.getenv('OUTREACH_INVITATION_SENDER_NAME') or researcher).strip()
    if not researcher or not affiliation or not EMAIL.fullmatch(reply_to) or not EMAIL.fullmatch(sender):
        raise ValueError('Researcher identity, university affiliation, sender, and valid reply-to address must be configured')
    intro=str(p.get('introduction') or '')
    description=str(p.get('business_description') or '')
    is_fixture=bool(record and record.get('fixture') is True and record.get('id') and
                    record.get('name')==name and record.get('website')==website)
    from .owner_test_fixtures import synthetic_fixture_copy
    synthetic_fixture=synthetic_fixture_copy(record,p)
    label=('OWNER-CONTROLLED STAGING TEST - NOT PRODUCTION OUTREACH\n'
           'SYNTHETIC PERSONALIZATION - NOT VERIFIED WEBSITE EVIDENCE\n\n' if synthetic_fixture else
           'OWNER-CONTROLLED STAGING TEST - NOT PRODUCTION OUTREACH\n\n' if is_fixture else '')
    copy=p.get('recipient_copy') or {}
    business_summary=copy.get('business_summary') or ''
    distinctive_detail=copy.get('distinctive_detail') or ''
    research_relevance=copy.get('research_relevance') or ''
    observation=(f'One detail that stood out: {copy.get("supported_observation")}\n\n'
                 if copy.get('supported_observation') else
                 'No website observation is asserted for this synthetic test fixture.\n\n' if synthetic_fixture else '')
    validate_invitation_template(subject_template,body_template,sender=sender,reply_to=reply_to,
        sender_name=sender_name,researcher_name=researcher,university_affiliation=affiliation)
    values={
        'label':label,
        'recipient_name':str(recipient_name or 'Business representative').strip() or 'Business representative',
        'company_name':str(name),'website':str(website),
        'business_summary':business_summary,
        'distinctive_detail':distinctive_detail,
        'research_relevance':research_relevance,
        'observation':observation,
        'form_url':str(form_url),'reference':str(reference),
        'researcher_name':researcher,'university_affiliation':affiliation,'reply_to':reply_to,
        'sender_name':sender_name,
    }
    body=render_template(body_template,values)
    subject=render_template(subject_template,values)
    # Keep owner-controlled fixture markings out of the reusable professor
    # template. Add them only to synthetic fixture invitation snapshots.
    if synthetic_fixture:
        body='OWNER-CONTROLLED STAGING TEST - NOT PRODUCTION OUTREACH\nSYNTHETIC PERSONALIZATION - NOT VERIFIED WEBSITE EVIDENCE\n\n'+body
    elif is_fixture:
        body='OWNER-CONTROLLED STAGING TEST - NOT PRODUCTION OUTREACH\n\n'+body
    if synthetic_fixture:
        return subject,body
    if generic_contract:
        return subject,body
    from .quality import quality_decisions
    decisions=quality_decisions(p)
    if not decisions['OUTREACH_REVIEW_READY']['passed']:
        raise ValueError('Rendered invitation is not review-ready: '+','.join(decisions['OUTREACH_REVIEW_READY']['reasons']))
    return subject,body
