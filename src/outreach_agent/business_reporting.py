"""Business-owner view of structured GEO evidence, using the existing DOCX template."""
from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.shared import Inches, Pt

from .report_quality import (
    GROUNDED_PLATFORM, SEARCH_PLATFORM, assess_report, normalized, observed_competitor, page_copy,
    page_index, pending_confirmation, public_url, report_evidence, rows, supported_observations, text,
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
    observations = supported_observations(evidence, site, query_by_id.keys())
    recommendations = rows(evidence.get("recommendations"))
    findings = rows(evidence.get("findings"))
    review_only = result.get("report_review_only") is True
    issues = assess_report(result,require_grounded=review_only)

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
    name = _shown(identity.get("business_name"), "Business identity not established")
    doc.add_heading(name + " | GEO website improvement report", 0)
    doc.add_paragraph(site or "Official site not established")
    if issues:
        notice = doc.add_paragraph()
        notice.add_run("INCOMPLETE DRAFT · ADMINISTRATOR REVIEW ONLY · DO NOT SEND").bold = True
    else:
        doc.add_paragraph("Evidence checks passed. Administrator approval of this exact document is still required.")
        if review_only:
            doc.add_paragraph("Administrator review only. No delivery is scheduled.")

    doc.add_heading("1. Executive summary", 1)
    _detail(doc, "Business", name + (f" · {identity['location']}" if text(identity.get("location")) else ""))
    if text(identity.get("address")):
        _detail(doc, "Address on record", identity["address"])
    doc.add_paragraph(f"Evidence in this version: {len({public_url(page['url']) for page in pages.values()})} website pages, "
                      f"{len(queries)} proposed discovery queries and {len(observations)} usable search observations.")
    if recommendations:
        first = sorted(
            recommendations,
            key=lambda item: ({"high": 0, "medium": 1, "low": 2}.get(normalized(item.get("priority")), 3),
                              pending_confirmation(item.get("owner_confirmation"))),
        )[0]
        _detail(doc, "First change to review", first.get("problem"))
    if issues:
        for issue in issues:
            doc.add_paragraph(issue, style="List Bullet")
    doc.add_paragraph("Recommendations are evidence-based proposals. This report does not establish an improvement after editing the site.")

    doc.add_heading("2. Current AI and search visibility", 1)
    platforms = rows(visibility.get("platforms"))
    if platforms:
        _add_table(doc, ["Platform", "What was measured or why unavailable"], [
            [_shown(platform.get("label"), _shown(platform.get("id"))),
             _shown(platform.get("status"), "Unavailable") + ": " +
             _shown(platform.get("reason"), "See the recorded observations for scope.")]
            for platform in platforms
        ])
    search = [item for item in observations if item["platform_id"]==SEARCH_PLATFORM]
    grounded = [item for item in observations if item["platform_id"]==GROUNDED_PLATFORM]
    if search:
        appeared = sum(obs["target_appeared"] for obs in search)
        doc.add_paragraph(f"The target's website appeared in {appeared} of {len(search)} recorded Exa search responses. "
                          "This describes search result placement, not AI answer visibility.")
    if grounded:
        resolved = [item for item in grounded if type(item.get("target_appeared")) is bool]
        ranked = [item for item in grounded if type(item.get("target_recommended")) is bool]
        appeared = sum(item["target_appeared"] for item in resolved)
        recommended = sum(item["target_recommended"] for item in ranked)
        doc.add_paragraph(f"OpenAI Responses API with web search: {len(grounded)} captured answers. "
                          f"Verified target appearance: {appeared}/{len(resolved)} identifiable answers; "
                          f"verified ranked recommendations: {recommended}/{len(ranked)} resolvable answers. "
                          "Unresolved answers are excluded from their respective denominators. "
                          "This is the API configuration shown, not ChatGPT consumer UI, Gemini or Google.")
    if not observations:
        doc.add_paragraph("No verified search observations or API answers are available for this version. "
                          "Absence of measurement is not zero visibility.")
    doc.add_paragraph("Exa retrieved pages are not answer citations. Do not combine these web-result positions "
                      "with ranked business recommendations or answer citations from the separate OpenAI API sample.")

    doc.add_heading("3. Consumer discovery queries and measured results", 1)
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
                    doc.add_paragraph(f"{entry['position']}. {entry['name']}"+(f" — {links}" if links else " — no verified citation"))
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
                _detail(doc,label+" unavailable",text(unavailable["reason"])[:350])

    doc.add_heading("4. Competitor comparison", 1)
    competitors = rows(evidence.get("competitors"))
    if not competitors:
        doc.add_paragraph("No competitor can be verified from this version. No comparison or rank advantage is claimed.")
    for competitor in competitors:
        doc.add_heading(_shown(competitor.get("name")), 2)
        _detail(doc, "Candidate site", public_url(competitor.get("url")))
        query = query_by_id.get(text(competitor.get("query_id")), {})
        comparison_source = observed_competitor(competitor,observations,site)
        if comparison_source:
            label = "Exa search result" if comparison_source==SEARCH_PLATFORM else "OpenAI API answer entry"
            _detail(doc,label,f"Position {competitor['position']} for {_shown(query.get('text'))}")
        else:
            doc.add_paragraph("This competitor was not confirmed in the recorded same-query results.")
        if text(competitor.get("content_excerpt")):
            label = "Model answer excerpt, not independent site copy" if comparison_source==GROUNDED_PLATFORM else "Public excerpt"
            _detail(doc,label,competitor["content_excerpt"][:650])
        if _joined(competitor.get("information_topics")):
            _detail(doc, "Information communicated", _joined(competitor["information_topics"]))
        if _joined(competitor.get("evidence_ids")):
            _detail(doc, "Evidence IDs", _joined(competitor["evidence_ids"]))
        _detail(doc, "Comparison limit", _shown(competitor.get("limitation"),
            "This sample does not establish which content caused the observed placement."))

    for page in rows(evidence.get("competitor_evidence")):
        if page.get("status")!="VERIFIED":
            continue
        doc.add_heading(_shown(page.get("competitor_name"))+" · public website evidence", 2)
        _detail(doc,"Page",public_url(page.get("url")))
        _detail(doc,"Observed site content",text(page.get("excerpt"))[:650])
        _detail(doc,"Linked provider evidence",_joined(page.get("provider_evidence_ids")))
        if text(page.get("captured_at")):
            _detail(doc,"Captured",page["captured_at"])

    doc.add_heading("5. Website findings and supporting evidence", 1)
    understanding=evidence.get("business_understanding")
    if isinstance(understanding,dict):
        doc.add_heading("Business facts grounded in the captured pages", 2)
        for fact in rows(understanding.get("facts")):
            if text(fact.get("value")):
                _detail(doc,_shown(fact.get("kind"),"Observed fact"),
                        text(fact["value"])+" ["+_joined(fact.get("evidence_ids"))+"]")
        for uncertainty in understanding.get("uncertainties",[]) if isinstance(understanding.get("uncertainties"),list) else []:
            if text(uncertainty):
                _detail(doc,"Uncertain",uncertainty)
    if not findings:
        doc.add_paragraph("No evidenced findings were supplied.")
    for finding in findings:
        doc.add_heading(_shown(finding.get("section")), 2)
        _detail(doc, "Page", public_url(finding.get("page_url")))
        _detail(doc, "Observed gap", finding.get("observation"))
        _detail(doc, "Evidence IDs", _joined(finding.get("evidence_ids")))
        if _joined(finding.get("competitor_evidence_ids")):
            _detail(doc,"Competitor evidence used",_joined(finding["competitor_evidence_ids"]))
        if pending_confirmation(finding.get("owner_confirmation")):
            _detail(doc, "Owner check", _joined(finding.get("owner_confirmation")) or "Requires confirmation")

    doc.add_heading("6. Prioritized, ready-to-implement website modifications", 1)
    ordered = sorted(recommendations, key=lambda item: (
        {"high": 0, "medium": 1, "low": 2}.get(normalized(item.get("priority")), 3),
        pending_confirmation(item.get("owner_confirmation")),
    ))
    if not ordered:
        doc.add_paragraph("No actionable edits were supplied.")
    for index, item in enumerate(ordered, 1):
        doc.add_heading(f"Edit {index} · " + _shown(item.get("section")), 2)
        _detail(doc, "Location", public_url(item.get("page_url")))
        if text(item.get("placement")):
            _detail(doc, "Where to edit", item["placement"])
        if text(item.get("implementation")):
            _detail(doc, "What to change", item["implementation"])
        _detail(doc, "Priority / effort", f"{_shown(item.get('priority'))} / {_shown(item.get('effort'))}")
        _detail(doc, "Problem", item.get("problem"))
        if text(item.get("original_quote")):
            _detail(doc, "Existing wording", item["original_quote"])
        _detail(doc, "Why this may help", item.get("rationale"))
        _detail(doc, "Evidence IDs", _joined(item.get("evidence_ids")))
        if _joined(item.get("related_observation_ids")):
            _detail(doc, "Discovery observations", _joined(item["related_observation_ids"]))
        if _joined(item.get("competitor_evidence_ids")):
            _detail(doc, "Competitor page evidence", _joined(item["competitor_evidence_ids"]))
        _detail(doc, "How to check", item.get("validation"))
        if pending_confirmation(item.get("owner_confirmation")):
            _detail(doc, "Confirm before implementation", _joined(item.get("owner_confirmation")) or "Requires owner confirmation")

    doc.add_heading("7. Proposed replacement content organized by URL", 1)
    by_url = {}
    for item in ordered:
        by_url.setdefault(public_url(item.get("page_url")), []).append(item)
    if not by_url:
        doc.add_paragraph("No proposed copy was supplied.")
    for url, edits in by_url.items():
        doc.add_heading(url or "Page not established", 2)
        for item in edits:
            status = "Owner confirmation required" if pending_confirmation(item.get("owner_confirmation")) else (
                "Proposed copy for review" if issues else "Proposed copy")
            doc.add_paragraph(status + " · " + _shown(item.get("section")), style="Heading 3")
            for paragraph in _shown(item.get("proposed_copy"), "No publishable wording supplied.").split("\n\n"):
                doc.add_paragraph(paragraph)

    doc.add_heading("8. Implementation roadmap", 1)
    doc.add_paragraph("Before edits: confirm page ownership, save current wording and resolve any owner questions.")
    if issues:
        doc.add_paragraph("Resolve the draft issues before authorizing changes or external delivery.")
    roadmap = evidence.get("roadmap")
    roadmap_steps = []
    if isinstance(roadmap, list):
        for step in roadmap[:10]:
            if isinstance(step, dict):
                label = text(step.get("phase")) or text(step.get("title")) or text(step.get("timing"))
                action = (_joined(step.get("actions")) or text(step.get("action"))
                          or text(step.get("description")) or text(step.get("detail")))
                action = f"{label}: {action}" if label and action else action or label
            else:
                action = text(step)
            if action:
                roadmap_steps.append(action[:500])
    if roadmap_steps:
        for step in roadmap_steps:
            doc.add_paragraph(step, style="List Bullet")
    else:
        for index, item in enumerate(ordered, 1):
            _detail(doc, f"Edit {index}", f"{_shown(item.get('section'))} · {_shown(public_url(item.get('page_url')))}")
    doc.add_paragraph("After publishing: confirm the edited URL loads and the revised wording is visible. Record the change date.")

    doc.add_heading("9. Post-implementation measurement plan", 1)
    doc.add_paragraph("Save the exact pre-edit queries, source, settings and ranking cutoff. Repeat those same queries after the updated pages are "
                      "discoverable. Record dates, the returned pages, target placements and missing runs. Compare only like-for-like results.")
    doc.add_paragraph("If the pre-edit baseline was unavailable, establish one before any edits you want to evaluate. "
                      "Use several comparable observations where feasible. A change in visibility is not proof that a specific edit caused it.")
    plan = evidence.get("measurement_plan")
    if isinstance(plan, dict):
        for key, label in (("baseline", "Baseline to save"), ("followup", "Follow-up"),
                           ("metrics", "Metrics to track"), ("attribution", "Interpretation")):
            if value := _joined(plan.get(key)):
                _detail(doc, label, value[:700])
    for item in ordered:
        if text(item.get("validation")):
            _detail(doc, _shown(item.get("section")), item["validation"])

    doc.add_heading("10. Evidence, methodology, and limitations", 1)
    for key, page in pages.items():
        doc.add_heading(_shown(page.get("title"), "Website source") + f" [{key}]", 2)
        _detail(doc, "URL", public_url(page.get("url")))
        if text(page.get("captured_at")):
            _detail(doc, "Captured", page["captured_at"])
        excerpt = text(page.get("excerpt")) or page_copy(page)
        if excerpt:
            _detail(doc, "Captured excerpt", excerpt[:650] + ("…" if len(excerpt) > 650 else ""))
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
        labels={"exa_search":"Exa search","openai_semantic":"OpenAI evidence analysis",
                "openai_web_recommendations":"OpenAI web-grounded recommendations"}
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
        if text(limitation):
            doc.add_paragraph(limitation, style="List Bullet")
    output.parent.mkdir(parents=True, exist_ok=True)
    doc.save(output)
    return output
