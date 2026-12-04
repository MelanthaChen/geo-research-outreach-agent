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
                'personalization': '{}', 'sending_group': group,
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


def test_split_package_sanitizes_only_xml_forbidden_text_and_preserves_link_context():
    url='https://forms.example/viewform?entry.1505759718=GEO-REFERENCE-01'
    body=f'Keep\tthis punctuation — café\n\nBefore the form: {url} — after it.'
    recipients=[{'id':'inv-1','candidate_id':'company-1','company_name':'Valid\x01 Company\x0b North',
        'recipient':'contact@example.org','subject':'Subject','body':body.replace('punctuation','punctuation\x02'),
        'reference':'GEO-REFERENCE-01','form_url':url,'personalization':'{}','sending_group':1}]
    payload=build_package(recipients,[],'Bulk subject',recipients_per_file=250)
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert set(archive.namelist())=={'Invitation_Template.docx','Part_01.xlsx','manifest.json','READ-ME.txt'}
        sheet=load_workbook(io.BytesIO(archive.read('Part_01.xlsx')),read_only=True,data_only=True)['Invitations']
        values=list(sheet.iter_rows(values_only=True));columns=list(values[0]);row=dict(zip(columns,values[1]))
        assert row['company_name']=='Valid Company North'
        assert row['email_body']=='Keep\tthis punctuation — café\n\nBefore the form: Click here — after it.'
        assert row['questionnaire_link_prefix']=='Before the form: '
        assert row['questionnaire_link_suffix']==' — after it.'
        xml=zipfile.ZipFile(io.BytesIO(archive.read('Invitation_Template.docx'))).read('word/document.xml').decode()
        assert 'MERGEFIELD questionnaire_link_prefix' in xml
        assert 'MERGEFIELD questionnaire_link_suffix' in xml
        assert 'MERGEFIELD questionnaire_url' in xml and 'HYPERLINK' in xml


def test_legacy_package_retains_optional_csv_and_word_previews():
    recipient={'id':'inv-legacy','candidate_id':'company-legacy','company_name':'Legacy Company',
        'recipient':'legacy@example.org','subject':'Subject','body':'Hi there,\n\nStudy invitation.',
        'reference':'GEO-LEGACY','form_url':'','personalization':'{}'}
    with zipfile.ZipFile(io.BytesIO(build_package([recipient],[],'Bulk subject'))) as archive:
        assert {'invitation-mail-merge.docx','invitations.xlsx','invitations.csv','personalized-previews.docx'} <= set(archive.namelist())
