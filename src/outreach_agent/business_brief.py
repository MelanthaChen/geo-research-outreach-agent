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
    DEPTH_PROTOCOL, EXPERIMENT_VERSIONS, GROUNDED_PLATFORM, ROUTINE_VERSION, SEARCH_PLATFORM, SOURCE_PROTOCOL,
    _competitor_page_matches, assess_report, controlled_evidence, copy_is_evidence_bound,
    depth_discovery, depth_evaluation, final_competitive_evidence, final_grounded_evidence,
    normalized, observed_competitor, page_copy, page_index, pending_confirmation, public_url,
    fingerprint, refs, report_evidence, rows, same_business_site, supported_observations, text, website_narrative,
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


def _owner_page(edit):
    """Use the URL's recognizable page name instead of a promotional heading."""
    from urllib.parse import urlsplit
    try:
        path=urlsplit(public_url(edit.get("page_url"))).path.strip("/")
    except ValueError:
        path=""
    if not path:
        return "Homepage"
    tail=path.split("/")[-1].split(".")[0]
    label=" ".join(re.findall(r"[A-Za-z]+",tail))
    if label and len(label)<32:
        return "FAQ" if label.lower() in ("faq","faqs") else label.title()
    return _shown_section(edit)


def _shown_section(edit):
    return text(edit.get("section")) or "Website page"


def _owner_choice(label):
    return {
        "Review first":"Start here",
        "Untested":"Consider next",
        "Defer":"Keep as is",
        "Tested; no clear gain":"Hold for now",
        "Tested; review evidence":"Review the evidence",
        "Review results first":"Check the trade-off",
    }.get(label,label)


def _snapshot_dates(records):
    from datetime import date
    days=set()
    for row in records:
        value=text(row.get("measured_at"))[:10]
        try:
            days.add(date.fromisoformat(value))
        except ValueError:
            continue
    if not days:
        return ""
    show=lambda d: f"{d.day} {d.strftime('%b %Y')}"
    return show(min(days)) if len(days)==1 else f"{show(min(days))} to {show(max(days))}"


def _answer_appearance_note(records):
    if not records:
        return "No usable answers in this group."
    known=[row for row in records if type(row.get("target_appeared")) is bool]
    unknown=len(records)-len(known)
    if known:
        count=sum(row["target_appeared"] is True for row in known)
        answer="answer" if len(known)==1 else "answers"
        note=f"Appeared in {count} of {len(known)} usable {answer}"
        if unknown:
            note+=" with a resolved outcome"
        note+="."
    else:
        note="No usable answer established whether the business appeared."
    if unknown:
        note+=f" {unknown} {'answer was' if unknown==1 else 'answers were'} unresolved, not counted as missing."
    return note


def _four_cards(doc, cards):
    widths=[3.53,3.53]
    table=_table(doc,widths)
    for idx in (0,2):
        row=_table_row(table,widths,["",""],fills=[BLUE,PALE] if idx==0 else [MINT,PALE])
        for cell,(label,value,note) in zip(row.cells,cards[idx:idx+2]):
            cell.vertical_alignment=WD_CELL_VERTICAL_ALIGNMENT.TOP
            p=cell.paragraphs[0]
            _run(p,label.upper()+"\n",size=8.3,color=TEAL,bold=True)
            _run(p,value,size=14.6,color=NAVY,bold=True)
            para=cell.add_paragraph()
            para.paragraph_format.space_after=Pt(5)
            _run(para,note,size=9.1,color=INK)
    return table


def _reading_note(doc, eyebrow, title, copy):
    t=_table(doc,[7.06])
    row=_table_row(t,[7.06],[""],fills=[MINT])
    p=row.cells[0].paragraphs[0]
    _run(p,eyebrow+"\n",size=8.5,color=TEAL,bold=True)
    _run(p,title,size=17,color=NAVY,bold=True)
    p=row.cells[0].add_paragraph()
    p.paragraph_format.space_after=Pt(5)
    _run(p,copy,color=INK)
    return t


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
    _run(p,f"WEBSITE IMPROVEMENT PLAN   /   {number:02d}",size=8.6,color=TEAL,bold=True)
    doc.add_heading(title,0)
    if dek:
        doc.add_paragraph(dek,style="Brief Deck")


