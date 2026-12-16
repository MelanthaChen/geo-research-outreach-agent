"""Plain-language companion DOCX from structured GEO evidence, without new research."""
from __future__ import annotations

import re
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.shared import Inches, Pt, RGBColor

from .report_quality import (
    DEPTH_PROTOCOL, EXPERIMENT_VERSIONS, GROUNDED_PLATFORM, SEARCH_PLATFORM, SOURCE_PROTOCOL,
    _competitor_page_matches, assess_report, controlled_evidence, copy_is_evidence_bound,
    depth_discovery, depth_evaluation, final_competitive_evidence, final_grounded_evidence,
    normalized, observed_competitor, page_copy, page_index, pending_confirmation, public_url,
    refs, report_evidence, rows, same_business_site, supported_observations, text, website_narrative,
)

INK = "192B3B"
NAVY = "12324A"
TEAL = "0A6C68"
BLUE = "DCEAF5"
MINT = "DBF0E8"
PALE = "F2F5F7"
GREY = "566978"
MUSTARD = "7D4E11"
MAX_QUERIES = 7
MAX_EDITS = 3


def _run(paragraph, label, *, size=None, color=None, bold=False):
    run = paragraph.add_run(label)
    run.bold = bold
    if size:
        run.font.size = Pt(size)
    if color:
        run.font.color.rgb = RGBColor.from_string(color)
    return run


def _fill(cell, color):
    prop = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), color)
    prop.append(shd)


def _row_keep(row):
    prop = row._tr.get_or_add_trPr()
    keep = OxmlElement("w:cantSplit")
    prop.append(keep)


def _table(doc, widths):
    table = doc.add_table(rows=0, cols=len(widths))
    table.autofit = False
    for col, width in zip(table.columns, widths):
        col.width = Inches(width)
    return table


def _table_row(table, widths, values, *, header=False, fills=None):
    row = table.add_row()
    _row_keep(row)
    if header:
        tag = OxmlElement("w:tblHeader")
        row._tr.get_or_add_trPr().append(tag)
    for i, (cell, width, value) in enumerate(zip(row.cells, widths, values)):
        cell.width = Inches(width)
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        _fill(cell, NAVY if header else (fills[i] if fills else PALE))
        p = cell.paragraphs[0]
        p.paragraph_format.space_before = Pt(3)
        p.paragraph_format.space_after = Pt(3)
        _run(p, str(value), size=9.2, color="FFFFFF" if header else INK, bold=header)
    return row


def _link(paragraph, title, url):
    url = public_url(url)
    if not url:
        _run(paragraph, title)
        return
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True))
    run = OxmlElement("w:r")
    props = OxmlElement("w:rPr")
    clr = OxmlElement("w:color")
    clr.set(qn("w:val"), TEAL)
    props.append(clr)
    under = OxmlElement("w:u")
    under.set(qn("w:val"), "single")
    props.append(under)
    value = OxmlElement("w:t")
    value.text = title
    run.append(props)
    run.append(value)
    link.append(run)
    paragraph._p.append(link)


def _labeled(doc, label, value):
    if not value:
        return
    p = doc.add_paragraph()
    _run(p, label + "  ", color=NAVY, bold=True)
    _run(p, value)


def _first_sentence(value, limit=225):
    """Keep a full source sentence, not a cut-off slogan or scraped interface."""
    v = re.sub(r"(?i)your browser does not support (?:the )?(?:video|audio)(?: tag)?[.!]?\s*", "", text(value))
    for match in re.finditer(r"(?:^|(?<=[.!?])\s+)([^.!?]+[.!?])(?=\s|$)", v):
        sentence = match[1].strip()
        if (7 <= len(sentence.split()) and len(sentence) <= limit
                and not re.search(r"\b[A-Z]{3,}[a-z]|[a-z][A-Z][a-z]", sentence)):
            return sentence
    return ""


def _plain(v):
    return website_narrative(text(v))[0]


def _dict(value):
    return value if isinstance(value, dict) else {}


def _measure_state(raw):
    if not raw:
        return "Not measured"
    flag = raw.get("target_resolution")
    if flag == "FAILED" or raw.get("status") == "FAILED":
        return "No usable response"
    if flag == "UNSAMPLED":
        return "Not sampled"
    if raw.get("status") == "MEASURED":
        return "Captured; not validated"
    return "Not measured"


