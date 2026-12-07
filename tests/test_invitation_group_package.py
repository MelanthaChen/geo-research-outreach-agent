import io
import json
import zipfile

from openpyxl import load_workbook

from outreach_v2.package import build_package


def test_split_package_preserves_group_membership_and_form_references():
    recipients = []
    for group, count in ((1, 250), (2, 250), (3, 75)):
        for offset in range(count):
            index = len(recipients)
            recipients.append({
                'id': f'inv-{index}', 'candidate_id': f'company-{index}',
                'company_name': f'Company {index:04}', 'recipient': f'contact{index}@example.org',
                'subject': 'Subject', 'body': 'Dear company,\n\nStudy invitation.',
                'reference': f'GEO-{index:032}', 'form_url': f'https://forms.example/?ref=GEO-{index:032}',
                'sending_group': group,
            })

    payload = build_package(recipients, [], 'Bulk subject', recipients_per_file=250)
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        names = archive.namelist()
        assert names.count('Invitation_Template.docx') == 1
        excel_names = sorted(name for name in names if name.endswith('.xlsx'))
        assert excel_names == ['Part_01.xlsx', 'Part_02.xlsx', 'Part_03.xlsx']
        exported = []
        for name in excel_names:
            sheet = load_workbook(io.BytesIO(archive.read(name)), read_only=True, data_only=True)['Invitations']
            rows = list(sheet.iter_rows(values_only=True))
            columns = rows[0]
            references = columns.index('invitation_reference')
            urls = columns.index('questionnaire_url')
            exported.extend((row[0], row[references], row[urls]) for row in rows[1:])
        assert len(exported) == 575
        assert len({item[0] for item in exported}) == 575
        assert {item[0] for item in exported[:250]} == {row['id'] for row in recipients[:250]}
        assert {reference for _, reference, _ in exported} == {row['reference'] for row in recipients}
        assert all(reference in url for _, reference, url in exported)
        manifest = json.loads(archive.read('manifest.json'))
        assert manifest['count'] == 575


def test_split_word_template_uses_recipient_specific_clickable_questionnaire_url():
    invitation={'id':'inv-1','candidate_id':'company-1','company_name':'Company 1','recipient':'owner@example.org',
        'subject':'Subject','body':'Hi there,\n\nPlease review the form: Click here when convenient. Thanks.',
        'reference':'GEO-REF-1','form_url':'https://forms.example/view?entry.177=GEO-REF-1',
        'sending_group':1}
    payload=build_package([invitation],[],'Bulk subject',recipients_per_file=250)
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        template=archive.read('Invitation_Template.docx')
        sheet=load_workbook(io.BytesIO(archive.read('Part_01.xlsx')),read_only=True,data_only=True)['Invitations']
        rows=list(sheet.iter_rows(values_only=True));headers=rows[0];row=dict(zip(headers,rows[1]))
        assert row['body_paragraph_02_prefix']=='Please review the form: '
        assert row['body_paragraph_02_suffix']==' when convenient. Thanks.'
        assert row['questionnaire_url']==invitation['form_url']
        with zipfile.ZipFile(io.BytesIO(template)) as docx:
            xml=docx.read('word/document.xml').decode()
        assert 'Set Send As to HTML' in archive.read('READ-ME.txt').decode()
        assert ' HYPERLINK "' in xml
        assert ' MERGEFIELD questionnaire_url \\* MERGEFORMAT ' in xml
        assert 'w:fldCharType="begin"' in xml and 'w:fldCharType="separate"' in xml and 'w:fldCharType="end"' in xml
        assert 'https://example.invalid/questionnaire' in xml
        assert 'body_paragraph_02_prefix' in xml and 'body_paragraph_02_suffix' in xml