def _document(name):
    doc=Document()
    doc.core_properties.title=f"{name} | Website improvement plan"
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
    _run(footer,name+"  |  Website improvement plan  •  ",size=8,color=GREY)
    fld=OxmlElement("w:fldSimple")
    fld.set(qn("w:instr"),"PAGE")
    footer._p.append(fld)
    return doc


def _copy_brief_operation(edit, decision):
    """Do not turn ambiguous or held records into publishing instructions."""
    if pending_confirmation(edit.get("owner_confirmation")):
        return "confirm"
    if decision in {"Defer", "Tested; no clear gain", "Review results first"}:
        return "hold"
    placement = _plain(edit.get("placement"))
    start = _plain(edit.get("implementation"))
    for instruction in (placement, start):
        if re.match(r"(?i)^(?:replace|substitute|rewrite)\b", instruction):
            return "replace"
        if re.match(r"(?i)^(?:(?:add|insert|append|place)\b|(?:immediately\s+)?(?:before|after)\b)", instruction):
            word = re.search(r"(?i)\b(before|after)\b", instruction)
            if word:
                return "before" if word[1].lower() == "before" else "after"
            if re.match(r"(?i)^append\b", instruction):
                return "after"
            # "Add to this section" does not specify an actual position next to the quote.
            return "confirm"
    return "confirm"


def _copy_brief_line(doc, label, body):
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(3)
    p.paragraph_format.keep_with_next = True
    _run(p, label + "   ", size=9.2, color=NAVY, bold=True)
    _run(p, body, size=9.2, color=INK)
    return p


def _copy_brief_tokens(value):
    return re.findall(r"\s+|[^\W_]+(?:[’'‐-][^\W_]+)*|[^\w\s]|_", value)


def _copy_brief_diff(before, after):
    """Token diffs are native Word runs, not screenshots or document comments."""
    from difflib import SequenceMatcher

    original, revised = _copy_brief_tokens(before), _copy_brief_tokens(after)
    sides = ([], [])
    for opcode, a, b, c, d in SequenceMatcher(None, original, revised, autojunk=False).get_opcodes():
        if a != b:
            sides[0].append(("".join(original[a:b]), "keep" if opcode == "equal" else "remove"))
        if c != d:
            sides[1].append(("".join(revised[c:d]), "keep" if opcode == "equal" else "add"))
    return sides


def _copy_brief_runs(paragraph, parts):
    paragraph.paragraph_format.space_before = Pt(4)
    paragraph.paragraph_format.space_after = Pt(4)
    paragraph.paragraph_format.line_spacing = 1.11
    for value, state in parts:
        run = _run(paragraph, value, size=9.4,
                   color=TEAL if state == "add" else "923F39" if state == "remove" else INK)
        if state == "add":
            run.underline = True
        if state == "remove":
            run.font.strike = True


