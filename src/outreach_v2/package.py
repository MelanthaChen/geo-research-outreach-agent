"""One Word mail-merge template and split Excel recipient files."""
from __future__ import annotations
import io,json,zipfile
from docx import Document
from docx.shared import Inches,Pt
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from openpyxl import Workbook

# Only Word Mail Merge inputs: recipient, recipient-specific questionnaire URL,
# and the body paragraph/URL fields added below. The unique reference remains
# in the merged message body and in the package manifest.
BASE=('Email Address','questionnaire_url')

def field(paragraph,name):
    element=OxmlElement('w:fldSimple');element.set(qn('w:instr'),f' MERGEFIELD {name} \\* MERGEFORMAT ')
    run=OxmlElement('w:r');text=OxmlElement('w:t');text.text='«'+name+'»';run.append(text);element.append(run);paragraph._p.append(element)

def hyperlink_field(paragraph):
    # Word does not evaluate a MERGEFIELD written as literal text inside a
    # simple HYPERLINK field. Build a complex HYPERLINK field and a real,
    # nested MERGEFIELD so Word resolves the recipient URL before composing
    # the message.
    def field_char(kind):
        char=OxmlElement('w:fldChar');char.set(qn('w:fldCharType'),kind)
        run=OxmlElement('w:r');run.append(char);paragraph._p.append(run)
    def instruction(value):
        instr=OxmlElement('w:instrText');instr.set('{http://www.w3.org/XML/1998/namespace}space','preserve');instr.text=value
        run=OxmlElement('w:r');run.append(instr);paragraph._p.append(run)
    def text(value):
        node=OxmlElement('w:t');node.text=value
        run=OxmlElement('w:r');run.append(node);paragraph._p.append(run)

    field_char('begin')
    instruction(' HYPERLINK "')
    field_char('begin')
    instruction(' MERGEFIELD questionnaire_url \\* MERGEFORMAT ')
    field_char('separate')
    text('https://example.invalid/questionnaire')
    field_char('end')
    instruction('" ')
    field_char('separate')
    text('Click here')
    field_char('end')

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
    link_indices=set()
    for inv in invitations:
        for index,paragraph in enumerate(inv['body'].split('\n\n'),1):
            if 'Click here' in paragraph:
                if paragraph.count('Click here')!=1:raise ValueError('Invitation paragraph must contain one questionnaire link label')
                link_indices.add(index)
    if link_indices and any(sum('Click here' in p for p in inv['body'].split('\n\n'))!=1 or
            next((i for i,p in enumerate(inv['body'].split('\n\n'),1) if 'Click here' in p),None) not in link_indices
            for inv in invitations):
        raise ValueError('Invitation questionnaire link placement must be consistent across the batch')
    columns=BASE+tuple(f'body_paragraph_{i:02}' for i in range(1,paragraphs+1))+tuple(
        name for i in sorted(link_indices) for name in (f'body_paragraph_{i:02}_prefix',f'body_paragraph_{i:02}_suffix'))
    rows=[]
    for inv in invitations:
        row={'Email Address':inv['recipient'],'questionnaire_url':inv['form_url']}
        row['_sending_group']=inv.get('sending_group')
        for i,value in enumerate(inv['body'].split('\n\n'),1):
            row[f'body_paragraph_{i:02}']=value
            if i in link_indices:
                prefix,suffix=value.split('Click here',1)
                row[f'body_paragraph_{i:02}_prefix']=prefix
                row[f'body_paragraph_{i:02}_suffix']=suffix
        if any(len(str(v))>32767 for v in row.values()):raise ValueError('Invitation exceeds Excel cell limit')
        rows.append(row)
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
        para=append_paragraph(merge)
        if i in link_indices:
            field(para,f'body_paragraph_{i:02}_prefix');hyperlink_field(para)
            field(para,f'body_paragraph_{i:02}_suffix')
        else:field(para,f'body_paragraph_{i:02}')
    docx=io.BytesIO();merge.save(docx)
    manifest={'template':'manual-invitation-v1/evidence-2','bulk_subject':bulk_subject,'columns':list(columns),
              'status':'DRAFT_GENERATED','sending_status':'UNVERIFIED','count':len(rows),
              'invitations':[{'invitation_id':inv['id'],'company_id':inv['candidate_id'],'company_name':inv['company_name'],
                'recipient_email':inv['recipient'],'invitation_reference':inv['reference'],'questionnaire_url':inv['form_url']}
                for inv in invitations],
              'excluded':excluded}
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as z:
        if split_output:
            z.writestr('Invitation_Template.docx',docx.getvalue())
            for part,data in xlsx_files:z.writestr(f'Part_{part:02}.xlsx',data)
        else:
            z.writestr('Invitation_Template.docx',docx.getvalue());z.writestr('Part_01.xlsx',xlsx_files[0][1])
        z.writestr('manifest.json',json.dumps(manifest,indent=2,ensure_ascii=False))
        z.writestr('READ-ME.txt','Word for Mac + Outlook Desktop\n\nOpen Invitation_Template.docx and select the Part_XX.xlsx recipient file for the sending group. In Word Mailings, choose Start Mail Merge > E-mail Messages, then Select Recipients > Use an Existing List. Preview every record.\n\nFinish & Merge > Merge to E-Mail. Use Email Address for the To field and the approved bulk subject. Set Send As to HTML so questionnaire hyperlinks remain clickable. Confirm the authorized researcher mailbox before sending.\n\nExport does not prove sending or receipt. Re-download the saved batch if interrupted; do not generate a new invitation.\n')
    return output.getvalue()
