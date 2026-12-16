"""Business-owner view of structured GEO evidence, using the existing DOCX template."""
from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.shared import Inches, Pt

from .report_quality import (
    EXPERIMENT_VERSIONS, GROUNDED_PLATFORM, SEARCH_PLATFORM, assess_report, controlled_evidence, normalized, observed_competitor, page_copy,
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
        return (pending_confirmation(item.get("owner_confirmation")), neutral and tested_edit(item),
                {"high": 0, "medium": 1, "low": 2}.get(normalized(item.get("priority")), 3))
    review_only = result.get("report_review_only") is True
    issues = assess_report(result,require_grounded=review_only)

    def narrative(value):
        return website_narrative(value)[0] if experimental else text(value)

    def discovery_context(doc, item, *prose_fields):
        refs=item.get("related_observation_ids")
        obs_keys={text(key) for key in refs} if isinstance(refs,list) else set()
        linked=[row for row in observations if row["source_id"] in obs_keys]
        if experimental:
            if any(website_narrative(item.get(field))[1] for field in prose_fields):
                doc.add_paragraph("An unverified measurement statement was omitted from the analysis. "
                                  "Only the linked observations below or in Section 3 establish discovery results.")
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
                        f'{query} · {disposition} [{obs["source_id"]}]')
        elif obs_keys:
            _detail(doc,"Discovery observations",_joined(refs))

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
                      f"{len(queries)} discovery queries, "
                      f"{sum(item['platform_id']==SEARCH_PLATFORM for item in observations)} measured web result lists and "
                      f"{sum(item['platform_id']==GROUNDED_PLATFORM for item in observations)} captured grounded API answers.")
    if neutral:
        _detail(doc, "Controlled test", f"Keep the current wording on {certificate['target_url']} for now. "
                "In two matched comparisons the proposed edit did not change target citations or citation visibility. "
                "This small test does not rule out a benefit for readers. Other edits have not been tested.")
    if recommendations:
        first = min(recommendations, key=review_order)
        issue=narrative(first.get("problem"))
        if issue and not (neutral and tested_edit(first)):
            _detail(doc, "First change to review", issue)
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
        if resolved and ranked:
            count=f"Target appeared in {appeared} of {len(resolved)} identity-resolved answers; " \
                f"ranked target recommendation in {recommended} of {len(ranked)} resolvable answers."
        else:
            count="Target appearance or rank cannot be estimated: no answer resolved the required identity or ranking evidence."
        doc.add_paragraph(f"OpenAI Responses API with web search: {len(grounded)} captured answers. {count} "
                          f"{len(grounded)-len(resolved)} unresolved answers are not negatives. "
                          "This is a provider API sample, not ChatGPT consumer UI, Gemini or Google.")
    if not observations:
        doc.add_paragraph("No verified search observations or API answers are available for this version. "
                          "Absence of measurement is not zero visibility.")
    if experimental:
        for platform,label in ((SEARCH_PLATFORM,"Exa"),(GROUNDED_PLATFORM,"OpenAI API")):
            evaluated=[row for row in rows(visibility.get("observations")) if row.get("platform_id")==platform]
            failed=sum(row.get("target_resolution")=="FAILED" for row in evaluated)
            unsampled=sum(row.get("target_resolution")=="UNSAMPLED" for row in evaluated)
            if failed or unsampled:
                _detail(doc,label+" measurement coverage",f"{failed} failed; {unsampled} outside the frozen budget sample. Neither counts as absence.")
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
        model_excerpt=competitor.get("platform_id")==GROUNDED_PLATFORM
        excerpt=narrative(competitor.get("content_excerpt")) if model_excerpt else text(competitor.get("content_excerpt"))
        if excerpt:
            label = "Model answer excerpt, not independent site copy" if model_excerpt else "Public excerpt"
            _detail(doc,label,excerpt[:650])
        if _joined(competitor.get("information_topics")):
            _detail(doc, "Information communicated", _joined(competitor["information_topics"]))
        if _joined(competitor.get("evidence_ids")):
            _detail(doc, "Evidence IDs", _joined(competitor["evidence_ids"]))
        _detail(doc, "Comparison limit", _shown(narrative(competitor.get("limitation")),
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
        if understanding.get("status")!="VALIDATED":
            doc.add_paragraph("Individual sourced facts are shown, but business understanding and the research sample are not fully validated.")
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
        gap=narrative(finding.get("observation"))
        _detail(doc, "Observed gap", _shown(gap,"No independent description of the site gap remains after evidence checks."))
        _detail(doc, "Evidence IDs", _joined(finding.get("evidence_ids")))
        if experimental:
            discovery_context(doc,finding,"observation")
        if _joined(finding.get("competitor_evidence_ids")):
            _detail(doc,"Competitor evidence used",_joined(finding["competitor_evidence_ids"]))
        if pending_confirmation(finding.get("owner_confirmation")):
            _detail(doc, "Owner check", _joined(finding.get("owner_confirmation")) or "Requires confirmation")

    doc.add_heading("6. Prioritized, ready-to-implement website modifications", 1)
    ordered = sorted(recommendations, key=review_order)
    if not ordered:
        doc.add_paragraph("No actionable edits were supplied.")
    for index, item in enumerate(ordered, 1):
        doc.add_heading(f"Edit {index} · " + _shown(item.get("section")), 2)
        _detail(doc, "Location", public_url(item.get("page_url")))
        hold = neutral and tested_edit(item)
        if hold:
            _detail(doc,"Decision","Defer this edit. Both comparisons were unchanged; do not publish it for visibility alone. "
                    "The wording and placement below document the tested proposal, not a rollout instruction.")
        if location := narrative(item.get("placement")):
            _detail(doc, "Where to edit", location)
        if action := narrative(item.get("implementation")):
            _detail(doc, "What to change", action)
        priority = "defer" if hold else _shown(item.get('priority'))
        _detail(doc, "Priority / effort", f"{priority} / {_shown(item.get('effort'))}")
        _detail(doc, "Problem", narrative(item.get("problem")))
        if text(item.get("original_quote")):
            _detail(doc, "Existing wording", item["original_quote"])
        _detail(doc, "Why this may help", narrative(item.get("rationale")))
        if experimental:
            tested=tested_edit(item)
            _detail(doc,"Evidence state","Evaluated in a controlled fixed-context test; no public-site improvement measured"
                    if tested else "Untested optimization hypothesis; no effect is established")
        _detail(doc, "Evidence IDs", _joined(item.get("evidence_ids")))
        discovery_context(doc,item,"placement","implementation","problem","rationale","validation")
        if _joined(item.get("competitor_evidence_ids")):
            _detail(doc, "Competitor page evidence", _joined(item["competitor_evidence_ids"]))
        _detail(doc, "How to check", narrative(item.get("validation")))
        if pending_confirmation(item.get("owner_confirmation")):
            _detail(doc, "Confirm before implementation", _joined(item.get("owner_confirmation")) or "Requires owner confirmation")

        elif experimental:
            _detail(doc, "Owner check", "No unresolved factual question recorded. Verify the quoted passage and current terms before making a change.")
        if experimental:
            _detail(doc,"API retest","Repeat the same linked query with the same web-enabled model and settings. "
                    "Record identity-resolved recommendation rate, position when ranked, official-site citations and whether "
                    "the answer reports the edited facts accurately. Log unknown identities and failed calls separately.")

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
            if neutral and tested_edit(item):
                status = "Tested wording only · defer"
            doc.add_paragraph(status + " · " + _shown(item.get("section")), style="Heading 3")
            copy=item.get("proposed_copy")
            if experimental and website_narrative(copy)[1]:
                # Do not rewrite copy covered by the intervention fingerprint.
                doc.add_paragraph("Replacement copy withheld pending review of an unverified measurement claim.")
            else:
                for paragraph in _shown(copy, "No publishable wording supplied.").split("\n\n"):
                    doc.add_paragraph(paragraph)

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
            if action := narrative(action):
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
            if value := narrative(_joined(plan.get(key))):
                _detail(doc, label, value[:700])
    for item in ordered:
        if check := narrative(item.get("validation")):
            _detail(doc, _shown(item.get("section")), check)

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
