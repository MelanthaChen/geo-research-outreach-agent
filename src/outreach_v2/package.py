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
    run=OxmlElement('w:r');begin=OxmlElement('w:fldChar');begin.set(qn('w:fldCharType'),'begin');run.append(begin);paragraph._p.append(run)
    run=OxmlElement('w:r');instruction=OxmlElement('w:instrText');instruction.set(qn('xml:space'),'preserve');instruction.text=f' MERGEFIELD {name} \\* MERGEFORMAT ';run.append(instruction);paragraph._p.append(run)
    run=OxmlElement('w:r');separate=OxmlElement('w:fldChar');separate.set(qn('w:fldCharType'),'separate');run.append(separate);paragraph._p.append(run)
    run=OxmlElement('w:r');text=OxmlElement('w:t');text.text='«'+name+'»';run.append(text);paragraph._p.append(run)
    run=OxmlElement('w:r');end=OxmlElement('w:fldChar');end.set(qn('w:fldCharType'),'end');run.append(end);paragraph._p.append(run)

def questionnaire_link(paragraph):
    """Create a Word HYPERLINK field whose destination is this row's merge value."""
    def marker(kind):
        run=OxmlElement('w:r');node=OxmlElement('w:fldChar');node.set(qn('w:fldCharType'),kind);run.append(node);paragraph._p.append(run)
    def instruction(value):
        run=OxmlElement('w:r');node=OxmlElement('w:instrText');node.set(qn('xml:space'),'preserve');node.text=value;run.append(node);paragraph._p.append(run)
    marker('begin');instruction(' HYPERLINK ')
    marker('begin');instruction(' MERGEFIELD questionnaire_url ');marker('separate')
    run=OxmlElement('w:r');node=OxmlElement('w:t');node.text='«questionnaire_url»';run.append(node);paragraph._p.append(run);marker('end')
    marker('separate')
    run=OxmlElement('w:r');props=OxmlElement('w:rPr');style=OxmlElement('w:rStyle');style.set(qn('w:val'),'Hyperlink');props.append(style);run.append(props)
    text=OxmlElement('w:t');text.text='Click here';run.append(text);paragraph._p.append(run);marker('end')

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

def build_package(invitations,excluded,bulk_subject,*,recipients_per_file=None,progress_callback=None):
    split_output=recipients_per_file is not None
    paragraphs=max(len(r['body'].split('\n\n')) for r in invitations)
    link_paragraphs={next((i for i,p in enumerate(r['body'].split('\n\n'),1) if r['form_url'] and r['form_url'] in p),None) for r in invitations}
    link_paragraphs.discard(None)
    if len(link_paragraphs)>1:raise ValueError('Questionnaire URL must appear in the same email paragraph for every recipient')
    link_paragraph=next(iter(link_paragraphs),None)
    columns=BASE+tuple(f'body_paragraph_{i:02}' for i in range(1,paragraphs+1))
    rows=[]
    for inv in invitations:
        p=json.loads(inv.get('personalization') or '{}');visible_body=inv['body'].replace(inv['form_url'],'Click here') if inv.get('form_url') else inv['body'];row=dict(zip(BASE,[inv['id'],inv['candidate_id'],inv['company_name'],inv['recipient'],inv['recipient'],
            inv['subject'],bulk_subject,visible_body,inv['reference'],inv['form_url'],p.get('business_description',''),p.get('company_strength',''),
            inv.get('sender_name'),inv.get('sender_email'),inv.get('reply_to'),inv.get('researcher_name'),inv.get('university_affiliation')]))
        row['_sending_group']=inv.get('sending_group')
        for i,value in enumerate(inv['body'].split('\n\n'),1):row[f'body_paragraph_{i:02}']=value.replace(inv['form_url'],'Click here') if inv.get('form_url') else value
        if any(len(str(v))>32767 for v in row.values()):raise ValueError('Invitation exceeds Excel cell limit')
        rows.append(row)
    csv_buffer=io.StringIO(newline='');writer=csv.DictWriter(csv_buffer,columns,lineterminator='\r\n');writer.writeheader()
    books=[];sheet_by_row={}
    if recipients_per_file is None: recipients_per_file=max(1,len(rows))
    if split_output and rows and all(row['_sending_group'] is not None for row in rows):
        parts=sorted({row['_sending_group'] for row in rows})
        part_rows=[(part,[row for row in rows if row['_sending_group']==part]) for part in parts]
    else:part_rows=[(start//recipients_per_file+1,rows[start:start+recipients_per_file]) for start in range(0,len(rows),recipients_per_file)]
    for part,part_values in part_rows:
        book=Workbook();sheet=book.active;sheet.title='Invitations';sheet.append(columns);sheet.freeze_panes='A2'
        books.append((part,book,sheet))
        for row in part_values:sheet_by_row[id(row)]=sheet
    for index,row in enumerate(rows,1):
        safe={k:("'"+str(row.get(k,'')) if str(row.get(k,'')).startswith(('=','+','-','@','\t','\r')) else row.get(k,'')) for k in columns}
        writer.writerow(safe)
        sheet=sheet_by_row[id(row)]
        sheet.append([safe[k] for k in columns])
        if progress_callback and index%250==0:progress_callback(index,len(rows))
    for _,_,sheet in books:
        sheet.auto_filter.ref=sheet.dimensions
        for col in ['A','B','C','D','E']:sheet.column_dimensions[col].width=32
    xlsx_files=[]
    for part,book,_ in books:
        xlsx=io.BytesIO();book.save(xlsx);xlsx_files.append((part,xlsx.getvalue()))
    merge=Document();style(merge)
    for i in range(1,paragraphs+1):
        paragraph=append_paragraph(merge)
        if i==link_paragraph:questionnaire_link(paragraph)
        else:field(paragraph,f'body_paragraph_{i:02}')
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
        if split_output:
            z.writestr('Invitation_Template.docx',docx.getvalue())
            for part,data in xlsx_files:z.writestr(f'Part_{part:02}.xlsx',data)
        else:
            z.writestr('invitation-mail-merge.docx',docx.getvalue());z.writestr('invitations.xlsx',xlsx_files[0][1])
            z.writestr('invitations.csv',csv_buffer.getvalue().encode('utf-8-sig'));z.writestr('personalized-previews.docx',rendered.getvalue())
        z.writestr('manifest.json',json.dumps(manifest,indent=2,ensure_ascii=False))
        z.writestr('READ-ME.txt','Word for Mac + Outlook Desktop\n\nOpen Invitation_Template.docx and select the Part_XX.xlsx recipient file for the sending group. In Word Mailings, choose Start Mail Merge > E-mail Messages, then Select Recipients > Use an Existing List. Preview every record.\n\nFinish & Merge > Merge to E-Mail. Use Email Address for the To field and the approved bulk subject. Confirm the authorized researcher mailbox before sending.\n\nExport does not prove sending or receipt. Re-download the saved batch if interrupted; do not generate a new invitation.\n')
    return output.getvalue()