def _copy_brief_card(doc, edit, decision, pages):
    operation = _copy_brief_operation(edit, decision)
    tag = {
        "replace": "REPLACE", "before": "INSERT BEFORE", "after": "INSERT AFTER",
        "hold": "HOLD", "confirm": "CONFIRM FIRST",
    }[operation]
    heading = doc.add_heading(text(edit["section"]), 1)
    heading.paragraph_format.space_before = Pt(6)
    heading.paragraph_format.space_after = Pt(2)
    _run(heading, "   /   " + tag, size=9.2, color=TEAL if operation in {"replace","before","after"} else MUSTARD, bold=True)
    url = public_url(edit.get("page_url"))
    line = doc.add_paragraph()
    line.paragraph_format.space_after = Pt(2)
    line.paragraph_format.keep_with_next = True
    _link(line, url, url)
    if operation == "hold":
        _copy_brief_line(doc, "Do not publish from this brief.", "Shown only to identify the wording that was evaluated.")
    elif operation == "confirm":
        _copy_brief_line(doc, "Do not paste yet.", "Confirm the facts and the exact insertion or replacement point first.")
    elif operation == "replace":
        _copy_brief_line(doc, "Where", "In this section, find the exact passage on the left. Replace it once with the full wording on the right.")
    else:
        where = "after" if operation == "after" else "before"
        _copy_brief_line(doc, "Where", f"In this section, insert the underlined paragraph immediately {where} the exact sentence on the left. Keep that sentence.")

    before = text(edit.get("original_quote"))
    # Cosmetic punctuation normalization in the display only. The archived
    # experiment copy, underlying edit and original captured quote do not change.
    after = re.sub(r"[ \t]+([.,;!?])(?=\s|$)", r"\1", text(edit.get("proposed_copy")))
    widths = [3.53, 3.53]
    table = _table(doc, widths)
    action_note = {"before": "Paste underlined paragraph only", "after": "Paste underlined paragraph only",
                   "replace": "Paste the full passage", "hold": "Reference only", "confirm": "Not yet for use"}[operation]
    _table_row(table, widths, ["Exact wording before", "Proposed wording  /  " + action_note], header=True)
    row = table.add_row()
    _row_keep(row)
    for cell, width, fill in zip(row.cells, widths, [PALE, MINT if operation not in {"hold","confirm"} else BLUE]):
        cell.width = Inches(width)
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
        _fill(cell, fill)
    left, right = row.cells
    if operation in {"before", "after"}:
        _copy_brief_runs(left.paragraphs[0], [(before, "keep")])
        first, next_ = ([(before, "keep")], [(after, "add")]) if operation == "after" else (
            [(after, "add")], [(before, "keep")])
        _copy_brief_runs(right.paragraphs[0], first)
        _copy_brief_runs(right.add_paragraph(), next_)
    else:
        removed, added = _copy_brief_diff(before, after)
        _copy_brief_runs(left.paragraphs[0], removed)
        _copy_brief_runs(right.paragraphs[0], added)
    # Only independent supporting URLs appear below; the page itself is linked above.
    source_urls = sorted({u for ref in refs(edit) if ref in pages and (u := public_url(pages[ref].get("url")))
                          and u.rstrip("/") != url.rstrip("/")})
    if source_urls:
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(3)
        p.paragraph_format.space_after = Pt(3)
        _run(p, "Supporting page" + ("s" if len(source_urls) > 1 else "") + "   ", size=8.8, color=GREY, bold=True)
        for index, source_url in enumerate(source_urls):
            if index:
                _run(p, "   •   ", size=8.8, color=GREY)
            _link(p, source_url, source_url)
    if pending_confirmation(edit.get("owner_confirmation")):
        owner = edit.get("owner_confirmation")
        reason = "; ".join(map(str, owner)) if isinstance(owner, list) else text(owner)
        p = doc.add_paragraph()
        _run(p, "Owner confirmation   ", size=9, color=MUSTARD, bold=True)
        _run(p, reason or "Confirm this claim or policy before using the wording.", size=9, color=INK)