def _result_cell(row, raw, site, *, api=False):
    if not row:
        return _measure_state(raw)
    if row.get("target_position"):
        main = "#" + str(row["target_position"])
    elif row.get("target_appeared") is True:
        main = "Present, unranked"
    elif row.get("target_appeared") is False:
        main = "Not found in this result"
    else:
        main = "Identity unresolved"
    if api:
        official = any(same_business_site(site, url) for url in row.get("cited_urls") or [])
        return main + ("\nCites official site" if official else "\nNo official site citation")
    return main


def _decision(edit, tests, historic):
    ident = text(edit.get("id"))
    if ident in tests:
        record = tests[ident]
        deltas = record["paired_deltas"]
        coverage = [row.get("required_fact_coverage") for row in deltas]
        declines = [row.get(key) for row in deltas for key in (
            "required_fact_coverage", "fact_quote_support", "target_source_cited", "target_reciprocal_rank")]
        if any(type(x) in (float, int) and x < 0 for x in declines):
            return "Review results first", "At least one paired fact, citation or shortlist measure worsened."
        if all(type(x) in (float, int) and x > 0 for x in coverage):
            return "Review first", "More preselected facts recovered in both comparisons."
        return "Tested; no clear gain", "A consistent benefit was not shown in both comparisons."
    if historic and historic.get("recommendation_id") == ident:
        if all(all(row.get(key) == 0 for key in ("citation_count", "pawc", "visibility_score"))
               for row in historic["paired_deltas"]):
            return "Defer", "The comparison was unchanged in both pairs."
        return "Tested; review evidence", "A fixed-context test exists; no live site effect was measured."
    return "Untested", "Supported copy proposal; no paired result verifies an effect."


def _ready_edits(evidence, site):
    pages = page_index(evidence, site)
    accepted=[]
    for row in rows(evidence.get("recommendations")):
        url=public_url(row.get("page_url"))
        anchors=[pages[id_] for id_ in sorted(refs(row)) if id_ in pages]
        original=normalized(row.get("original_quote"))
        if (not url or not original or not text(row.get("id")) or not text(row.get("section"))
                or not _plain(row.get("placement")) or not _plain(row.get("implementation"))
                or any(website_narrative(row.get(key))[1] for key in ("proposed_copy","original_quote"))
                or not any(public_url(p.get("url"))==url and original in normalized(page_copy(p)) for p in anchors)
                or not copy_is_evidence_bound(row,anchors)):
            continue
        accepted.append(row)
    return accepted


def _percent(value):
    return str((Decimal(str(value))*100).quantize(Decimal(1),rounding=ROUND_HALF_UP))+"%"


def _metric_bars(doc, baseline, treatment):
    """Use a native Word 10-segment bar, with exact percentages printed beside it."""
    widths=[.9]+[.43]*10+[.66]
    chart=_table(doc,widths)
    for arm, value, ink in (("Original",baseline,"426D91"),("Proposed",treatment,TEAL)):
        valid=type(value) in (float,int) and 0<=value<=1
        filled=round(value*10) if valid else 0
        _table_row(chart,widths,[arm]+[""]*10+[_percent(value) if valid else "n/a"],
                   fills=[BLUE]+[ink]*filled+[PALE]*(10-filled)+[BLUE])


def _page(doc, number, title, dek=None):
    p=doc.add_paragraph()
    p.paragraph_format.page_break_before=(number>1)
    p.paragraph_format.keep_with_next=True
    _run(p,f"GEO WEBSITE BRIEF   /   {number:02d}",size=8.6,color=TEAL,bold=True)
    doc.add_heading(title,0)
    if dek:
        doc.add_paragraph(dek,style="Brief Deck")


