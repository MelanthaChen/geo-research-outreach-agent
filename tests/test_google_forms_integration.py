import pytest

from outreach_agent.google_forms_integration import (
    INVITATION_REFERENCE_ENTRY, parse_sheet_row, prefilled_form_url, sync_sheet_rows,
)


def test_prefilled_url_uses_configured_reference_field():
    url = prefilled_form_url('GEO-ABC')
    assert INVITATION_REFERENCE_ENTRY.startswith('entry.')
    assert f'{INVITATION_REFERENCE_ENTRY}=GEO-ABC' in url


def test_current_response_mapping_preserves_representative_fields():
    row = {
        'Timestamp': '2026-10-22T18:00:00Z',
        'Invitation Reference': 'GEO-ABC',
        'Is your company interested in participating in this research?': 'Yes',
        'Does your company authorize our research team to conduct the research described above?': 'No',
        'Full Name of the Authorized Company Representative': 'Test Representative',
        'Job Title of the Authorized Company Representative': 'Founder',
        'Business Email Address of the Authorized Company Representative': 'rep@example.test',
    }
    parsed = parse_sheet_row(row)
    assert parsed.research_interest == 'YES'
    assert parsed.research_authorization == 'NO'
    assert parsed.representative_name == 'Test Representative'
    assert parsed.representative_role == 'Founder'
    assert parsed.contact_email == 'rep@example.test'


def test_legacy_four_question_rows_remain_review_only():
    parsed = parse_sheet_row({
        'Invitation Reference': 'GEO-OLD', 'Your Name and Role': 'Owner / Founder',
        'Business Email Address': 'owner@example.test', 'Research Participation & Consent': 'Yes',
    })
    assert parsed.research_interest == 'YES'
    assert parsed.research_authorization == 'NEEDS_REVIEW'
    assert parsed.representative_name == 'Owner'
    assert parsed.representative_role == 'Founder'


def test_current_single_authorization_form_never_invents_interest():
    from outreach_agent.google_forms_integration import CURRENT_AUTHORIZATION_HEADER
    row={'Timestamp':'2026-12-04T18:00:00Z','Invitation Reference':'GEO-NEW',
         CURRENT_AUTHORIZATION_HEADER:'Yes','Your full name':'Respondent',
         'Your job title':'Owner','Your business email address':'owner@example.org'}
    parsed=parse_sheet_row(row)
    assert parsed.research_interest=='NOT_ASKED'
    assert parsed.research_authorization=='YES'
    assert parsed.consent=='YES'
    for answer in ('No','', 'not sure'):
        row[CURRENT_AUTHORIZATION_HEADER]=answer
        parsed=parse_sheet_row(row)
        assert parsed.research_interest=='NOT_ASKED'
        assert parsed.research_authorization in {'NO','NEEDS_REVIEW'}


def test_sheet_batch_adapter_counts_results():
    statuses = iter(['RECEIVED', 'DUPLICATE', 'NEEDS_REVIEW'])
    rows = [{'Invitation Reference': value} for value in 'abc']
    result = sync_sheet_rows(rows, process=lambda _: next(statuses))
    assert result == {'seen': 3, 'processed': 1, 'duplicates': 1, 'needs_review': 1}