def _comparison_snapshot(candidates, observations, queries, site):
    """Use every recorded peer position in usable answers, not a curated shortlist.

    Observations must already have passed the business evidence validators.
    Web-result peer names still require the original same-result URL/position join.
    Neither ranking method asserts facts about peer websites.
    """
    by_query = {}
    for obs in observations:
        qid, platform = obs.get("query_id"), obs.get("platform_id")
        if qid not in queries or platform not in (GROUNDED_PLATFORM, SEARCH_PLATFORM):
            continue
        if obs.get("target_appeared") is True:
            rank = obs.get("target_position")
            own = f"#{rank}" if type(rank) is int and rank > 0 else "Seen, rank unclear"
        elif obs.get("target_appeared") is False:
            own = "Not listed"
        else:
            own = "Identity unclear"
        peers = set()
        if platform == GROUNDED_PLATFORM:
            annotations = {item["id"]: public_url(item.get("url"))
                           for item in rows(obs.get("citation_evidence")) if text(item.get("id"))}
            for entry in rows(obs.get("recommendation_entries")):
                rank, name, owned = entry.get("position"), text(entry.get("name")), entry.get("is_target")
                linked = refs(entry)
                if (owned is False and type(rank) is int and rank > 0 and name
                        and linked <= annotations.keys()
                        and {public_url(url) for url in entry.get("citation_urls") or []}
                            == {annotations[key] for key in linked}
                        and all(annotations[key] for key in linked)):
                    peers.add((rank,name if linked else name+" (not cited)"))
        else:
            for peer in candidates:
                rank, name = peer.get("position"), text(peer.get("name"))
                if (type(rank) is int and rank > 0 and name
                        and observed_competitor(peer,[obs],site) == SEARCH_PLATFORM):
                    peers.add((rank,name))
        by_query.setdefault(qid,{}).setdefault(platform,[]).append((own,sorted(peers)))
    return by_query


def _comparison_cell(paragraph, entries, missing):
    paragraph.paragraph_format.space_before=Pt(2)
    paragraph.paragraph_format.space_after=Pt(2)
    for index,(own,peers) in enumerate(entries or []):
        if index:
            _run(paragraph,"\n",size=8.7)
        _run(paragraph,"You "+own,size=8.7,bold=True,color=NAVY)
        _run(paragraph,(" · "+"; ".join(f"#{rank} {name}" for rank,name in peers))
             if peers else " · No verified peer position",size=8.7,color=INK)
    if not entries:
        _run(paragraph,missing,size=8.7,color=GREY)