def _document(name):
    doc=Document()
    doc.core_properties.title=f"{name} | Website improvement brief"
    doc.core_properties.subject="Website decisions, research findings and proposed edits"
    sec=doc.sections[0]
    sec.top_margin=Inches(.64)
    sec.bottom_margin=Inches(.62)
    sec.left_margin=sec.right_margin=Inches(.72)
    sec.footer_distance=Inches(.31)
    for label,size,color in (("Normal",10,INK),("Title",27,NAVY),("Heading 1",14,NAVY),
                              ("Heading 2",11,TEAL)):
        st=doc.styles[label]
        st.font.name="Calibri"
        st.font.size=Pt(size)
        st.font.color.rgb=RGBColor.from_string(color)
        st.paragraph_format.space_after=Pt(5)
        st.paragraph_format.widow_control=True
        if label!="Normal":
            st.font.bold=True
            st.paragraph_format.space_before=Pt(7)
            st.paragraph_format.keep_with_next=True
    from docx.enum.style import WD_STYLE_TYPE
    deck=doc.styles.add_style("Brief Deck",WD_STYLE_TYPE.PARAGRAPH)
    deck.base_style=doc.styles["Normal"]
    deck.font.size=Pt(11)
    deck.font.color.rgb=RGBColor.from_string(GREY)
    deck.paragraph_format.space_after=Pt(9)
    footer=sec.footer.paragraphs[0]
    footer.alignment=WD_ALIGN_PARAGRAPH.RIGHT
    _run(footer,name+"  |  Website improvement brief  •  ",size=8,color=GREY)
    fld=OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"),"PAGE")
    footer._p.append(fld)
    return doc


