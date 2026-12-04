"""One native Word email merge, identical CSV/XLSX schemas, no send claims."""
from __future__ import annotations
import csv,io,json,zipfile
from docx import Document
from docx.shared import Inches,Pt
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from docx.enum.text import WD_BREAK
from openpyxl import Workbook

BASE=('invitation_id','company_id','company_name','recipient_email','Email Address','email_subject',
      'bulk_subject','email_body','invitation_reference','questionnaire_url','business_description','company_strength',
      'sender_name','sender_email','reply_to','researcher_name','university_affiliation')

def field(paragraph,name):
    element=OxmlElement('w:fldSimple');element.set(qn('w:instr'),f' MERGEFIELD {name} \\* MERGEFORMAT ')
    run=OxmlElement('w:r');text=OxmlElement('w:t');text.text='«'+name+'»';run.append(text);element.append(run);paragraph._p.append(element)

def append_paragraph(doc,text='',style_name=None):
    """Append in constant time while keeping Word's section properties last.

    python-docx's public ``add_paragraph`` scans the body to find the insertion
    point before ``sectPr`` on every call. Large invitation previews contain
    tens of thousands of paragraphs, making that repeated scan quadratic.
    """
    body=doc._element.body
    sect_pr=getattr(doc,'_outreach_section_properties',None)
    if sect_pr is None:
        sect_pr=body.sectPr
        doc._outreach_section_properties=sect_pr
    paragraph_xml=OxmlElement('w:p')
    body.append(paragraph_xml)
    # ``sectPr`` must remain the body's last element. Move the existing node
    # to the end instead of calculating an insertion index from all siblings.
    body.append(sect_pr)
    paragraph=Paragraph(paragraph_xml,doc._body)
    if style_name is not None:
        style_ids=getattr(doc,'_outreach_style_ids',None)
        if style_ids is None:
            style_ids={};doc._outreach_style_ids=style_ids
        style_id=style_ids.get(style_name)
        if style_id is None:
            style_id=doc.styles[style_name].style_id;style_ids[style_name]=style_id
        paragraph._p.get_or_add_pPr().get_or_add_pStyle().val=style_id
    if text:paragraph.add_run(str(text))
    return paragraph

def style(doc):
    section=doc.sections[0];section.top_margin=section.bottom_margin=Inches(.7)
    section.left_margin=section.right_margin=Inches(.8)
    normal=doc.styles['Normal'];normal.font.name='Calibri';normal.font.size=Pt(10)
    normal.paragraph_format.space_after=Pt(7)

def build_package(invitations,excluded,bulk_subject,*,progress_callback=None):
    paragraphs=max(len(r['body'].split('\n\n')) for r in invitations)
    columns=BASE+tuple(f'body_paragraph_{i:02}' for i in range(1,paragraphs+1))
    rows=[]
    for inv in invitations:
        p=json.loads(inv.get('personalization') or '{}');row=dict(zip(BASE,[inv['id'],inv['candidate_id'],inv['company_name'],inv['recipient'],inv['recipient'],
            inv['subject'],bulk_subject,inv['body'],inv['reference'],inv['form_url'],p.get('business_description',''),p.get('company_strength',''),
            inv.get('sender_name'),inv.get('sender_email'),inv.get('reply_to'),inv.get('researcher_name'),inv.get('university_affiliation')]))
        for i,value in enumerate(inv['body'].split('\n\n'),1):row[f'body_paragraph_{i:02}']=value
        if any(len(str(v))>32767 for v in row.values()):raise ValueError('Invitation exceeds Excel cell limit')
        rows.append(row)
    csv_buffer=io.StringIO(newline='');writer=csv.DictWriter(csv_buffer,columns,lineterminator='\r\n');writer.writeheader()
    book=Workbook();sheet=book.active;sheet.title='Invitations';sheet.append(columns);sheet.freeze_panes='A2'
    for index,row in enumerate(rows,1):
        safe={k:("'"+str(row.get(k,'')) if str(row.get(k,'')).startswith(('=','+','-','@','\t','\r')) else row.get(k,'')) for k in columns}
        writer.writerow(safe)
        sheet.append([safe[k] for k in columns])
        if progress_callback and index%250==0:progress_callback(index,len(rows))
    sheet.auto_filter.ref=sheet.dimensions
    for col in ['A','B','C','D','E']:sheet.column_dimensions[col].width=32
    xlsx=io.BytesIO();book.save(xlsx)
    merge=Document();style(merge)
    for i in range(1,paragraphs+1):field(append_paragraph(merge),f'body_paragraph_{i:02}')
    docx=io.BytesIO();merge.save(docx)
    preview=Document();style(preview)
    for index,inv in enumerate(invitations):
        if index:append_paragraph(preview).add_run().add_break(WD_BREAK.PAGE)
        append_paragraph(preview,inv['company_name'],style_name='Title')
        append_paragraph(preview,'To: '+inv['recipient'])
        append_paragraph(preview,'V1 subject: '+inv['subject'])
        append_paragraph(preview,'Bulk send subject: '+bulk_subject)
        for paragraph in inv['body'].split('\n\n'):append_paragraph(preview,paragraph)
        if progress_callback and (index+1)%250==0:progress_callback(index+1,len(invitations))
    rendered=io.BytesIO();preview.save(rendered)
    manifest={'template':'manual-invitation-v1/evidence-2','bulk_subject':bulk_subject,'columns':list(columns),
              'status':'DRAFT_GENERATED','sending_status':'UNVERIFIED','count':len(rows),
              'invitations':[{k:row[k] for k in ('invitation_id','company_id','company_name','recipient_email','invitation_reference','questionnaire_url')} for row in rows],
              'excluded':excluded}
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('invitation-mail-merge.docx',docx.getvalue());z.writestr('invitations.xlsx',xlsx.getvalue())
        z.writestr('invitations.csv',csv_buffer.getvalue().encode('utf-8-sig'));z.writestr('personalized-previews.docx',rendered.getvalue())
        z.writestr('manifest.json',json.dumps(manifest,indent=2,ensure_ascii=False))
        z.writestr('READ-ME.txt','Word for Mac + Outlook Desktop\n\nOpen invitation-mail-merge.docx. On Mailings choose Start Mail Merge > E-mail Messages, then Select Recipients > Use an Existing List. Select invitations.xlsx (Invitations sheet), or invitations.csv (UTF-8). Preview every record.\n\nFinish & Merge > Merge to E-Mail. To: Email Address (or recipient_email). Subject: '+bulk_subject+'. Use HTML and all records. Confirm that the selected Outlook account is the authorized researcher mailbox; its configured mailbox profile controls the actual From display name. The sender_name column is the approved study identity for review and must match that account.\n\nExport does not prove sending or receipt. Re-download this saved batch if interrupted; do not generate a new invitation. Original V1 subjects are retained in the data and previews; the shared bulk subject was authorized for this workflow.\n')
    return output.getvalue()