def _peer_site_example(doc, pages, candidates, observations, site):
    page=next((page for page in pages if _competitor_page_matches(page,candidates,observations,site)),None)
    if not page:
        return
    p=doc.add_paragraph()
    _run(p,"Website evidence, separately checked   ",bold=True,color=NAVY)
    _link(p,text(page.get("competitor_name")),page["url"])
    excerpt=_plain(page.get("excerpt"))
    if excerpt:
        # The captured page may contain navigation or titles before the body.
        chunks=[line.strip() for line in str(page.get("excerpt","")).splitlines()]
        start=next((line for line in chunks if len(line)>55),excerpt)
        _run(p,": “"+_first_sentence(start,limit=145)+"”",size=9.1,color=INK)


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
    verified_trials=[val for row in rows(depth.get("evaluations")) if (val:=depth_evaluation(row,evidence,site))]
    routine=result.get("report_version")==ROUTINE_VERSION
    if routine and competitive is None:
        # A validated fixed-corpus test in the one-job routine study is not
        # a second trial just because it also supplies the owner chart.
        competitive=next((trial for trial in verified_trials if trial.get("protocol")==DEPTH_PROTOCOL),None)
    tests={val["recommendation_id"]:val for val in verified_trials}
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
    snapshot=_snapshot_dates([*observations,*expanded,*followup])
    coverage=lambda records: f"{sum(r.get('target_appeared') is True for r in records)}/{len(records)}" if records else "Not measured"

    combined_exa=[*original_exa,*expanded]
    combined_api=[*original_api,*followup]
    recognized_recs=[row for row in combined_api if type(row.get("target_recommended")) is bool]
    recs=sum(row.get("target_recommended") is True for row in recognized_recs)
    evidence_clauses=[]
    if combined_exa:
        count=sum(row.get("target_appeared") is True for row in combined_exa)
        plural="lists" if len(combined_exa)!=1 else "list"
        evidence_clauses.append(f"the official site appeared in {count} of {len(combined_exa)} Exa search {plural}")
    if recognized_recs:
        answers="answers" if len(recognized_recs)!=1 else "answer"
        qualifier=" with a verified recommendation outcome" if len(recognized_recs)!=len(combined_api) else ""
        ranked=[row["target_position"] for row in recognized_recs
                if type(row.get("target_position")) is int and row["target_position"]>0]
        leading=(f" (first in {ranked.count(1)} of {len(ranked)} with a listed position)" if ranked else "")
        evidence_clauses.append(f"the business was recommended in {recs} of {len(recognized_recs)} usable OpenAI {answers}{qualifier}{leading}")
    visibility_assessment=("In the saved snapshot, "+" and ".join(evidence_clauses)+"."
                           if evidence_clauses else "There is no usable saved visibility measurement for this assessment.")

    doc=_document(name)
    _page(doc,1,name+" | Website improvement plan",(
        f"{location}  •  What to change first, what to leave alone, and how to check the result."
        if location else "What to change first, what to leave alone, and how to check the result."))
    if site:
        _link(doc.add_paragraph(),"Official website",site)
    blockers=assess_report(result,require_grounded=True)
    lead=next((edit for edit in featured if _decision(edit,tests,history)[0]=="Review first"
               and not pending_confirmation(edit.get("owner_confirmation"))),None)
    if lead:
        proof=tests.get(lead["id"])
        arms=_dict(_dict(proof).get("arms"))
        a=_dict(_dict(arms.get("original")).get("required_fact_coverage")).get("mean")
        b=_dict(_dict(arms.get("treatment")).get("required_fact_coverage")).get("mean")
        finding=(f"the model recovered {_percent(b)} of the checked facts with the revised copy, "
                 f"versus {_percent(a)} with the original"
                 if type(a) in (int,float) and type(b) in (int,float) and b>a else
                 "both comparisons recovered more of the checked facts with the revised copy")
        query=_dict(by_id.get(_dict(proof).get("query_id")))
        intent=_plain(query.get("intent"))
        purpose=(f"Make details about {intent} easier to find" if intent and len(intent.split())<=6
                 else "Make the details customers need easier to find")
        scope="one page" if _dict(proof).get("environment")=="controlled_single_first_party_context" else "fixed page content"
        _reading_note(doc,"EXECUTIVE ASSESSMENT","Start with the "+_owner_page(lead)+" page",
                      f"{visibility_assessment} {purpose}: {finding}. "
                      f"Two matched comparisons used {scope}, so this supports clearer wording, not a claim of better live rankings.")
    else:
        _reading_note(doc,"EXECUTIVE ASSESSMENT","Verify the proposed wording before you change the site",
                      f"{visibility_assessment} There is no repeatable test result that supports putting one edit first. "
                      "Use the checklists and source pages to choose the smallest useful edit.")
    doc.add_heading("Your decisions",1)
    widths=[1.49,1.68,3.89]
    table=_table(doc,widths)
    _table_row(table,widths,["What to do","Page","What supports the decision"],header=True)
    for edit in featured:
        label,why=_decision(edit,tests,history)
        display=_owner_choice(label)
        if pending_confirmation(edit.get("owner_confirmation")):
            display="Confirm first"
            why="Make sure the details are current before editing. "+why
        elif label=="Review first":
            why="In both test pairs, the revised wording helped the model repeat more of the checked facts."
        elif label=="Untested":
            why="The site supports the proposed wording; this specific edit was not tested."
        elif label=="Defer":
            why="Neither pair showed an improvement. Keep the live page as is for now."
        _table_row(table,widths,[display,_owner_page(edit),why],
                   fills=[MINT if label=="Review first" else BLUE,PALE,PALE])
    if not featured:
        _table_row(table,widths,["No verified edit","—","Do not use copy without verified sources and a location on the page."])
    if len(edits)>len(featured):
        count=len(edits)-len(featured)
        doc.add_paragraph(f"The companion evidence report includes {count} more "
                          f"{'proposal' if count==1 else 'proposals'}.")
    doc.add_heading("What we found in a small snapshot",1)
    official_citations=sum(any(same_business_site(site,url) for url in row.get("cited_urls") or []) for row in combined_api)
    unresolved_count=len(combined_api)-len(recognized_recs)
    verified_page_count=len({public_url(row.get("url")) for row in pages.values() if fingerprint(row.get("content_sha256"))})
    completed=len({(row.get("protocol"),row.get("recommendation_id"),row.get("plan_sha256"))
                   for row in [history,*verified_trials,competitive] if row})
    citation_note=(f"Official website cited separately in {official_citations} of {len(combined_api)} usable answers."
                   if combined_api else "No usable answer was captured.")
    if unresolved_count:
        citation_note=f"{unresolved_count} usable without a clear recommendation result; excluded from the fraction. "+citation_note
    _four_cards(doc,[
        ("Web search coverage",coverage([*original_exa,*expanded]),
         "Lists containing the official site. Original: "+coverage(original_exa)+". Additional: "+coverage(expanded)+"."),
        ("Recommended in usable AI answers",
         f"{recs} of {len(recognized_recs)}" if recognized_recs else "Not established",
         citation_note),
        ("Website pages analyzed",str(verified_page_count),
         "Distinct first-party pages with saved captures."),
        ("Completed experiments",str(completed),
         "Validated tests, not the number of paired answers. None measured a live site change."),
    ])
    p=doc.add_paragraph()
    _run(p,"AI, original: ",bold=True,color=NAVY)
    _run(p,_answer_appearance_note(original_api))
    _run(p,"  AI, follow-up: ",bold=True,color=NAVY)
    _run(p,_answer_appearance_note(followup))
    doc.add_paragraph("The AI count is for the captured OpenAI API answers, not a current ranking or a public recommendation rate.")
    if snapshot:
        _labeled(doc,"Captured",snapshot)
    _labeled(doc,"Before you act","Some evidence is incomplete. Review the gaps before using these findings." if blockers else
             "Review the wording before publishing. No change to the live site was made as part of this study.")

    _page(doc,2,"Search and AI visibility","One row per question. A search position and an AI recommendation are separate findings.")
    qwidth=[3.4,1.59,2.07]
    table=_table(doc,qwidth)
    _table_row(table,qwidth,["Question we asked","Web search (Exa)","Web-enabled AI (OpenAI)"],header=True)
    for q in queries[:MAX_QUERIES]:
        ident=q["id"]
        exa=old.get((SEARCH_PLATFORM,ident))
        expanded_exa=more.get(ident)
        web=old.get((GROUNDED_PLATFORM,ident))
        later=extended_api.get(ident)
        search_row=exa or expanded_exa
        exa_label=_result_cell(search_row,raw_original.get((SEARCH_PLATFORM,ident)),site)
        if search_row:
            if search_row.get("target_appeared") is False and type(search_row.get("top_k")) is int:
                exa_label="Not in checked results"
            exa_label+="\n"+("Original" if exa else "Additional")
        if later:
            ai_label="Follow-up: "+_result_cell(later,raw_extended_api.get(ident),site,api=True)
        elif web:
            ai_label="Original: "+_result_cell(web,raw_original.get((GROUNDED_PLATFORM,ident)),site,api=True)
        elif ident in extended_ids:
            state=_measure_state(raw_extended_api.get(ident))
            ai_label="Follow-up: "+state.lower()
        else:
            ai_label=_measure_state(raw_original.get((GROUNDED_PLATFORM,ident)))
        _table_row(table,qwidth,[q["text"],exa_label,ai_label])
    if not queries:
        _table_row(table,qwidth,["No exact discovery questions are available.","Not measured","Not measured"])
    if len(queries)>MAX_QUERIES:
        count=len(queries)-MAX_QUERIES
        doc.add_paragraph(f"{count} more {'question is' if count==1 else 'questions are'} listed in the companion evidence report.")
    if snapshot:
        _labeled(doc,"When measured",snapshot)
    doc.add_heading("How to read this",1)
    doc.add_paragraph("“Original” is the first group of questions. “Additional” and “Follow-up” cover other questions, not an "
                      "after-edit check. A # in Exa refers to a web result; a # in OpenAI refers to the order in one answer. "
                      "Citing the official website is separate from listing the business.")
    fail=[r for r in raw_extended_api.values() if r.get("target_resolution")=="FAILED"]
    if fail or rows(grounded.get("attempt_history")):
        doc.add_paragraph("“No usable response” means we could not verify an answer. It does not mean the business was missing.")
    doc.add_paragraph("These are limited samples from Exa and the OpenAI API. They do not measure Google results, Gemini, or the ChatGPT app.")

    _page(doc,3,"Peer positions and wording tests",
          "Compare positions within the same result. Use wording tests to decide what to try, not to predict rank.")
    observed_all=[*observations,*expanded,*followup]
    extension=_dict(depth.get("expanded_discovery"))
    peer_rows=[*rows(evidence.get("competitors")),*rows(extension.get("competitors")),*rows(grounded.get("competitors"))]
    peer_pages=[*rows(evidence.get("competitor_evidence")),*rows(extension.get("competitor_evidence")),
                *rows(grounded.get("competitor_evidence")),*rows(final.get("competitive_sources"))]
    doc.add_heading("Who appeared for the same questions",1)
    compared=_comparison_snapshot(peer_rows,observed_all,by_id,site)
    if compared:
        widths=[1.37,3.57,2.12]
        table=_table(doc,widths)
        _table_row(table,widths,["Customer need","AI answer positions","Web search positions (Exa)"],header=True)
        for query in queries:
            qid=query["id"]
            if not (surfaces:=compared.get(qid)):
                continue
            intent=text(query.get("intent")) or text(query.get("category")) or query["text"]
            record=_table_row(table,widths,[intent,"",""])
            ap=record.cells[1].paragraphs[0]
            xp=record.cells[2].paragraphs[0]
            _comparison_cell(ap,surfaces.get(GROUNDED_PLATFORM),"No usable answer")
            _comparison_cell(xp,surfaces.get(SEARCH_PLATFORM),"No usable search result")
        doc.add_paragraph("AI names and positions come from usable saved answers and include peers above and below you. "
                          "Exa lists your site and comparable businesses linked to the same search. These are separate snapshots, not market-wide rankings.")
        _peer_site_example(doc,peer_pages,peer_rows,observed_all,site)
        doc.add_paragraph("A peer’s website wording does not explain why it appeared at a given position.")
    else:
        doc.add_paragraph("No verified positions are available to compare. Website-only evidence does not establish rank.")

    doc.add_heading("What the wording tests found",1)
    trial=next((tests.get(edit["id"]) for edit in featured if tests.get(edit["id"],{}).get("protocol")==SOURCE_PROTOCOL),None)
    if trial:
        test_edit=next(e for e in featured if e["id"]==trial["recommendation_id"])
        _labeled(doc,"Single-page test",test_edit["section"])
        for label,key in (("Details the model found","required_fact_coverage"),
                          ("Answers that cited the page","target_source_cited")):
            doc.add_heading(label,2)
            _metric_bars(doc,*[trial["arms"][arm][key]["mean"] for arm in ("original","treatment")])
        doc.add_paragraph("Two answers per version; one page only. The first chart averages how many of the facts chosen before the test were found. "
                          "Neither chart measures web search or public recommendations.")
    generic=next((v for v in tests.values() if v.get("protocol")==DEPTH_PROTOCOL),None)
    if generic and not trial:
        _labeled(doc,"Fixed-source wording test",text(generic.get("query_text")))
        if all("required_fact_coverage" in generic["arms"][arm] for arm in ("original","treatment")):
            doc.add_heading("Details the model found",2)
            _metric_bars(doc,*[generic["arms"][arm]["required_fact_coverage"]["mean"] for arm in ("original","treatment")])
        doc.add_paragraph("The same sources were used for both pairs. No public ranking was measured.")
    if history:
        tested=next((edit for edit in edits if edit["id"]==history["recommendation_id"]),None)
        title=text(_dict(tested).get("section")) or "Earlier paired test"
        both_zero=all(row["citation_count"]==0 and row["pawc"]==0 for row in history["paired_deltas"])
        _labeled(doc,title,"Neither comparison found a change in the number of citations to your site." if both_zero else
                 "A separate test checked citations with fixed sources. The technical report shows the paired results.")
    if competitive:
        _labeled(doc,"Test with peer pages","The model was shown the same verified peer pages for both versions. "
                 "The bars count how often it listed your business, in two answers per version.")
        doc.add_heading("Appeared in the controlled shortlist",2)
        _metric_bars(doc,*[competitive["arms"][arm]["target_listed"]["mean"]
                                                            for arm in ("original","treatment")])
    elif final:
        reason=_first_sentence(_dict(final.get("competitive_evaluation")).get("reason"),limit=150)
        _labeled(doc,"Test with peer pages","No validated matched result. "+reason)
    if not tests and not history and not competitive:
        doc.add_paragraph("No valid paired evidence is available. Proposed edits remain untested.")

    _page(doc,4,"Website copy and placement",
          "Find the exact text on the left. Underlined text is added; struck-through text is removed. A hold is not an instruction.")
    if not featured:
        doc.add_paragraph("No proposed wording passed the exact-source and location checks for this brief.")
    for edit in featured:
        label, _ = _decision(edit, tests, history)
        _copy_brief_card(doc, edit, label, pages)

    _page(doc,5,"Who does what next","Keep the owner’s decisions separate from the website work and the measurement.")
    doc.add_heading("For the business owner",1)
    doc.add_paragraph("Confirm that the wording matches your current terms, especially any fee, rule, accessibility claim or booking condition. "
                      "Choose whether to approve one edit. Leave deferred pages untouched. You do not need to run AI tests yourself.")
    doc.add_heading("For the website team",1)
    doc.add_paragraph("Before publishing, save the current wording and URL. Make only the owner-approved change in the specified spot. "
                      "Check the page and its links, record the publication date, and verify that the revised text can be found online.")
    doc.add_heading("For the research team",1)
    lead=next((e for e in featured if _decision(e,tests,history)[0] not in ("Defer","Tested; no clear gain","Review results first")),None)
    frozen=next((by_id[q] for q in (lead.get("related_query_ids") or []) if q in by_id),None) if lead else None
    if lead and lead["id"] in tests:
        exact_query=text(tests[lead["id"]].get("query_text"))
    else:
        exact_query=text(_dict(frozen).get("text"))
    if exact_query:
        _labeled(doc,"First question to track",exact_query)
    t=_table(doc,[1.49,5.57])
    _table_row(t,[1.49,5.57],["When","What to record"],header=True)
    _table_row(t,[1.49,5.57],["Before publication",
        "With separate approval, save dated answers. Fix the question, provider, model, settings and number of runs. Agree which details should appear."])
    _table_row(t,[1.49,5.57],["After the edit is found",
        "Rerun the same checks once the revised page is discoverable. Keep one unchanged question to spot wider shifts."])
    _table_row(t,[1.49,5.57],["When reviewing",
        "Report how often the business was recommended, its position when stated, links cited and which facts were correct. List unanswered or ambiguous runs separately."])
    doc.add_heading("What would count as progress?",1)
    doc.add_paragraph("Look first for more accurate answers to the customer’s question. A single change in rank, or just moving in an Exa list, "
                      "does not show that the edit helped. Stop if policy facts, authorization or budget are unclear.")
    if blockers:
        _labeled(doc,"Before any release","Some research checks are incomplete. Review them in the companion evidence report.")
    output=Path(output)
    output.parent.mkdir(parents=True,exist_ok=True)
    doc.save(output)
    return output
