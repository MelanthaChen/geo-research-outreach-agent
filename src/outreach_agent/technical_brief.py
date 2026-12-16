"""Administrator-only technical companion built from validated, immutable GEO evidence."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit, urlunsplit

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from docx.table import Table
from docx.text.paragraph import Paragraph

from .business_reporting import generate_business_report
from .report_quality import (
    EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION,
    GROUNDED_PLATFORM, SEARCH_PLATFORM, report_evidence, rows,
    single_settled_grounded_failure, text,
)


_APPENDIX = "Appendix A · Technical evidence"
_EMAIL = re.compile(r"[\w.!#$%&'*+/=?^_" + chr(96) + r"{|}~-]+(?:\s*@\s*|\s+\[at\]\s+)[\w.-]+\.[A-Za-z]{2,}", re.I)
_PHONE = re.compile(r"(?<![\w\d/+])(?:\+?1[\s.-]+)?(?:\(\d{3}\)[\s.-]*|\d{3}[\s.-]+)\d{3}[\s.-]+\d{4}(?![\w\d])")
_CONTEXT_PHONE = re.compile(r"(?i)(\b(?:tel(?:ephone)?|fax|phone|mobile|text|call)\s*[:.]?\s*)\+?\d(?:[\d. ()-]{5,18})\d")
_CRED = re.compile(
    r"(?i)\b(?:sk-(?:proj-|svcacct-)?[\w-]{12,}|(?:gh[pousr]_|github_pat_)[\w-]{12,}|"
    r"xox[baprs]-[\w-]{10,}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})\b"
)
_AUTH = re.compile(r"(?i)\b(?:authorization\s*:\s*)?(?:bearer|basic)\s+[A-Za-z0-9._+/=-]{8,}")
_ASSIGNED = re.compile(
    r"""(?ix)\b((?:[\w-]*?(?:api[_ -]?key|password|passwd|secret|token|cookie|credential|session[_ -]?id|"""
    r"""database[_ -]?url|dsn|authorization)[\w-]*?))\s*["']?\s*[:=]\s*["']?([^\s;,"'<>]+)"""
)
_URI = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]{1,20}://|mailto:|tel:)[^\s<>\"“”]+", re.I)
_BLINDED_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.I | re.S)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_XML_SPACE = re.compile(r"[\ud800-\udfff\ufffe\uffff]")


def _safe_url(value):
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in {"http", "https"} or not host or parts.username or parts.password
                or "." not in host or host.endswith((".internal", ".localhost", ".local", ".lan"))):
            return "[non-public reference removed]"
        try:
            ipaddress.ip_address(host)
            return "[address reference removed]"
        except ValueError:
            pass
        path = unquote(parts.path)
        if (_EMAIL.search(path) or _CRED.search(path)
                or re.search(r"(?i)/(?:admin|accounts?|oauth|consent|session|auth|token|reset)(?:/|$)", path)):
            return "[sensitive reference removed]"
        # Strip query strings/fragments globally, even when the source is public.
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except (ValueError, TypeError):
        return "[invalid reference removed]"


def _safe(value):
    if not isinstance(value, str):
        return ""
    value = _XML_SPACE.sub("", _CONTROL.sub("", value))
    value = _BLINDED_KEY.sub("[credential removed]", value)

    def uri(match):
        source = match.group(0)
        clean = source.rstrip(").,;]!?")
        return _safe_url(clean) + source[len(clean):]

    value = _URI.sub(uri, value)
    value = _EMAIL.sub("[contact removed]", value)
    value = _PHONE.sub("[contact removed]", value)
    value = _CONTEXT_PHONE.sub(r"\1[contact removed]", value)
    value = _AUTH.sub("[credential removed]", value)
    value = _ASSIGNED.sub(r"\1=[credential removed]", value)
    return _CRED.sub("[credential removed]", value).strip()


def _dict(value):
    return value if isinstance(value, dict) else {}


def _shown(value):
    if type(value) is bool:
        return "yes" if value else "no"
    if type(value) is int or type(value) is float and isfinite(value):
        return str(value)
    if isinstance(value, str):
        return _safe(value)
    if isinstance(value, list):
        return "; ".join(x for item in value if (x := _shown(item)))
    return ""


def _detail(doc, label, value):
    if not (datum := _shown(value)):
        return
    p = doc.add_paragraph()
    p.add_run(_safe(label) + ": ").bold = True
    p.add_run(datum)


def _fields(doc, row, fields):
    for key, label in fields:
        _detail(doc, label, row.get(key))


def _body(doc, heading, content):
    if isinstance(content, str) and (published := _safe(content)):
        doc.add_heading(heading, 4)
        for line in published.splitlines():
            if line.strip():
                doc.add_paragraph(line)
    elif isinstance(content, str):
        doc.add_paragraph("No renderable text remains after sensitive-data redaction.")


def _table(doc, headers, data):
    if not data:
        return
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Light Shading Accent 1"
    header = table.rows[0]
    from docx.oxml import OxmlElement
    header._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    for cell, label in zip(header.cells, headers):
        cell.text = _safe(label)
    for record in data:
        cells = table.add_row().cells
        for cell, value in zip(cells, record):
            cell.text = _shown(value) or "—"
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
    for row in table.rows:
        for cell in row.cells:
            for p in cell.paragraphs:
                p.paragraph_format.space_after = Pt(3)


def _write_canonical_appendix(doc, result, template):
    """Preserve original appendix text/tables; never copy template metadata or link targets."""
    with TemporaryDirectory(prefix="geo-technical-") as temporary:
        src = Document(generate_business_report(result, Path(temporary) / "internal.docx", Path(template)))
        started = False
        for child in src._element.body:
            if child.tag == qn("w:p"):
                p = Paragraph(child, src)
                if not started:
                    started = p.text.strip() == _APPENDIX
                    continue
                if not (value := _safe(p.text)):
                    continue
                style = p.style.name
                if style in {"Heading 1", "Heading 2", "Heading 3", "Heading 4"}:
                    doc.add_heading(value, min(4, int(style[-1])))
                elif style in {"List Bullet", "List Number"}:
                    doc.add_paragraph(value, style)
                else:
                    doc.add_paragraph(value)
            elif started and child.tag == qn("w:tbl"):
                matrix = [[cell.text for cell in row.cells] for row in Table(child, src).rows]
                if matrix:
                    _table(doc, matrix[0], matrix[1:])
        if not started:
            raise ValueError("The original technical appendix was not found")


def _envelope_hash(result):
    return hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _retry_appendix(result, supplement, site):
    if supplement is None:
        return None
    before, after = report_evidence(result), report_evidence(supplement)
    if (not before or not after or result.get("report_version") != EXPERIMENT_FINAL_VERSION
            or supplement.get("report_version") != EXPERIMENT_GROUNDED_RETRY_VERSION
            or supplement.get("prior_business_result_version") != result.get("source_profile_version")
            or not result.get("record_id") or not supplement.get("record_id")
            or result.get("record_id") == supplement.get("record_id")
            or any(not result.get(k) or result.get(k) != supplement.get(k)
                   for k in ("source_profile_id", "property_id", "audit_id"))
            or any(before.get(k) != after.get(k) for k in (
                "identity", "pages", "queries", "visibility", "recommendations", "findings",
                "competitors", "competitor_evidence", "deep_study", "controlled_intervention",
            ))):
        raise ValueError("Supplemental diagnostics are not from the exact reviewed research lineage")
    old = _dict(before.get("final_study"))
    new = _dict(after.get("final_study"))
    prior = single_settled_grounded_failure(before, site)
    old_live, new_live = _dict(old.get("expanded_grounded")), _dict(new.get("expanded_grounded"))
    originals, attempts = rows(old_live.get("observations")), rows(new_live.get("observations"))
    current = next((row for row in attempts if prior and row.get("query_id") == prior["query_id"]), None)
    retry = _dict(new.get("grounded_retry"))
    if (prior is None or current is None or new_live.get("status") != "PARTIAL"
            or new_live.get("attempt_history") != [prior] or len(attempts) != len(originals)
            or any(new_live.get(k) != old_live.get(k) for k in ("queries", "platform_id", "protocol"))
            or any(new.get(k) != old.get(k) for k in old if k not in ("expanded_grounded", "status"))
            or [row for row in attempts if row.get("query_id") != prior["query_id"]]
              != [row for row in originals if row.get("query_id") != prior["query_id"]]
            or current.get("target_resolution") != "FAILED" or current.get("status") != "UNAVAILABLE"
            or current.get("platform_id") != GROUNDED_PLATFORM or current.get("target_appeared") is not None
            or not text(current.get("source_id")) or current.get("record_id") != current["source_id"]
            or not text(current.get("provider_response_id"))
            or current.get("source_id") in {r.get("source_id") for r in originals}
            or current.get("provider_response_id") in {r.get("provider_response_id") for r in originals}
            or retry.get("status") != "FAILED" or retry.get("prior_attempt_id") != prior.get("source_id")
            or retry.get("attempt_id") != current["source_id"] or current.get("prior_attempt_id") != prior.get("source_id")):
        raise ValueError("Supplemental retry replaced more than the original failed observation")
    return current, retry, _dict(after.get("provider_budget"))


def _observation(doc, row, query_text):
    surface = row.get("platform_id")
    doc.add_heading((("Exa placement" if surface == SEARCH_PLATFORM else "OpenAI API observation")
                     + " · " + (query_text or "Unrecorded query")), 3)
    _fields(doc, row, (
        ("query_id", "Query ID"), ("source_id", "Observation ID"), ("provider_request_id", "Provider request ID"),
        ("provider_response_id", "Provider response ID"), ("prior_attempt_id", "Prior attempt ID"),
        ("measured_at", "Captured at"), ("status", "Capture status"), ("target_resolution", "Attribution"),
        ("reason", "Recorded limitation"), ("measurement_type", "Measurement"),
        ("model", "Provider model"), ("protocol", "Protocol"), ("retry_protocol", "Retry protocol"),
        ("top_k", "Result cutoff"), ("reservation_sequence", "Reservation sequence"), ("web_tool_calls", "Returned web-action records"),
        ("target_appeared", "Target appeared"), ("target_recommended", "Target recommended"),
        ("target_position", "Verified target position"), ("mentions", "Target mentions"),
        ("target_result_name_mentions", "Target-naming same-site Exa results"),
        ("recommendations", "Ranked entries"), ("citations", "Distinct cited URLs"),
    ))
    if row.get("target_resolution") in {"FAILED", "UNSAMPLED", "UNRESOLVED"}:
        doc.add_paragraph("No verified target absence or rank is inferred from this status.")
    if diagnostics := _dict(row.get("response_diagnostics")):
        _fields(doc, diagnostics, (("response_status", "Provider response status"),
                                   ("incomplete_reason", "Provider incomplete reason"),
                                   ("completed_web_actions", "Completed web actions"),
                                   ("completed_text_blocks", "Completed text blocks")))
    if usage := _dict(row.get("provider_usage")):
        _fields(doc, usage, (("input_tokens", "Input tokens"), ("output_tokens", "Output tokens")))
    if row.get("answer_excerpt"):
        _body(doc, "Persisted API answer text (not independently verified claims)", row["answer_excerpt"])
    _table(doc, ["Annotation ID", "Public URL", "Saved title", "Character offsets"], [
        [r.get("id"), r.get("url"), r.get("title"),
         f'{r["start_index"]}–{r["end_index"]}' if type(r.get("start_index")) is int and
         type(r.get("end_index")) is int else None]
        for r in rows(row.get("citation_evidence"))
    ])
    _table(doc, ["Answer position", "Returned name", "Target attribution", "Annotation IDs"], [
        [r.get("position"), r.get("name"), r.get("is_target"), r.get("evidence_ids")]
        for r in rows(row.get("recommendation_entries"))
    ])
    _table(doc, ["Result rank", "Title and public URL", "Result ID", "Provider snippet (if saved)"], [
        [r.get("rank"), [r.get("title"), r.get("url")], r.get("source_id"), r.get("snippet")]
        for r in rows(row.get("results"))
    ])
    for proof in rows(row.get("identity_evidence")):
        doc.add_heading("Independently linked identity evidence", 4)
        _fields(doc, proof, (
            ("id", "Proof ID"), ("url", "Listing URL"), ("verification", "Verification method"),
            ("content_scope", "Content scope"), ("captured_at", "Corroboration capture time"),
            ("observed_name", "Observed name"), ("name_evidence", "Saved heading"),
            ("observed_locality", "Observed locality"), ("address_evidence", "Address witness"),
            ("source_observation_id", "Source observation ID"), ("citation_id", "Annotation ID"),
            ("exa_observation_id", "Exa observation ID"), ("exa_result_id", "Exa result ID"),
            ("exa_request_id", "Search request ID"), ("contents_request_id", "Contents request ID"),
            ("snapshot_record_id", "Snapshot ID"), ("content_sha256", "SHA-256 of captured content"),
            ("excerpt_sha256", "SHA-256 of captured excerpt"), ("excerpt", "Saved identity excerpt"),
        ))
    for entry in rows(row.get("identity_diagnostics")):
        _detail(doc, "Recorded identity check", entry.get("code"))


_TRIAL_KEYS = (
    ("status", "Recorded stage status"), ("reason", "Recorded limitation"), ("mode", "Study mode"),
    ("protocol", "Evaluation protocol"), ("sampling_protocol", "Sampling protocol"),
    ("model", "Model"), ("recommendation_id", "Recommendation ID"), ("query_id", "Query ID"),
    ("query_text", "Exact query"), ("target_url", "Target URL"), ("plan_sha256", "Plan SHA-256"),
    ("evaluation_record_id", "Evaluation record"), ("original_sha256", "Original arm SHA-256"),
    ("treatment_sha256", "Treatment arm SHA-256"), ("proposed_copy_sha256", "Proposed copy SHA-256"),
)
_METRICS = ("citation_count", "pawc", "visibility_score", "target_listed", "target_position",
            "target_reciprocal_rank", "target_source_cited", "fact_quote_support",
            "required_fact_coverage", "required_facts_recovered", "emitted_fact_quotes", "supported_fact_quotes")


def _trial(doc, title, trial):
    if not trial:
        return
    doc.add_heading(title, 3)
    _fields(doc, trial, _TRIAL_KEYS)
    settings = _dict(trial.get("settings"))
    if settings:
        _fields(doc, settings, (
            ("temperature", "Temperature"), ("top_p", "Top-p"), ("max_output_tokens", "Output token cap"),
            ("repetitions_per_condition", "Repetitions per condition"), ("retrieval", "Retrieval"),
        ))
        if "provider_seed" in settings:
            _detail(doc, "Provider seed", settings["provider_seed"] if settings["provider_seed"] is not None else "No provider seed set")
        if settings.get("paired_order"):
            _detail(doc, "Counterbalanced schedule in execution order",
                    [f"Pair {_shown(r[0])}, {_shown(r[1])}" for r in settings["paired_order"]
                     if isinstance(r, (tuple, list)) and len(r) == 2])
    for source in [_dict(trial.get("target_source")), *rows(trial.get("references"))]:
        if source:
            _fields(doc, source, (
                ("evidence_id", "Frozen document ID"), ("url", "Frozen document URL"),
                ("captured_at", "Capture timestamp"), ("content_sha256", "Content SHA-256"),
                ("snapshot_sha256", "Snapshot SHA-256"), ("provider_evidence_ids", "Provider evidence links"),
                ("verified_intent_passage", "Independently verified intent passage"),
            ))
    for check in rows(trial.get("fact_checks")):
        _fields(doc, check, (("id", "Predeclared criterion ID"), ("page_id", "Evidence page ID"),
                             ("quote", "Source quote for criterion"), ("criterion", "Scored fact criterion")))
    for sample in rows(trial.get("samples")):
        doc.add_heading(f'Pair {_shown(sample.get("pair_index")) or "?"} · {_shown(sample.get("condition")) or "Unknown arm"}', 4)
        _fields(doc, sample, (
            ("provider_response_id", "Provider response ID"), ("captured_at", "Captured at"),
            ("provider_created_at", "Provider timestamp"), ("model", "Actual model"),
        ))
        metrics = _dict(sample.get("metrics")) or sample
        _detail(doc, "Recorded metrics", [f"{key}={_shown(metrics.get(key)) or 'not scored'}"
                                         for key in _METRICS if key in metrics])
        content = sample.get("answer") or sample.get("answer_excerpt")
        if isinstance(content, str) and content.strip():
            _body(doc, "Persisted sample response (not claims of real-world effect)", content)
        else:
            doc.add_paragraph("Only the recorded metrics and references are available for this sample.")
    for key in _METRICS:
        val = _dict(trial.get("metric_definitions")).get(key)
        if isinstance(val, str):
            _detail(doc, key, val)
    if trial.get("limitations"):
        _detail(doc, "Recorded limits", trial.get("limitations"))


def _budget(doc, title, budget):
    if budget.get("currency") != "USD" or budget.get("is_invoice") is not False:
        return
    doc.add_heading(title, 3)
    _fields(doc, budget, (
        ("configured_ceiling_usd", "Cumulative ceiling (USD)"),
        ("reserved_or_accounted_usd", "Reserved or conservatively accounted (USD)"),
        ("estimated_usd_by_known_usage", "Estimated known usage (USD)"),
        ("inherited_accounted_usd", "Earlier checkpoint budget included (USD)"),
        ("reused_earlier_checkpoint", "Earlier checkpoint included"), ("unresolved_provider_usage", "Unresolved provider usage"),
    ))
    _table(doc, ["Provider surface", "Reserved", "Settled", "Input tokens", "Output tokens", "Known-usage estimate (USD)"], [
        [key, counts.get("requests_reserved"), counts.get("responses_settled"), counts.get("input_tokens"),
         counts.get("output_tokens"), counts.get("estimated_usd_by_known_usage")]
        for key, counts in sorted(_dict(budget.get("surfaces")).items())
        if key in {"exa_search", "exa_contents", "openai_semantic", "openai_web_recommendations", "openai_controlled_experiment"}
        and isinstance(counts, dict)
    ])
    doc.add_paragraph("The ceiling, reservations and estimated usage are not provider invoices. Cumulative snapshots already include "
                      "inherited spend; do not add snapshots together.")


def _source_packet(doc, evidence, live):
    doc.add_heading("Archived website and comparison sources", 2)
    groups = [
        ("First-party website", evidence.get("pages")), ("Original comparison source", evidence.get("competitor_evidence")),
        ("Expanded Exa comparison source", _dict(_dict(evidence.get("deep_study")).get("expanded_discovery")).get("competitor_evidence")),
        ("Expanded API comparison source", live.get("competitor_evidence")),
        ("Verified competitive comparison source", _dict(evidence.get("final_study")).get("competitive_sources")),
    ]
    seen = set()
    for label, values in groups:
        for row in rows(values):
            marker = (text(row.get("id")), text(row.get("url")), text(row.get("content_sha256")))
            if marker in seen:
                continue
            seen.add(marker)
            doc.add_heading(_safe(label + " · " + (text(row.get("title")) or text(row.get("id")) or "Snapshot")), 3)
            _fields(doc, row, (
                ("id", "Evidence ID"), ("url", "Public URL"), ("status", "Source status"), ("competitor_name", "Business"),
                ("query_id", "Linked query"), ("provider_evidence_ids", "Linked provider evidence"),
                ("captured_at", "Captured at"), ("content_sha256", "Content SHA-256"), ("headings", "Recorded headings"),
            ))
            source_text = row.get("text") or row.get("excerpt")
            _body(doc, "Archived excerpt (may cover only part of the page)", source_text)
            _detail(doc, "Recorded exact source quotes", [v for v in row.get("exact_quotes", [])
                    if isinstance(v, str) and v and v not in (source_text or "")] if isinstance(row.get("exact_quotes"), list) else None)


def _protocol_notes(doc, observations):
    doc.add_heading("Protocols and interpretation", 2)
    surface_names = {row.get("platform_id") for row in observations}
    protocol_names = {row.get("protocol") for row in observations if isinstance(row.get("protocol"), str)}
    if SEARCH_PLATFORM in surface_names:
        doc.add_paragraph("Exa Search used the Auto result type for the frozen query text. The saved rows report result order and the requested "
                          "top-k cutoff. These are Exa results, not Google rankings or AI recommendations.")
    if "openai-grounded-discovery/v1" in protocol_names:
        doc.add_paragraph("OpenAI Responses API grounded-discovery/v1 requested the saved model and web search with external access enabled. "
                          "The request requires the web tool, limits logical tool calls to one, disables reasoning, uses the default service tier, "
                          "and does not store the full response at the provider (store=false). The initial protocol allows up to 1,024 output tokens "
                          "and five ranked entries. The parser requires a completed answer, completed web-action evidence, and provider URL annotations; "
                          "two action records are acceptable only within its typed action checks. This does not measure consumer ChatGPT or other products.")
    if any(row.get("retry_protocol") == "reviewed-settled-grounded-retry/v1" for row in observations):
        doc.add_paragraph("The reviewed retry kept the exact query and the same attribution checks. It asked for concise answer lines and "
                          "allowed up to 1,536 output tokens. It is an independent, single archived attempt; a failed retry remains unmeasured.")
    if any(p.get("content_scope") == "EXA_CONTENTS_CACHE_ONLY"
           for row in observations for p in rows(row.get("identity_evidence"))):
        doc.add_paragraph("Cached Exa contents were used only to verify the same listing and full postal address. The cached lookup did not "
                          "repeat the query, retrieve a live page or update the original rank.")
    doc.add_paragraph("Closed-corpus and extraction trials compare exact frozen alternatives using the recorded per-trial settings and timestamps. "
                      "They are descriptive at this sample size. A factual extraction gain is neither a measured rank gain nor causal evidence about a live site.")


def build_technical_docx(output_path: Path, *, result: dict, template: Path, supplement: dict | None = None) -> Path:
    """Render independently shareable admin evidence, never fetch or make a provider request."""
    evidence = report_evidence(result)
    if not evidence:
        raise ValueError("A versioned research result with validated business evidence is required")
    identity = _dict(evidence.get("identity"))
    site = text(identity.get("website"))
    if not site or not text(identity.get("business_name")):
        raise ValueError("This research evidence is not bound to a business and website")
    retry = _retry_appendix(result, supplement, site)
    out = Path(output_path)
    doc = Document()  # New package: no legacy headers, comments, links, or document properties.
    props = doc.core_properties
    props.title = "Technical evidence report"
    props.author = ""
    props.last_modified_by = ""
    props.comments = ""
    section = doc.sections[0]
    section.top_margin, section.bottom_margin = Inches(0.68), Inches(0.68)
    section.left_margin, section.right_margin = Inches(0.74), Inches(0.74)
    regular = doc.styles["Normal"]
    regular.font.name, regular.font.size = "Calibri", Pt(10.5)
    regular.paragraph_format.space_after = Pt(5)
    label = doc.add_paragraph("RESEARCH RECORD / ADMINISTRATOR REVIEW")
    label.runs[0].font.color.rgb = RGBColor.from_string("205779")
    label.runs[0].bold = True
    doc.add_heading(_safe(identity["business_name"]) + " · Technical evidence report", 0)
    _detail(doc, "Official website", site)
    _detail(doc, "Evidence version", result.get("report_version"))
    _detail(doc, "Evidence envelope SHA-256", _envelope_hash(result))
    doc.add_paragraph("Research companion to the business-facing report. These are archived observations and study records, not an approval to "
                      "publish, send, or implement changes. Observed provider text is reported as captured and is not independent factual verification.")
    doc.add_paragraph("This packet reproduces the original technical appendix and adds the available observation details. Private contact details, credentials, "
                      "and URL queries are removed. Original character offsets and snapshot hashes refer to the unredacted archive. Unrecorded provider "
                      "payloads and website content are not reconstructed.")

    doc.add_heading("Formal technical appendix", 1)
    _write_canonical_appendix(doc, result, template)

    query_map = {row.get("id"): text(row.get("text")) for row in rows(evidence.get("queries")) if text(row.get("id"))}
    visibility, depth, final = (_dict(evidence.get(k)) for k in ("visibility", "deep_study", "final_study"))
    exa_expanded, live = _dict(depth.get("expanded_discovery")), _dict(final.get("expanded_grounded"))
    for group in (exa_expanded, live):
        query_map.update({q["id"]: text(q.get("text")) for q in rows(group.get("queries")) if text(q.get("id"))})
    cohorts = [
        ("Original frozen observation cohort", rows(visibility.get("observations"))),
        ("Extended Exa placement cohort", rows(exa_expanded.get("observations"))),
        ("Extended OpenAI Responses API cohort", rows(live.get("observations"))),
        ("Earlier failed attempts kept for audit", rows(live.get("attempt_history"))),
    ]
    doc.add_heading("Observation and source register", 1)
    _protocol_notes(doc, [r for _, cohort in cohorts for r in cohort] + ([retry[0]] if retry else []))
    if query_map:
        doc.add_heading("Exact discovery questions and evidence keys", 2)
        qs = {q["id"]: q for q in rows(evidence.get("queries")) if text(q.get("id"))}
        _table(doc, ["Query ID", "Exact question", "Intent", "Source page IDs"],
               [[key, val, qs.get(key, {}).get("intent"), qs.get(key, {}).get("evidence_ids")]
                for key, val in query_map.items()])
    for title, cohort in cohorts:
        eligible = [row for row in cohort if row.get("platform_id") in {SEARCH_PLATFORM, GROUNDED_PLATFORM}]
        if eligible:
            doc.add_heading(title, 2)
            for row in eligible:
                _observation(doc, row, query_map.get(row.get("query_id"), ""))
    _source_packet(doc, evidence, live)

    doc.add_heading("Controlled evaluation record", 1)
    _trial(doc, "Original fixed-corpus paired experiment", _dict(evidence.get("controlled_intervention")))
    for trial in rows(depth.get("evaluations")):
        _trial(doc, "Follow-up matched evaluation", trial)
    _trial(doc, "Competitive matched evaluation", _dict(final.get("competitive_evaluation")))

    doc.add_heading("Provider and checkpoint accounting", 1)
    for title, group in (("Expanded Exa stage", exa_expanded), ("Expanded API stage", live), ("Depth-study budget", depth)):
        projection = _dict(group.get("budget_projection"))
        if projection:
            doc.add_heading(title, 3)
            _fields(doc, projection, tuple((key, key.replace("_", " ").capitalize()) for key in (
                "accounted_usd", "remaining_worst_case_hold_usd", "projected_max_usd", "configured_ceiling_usd",
                "minimum_ceiling_usd", "within_ceiling", "scope_fits", "authorized_new_grounded_calls",
                "extra_ceiling_for_one_grounded_query_usd", "extra_ceiling_for_two_grounded_queries_usd",
            )))
    routine = _dict(evidence.get("routine_study"))
    if routine:
        doc.add_heading("Automatic research scope and stopping point", 2)
        _fields(doc, routine, (("protocol", "Planning protocol"), ("status", "Execution status"),
                               ("scope", "Authorized scope"), ("tested_count", "Validated tests")))
        for section in (exa_expanded, live, _dict(depth.get("editorial"))):
            if section.get("reason"):
                doc.add_paragraph(str(section["reason"]))
        for note in depth.get("limitations") or []:
            doc.add_paragraph(str(note))
    _budget(doc, "Budget at the formal evidence checkpoint", _dict(evidence.get("provider_budget")))
    if retry:
        row, retry_stage, budget = retry
        doc.add_heading("Later archived diagnostic · not part of the formal report counts", 1)
        _detail(doc, "Diagnostic evidence version", supplement.get("report_version"))
        _detail(doc, "Diagnostic envelope SHA-256", _envelope_hash(supplement))
        _fields(doc, retry_stage, (("protocol", "Retry protocol"), ("plan_id", "Retry plan ID")))
        doc.add_paragraph("This linked attempt did not yield a validated measurement. The earlier failed observation and all reported results "
                          "are unchanged. Its budget snapshot is cumulative, not a separate amount to add.")
        _observation(doc, row, query_map.get(row.get("query_id"), ""))
        _budget(doc, "Budget after the archived retry", budget)
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(out)
    return out
