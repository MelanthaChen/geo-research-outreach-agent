"""Business-owner view of structured GEO evidence, using the existing DOCX template."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re

from docx import Document
from docx.shared import Inches, Pt
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT

from .report_quality import (
    EXPERIMENT_VERSIONS, GROUNDED_PLATFORM, ROUTINE_VERSION, SEARCH_PLATFORM, assess_report, controlled_evidence, depth_discovery, depth_evaluation, final_competitive_evidence, final_grounded_evidence, same_business_site, SOURCE_PROTOCOL, SOURCE_METRICS, normalized, observed_competitor, page_copy,
    page_index, pending_confirmation, public_url, report_evidence, rows, supported_observations, text, website_narrative,
)
from .reporting import _add_table, _clear_document


def _shown(value, default="Not established"):
    return text(value) or default


def _joined(value):
    values = value if isinstance(value, list) else [value]
    return "; ".join(text(item) for item in values if text(item))


def _detail(doc, label, value):
    paragraph = doc.add_paragraph()
    paragraph.add_run(label + ": ").bold = True
    paragraph.add_run(_shown(value))


def _draft_diagnostics(evidence):
    """Return only approved descriptions, not raw model output or provider traces."""
    labels = {
        "ROBOTS_POLICY_UNAVAILABLE_OR_RESTRICTED":
            "The original cited listing did not permit an automated verification fetch.",
        "INVALID_SOURCE_SELECTION":
            "A proposed edit did not establish both the target passage and its factual sources.",
        "ORIGINAL_QUOTE_NOT_VERIFIED_IN_SECTION":
            "A proposed edit could not be located in the captured page section.",
        "COPY_NOT_FACT_BOUND_OR_SUBSTANTIAL":
            "Proposed wording was not sufficiently supported by the captured passages.",
        "REPLACEMENT_REMOVES_VERIFIED_CONDITION_OR_NUMBER":
            "Proposed wording omitted a verified condition or number.",
        "INCOMPLETE_IMPLEMENTATION_OR_MEASUREMENT_PLAN":
            "A proposed edit did not include a usable implementation or measurement plan.",
    }
    analysis = evidence.get("completion_analysis")
    diagnostics = list(rows(analysis.get("diagnostics"))) if isinstance(analysis, dict) else []
    visibility = evidence.get("visibility")
    if isinstance(visibility, dict):
        for obs in rows(visibility.get("observations")):
            if obs.get("target_resolution") == "UNRESOLVED":
                diagnostics.extend(rows(obs.get("identity_diagnostics")))
    return list(dict.fromkeys(labels[code] for item in diagnostics
                              if isinstance(code := item.get("code"), str) and code in labels))


def _link_detail(doc, label, label_urls):
    paragraph = doc.add_paragraph()
    paragraph.add_run(label + ": ").bold = True
    for index, (name, url) in enumerate(label_urls):
        if index:
            paragraph.add_run("; ")
        if not url:
            paragraph.add_run(name)
            continue
        link = OxmlElement("w:hyperlink")
        link.set(qn("r:id"), paragraph.part.relate_to(url, RT.HYPERLINK, is_external=True))
        run = OxmlElement("w:r")
        style = OxmlElement("w:rPr")
        color = OxmlElement("w:color")
        color.set(qn("w:val"), "1D5E8D")
        style.append(color)
        underline = OxmlElement("w:u")
        underline.set(qn("w:val"), "single")
        style.append(underline)
        run.append(style)
        node = OxmlElement("w:t")
        node.text = name
        run.append(node)
        link.append(run)
        paragraph._p.append(link)


def _competitor_label(name):
    value = name.split(":", 1)[0]
    value = re.sub(r"(?i)(?:\s+(?:bed\s*(?:&|and)?\s*breakfast|b\s*&\s*b))$", "", value)
    return normalized(value).removeprefix("the ")


def _readable_finding(value):
    """Do not complete a sentence that was cut short in a historical capture."""
    ends = list(re.finditer(r"[.!?](?=\s|$)", value))
    if ends and ends[-1].end() != len(value):
        return value[:ends[-1].end()]
    if not ends and len(value.split()) >= 18:
        return ""
    return value


_SITE_SHELL = re.compile(
    r"(?:Your browser does not support (?:the )?(?:video|audio)(?: tag)?|"
    r"This (?:video|audio) could not be loaded|"
    r"Please enable JavaScript (?:to continue|to (?:view|use) this (?:site|page)))\s*[.!]?\s*",
    re.IGNORECASE,
)


def _complete_sentences(value):
    """Use complete saved sentences; never invent the end of a cut-off check."""
    ends = [match.end() for match in re.finditer(r"[.!?](?:[”’'\"])?(?=\s|$)", value)
            if not re.search(r"(?:\b(?:no|e\.g|i\.e|dr|mr|ms|st)|\b[A-Z])\.$", value[:match.end()], re.I)]
    return value[:ends[-1]].strip() if ends else ""


def _website_excerpt(value):
    return _readable_finding(_SITE_SHELL.sub("",text(value)).strip())


def generate_business_report(result, output: Path, template: Path) -> Path:
    evidence = report_evidence(result)
    identity = evidence.get("identity")
    identity = identity if isinstance(identity, dict) else {}
    site = public_url(identity.get("website"))
    queries = rows(evidence.get("queries"))
    query_by_id = {text(item.get("id")): item for item in queries if text(item.get("id"))}
    pages = page_index(evidence, site)
    visibility = evidence.get("visibility")
    visibility = visibility if isinstance(visibility, dict) else {}
    experimental=result.get("report_version") in EXPERIMENT_VERSIONS
    observations = supported_observations(evidence,site,query_by_id.keys(),experimental=experimental)
    certificate=controlled_evidence(evidence,site) if experimental else None
    depth = evidence.get("deep_study") if isinstance(evidence.get("deep_study"), dict) else {}
    expanded = depth.get("expanded_discovery") if isinstance(depth.get("expanded_discovery"), dict) else {}
    depth_questions, depth_observations = depth_discovery(evidence,site)
    final = evidence.get("final_study") if isinstance(evidence.get("final_study"),dict) else {}
    expanded_answers = final.get("expanded_grounded") if isinstance(final.get("expanded_grounded"),dict) else {}
    _, followup_answers = final_grounded_evidence(evidence,site)
    competitive = final_competitive_evidence(evidence,site)
    competitive_scope = final.get("competitive_evaluation") if isinstance(final.get("competitive_evaluation"),dict) else {}
    followup_outcomes = {row.get("query_id"):row for row in rows(expanded_answers.get("observations"))}
    earlier_failed = [row for row in rows(expanded_answers.get("attempt_history"))
                      if row.get("target_resolution")=="FAILED" and row.get("query_id") in query_by_id]

    original_search = [row for row in observations if row["platform_id"]==SEARCH_PLATFORM]
    original_ai = [row for row in observations if row["platform_id"]==GROUNDED_PLATFORM]

    def exa_count(records):
        return f"{sum(row.get('target_appeared') is True for row in records)}/{len(records)}" if records else "not measured"

    def cohort_outcome(row):
        if row.get("target_position"):
            return f"Appeared at #{row['target_position']}"
        if row.get("target_appeared") is True:
            return "Appeared without rank"
        if row.get("target_appeared") is False:
            return "Not present in the recorded results"
        return "Identity unresolved"

    def official_site_cited(row):
        return any(same_business_site(site,url) for url in row.get("cited_urls",[]))

    def answer_summary(records):
        if not records:
            return "No validated answer captured."
        resolved = [row for row in records if type(row.get("target_appeared")) is bool]
        ranked = [row for row in records if type(row.get("target_recommended")) is bool]
        citations = sum(official_site_cited(row) for row in records)
        appearances = (f"{sum(row['target_appeared'] for row in resolved)}/{len(resolved)}"
                       if resolved else "not estimable")
        recommendations = (f"{sum(row['target_recommended'] for row in ranked)}/{len(ranked)}"
                           if ranked else "not estimable")
        pending=len(records)-len(resolved)
        return (f"{len(records)} captured. Verified appearances: {appearances}; ranked recommendations: {recommendations}. "
                f"{citations}/{len(records)} answers cited the official website. "
                + (f"{pending} unresolved; none treated as absent." if pending else "No unresolved business identities."))

    evaluation_rows = rows(depth.get("evaluations"))
    evaluations = {r["recommendation_id"]:r for row in evaluation_rows if (r:=depth_evaluation(row,evidence,site))}
    outcomes = {text(row.get("recommendation_id")):row for row in evaluation_rows}
    all_pages = {**pages, **{text(row.get("id")):row for row in rows(evidence.get("competitor_evidence"))}}
    all_pages.update({text(row.get("id")): row for row in rows(expanded.get("competitor_evidence"))})
    audit_entries = []
    annotations = [
        ("Listed in shortlist","target_listed",True),
        ("Edited page cited","target_source_cited",True),
        ("Cited quotes matched a source","fact_quote_support",True),
        ("Preselected details reproduced","required_fact_coverage",True),
        ("Mean shortlist position when listed","target_position",False),
    ]

    def evaluation_labels(row):
        return [item for item in annotations if row.get("protocol")!=SOURCE_PROTOCOL or item[1] in SOURCE_METRICS]

    def signals(item):
        tested = evaluations.get(text(item.get("id")))
        if not tested:
            return None, None
        treated = tested["paired_deltas"]
        def counts(key, sign):
            return sum(type(row.get(key)) in (int,float) and sign*row[key] > 1e-6 for row in treated)
        regressions = any(counts(key,-1) for key in ("target_reciprocal_rank","target_source_cited",
                                                   "fact_quote_support","required_fact_coverage"))
        consistent_details = counts("required_fact_coverage",1)==2
        consistent_discovery = any(counts(key,1)==2 for key in ("target_reciprocal_rank","target_source_cited"))
        if regressions:
            return "Review results before adopting", "At least one measured signal worsened in a matched comparison."
        if consistent_details:
            return "Review first for clearer answers", "Both comparisons reproduced more of the preselected website details."
        if consistent_discovery:
            signal = "citation of the supplied page" if tested.get("protocol")==SOURCE_PROTOCOL else "a shortlist or citation signal"
            return "Promising in this small test", f"Both comparisons improved {signal}."
        return "Defer on experiment evidence", "The two comparisons did not show a consistent benefit."

    def held(item):
        return (neutral and tested_edit(item)) or signals(item)[0]=="Defer on experiment evidence"

    def show_metric(block, percent):
        avg = block.get("mean")
        if type(avg) not in (int,float):
            return "Not scored"
        shown = f"{avg:.0%}" if percent else f"{avg:.1f}"
        count = block.get("scored_samples")
        return f"{shown} ({count} scored)"


    def remember(label, row, keys=("evidence_ids", "related_observation_ids", "competitor_evidence_ids")):
        if trail := " · ".join(_joined(row.get(key)) for key in keys if _joined(row.get(key))):
            audit_entries.append((label, trail))

    def sources(doc, label, item, fields):
        urls = {}
        for field in fields:
            for key in item.get(field) or []:
                source = all_pages.get(key) or {}
                if url := public_url(source.get("url")):
                    urls.setdefault(url, _shown(source.get("title") or source.get("competitor_name"), url))
        if urls:
            _link_detail(doc, label, [(title, url) for url, title in urls.items()])

    recommendations = rows(evidence.get("recommendations"))
    findings = rows(evidence.get("findings"))
    neutral = bool(certificate and all(
        row[key]==0 for row in certificate["paired_deltas"]
        for key in ("citation_count","pawc","visibility_score")
    ))
    def tested_edit(item):
        return bool(certificate and certificate["recommendation_id"]==item.get("id"))

    def review_order(item):
        # A neutral intervention is not a priority on visibility grounds.
        label,_=signals(item)
        return (pending_confirmation(item.get("owner_confirmation")), held(item),
                0 if label in ("Review first for clearer answers","Promising in this small test") else 1,
                {"high": 0, "medium": 1, "low": 2}.get(normalized(item.get("priority")), 3))
    review_only = result.get("report_review_only") is True
    layout_preview = result.get("layout_preview_only") is True
    issues = assess_report(result,require_grounded=review_only)

    def narrative(value):
        return website_narrative(value)[0] if experimental else text(value)

    def discovery_context(doc, item, *prose_fields):
        refs=item.get("related_observation_ids")
        obs_keys={text(key) for key in refs} if isinstance(refs,list) else set()
        linked=[row for row in [*observations,*depth_observations] if row["source_id"] in obs_keys]
        if experimental:
            if any(website_narrative(item.get(field))[1] for field in prose_fields):
                doc.add_paragraph("An unverified measurement statement was omitted from the analysis. "
                                  "The measured results are listed under “How customers find you”.")
            for obs in linked:
                query=_shown(query_by_id[obs["query_id"]].get("text"))
                position=obs["target_position"]
                if obs["platform_id"]==GROUNDED_PLATFORM:
                    label="OpenAI API answer"
                    disposition=(f"verified target at answer position {position}" if position is not None
                                 else "target identity unresolved; neither absence nor position is established"
                                 if obs.get("target_appeared") is None
                                 else "verified target appearance without ranked position" if obs["target_appeared"]
                                 else "no verified target appearance in this answer")
                else:
                    label="Exa web search"
                    disposition=(f"target website at web result {position}" if position is not None
                                 else "target website not identified in returned links")
                _detail(doc,label+" discovery context",
                        f'{query} · {disposition}')
        elif obs_keys:
            remember("Discovery observations",item,("related_observation_ids",))

    doc = Document(str(template))
    _clear_document(doc)
    for section in doc.sections:
        section.top_margin = Inches(.65)
        section.bottom_margin = Inches(.55)
        section.left_margin = Inches(.75)
        section.right_margin = Inches(.75)
    normal = doc.styles["Normal"]
    normal.font.name = "Aptos"
    normal.font.size = Pt(10)
    normal.paragraph_format.space_after = Pt(5)
    normal.paragraph_format.keep_together = True
    normal.paragraph_format.widow_control = True
    for style in ("Title","Heading 1","Heading 2","Heading 3"):
        doc.styles[style].paragraph_format.keep_with_next = True
    name = _shown(identity.get("business_name"), "Business identity not established")
    doc.add_heading(name + " | Website recommendations", 0)
    doc.add_paragraph(site or "Official site not established")
    if issues:
        notice = doc.add_paragraph()
        notice.add_run("INCOMPLETE DRAFT · ADMINISTRATOR REVIEW ONLY · DO NOT SEND").bold = True
    elif layout_preview:
        doc.add_paragraph("ADMINISTRATOR LAYOUT PREVIEW · NOT AN APPROVAL COPY · DO NOT SEND")
    else:
        doc.add_paragraph("Evidence checks passed. Administrator approval of this exact document is still required.")
        if review_only:
            doc.add_paragraph("Administrator review only. No delivery is scheduled.")

    doc.add_heading("Start here", 1)
    _detail(doc, "Business", name + (f" · {identity['location']}" if text(identity.get("location")) else ""))
    if text(identity.get("address")):
        _detail(doc, "Address on record", identity["address"])
    page_count=len({public_url(page['url']) for page in pages.values()})
    if final:
        _detail(doc, "Exa website appearances", f"{exa_count(original_search)} original, "
                f"{exa_count(depth_observations)} expanded, {exa_count([*original_search,*depth_observations])} combined.")
        followup_word="answer" if len(followup_answers)==1 else "answers"
        original_word="answer" if len(original_ai)==1 else "answers"
        _detail(doc,"Web-enabled OpenAI answers",f"{len(original_ai)} original {original_word}, "
                f"plus {len(followup_answers)} follow-up {followup_word} across the previously excluded questions.")
        doc.add_paragraph(f"The study reviewed {page_count} website pages and {len(queries)} discovery questions.")
    else:
        expanded_note=f", plus {len(depth_observations)} additional Exa result lists" if depth_observations else ""
        doc.add_paragraph(f"Evidence in this version: {page_count} website pages, {len(queries)} discovery queries, "
                          f"{len(original_search)} original Exa result lists{expanded_note}, and "
                          f"{len(original_ai)} original web-enabled API answers.")
    if neutral:
        _detail(doc, "Controlled test", f"Keep the current wording on {certificate['target_url']} for now. "
                "In two matched comparisons the proposed edit did not change target citations or citation visibility. "
                "This small test does not rule out a benefit for readers.")
    if recommendations:
        first = min(recommendations, key=review_order)
        issue=_readable_finding(narrative(first.get("problem")))
        if issue and not held(first):
            _detail(doc, "First change to review", f"{_shown(first.get('section'))}: {issue}")
    if issues:
        for issue in issues:
            doc.add_paragraph(issue, style="List Bullet")
    doc.add_paragraph("Recommendations are evidence-based proposals. This report does not establish an improvement after editing the site.")

    doc.add_heading("Recommended website edits", 1)
    ordered = sorted(recommendations, key=review_order)
    if not ordered:
        doc.add_paragraph("No actionable edits were supplied.")
    for index, item in enumerate(ordered, 1):
        doc.add_heading(f"Edit {index} · " + _shown(item.get("section")), 2)
        _detail(doc, "Location", public_url(item.get("page_url")))
        hold = held(item)
        label,outcome = signals(item)
        if label:
            _detail(doc,"Controlled comparison",label+". "+outcome+" See the matched results below.")
        elif hold:
            _detail(doc,"Decision","Defer this edit. Both comparisons were unchanged; do not publish it for visibility alone. "
                    "The wording and placement below document the tested proposal, not a rollout instruction.")
        if not hold and (location := narrative(item.get("placement"))):
            _detail(doc, "Where to edit", location)
        if not hold and (action := narrative(item.get("implementation"))):
            _detail(doc, "What to change", action)
        priority = "defer" if hold else _shown(item.get('priority'))
        _detail(doc, "Priority / effort", f"{priority} / {_shown(item.get('effort'))}")
        if problem := _readable_finding(narrative(item.get("problem"))):
            _detail(doc, "Why this section", problem)
        if text(item.get("original_quote")):
            _detail(doc, "Existing wording", item["original_quote"])
        _detail(doc, "Why this may help", narrative(item.get("rationale")))
        if experimental:
            tested=tested_edit(item)
            old_label="Evaluated in a controlled fixed-context test; no public-site improvement measured" if tested else ""
            record=outcomes.get(text(item.get("id"))) or {}
            if old_label:
                _detail(doc,"Evidence state",old_label)
            elif not label:
                _detail(doc,"Evidence state","Untested optimization hypothesis; no effect is established.")
                if reason:=text(record.get("reason")):
                    _detail(doc,"Why there is no scored comparison",reason)
        sources(doc, "Source pages", item, ("evidence_ids", "competitor_evidence_ids"))
        remember("Edit: "+_shown(item.get("section")), item)
        discovery_context(doc,item,"placement","implementation","problem","rationale","validation")
        evaluation=evaluations.get(text(item.get("id"))) or {}
        source_only=evaluation.get("protocol")==SOURCE_PROTOCOL
        if source_only and not hold:
            _detail(doc, "How to check", "Repeat the exact question below against the original and revised page separately, "
                    "with the same model and settings. Record whether the page is cited with a supported quote, the share "
                    "of returned quotes that match their source, and the share of previously specified facts recovered. "
                    "No ranking is scored.")
        elif not hold and (check := _complete_sentences(narrative(item.get("validation")))):
            _detail(doc, "How to check", check)
        if pending_confirmation(item.get("owner_confirmation")):
            _detail(doc, "Confirm before implementation", _joined(item.get("owner_confirmation")) or "Requires owner confirmation")

        elif experimental:
            _detail(doc, "Owner check", "No unresolved factual question recorded. Verify the quoted passage and current terms before making a change.")
        if experimental and not hold and not source_only:
            _detail(doc,"API retest","Repeat the same linked query with the same web-enabled model and settings. "
                    "Record identity-resolved recommendation rate, position when ranked, official-site citations and whether "
                    "the answer reports the edited facts accurately. Log unknown identities and failed calls separately.")

        proposed = item.get("proposed_copy")
        if experimental and website_narrative(proposed)[1]:
            doc.add_paragraph("Replacement copy withheld pending review of an unverified measurement claim.")
        elif not (neutral and tested_edit(item)):
            doc.add_paragraph("Wording evaluated (do not roll out yet)" if hold else "Suggested wording", style="Heading 3")
            for block in _shown(proposed, "No publishable wording supplied.").split("\n\n"):
                doc.add_paragraph(block)

    doc.add_heading("How customers find you", 1)
    platforms = rows(visibility.get("platforms"))
    if platforms:
        _add_table(doc, ["Platform", "What was measured or why unavailable"], [
            [_shown(platform.get("label"), _shown(platform.get("id"))),
             _shown(platform.get("status"), "Unavailable") + ": " +
             _shown(platform.get("reason"), "See the recorded observations for scope.")]
            for platform in platforms
        ])
    search=original_search
    grounded=original_ai
    if final:
        _add_table(doc,["Exa web-search cohort","Official website appeared"],
                   [["Original frozen intents",exa_count(original_search)],
                    ["Expanded intents",exa_count(depth_observations)],
                    ["Combined across both distinct cohorts",exa_count([*original_search,*depth_observations])]])
        doc.add_paragraph("These ratios describe whether the official website appeared in the captured Exa lists. "
                          "They are not AI recommendation rates.")
        _detail(doc,"OpenAI API · original frozen intents",answer_summary(original_ai))
        _detail(doc,"OpenAI API · follow-up on originally excluded intents",answer_summary(followup_answers))
        if earlier_failed:
            doc.add_paragraph("One earlier response was unusable and excluded from the answer counts. "
                              "Only that question was retried; the first attempt remains in the appendix.")

        doc.add_paragraph("The follow-up measured questions left out of the original OpenAI sample. "
                          "These are separate groups of questions, not a before/after change and not consumer ChatGPT rankings.")
    else:
        if search:
            appeared = sum(obs["target_appeared"] for obs in search)
            doc.add_paragraph(f"The target's website appeared in {appeared} of {len(search)} recorded Exa search responses. "
                              "This describes search result placement, not AI answer visibility.")
        if grounded:
            _detail(doc,"OpenAI Responses API with web search",answer_summary(grounded))
            doc.add_paragraph("This is a provider API sample, not ChatGPT consumer UI, Gemini or Google.")
    if not observations:
        doc.add_paragraph("No verified search observations or API answers are available for this version. "
                          "Absence of measurement is not zero visibility.")
    if experimental:
        for platform,label in ((SEARCH_PLATFORM,"Exa"),(GROUNDED_PLATFORM,"OpenAI API")):
            evaluated=[row for row in rows(visibility.get("observations")) if row.get("platform_id")==platform]
            failed=sum(row.get("target_resolution")=="FAILED" for row in evaluated)
            unsampled=sum(row.get("target_resolution")=="UNSAMPLED" for row in evaluated)
            if failed or unsampled:
                _detail(doc,label+" · original measurement coverage" if final else label+" measurement coverage",
                        f"{failed} failed; {unsampled} outside the original frozen budget sample. Neither counts as absence.")
    doc.add_paragraph("Exa retrieved pages are not answer citations. Do not combine these web-result positions "
                      "with ranked business recommendations or answer citations from the separate OpenAI API sample.")

    if final:
        early={(row["platform_id"],row["query_id"]):row for row in observations}
        extended_exa={row["query_id"]:row for row in depth_observations}
        extended_ai={row["query_id"]:row for row in followup_answers}
        intended={row["id"] for row in depth_questions}
        def observed_answer(row):
            return cohort_outcome(row)+"; "+("official-site citation" if official_site_cited(row) else "no official-site citation")
        def row_for(question):
            ident=question["id"]
            original=early.get((GROUNDED_PLATFORM,ident))
            exa_row=early.get((SEARCH_PLATFORM,ident)) or extended_exa.get(ident)
            followup=extended_ai.get(ident)
            state=followup_outcomes.get(ident,{})
            if followup:
                later_label=observed_answer(followup)
            elif ident not in intended:
                later_label="Not in follow-up cohort"
            elif state.get("status")=="MEASURED":
                later_label="Captured but not validated"
            elif state:
                later_label="No usable answer"
            else:
                later_label="Not measured in follow-up"
            original_status=next((row for row in rows(visibility.get("observations"))
                if row.get("query_id")==ident and row.get("platform_id")==GROUNDED_PLATFORM),{})
            early_label=observed_answer(original) if original else (
                "Excluded from original sample" if original_status.get("target_resolution")=="UNSAMPLED"
                else "No usable original answer")
            return [question["text"],cohort_outcome(exa_row) if exa_row else "Not measured",early_label,later_label]
        if queries:
            _add_table(doc,["Discovery question","Exa web search","OpenAI original","OpenAI follow-up"],
                       [row_for(q) for q in queries if text(q.get("id")) and text(q.get("text"))])
        if reason:=_complete_sentences(text(expanded_answers.get("reason"))):
            _detail(doc,"Follow-up limitation",reason)
    else:
        if queries:
            _add_table(doc, ["Discovery question", "OpenAI web-enabled API", "Exa web search"], [
                [query["text"], *[
                    next((f"Appeared at #{row['target_position']}" if row.get("target_position") else
                          "Appeared without rank" if row.get("target_appeared") is True else
                          "Not present in this response" if row.get("target_appeared") is False else "Identity unresolved"
                          for row in [*observations,*depth_observations] if row["query_id"]==query["id"] and row["platform_id"]==platform),
                         next(("Request failed" if row.get("target_resolution")=="FAILED" else "Not sampled"
                               for row in rows(visibility.get("observations")) if row.get("query_id")==query["id"]
                               and row.get("platform_id")==platform and row.get("status")=="UNAVAILABLE"), "Not measured"))
                    for platform in (GROUNDED_PLATFORM,SEARCH_PLATFORM)]]
                for query in queries if text(query.get("id")) and text(query.get("text"))
            ])
    for obs in [*grounded,*followup_answers]:
        for proof in rows(obs.get("identity_evidence")):
            if url := public_url(proof.get("url")):
                _link_detail(doc, "Independent business identity evidence", [
                    (_shown(proof.get("observed_name")) + " · " + _shown(proof.get("observed_address")), url)])
    if depth_questions and not final:
        doc.add_paragraph("The expanded search recorded Exa results for: " + "; ".join(row["text"] for row in depth_questions)
                          + " These additional rows have no corresponding AI recommendation measurement.")
    if reason:=text(expanded.get("reason")):
        _detail(doc,"Follow-up search limitation",reason)
    doc.add_paragraph("Appendix A records all captured rankings, citations and readouts with their original timestamps.")

    groups = {}
    competitors = [*rows(evidence.get("competitors")), *rows(expanded.get("competitors"))]
    competitor_pages = [*rows(evidence.get("competitor_evidence")), *rows(expanded.get("competitor_evidence"))]
    compared_queries = {**query_by_id, **{text(row.get("id")):row for row in rows(expanded.get("queries"))}}
    expanded_obs = list(depth_observations)
    for item in competitors:
        source = observed_competitor(item, observations + expanded_obs, site)
        if not source:
            continue
        name = _shown(item.get("name")).split(":", 1)[0]
        key = _competitor_label(name)
        if not key:
            continue
        group = groups.setdefault(key, {"name":name, "observed":set(), "sites":{}, "listings":set()})
        group["observed"].add((source, _shown(compared_queries.get(text(item.get("query_id")), {}).get("text")), item["position"]))
        if url := public_url(item.get("url")):
            group["listings"].add(url)
        remember(name + " observation", item)
    for item in competitor_pages:
        url = public_url(item.get("url"))
        if item.get("status") != "VERIFIED" or not url:
            continue
        name = _shown(item.get("competitor_name")).split(":", 1)[0]
        key = _competitor_label(name)
        if not key:
            continue
        group = groups.setdefault(key, {"name":name, "observed":set(), "sites":{}, "listings":set()})
        group["sites"].setdefault(url, _website_excerpt(item.get("excerpt")))
        remember(name + " page", item, ("provider_evidence_ids",))
    useful=[]
    for group in groups.values():
        for url, excerpt in group["sites"].items():
            if not excerpt:
                continue
            sentences=re.split(r"(?<=[.!?])\s+", _complete_sentences(excerpt))
            # Scraped menus and video labels can run into a paragraph without
            # spaces. Prefer the next intact sentence; don't splice source copy.
            detail=next((line for line in sentences if len(line.split())>=7
                         and not re.search(r"\b[A-Z]{3,}[a-z]|[a-z][A-Z][a-z]",line)),None)
            if detail:
                useful.append((group["name"],url,detail))
                break
    if useful:
        doc.add_heading("Useful comparison", 1)
        for name, url, detail in useful[:2]:
            _link_detail(doc,"Comparable website",[(name,url)])
            _detail(doc,"Detail shown on its site",detail)
        doc.add_paragraph("This comparison shows how other pages present information; it does not explain their placement.")

    if experimental and (result.get("report_version")!=ROUTINE_VERSION or certificate or not evaluations):
        doc.add_heading("What the controlled test found", 1)
        if certificate:
            _detail(doc, "Question tested", certificate["query_text"])
            _detail(doc, "Page tested", certificate["target_url"])
            if neutral:
                doc.add_paragraph("In both matched comparisons the proposed wording left the citation count and citation score unchanged.")
                if all(row["pawc"] == 1 for row in certificate["samples"] if row["condition"]=="original"):
                    doc.add_paragraph("The original was already at the maximum score, so this metric had no room to show a gain.")
            else:
                _add_table(doc, ["Matched comparison", "Change in target citations", "Change in citation score"],
                           [[str(row["pair_index"]),f"{row['citation_count']:+g}",f"{row['pawc']:+.3f}"]
                            for row in certificate["paired_deltas"]])
            doc.add_paragraph("This model comparison held other pages fixed. It did not test a live website change, "
                              "consumer ChatGPT rankings, or customer outcomes. See Appendix A for the exact comparison.")
        else:
            doc.add_paragraph("No validated controlled result is available. Each edit remains an untested proposal.")

    if depth:
        doc.add_heading("Additional matched tests",1)
        for item in recommendations:
            ident=text(item.get("id"))
            if ident not in outcomes:
                continue
            row=evaluations.get(ident)
            doc.add_heading(_shown(item.get("section")),2)
            if not row:
                doc.add_paragraph("No complete matched result. " + _shown(outcomes[ident].get("reason"),"The edit remains untested."))
                continue
            _detail(doc,"Question",row["query_text"])
            _detail(doc,"Page",row["target_url"])
            if row.get("protocol")==SOURCE_PROTOCOL:
                doc.add_paragraph("Only the page being edited was supplied. No competing pages or web results were available in this test. "
                                  "Shortlist placement and public ranking are not applicable; we checked whether the answer "
                                  "cited the page and repeated supported details.")

            _add_table(doc,["Measure","Original wording","Proposed wording"],
                       [[label,*[show_metric(row["arms"][arm][key],percent) for arm in ("original","treatment")]]
                        for label,key,percent in evaluation_labels(row)])
            for fact in rows(row.get("fact_checks")):
                if quote:=text(fact.get("criterion") or fact.get("quote")):
                    _detail(doc,"Detail checked",quote)
            doc.add_paragraph("Two matched answers per version; percentages are descriptive, not general success rates. "
                              "The quote checks do not certify every factual claim, and no live platform ranking was tested.")
        if not evaluation_rows:
            doc.add_paragraph("No new edit produced an eligible matched comparison. Existing results are preserved.")
        doc.add_paragraph("A promising controlled result supports a decision to review wording; it does not promise a public ranking gain.")

    if final:
        doc.add_heading("Separate competitive comparison",1)
        if competitive:
            _detail(doc,"Question",competitive["query_text"])
            _detail(doc,"Edited page",competitive["target_url"])
            doc.add_paragraph("The exact same page edit was tested again with independently captured comparable pages. "
                              "Each matched pair used the same fixed context in both versions. These results do not replace "
                              "the separate single-page fact check or measure live rankings.")
            _add_table(doc,["Measure","Original wording","Proposed wording"],
                       [[label,*[show_metric(competitive["arms"][arm][key],percent) for arm in ("original","treatment")]]
                        for label,key,percent in evaluation_labels(competitive)])
            for pair in competitive["paired_deltas"]:
                fact=pair.get("required_fact_coverage")
                rank=pair.get("target_position")
                _detail(doc,f"Pair {pair['pair_index']}",
                        (f"change in preselected facts recovered: {fact:+.0%}" if fact is not None else "fact coverage not scored")
                        + (f"; shortlist position changed by {rank:+g}" if rank is not None else "; shortlist position not comparable"))
            doc.add_paragraph("There were two matched pairs. Differences are descriptive and do not establish a public effect.")
        else:
            reason = text(competitive_scope.get("reason"))
            _detail(doc,"Outcome","No validated competitive comparison is available. "+(_complete_sentences(reason) or "The earlier experiments remain separate."))

    doc.add_heading("Implementation checklist", 1)
    doc.add_paragraph("Before edits: confirm page ownership, save current wording and resolve any owner questions.")
    if issues:
        doc.add_paragraph("Resolve the draft issues before authorizing changes or external delivery.")
    launch = [item for item in ordered if not held(item) and signals(item)[0]!="Review results before adopting"]
    if not launch:
        doc.add_paragraph("No edit is recommended for rollout based on this evidence.")
    for item in launch:
        label = "Confirm before editing" if pending_confirmation(item.get("owner_confirmation")) else "Review now"
        _detail(doc, label, f"{_shown(item.get('section'))} · {_shown(public_url(item.get('page_url')))}")
    doc.add_paragraph("After publishing: confirm the edited URL loads and the revised wording is visible. Record the change date.")

    doc.add_heading("How to measure a change", 1)
    doc.add_paragraph("Save the exact pre-edit queries, source, settings and ranking cutoff. Repeat those same queries after the updated pages are "
                      "discoverable. Record dates, the returned pages, target placements and missing runs. Compare only like-for-like results.")
    doc.add_paragraph("If the pre-edit baseline was unavailable, establish one before any edits you want to evaluate. "
                      "Use several comparable observations where feasible. A change in visibility is not proof that a specific edit caused it.")
    plan = evidence.get("measurement_plan")
    if isinstance(plan, dict):
        for key, label in (("baseline", "Baseline to save"), ("followup", "Follow-up"),
                           ("metrics", "Metrics to track"), ("attribution", "Interpretation")):
            if value := _complete_sentences(narrative(_joined(plan.get(key)))):
                _detail(doc, label, value)

    doc.add_page_break()
    doc.add_heading("Appendix A · Technical evidence", 1)
    doc.add_heading("Captured results and timestamps", 2)
    if not queries:
        doc.add_paragraph("No evidence-based queries were supplied.")
    for query in queries:
        doc.add_heading(_shown(query.get("text"), "Query not recorded"), 2)
        _detail(doc, "Discovery intent", _shown(query.get("category")) + " · " + _shown(query.get("intent")))
        for obs in (item for item in observations if item["query_id"] == query.get("id")):
            if obs["platform_id"]==GROUNDED_PLATFORM:
                position = obs.get("target_position")
                appeared = obs.get("target_appeared")
                disposition = (f"Verified target recommendation at position {position}" if position is not None
                    else "verified target appearance, no confirmed ranked position" if appeared is True
                    else "no verified target appearance" if appeared is False else "target identity unresolved")
                doc.add_paragraph(f"OpenAI Responses API with web search · {obs['model']} · {obs['measured_at']} · {disposition}.")
                _detail(doc,"Answer metrics",
                    f"{obs['recommendations']} explicitly ranked entries; {obs['citations']} distinct annotated URLs; "
                    f"verified target mentions: {obs['mentions'] if obs.get('mentions') is not None else 'unresolved'}")
                _detail(doc,"Observation evidence",obs.get("source_id"))
                for entry in rows(obs.get("recommendation_entries")):
                    links = _joined(entry.get("citation_urls"))
                    unresolved=(" (entry name as returned; target identity not verified)"
                                if experimental and obs.get("target_appeared") is None and entry.get("is_target") is None else "")
                    doc.add_paragraph(f"{entry['position']}. {entry['name']}{unresolved}"+
                                      (f" — {links}" if links else " — no verified citation"))
                    adjudication=entry.get("identity_resolution")
                    if (entry.get("is_target") is True and isinstance(adjudication,dict)
                            and adjudication.get("basis")=="CORROBORATED_THIRD_PARTY_ENTITY"):
                        _detail(doc,"Target identity independently corroborated","Recorded citation and public entity match; "+_joined(adjudication.get("evidence_ids")))
                for corroboration in rows(obs.get("identity_evidence")):
                    if corroboration.get("id") and public_url(corroboration.get("url")):
                        _detail(doc,"Identity evidence "+str(corroboration["id"]),
                                public_url(corroboration["url"])+" · "+_shown(corroboration.get("observed_name"))+
                                " · "+_shown(corroboration.get("observed_address"))+
                                (" · matched to an archived Exa listing excerpt"
                                 if corroboration.get("content_scope")=="ARCHIVED_EXA_RESULT_SNIPPET" else
                                 " · matched name and full postal address in the same listing's cached Exa text, retrieved "
                                 + _shown(corroboration.get("captured_at")) + " for identity only, not a new recommendation"
                                 if corroboration.get("content_scope")=="EXA_CONTENTS_CACHE_ONLY" else ""))
                if obs["cited_urls"]:
                    _detail(doc,"Annotated answer URLs",_joined(obs["cited_urls"]))
                continue
            position = obs["target_position"]
            result_label = f"Target website at result {position}" if position is not None else "Target website not identified in returned results"
            doc.add_paragraph(f"{obs['platform_id'].upper()} · {obs['measured_at']} · requested top {obs['top_k']} · {result_label}.")
            name_mentions = obs.get("target_result_name_mentions")
            if type(name_mentions) is int and 0 <= name_mentions <= len(obs["results"]):
                doc.add_paragraph(f"Same-site search results naming the target: {name_mentions}. This is not an AI answer mention.")
            _detail(doc, "Observation evidence", obs.get("source_id"))
            for hit in rows(obs.get("results")):
                title = _shown(hit.get("title"), public_url(hit.get("url")))
                doc.add_paragraph(f"{hit['rank']}. {title} — {public_url(hit.get('url'))}")
        if not any(item["query_id"] == query.get("id") for item in observations):
            doc.add_paragraph("No usable measurement for this query.")
        for unavailable in rows(visibility.get("observations")):
            if unavailable.get("query_id")==query.get("id") and unavailable.get("status")=="UNAVAILABLE" and text(unavailable.get("reason")):
                label = "OpenAI Responses API" if unavailable.get("platform_id")==GROUNDED_PLATFORM else "Exa"
                state={"FAILED":"failed","UNSAMPLED":"not sampled"}.get(unavailable.get("target_resolution"),"unavailable")
                _detail(doc,label+" "+state,text(unavailable["reason"])[:350])

    if experimental:
        doc.add_heading("Controlled intervention evaluation", 2)
        if certificate:
            _detail(doc,"What was compared","Original page versus the exact proposed edit in an unchanged document context. "
                    "The website was not changed; these are not public search or ChatGPT rankings.")
            _detail(doc,"Query",certificate["query_text"])
            _detail(doc,"Edited page",certificate["target_url"])
            _detail(doc,"Model and fixed settings",str(certificate["model"])+"; "+
                    "; ".join(f"{key}={value}" for key,value in certificate["settings"].items() if isinstance(value,(str,bool,int,float))))
            _detail(doc,"Plan fingerprint",certificate["plan_sha256"])
            _detail(doc,"Original / treatment fingerprints",certificate["original_sha256"]+" / "+certificate["treatment_sha256"])
            _detail(doc,"Exact edit bound to the test",certificate["recommendation_id"])
            historic = next((row for row in recommendations if tested_edit(row)), None)
            if historic and not website_narrative(historic.get("proposed_copy"))[1]:
                _detail(doc,"Exact wording evaluated · historical record",historic.get("proposed_copy"))
            _add_table(doc,["Condition / pair","Target citations","PAWC","Experimental visibility"],[[f"{row['condition']} / {row['pair_index']}",
                str(row["citation_count"]),f"{row['pawc']:.3f}",f"{row['visibility_score']:.3f}"]
                for row in certificate["samples"]])
            _add_table(doc,["Pair: treatment minus original","Target citations","PAWC","Experimental visibility"],
                [[str(row["pair_index"]),f"{row['citation_count']:+g}",f"{row['pawc']:+.3f}",f"{row['visibility_score']:+.3f}"]
                 for row in certificate["paired_deltas"]])
            if neutral:
                doc.add_paragraph("Neither pair showed a change in target citations, PAWC or the displayed visibility score.")
            if all(row["pawc"]==1 for row in certificate["samples"]):
                doc.add_paragraph("The original already reached the maximum score in both runs. This metric had no room to register an improvement.")
            doc.add_paragraph("PAWC and the displayed visibility score express the same bounded evaluator signal. "
                              "Two pairs describe only this experiment and do not establish statistical significance or a causal public effect.")
            for item in certificate["samples"]:
                _detail(doc,f"{item['condition']} pair {item['pair_index']} record",
                    item["provider_response_id"]+" · "+item["captured_at"])
            for reference in certificate["references"]:
                _detail(doc,"Fixed context source "+reference["evidence_id"],
                        reference["url"]+" · "+reference["captured_at"]+" · "+reference["content_sha256"])
            for limitation in certificate.get("limitations") or []:
                if text(limitation):
                    doc.add_paragraph(limitation,style="List Bullet")
        else:
            reported=evidence.get("controlled_intervention")
            reason=reported.get("reason") if isinstance(reported,dict) else None
            _detail(doc,"No validated treatment result",_shown(reason,"The completed paired evidence is insufficient or unavailable."))
            doc.add_paragraph("All proposed edits remain hypotheses. No controlled effect or public-site improvement is claimed.")

    if depth:
        doc.add_heading("Expanded search captures and matched tests",2)
        for row in depth_observations:
            label = next((q["text"] for q in depth_questions if q["id"]==row["query_id"]),row["query_id"])
            _detail(doc,"Exa query",label)
            _detail(doc,"Capture",row["measured_at"]+" · "+row["source_id"])
            _add_table(doc,["Rank","Title","URL"],[
                [str(hit["rank"]),_shown(hit.get("title")),public_url(hit["url"])] for hit in rows(row.get("results"))])
        for row in evaluation_rows:
            _detail(doc,"Candidate",row.get("recommendation_id"))
            _detail(doc,"Status",row.get("status"))
            if row.get("reason"):
                _detail(doc,"Recorded limitation",row["reason"])
            if not depth_evaluation(row,evidence,site):
                continue
            _detail(doc,"Frozen plan / evaluation",row["plan_sha256"]+" · "+row["evaluation_record_id"])
            _detail(doc,"Original / proposed fingerprints",row["original_sha256"]+" / "+row["treatment_sha256"])
            _detail(doc,"Model and fixed settings",row["model"]+" · "+"; ".join(f"{key}={value}" for key,value in row["settings"].items()))
            _add_table(doc,["Pair","Arm","Response record","Captured","Matched metrics"],[
                [str(sample["pair_index"]),sample["condition"],sample["provider_response_id"],sample["captured_at"],
                 "; ".join(f"{name}={sample['metrics'].get(key)}" for name,key,_ in evaluation_labels(row))]
                for sample in row["samples"]])
            if row.get("protocol")==SOURCE_PROTOCOL:
                source=row["target_source"]
                _detail(doc,"Single source snapshot",source["url"]+" · "+source["captured_at"]+" · "+source["snapshot_sha256"])
            for reference in row["references"]:
                _detail(doc,"Fixed comparison page",reference["url"]+" · "+reference["captured_at"]+" · "+reference["content_sha256"])
            for metric,definition in (row.get("metric_definitions") or {}).items():
                _detail(doc,metric,text(definition))
            for limit in row.get("limitations") or []:
                if text(limit):
                    doc.add_paragraph(limit,style="List Bullet")

    if final:
        doc.add_heading("Follow-up OpenAI answers for the originally excluded questions",2)
        for row in followup_answers:
            _detail(doc,"Question",query_by_id[row["query_id"]]["text"])
            _detail(doc,"Model / capture / result",row["model"]+" · "+row["measured_at"]+" · "+cohort_outcome(row))
            _detail(doc,"Evidence / response record",row["source_id"]+" · "+row["provider_response_id"])
            for entry in rows(row.get("recommendation_entries")):
                _detail(doc,f"Answer position {entry['position']}",entry["name"]+" · "+_joined(entry.get("citation_urls")))
            if row.get("cited_urls"):
                _detail(doc,"Answer citations",_joined(row["cited_urls"]))
        if earlier_failed:
            doc.add_heading("Earlier failed attempt retained for audit",2)
            for row in earlier_failed:
                _detail(doc,"Question",query_by_id[row["query_id"]]["text"])
                _detail(doc,"Outcome","Unusable provider response. Not a measured absence and excluded from all answer counts.")
                if text(row.get("reason")):
                    _detail(doc,"Recorded limitation",text(row["reason"]))
                _detail(doc,"Attempt / response record",text(row.get("source_id"))+" · "+text(row.get("provider_response_id")))
                if text(row.get("measured_at")):
                    _detail(doc,"Attempt timestamp",text(row["measured_at"]))
        if competitive:
            doc.add_heading("Separate competitive matched-test provenance",2)
            _detail(doc,"Plan / evaluation",competitive["plan_sha256"]+" · "+competitive["evaluation_record_id"])
            for row in competitive["references"]:
                _detail(doc,"Verified comparison source",row["url"]+" · "+row["captured_at"]+" · "+row["content_sha256"])
                _detail(doc,"Verified intent passage",row["verified_intent_passage"])
                _detail(doc,"Linked provider evidence",_joined(row["provider_evidence_ids"]))
            for row in competitive["samples"]:
                _detail(doc,f"Pair {row['pair_index']} · {row['condition']}",row["provider_response_id"]+" · "+row["captured_at"])
            for note in competitive.get("limitations") or []:
                if text(note):
                    doc.add_paragraph(note,style="List Bullet")

    doc.add_heading("Same-query competitors and website sources",2)
    if not groups:
        doc.add_paragraph("No same-question competitor could be verified.")
    for group in groups.values():
        doc.add_heading(group["name"], 3)
        if group["sites"]:
            _link_detail(doc, "Independently captured website", [(url,url) for url in group["sites"]])
            for excerpt in dict.fromkeys(group["sites"].values()):
                if excerpt:
                    _detail(doc, "What the page shows", excerpt)
        else:
            doc.add_paragraph("Seen in an answer or search result; the business’s own site was not independently checked.")
        for surface, question, position in sorted(group["observed"]):
            _detail(doc, "OpenAI API" if surface==GROUNDED_PLATFORM else "Exa search", f"#{position} for “{question}”")
        remaining = sorted(group["listings"] - group["sites"].keys())
        if remaining:
            _link_detail(doc, "Listings as returned", [(f"Source {index}",url) for index,url in enumerate(remaining,1)])
    if groups:
        doc.add_paragraph("Matching listing names are grouped for readability. Placement is not evidence that the website wording caused it.")

    doc.add_heading("First-party facts and additional findings", 2)
    understanding=evidence.get("business_understanding")
    if isinstance(understanding,dict):
        doc.add_heading("Business facts grounded in the captured pages", 2)
        if understanding.get("status")!="VALIDATED":
            doc.add_paragraph("Individual sourced facts are shown, but business understanding and the research sample are not fully validated.")
        for fact in rows(understanding.get("facts")):
            if text(fact.get("value")):
                _detail(doc,_shown(fact.get("kind"),"Observed fact"),text(fact["value"]))
                remember("Website fact: "+text(fact["value"]),fact)
        for uncertainty in understanding.get("uncertainties",[]) if isinstance(understanding.get("uncertainties"),list) else []:
            if text(uncertainty):
                _detail(doc,"Uncertain",uncertainty)
    if not findings:
        doc.add_paragraph("No evidenced findings were supplied.")
    for finding in findings:
        doc.add_heading(_shown(finding.get("section")), 2)
        _detail(doc, "Page", public_url(finding.get("page_url")))
        gap=_readable_finding(narrative(finding.get("observation")))
        _detail(doc, "Observed gap", _shown(gap,"No independent description of the site gap remains after evidence checks."))
        sources(doc, "Source pages", finding, ("evidence_ids","competitor_evidence_ids"))
        remember("Finding: "+_shown(finding.get("section")), finding)
        if experimental:
            discovery_context(doc,finding,"observation")
        if pending_confirmation(finding.get("owner_confirmation")):
            _detail(doc, "Owner check", _joined(finding.get("owner_confirmation")) or "Requires confirmation")

    if audit_entries:
        _add_table(doc, ["Claim or edit", "Archived sources"], [[label, provenance] for label,provenance in audit_entries])
    doc.add_heading("Published source snapshots", 2)
    for key, page in pages.items():
        doc.add_heading(_shown(page.get("title"), "Website source") + f" [{key}]", 2)
        _detail(doc, "URL", public_url(page.get("url")))
        if text(page.get("captured_at")):
            _detail(doc, "Captured", page["captured_at"])
        excerpt = text(page.get("excerpt")) or page_copy(page)
        if excerpt:
            _detail(doc, "Captured excerpt (may be partial)", excerpt)
    doc.add_paragraph("Website statements are first-party published information. A detected statement has not necessarily been independently verified. "
                      "Search observations report only the query, source, cutoff and capture time shown.")
    progress=evidence.get("research_progress")
    if isinstance(progress,dict):
        stages={key.replace("_"," ").title():text(value) for key,value in progress.items()
                if isinstance(key,str) and text(value)}
        if stages:
            doc.add_heading("Research stage evidence", 2)
            for label,status in list(stages.items())[:12]:
                _detail(doc,label,status)
    if issues and review_only and (diagnostics := _draft_diagnostics(evidence)):
        doc.add_heading("Why evidence was withheld", 2)
        for description in diagnostics:
            doc.add_paragraph(description, style="List Bullet")
    budget = evidence.get("provider_budget")
    if isinstance(budget,dict) and budget.get("currency")=="USD" and budget.get("is_invoice") is False:
        from math import isfinite
        def money(value):
            return f"USD {value:.4f}" if type(value) in {float,int} and isfinite(value) and value>=0 else "Not established"
        doc.add_heading("Provider requests and estimated usage", 2)
        _detail(doc,"Estimated known-usage cost",money(budget.get("estimated_usd_by_known_usage")))
        _detail(doc,"Reserved or accounted budget",money(budget.get("reserved_or_accounted_usd")))
        _detail(doc,"Configured ceiling",money(budget.get("configured_ceiling_usd")))
        surfaces=budget.get("surfaces")
        labels={"exa_search":"Exa search", "exa_contents":"Exa cached listing verification","openai_semantic":"OpenAI evidence analysis",
                "openai_web_recommendations":"OpenAI web-grounded recommendations",
                "openai_controlled_experiment":"OpenAI controlled comparison"}
        if isinstance(surfaces,dict):
            for surface,label in labels.items():
                counts=surfaces.get(surface)
                if not isinstance(counts,dict):
                    continue
                reserved=counts.get("requests_reserved")
                settled=counts.get("responses_settled")
                if type(reserved) is int and type(settled) is int:
                    _detail(doc,label,f"{reserved} reserved; {settled} settled responses; "
                            f"{money(counts.get('estimated_usd_by_known_usage'))} estimated known usage")
        doc.add_paragraph("These are recorded estimates and reservations, not the provider invoice. "
                          "A reservation alone does not prove a request was sent or billed.")
        if budget.get("unresolved_provider_usage"):
            doc.add_paragraph("Some provider usage remains unresolved; do not treat the estimate as a final charge.")
    limitations = evidence.get("limitations") if isinstance(evidence.get("limitations"), list) else []
    for limitation in limitations:
        if description := narrative(limitation):
            doc.add_paragraph(description, style="List Bullet")
    output.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output)
    return output