def generate_business_brief(result: dict, output: Path) -> Path:
    """Render only the owner brief. The existing report remains the technical record."""
    evidence=report_evidence(result)
    if evidence is None:
        raise ValueError("A structured business research envelope is required")
    identity=_dict(evidence.get("identity"))
    site=public_url(identity.get("website"))
    name=text(identity.get("business_name")) or "Business website"
    location=text(identity.get("location"))
    queries=[q for q in rows(evidence.get("queries")) if text(q.get("id")) and text(q.get("text"))]
    by_id={q["id"]:q for q in queries}
    visibility=_dict(evidence.get("visibility"))
    observations=supported_observations(evidence,site,by_id.keys(),experimental=result.get("report_version") in EXPERIMENT_VERSIONS)
    expanded_qs,expanded=depth_discovery(evidence,site)
    _,followup=final_grounded_evidence(evidence,site)
    final=_dict(evidence.get("final_study"))
    grounded=_dict(final.get("expanded_grounded"))
    depth=_dict(evidence.get("deep_study"))
    history=controlled_evidence(evidence,site)
    competitive=final_competitive_evidence(evidence,site)
    tests={val["recommendation_id"]:val for row in rows(depth.get("evaluations"))
           if (val:=depth_evaluation(row,evidence,site))}
    edits=_ready_edits(evidence,site)
    priority={"Review first":0,"Untested":1,"Tested; no clear gain":2,"Tested; review evidence":2,
              "Review results first":2,"Defer":3}
    edits.sort(key=lambda edit:(pending_confirmation(edit.get("owner_confirmation")),
                               priority[_decision(edit,tests,history)[0]],
                               {"high":0,"medium":1,"low":2}.get(normalized(edit.get("priority")),3)))
    # Do not drop the clearest warning when a case includes many other proposed edits.
    featured=edits[:MAX_EDITS]
    if len(edits)>MAX_EDITS and any(_decision(edit,tests,history)[0]=="Defer" for edit in edits):
        if not any(_decision(edit,tests,history)[0]=="Defer" for edit in featured):
            featured[-1]=next(edit for edit in edits if _decision(edit,tests,history)[0]=="Defer")
    pages=page_index(evidence,site)
    raw_original={(r.get("platform_id"),r.get("query_id")):r for r in rows(visibility.get("observations"))}
    old={(r["platform_id"],r["query_id"]):r for r in observations}
    more={r["query_id"]:r for r in expanded}
    extended_api={r["query_id"]:r for r in followup}
    raw_extended_api={r.get("query_id"):r for r in rows(grounded.get("observations"))}
    extended_ids={r.get("id") for r in expanded_qs}
    original_exa=[r for r in observations if r["platform_id"]==SEARCH_PLATFORM]
    original_api=[r for r in observations if r["platform_id"]==GROUNDED_PLATFORM]
    coverage=lambda records: f"{sum(r.get('target_appeared') is True for r in records)}/{len(records)}" if records else "Not measured"

    doc=_document(name)
    _page(doc,1,name+" | Website decisions",(
        f"{location}  •  Find the next edit worth reviewing, what supports it, and what is still unknown."
        if location else "The next edit worth reviewing, what supports it, and what is still unknown."))
    if site:
        _link(doc.add_paragraph(),"Official website",site)
    blockers=assess_report(result,require_grounded=True)
    _labeled(doc,"Document status","Incomplete evidence; administrator review only." if blockers else
             "Prepared for review. Findings do not approve or schedule release.")
    doc.add_heading("Decisions in two minutes",1)
    widths=[1.34,2.16,3.56]
    table=_table(doc,widths)
    _table_row(table,widths,["Decision","Page or section","Why"],header=True)
    for edit in featured:
        label,why=_decision(edit,tests,history)
        if pending_confirmation(edit.get("owner_confirmation")):
            label="Confirm first"
            why="Owner confirmation is required. "+why
        _table_row(table,widths,[label,text(edit["section"]),why],fills=[MINT,PALE,PALE])
    if not featured:
        _table_row(table,widths,["No verified edit","–","Do not implement copy without an exact source and location."])
    if len(edits)>len(featured):
        doc.add_paragraph(f"{len(edits)-len(featured)} additional verified proposals are documented in the technical report.")
    doc.add_heading("Where the site was found",1)
    counts=[("Exa original",coverage(original_exa)),("Exa expanded",coverage(expanded)),
            ("Exa combined",coverage([*original_exa,*expanded]))]
    t=_table(doc,[2.35,2.35,2.36])
    _table_row(t,[2.35,2.35,2.36],[row[0] for row in counts],header=True)
    _table_row(t,[2.35,2.35,2.36],[row[1] for row in counts],fills=[MINT,MINT,MINT])
    doc.add_paragraph(f"Usable web-enabled OpenAI API answers: {len(original_api)} original and {len(followup)} follow-up. "
                      "Search-list coverage and AI recommendations are different measurements.")
    doc.add_heading("In this brief",1)
    doc.add_paragraph("Discovery by exact question  •  Peers and tests  •  Copy to review  •  Rollout and measurement")

    _page(doc,2,"How customers find you","Recorded responses only. Blank or failed observations are not a negative result.")
    qwidth=[3.29,1.04,1.35,1.38]
    table=_table(doc,qwidth)
    _table_row(table,qwidth,["Exact discovery question","Exa search","OpenAI original","OpenAI follow-up"],header=True)
    for q in queries[:MAX_QUERIES]:
        ident=q["id"]
        exa=old.get((SEARCH_PLATFORM,ident))
        web=old.get((GROUNDED_PLATFORM,ident))
        later=extended_api.get(ident)
        exa_label=_result_cell(exa or more.get(ident),raw_original.get((SEARCH_PLATFORM,ident)),site)
        if exa or ident in more:
            exa_label+="\n"+("Original" if exa else "Expanded")
        if ident in extended_ids and not web and _dict(raw_original.get((GROUNDED_PLATFORM,ident))).get("target_resolution")=="UNSAMPLED":
            web_label="Excluded from original cohort"
        else:
            web_label=_result_cell(web,raw_original.get((GROUNDED_PLATFORM,ident)),site,api=True)
        latest=_result_cell(later,raw_extended_api.get(ident),site,api=True) if ident in extended_ids else "Not in follow-up cohort"
        _table_row(table,qwidth,[q["text"],exa_label,web_label,latest])
    if not queries:
        _table_row(table,qwidth,["No exact discovery questions are available.","Not measured","Not measured","Not measured"])
    if len(queries)>MAX_QUERIES:
        doc.add_paragraph(f"{len(queries)-MAX_QUERIES} remaining questions are listed in the technical report.")
    dates=sorted({str(row["measured_at"])[:10] for row in [*observations,*expanded,*followup] if row.get("measured_at")})
    if dates:
        _labeled(doc,"Dates captured",dates[0] if len(dates)==1 else dates[0]+" to "+dates[-1])
    doc.add_heading("What the denominators mean",1)
    doc.add_paragraph("Exa counts result lists that contain the official site. OpenAI API columns show the answer position only "
                      "where identity was verified and a position was stated. An official site citation is counted separately.")
    fail=[r for r in raw_extended_api.values() if r.get("target_resolution")=="FAILED"]
    if fail or rows(grounded.get("attempt_history")):
        doc.add_paragraph("At least one attempted follow-up did not produce a usable response. Failed attempts are excluded from answer counts.")
    doc.add_paragraph("The follow-up questions were outside the original sample, so these are not before-and-after groups. "
                      "No consumer ChatGPT, Gemini or Google AI rankings were measured by these records.")

    _page(doc,3,"What peers and tests show","A peer can illustrate useful information; a paired test isolates the changed wording.")
    observed_all=[*observations,*expanded,*followup]
    extension=_dict(depth.get("expanded_discovery"))
    peer_rows=[*rows(evidence.get("competitors")),*rows(extension.get("competitors")),*rows(grounded.get("competitors"))]
    peer_pages=[*rows(evidence.get("competitor_evidence")),*rows(extension.get("competitor_evidence")),
                *rows(grounded.get("competitor_evidence")),*rows(final.get("competitive_sources"))]
    doc.add_heading("Comparable website evidence",1)
    displayed=set()
    peer_count=0
    for page in peer_pages:
        label=text(page.get("competitor_name")).split(":")[0]
        url=public_url(page.get("url"))
        if not label or not url or url in displayed or not _competitor_page_matches(page,peer_rows,observed_all,site):
            continue
        displayed.add(url)
        peer_count+=1
        p=doc.add_paragraph()
        _link(p,label,url)
        _run(p,"  •  "+text(_dict(by_id.get(page.get("query_id"))).get("intent")),color=GREY)
        if quote:=_first_sentence(page.get("excerpt")):
            _labeled(doc,"On the peer’s own site",quote)
        if peer_count==2:
            break
    if not peer_count:
        names=list(dict.fromkeys(text(row.get("name")).split(":")[0] for row in peer_rows
                                 if text(row.get("name")) and observed_competitor(row,observed_all,site)))
        if names:
            doc.add_paragraph("Observed peers include "+", ".join(names[:3])
                              +". Their equivalent facts were not independently verified; no like-for-like comparison is made.")
        else:
            doc.add_paragraph("No comparable peer has both a validated discovery observation and enough matching website evidence.")
    else:
        doc.add_paragraph("This illustrates what the peer explains on its site. It does not explain why the peer appeared at a given position.")

    doc.add_heading("Matched comparisons",1)
    trial=next((tests.get(edit["id"]) for edit in featured if tests.get(edit["id"],{}).get("protocol")==SOURCE_PROTOCOL),None)
    if trial:
        test_edit=next(e for e in featured if e["id"]==trial["recommendation_id"])
        _labeled(doc,"Single-page test",test_edit["section"])
        for label,key in (("Average coverage of preselected facts","required_fact_coverage"),
                          ("Responses citing the edited page","target_source_cited")):
            doc.add_heading(label,2)
            _metric_bars(doc,*[trial["arms"][arm][key]["mean"] for arm in ("original","treatment")])
        doc.add_paragraph("Two paired answers per version; only the destination page was supplied. "
                          "These measures do not include shortlist rank, web retrieval or public recommendations.")
    generic=next((v for v in tests.values() if v.get("protocol")==DEPTH_PROTOCOL),None)
    if generic and not trial:
        _labeled(doc,"Fixed-context paired test",text(generic.get("query_text")))
        if all("required_fact_coverage" in generic["arms"][arm] for arm in ("original","treatment")):
            doc.add_heading("Average coverage of preselected facts",2)
            _metric_bars(doc,*[generic["arms"][arm]["required_fact_coverage"]["mean"] for arm in ("original","treatment")])
        doc.add_paragraph("A fixed set of documents was used for two pairs. A change here is not a public ranking result.")
    if history:
        tested=next((edit for edit in edits if edit["id"]==history["recommendation_id"]),None)
        title=text(_dict(tested).get("section")) or "Earlier paired test"
        both_zero=all(row["citation_count"]==0 and row["pawc"]==0 for row in history["paired_deltas"])
        _labeled(doc,title,"Target citation count and score were unchanged in both pairs." if both_zero else
                 "A separate paired citation test ran in a fixed context; see the technical report for its values.")
    if competitive:
        _labeled(doc,"Separate competitive study","The exact edit was tested with verified peer pages. "
                 "This is a controlled shortlist, not a public ranking.")
        doc.add_heading("Appeared in the controlled shortlist",2)
        _metric_bars(doc,*[competitive["arms"][arm]["target_listed"]["mean"]
                                                            for arm in ("original","treatment")])
        doc.add_paragraph("Chart: share of the two responses per version that listed the target, with peer pages held fixed.")
    elif final:
        reason=_first_sentence(_dict(final.get("competitive_evaluation")).get("reason"),limit=220)
        _labeled(doc,"Separate competitive study","No validated matched result. "+reason)
    if not tests and not history and not competitive:
        doc.add_paragraph("No valid paired evidence is available. Proposed edits remain untested.")

    _page(doc,4,"Copy to review","The exact location and source text are shown so that the owner can find and verify the change.")
    if not featured:
        doc.add_paragraph("No proposed wording passed the exact-source and location checks for this brief.")
    for edit in featured:
        label,_=_decision(edit,tests,history)
        section=text(edit["section"])
        doc.add_heading(label+"  |  "+section,1)
        edit_url=public_url(edit["page_url"])
        p=doc.add_paragraph()
        _link(p,edit_url,edit_url)
        if label not in ("Defer","Tested; no clear gain","Review results first"):
            _labeled(doc,"Where",_plain(edit["placement"]))
            _labeled(doc,"Implementation",_plain(edit["implementation"]))
        else:
            _labeled(doc,"Historical test placement",_plain(edit["placement"]))
            _labeled(doc,"Do not roll out on visibility grounds alone","The right-hand text records what was evaluated.")
        widths=[3.53,3.53]
        t=_table(doc,widths)
        _table_row(t,widths,["Exact wording before","Proposed wording"],header=True)
        # Copyediting only: remove stray spaces before punctuation in proposed text.
        # The original captured quote and scored experiment wording stay byte-exact.
        proposed=re.sub(r"[ \t]+([.,;!?])(?=\s|$)",r"\1",text(edit["proposed_copy"]))
        _table_row(t,widths,[text(edit["original_quote"]),proposed],fills=[PALE,MINT])
        p=doc.add_paragraph()
        _run(p,"Sources: ",bold=True,color=NAVY)
        supports=[pages[key] for key in sorted(refs(edit)) if key in pages][:3]
        for i, page in enumerate(supports):
            if i:
                _run(p,"; ")
            _link(p,text(page.get("title")) or "Captured website page",page.get("url"))
        if pending_confirmation(edit.get("owner_confirmation")):
            owner=edit.get("owner_confirmation")
            _labeled(doc,"Owner confirmation","; ".join(map(str,owner)) if isinstance(owner,list) else
                     (text(owner) or "Confirm this claim or policy before using the wording."))

    _page(doc,5,"Owner checklist and measurement","A proposed workflow, not a request to publish or run paid checks today.")
    def step(number, heading, prose):
        doc.add_heading(f"{number}   {heading}",1)
        doc.add_paragraph(prose)
    step(1,"Confirm the facts and placement","Check the quoted sentence still exists. Confirm every current fee, access requirement "
         "or eligibility condition with the owner. Keep the prior wording and a dated page snapshot.")
    lead=next((e for e in featured if _decision(e,tests,history)[0] not in ("Defer","Tested; no clear gain","Review results first")),None)
    frozen=next((by_id[q] for q in (lead.get("related_query_ids") or []) if q in by_id),None) if lead else None
    if lead and lead["id"] in tests:
        exact_query=text(tests[lead["id"]].get("query_text"))
    else:
        exact_query=text(_dict(frozen).get("text"))
    if exact_query:
        _labeled(doc,"First question to freeze",exact_query)
    step(2,"Establish a comparable baseline","If separately authorized, capture dated responses before changing the page. "
         "Keep the exact question, provider, model, settings and search cutoff. For a small pilot, agree in advance on five "
         "separate runs per period and the facts each answer should report.")
    step(3,"Repeat only after the change is discoverable","If the owner separately authorizes publication, make one documented edit, "
         "confirm the revised URL is discoverable and repeat the same questions and number of runs. Keep an unchanged question as a drift check.")
    step(4,"Report results with denominators","Separate verified recommendations, position when stated, official site and edited-page "
         "citations, and correctness of the specified facts. Log failed or unresolved responses separately rather than counting them as absence.")
    doc.add_heading("When to defer",1)
    doc.add_paragraph("Pause if the copied terms cannot be confirmed, any scope or budget is unclear, or only the search list moved. "
                      "Small changes in a provider sample do not establish a public ranking gain or prove the edit caused the change.")
    if blockers:
        _labeled(doc,"Before any release","This brief has incomplete research evidence. Use the technical report to review the outstanding checks.")
    output=Path(output)
    output.parent.mkdir(parents=True,exist_ok=True)
    doc.save(output)
    return output
