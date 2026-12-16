"""Fail-closed checks for the business report evidence contract.

These deterministic checks cannot certify the truth of a marketing claim or
replace an administrator's review of the exact DOCX. They reject missing,
unbound, inconsistent and obviously unusable data before that review.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import re
import unicodedata
from urllib.parse import urlsplit

SCHEMA = "geo-business-report/v2"
RENDERER = "geo-business-report-v2"
GROUNDED_PLATFORM = "openai_web_recommendations"
SEARCH_PLATFORM = "exa"
LEGACY_ISSUE = "This document predates the business evidence checks. Generate a new report from a versioned result."


def rows(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def text(value):
    return value.strip() if isinstance(value, str) else ""


def normalized(value):
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text(value)).casefold()))


def public_url(value):
    try:
        parts = urlsplit(text(value))
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
            return ""
        return parts._replace(fragment="").geturl().rstrip("/")
    except ValueError:
        return ""


def same_business_site(site, url):
    try:
        hosts = [urlsplit(public_url(value)).hostname for value in (site, url)]
        return bool(all(hosts) and hosts[0].removeprefix("www.") == hosts[1].removeprefix("www."))
    except (TypeError, ValueError):
        return False


def parsed_time(value):
    try:
        return datetime.fromisoformat(text(value).replace("Z", "+00:00")).utcoffset() is not None
    except ValueError:
        return False


def refs(item):
    values = item.get("evidence_ids")
    return {text(value) for value in values if text(value)} if isinstance(values, list) else set()


def report_evidence(result):
    value = result.get("report_evidence")
    return value if isinstance(value, dict) and value.get("schema_version") == SCHEMA else None


def page_copy(page):
    quotes = page.get("exact_quotes")
    excerpts = (quotes if isinstance(quotes, list) else []) + [page.get(key) for key in ("text", "excerpt")]
    return " ".join(text(value) for value in excerpts if text(value))


def page_index(evidence, site):
    return {
        text(item.get("id")): item
        for item in rows(evidence.get("pages"))
        if text(item.get("id")) and same_business_site(site, item.get("url"))
        and page_copy(item)
    }


def pending_confirmation(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, list):
        return any(pending_confirmation(v) for v in value)
    return normalized(value) not in {"", "none", "not required", "not needed", "no", "n a"}


def copy_is_evidence_bound(edit, supporting_pages):
    quoted = normalized(edit.get("original_quote"))
    source = " ".join(normalized(page_copy(page)) for page in supporting_pages)
    if quoted and quoted not in source:
        return False
    copy = normalized(edit.get("proposed_copy"))
    if not copy or copy == quoted:
        return False
    # Numeric claims in replacement copy must already be in the captured
    # excerpts. This is conservative; it is not general claim verification.
    return set(re.findall(r"\d[\w.]*", copy)) <= set(re.findall(r"\d[\w.]*", source))


def _grounded_answer_valid(obs, site):
    if (obs.get("measurement_type") != "web_grounded_recommendation"
            or obs.get("protocol")!="openai-grounded-discovery/v1" or obs.get("web_tool_calls")!=1
            or not text(obs.get("provider_response_id")) or not text(obs.get("model"))):
        return False
    annotations = rows(obs.get("citation_evidence"))
    annotation_urls = {text(item.get("id")): public_url(item.get("url")) for item in annotations}
    if (not annotation_urls or len(annotation_urls)!=len(annotations) or "" in annotation_urls
            or "" in annotation_urls.values()):
        return False
    cited = obs.get("cited_urls")
    if (not isinstance(cited,list) or {public_url(url) for url in cited} != set(annotation_urls.values())
            or type(obs.get("citations")) is not int or obs["citations"]!=len(set(annotation_urls.values()))):
        return False
    entries = rows(obs.get("recommendation_entries"))
    if type(obs.get("recommendations")) is not int or obs["recommendations"] != len(entries):
        return False
    positions = set()
    target_positions = []
    for entry in entries:
        position = entry.get("position")
        if (type(position) is not int or position < 1 or position in positions or not text(entry.get("name"))
                or (entry.get("is_target") is not None and type(entry["is_target"]) is not bool)):
            return False
        positions.add(position)
        urls = entry.get("citation_urls")
        if not isinstance(urls,list) or not refs(entry) <= annotation_urls.keys():
            return False
        links = {public_url(url) for url in urls}
        if links != {annotation_urls[key] for key in refs(entry)}:
            return False
        if entry.get("is_target") is True:
            if not any(same_business_site(site,url) for url in links):
                return False
            target_positions.append(position)
    appeared, recommended = obs.get("target_appeared"), obs.get("target_recommended")
    mentions = obs.get("mentions")
    if not all(value is None or type(value) is bool for value in (appeared,recommended)):
        return False
    if mentions is not None and (type(mentions) is not int or mentions < 0):
        return False
    if (appeared is True or target_positions or (mentions or 0)>0) and not any(
            same_business_site(site,url) for url in annotation_urls.values()):
        return False
    if len(target_positions)>1:
        return appeared is None and recommended is None and obs.get("target_position") is None and mentions is None
    if target_positions and (recommended is not True or appeared is not True):
        return False
    if not target_positions and recommended is True:
        return False
    return obs.get("target_position") == (min(target_positions) if target_positions else None)


def observed_competitor(item, observations, site):
    """Return the one grounded observation which supports the comparison."""
    url = public_url(item.get("url"))
    if not url or same_business_site(site,url) or item.get("observed") is not True:
        return None
    for obs in observations:
        platform = obs["platform_id"]
        if obs["query_id"]!=item.get("query_id") or item.get("platform_id",SEARCH_PLATFORM)!=platform:
            continue
        if platform==SEARCH_PLATFORM and any(not row["is_target"] and row["rank"]==item.get("position")
                and public_url(row["url"])==url and row["source_id"] in refs(item)
                for row in rows(obs.get("results"))):
            return platform
        if platform==GROUNDED_PLATFORM:
            annotations = {row["id"]:public_url(row["url"]) for row in rows(obs.get("citation_evidence"))}
            compared = refs(item)
            if compared and compared <= annotations.keys() and any(
                    row.get("is_target") is False and row.get("position")==item.get("position")
                    and normalized(row.get("name"))==normalized(item.get("name"))
                    and compared <= refs(row)
                    and any(same_business_site(url,annotations[key]) for key in compared)
                    for row in rows(obs.get("recommendation_entries"))):
                return platform
    return None


def supported_observations(evidence, site, query_ids):
    visibility = evidence.get("visibility")
    visibility = visibility if isinstance(visibility, dict) else {}
    platforms = {
        text(item.get("id")): item for item in rows(visibility.get("platforms"))
        if (text(item.get("id")),item.get("measurement_type")) in {
            (SEARCH_PLATFORM,"search_result_placement"),(GROUNDED_PLATFORM,"web_grounded_recommendation")}
        and item.get("status") in {"MEASURED", "PARTIAL"}
    }
    valid = []
    seen = set()
    for obs in rows(visibility.get("observations")):
        platform, query = text(obs.get("platform_id")), text(obs.get("query_id"))
        key = (platform, query)
        if (key in seen or platform not in platforms or query not in query_ids
                or obs.get("status") != "MEASURED" or not parsed_time(obs.get("measured_at"))
                or not text(obs.get("source_id"))):
            continue
        if platform == GROUNDED_PLATFORM:
            if _grounded_answer_valid(obs,site):
                seen.add(key)
                valid.append(obs)
            continue
        found = rows(obs.get("results"))
        top = obs.get("top_k")
        if type(top) is not int or not 1 <= top <= 100:
            continue
        if any(type(row.get("rank")) is not int or not 1 <= row["rank"] <= top
               or not text(row.get("source_id")) or not public_url(row.get("url"))
               or type(row.get("is_target")) is not bool
               or (row["is_target"] and not same_business_site(site, row["url"]))
               for row in found):
            continue
        if len(found) != len({row["rank"] for row in found}):
            continue
        target_ranks = [row["rank"] for row in found if row["is_target"]]
        position = min(target_ranks) if target_ranks else None
        if type(obs.get("target_appeared")) is not bool or obs["target_appeared"] != bool(target_ranks):
            continue
        if obs.get("target_position") != position or (position is not None and type(obs["target_position"]) is not int):
            continue
        # Search retrieval cannot establish answer mentions, recommendations
        # or citations. Null is distinct from a measured zero.
        if (any(obs.get(field) is not None for field in ("mentions", "recommendations", "citations"))
                or obs.get("cited_urls") not in (None, [])):
            continue
        seen.add(key)
        valid.append(obs)
    return valid


def _semantically_validated(value):
    return isinstance(value,dict) and value.get("method")=="evidence_bound_llm" and value.get("status")=="VALIDATED"


def _competitor_page_matches(item, candidates, observations, target_site):
    name=normalized(item.get("competitor_name"))
    references={text(value) for value in item["provider_evidence_ids"] if text(value)} if isinstance(item.get("provider_evidence_ids"),list) else set()
    if (item.get("status")!="VERIFIED" or not text(item.get("id")) or not name or not references
            or not public_url(item.get("url")) or not text(item.get("excerpt")) or not parsed_time(item.get("captured_at"))
            or not re.fullmatch(r"[a-fA-F0-9]{64}",text(item.get("content_sha256")))):
        return False
    return any(item.get("query_id")==candidate.get("query_id") and name==normalized(candidate.get("name"))
               and same_business_site(item["url"],candidate.get("url"))
               and references <= refs(candidate)
               and observed_competitor(candidate,observations,target_site)
               for candidate in candidates)


def assess_report(result, *, expected_website=None, expected_business=None, require_grounded=False):
    evidence = report_evidence(result)
    if evidence is None:
        return (LEGACY_ISSUE,)
    issues = []
    v3=result.get("report_version")=="business-v3"
    identity = evidence.get("identity")
    identity = identity if isinstance(identity, dict) else {}
    site, name = text(identity.get("website")), text(identity.get("business_name"))
    page_by_id = page_index(evidence, site)
    checked_pages = {
        key: page for key, page in page_by_id.items()
        if re.fullmatch(r"[a-fA-F0-9]{64}", text(page.get("content_sha256")))
    }
    if (identity.get("status") != "VERIFIED" or not public_url(site)
            or not name or not text(identity.get("location")) or not refs(identity)
            or not refs(identity) <= checked_pages.keys()
            or (expected_website and not same_business_site(expected_website, site))
            or (expected_business and normalized(name) != normalized(expected_business))):
        issues.append("Verify the business name, location and official website against first-party evidence and the invitation.")
    page_urls = {public_url(page["url"]) for page in checked_pages.values()}
    if len(page_urls) < 2 or len(page_by_id) != len(rows(evidence.get("pages"))):
        issues.append("Provide at least two distinct relevant first-party pages with captured text and evidence fingerprints.")

    queries = {}
    query_names = set()
    target_brand = f" {normalized(name)} "
    for item in rows(evidence.get("queries")):
        ident, phrase = text(item.get("id")), normalized(item.get("text"))
        if (ident and phrase and target_brand not in f" {phrase} " and len(phrase.split()) >= 4
                and text(item.get("category")) and text(item.get("intent"))
                and refs(item) and refs(item) <= checked_pages.keys()
                and ident not in queries and phrase not in query_names):
            queries[ident] = item
            query_names.add(phrase)
    if (len(queries) < 3 or len(queries) != len(rows(evidence.get("queries")))
            or len({(normalized(query.get("category")), normalized(query.get("intent")))
                   for query in queries.values()}) < 2):
        issues.append("Use at least three distinct, non-branded discovery queries across two evidence-based consumer intents.")

    observations = supported_observations(evidence, site, queries.keys())
    measured_queries = defaultdict(set)
    for obs in observations:
        if type(obs.get("target_appeared")) is bool:
            measured_queries[obs["platform_id"]].add(obs["query_id"])
    if not any(len(covered) >= 3 for covered in measured_queries.values()):
        issues.append("Capture actual, dated search observations or verified API answers for at least three discovery queries on one supported platform.")
    if (require_grounded or v3) and len(measured_queries[GROUNDED_PLATFORM])<3:
        issues.append("Capture three web-grounded API answers with resolved target identity. Exa web placement alone does not measure recommendation visibility.")
    visibility = evidence.get("visibility")
    visibility = visibility if isinstance(visibility, dict) else {}
    platforms = rows(visibility.get("platforms"))
    unsupported_labels = " ".join(normalized(item.get("label")) for item in platforms
                                  if item.get("status") == "UNAVAILABLE" and text(item.get("reason")))
    if not all(label in unsupported_labels for label in ("chatgpt", "gemini", "google")):
        issues.append("Explicitly identify and explain unavailable ChatGPT, Gemini and Google measurements.")

    if not any(text(item.get("content_excerpt")) and observed_competitor(item,observations,site)
               for item in rows(evidence.get("competitors"))):
        issues.append("Identify at least one genuine same-query competitor with a grounded excerpt tied to the recorded observations.")

    competitor_page_ids=set()
    if v3:
        understanding=evidence.get("business_understanding")
        facts=rows(understanding.get("facts")) if isinstance(understanding,dict) else []
        witnessed_facts=set()
        fact_kinds=set()
        for fact in facts:
            support=refs(fact)
            quote=normalized(fact.get("quote"))
            if (text(fact.get("id")) and text(fact.get("value")) and normalized(fact.get("kind"))
                    and support and support <= checked_pages.keys() and quote
                    and any(quote in normalized(page_copy(checked_pages[key])) for key in support)):
                witnessed_facts.add(fact["id"])
                fact_kinds.add(normalized(fact["kind"]))
        if not _semantically_validated(understanding) or len(witnessed_facts)<3 or len(fact_kinds)<2:
            issues.append("Complete evidence-bound business understanding with at least three verified facts across two kinds.")
        if not _semantically_validated(evidence.get("semantic_analysis")):
            issues.append("Complete validated evidence-grounded analysis. Deterministic placeholders are not a completed analysis.")
        competitor_page_ids={item["id"] for item in rows(evidence.get("competitor_evidence"))
            if _competitor_page_matches(item,rows(evidence.get("competitors")),observations,site)}
        if not competitor_page_ids:
            issues.append("Capture first-party competitor content linked to an actual discovery result or answer citation.")
        progress=evidence.get("research_progress")
        budget=evidence.get("provider_budget")
        if ((isinstance(progress,dict) and progress.get("unsettled_provider"))
                or (isinstance(budget,dict) and budget.get("unresolved_provider_usage"))):
            issues.append("Reconcile the unresolved provider request from its saved checkpoint before approval.")

    findings = set()
    uses_competitor_page=False
    for item in rows(evidence.get("findings")):
        page_url = public_url(item.get("page_url"))
        support = refs(item)
        if (page_url in page_urls and text(item.get("section")) and text(item.get("observation"))
                and support and support <= checked_pages.keys()
                and any(public_url(checked_pages[key]["url"]) == page_url for key in support)):
            findings.add((page_url, normalized(item["section"])))
            refs_for_comparison=item.get("competitor_evidence_ids")
            if isinstance(refs_for_comparison,list):
                uses_competitor_page |= bool({text(key) for key in refs_for_comparison} & competitor_page_ids)
    if v3 and competitor_page_ids and not uses_competitor_page:
        issues.append("Ground at least one substantive finding in independently verified competitor page evidence.")
    edits = set()
    observed_by_id={text(obs.get("source_id")):obs["query_id"] for obs in observations}
    for item in rows(evidence.get("recommendations")):
        page_url = public_url(item.get("page_url"))
        support = refs(item)
        needed = ("section", "problem", "proposed_copy", "rationale", "priority", "effort", "validation")
        if ((page_url, normalized(item.get("section"))) not in findings or any(not text(item.get(key)) for key in needed)
                or not support or not support <= checked_pages.keys() or pending_confirmation(item.get("owner_confirmation"))):
            continue
        if v3:
            related_queries = {text(value) for value in item.get("related_query_ids",[])
                               if text(value)} if isinstance(item.get("related_query_ids"),list) else set()
            related_observations = {text(value) for value in item.get("related_observation_ids",[])
                                    if text(value)} if isinstance(item.get("related_observation_ids"),list) else set()
            if (item.get("method")!="evidence_bound_llm" or not text(item.get("placement"))
                    or not text(item.get("implementation")) or len(normalized(item.get("proposed_copy")).split())<30
                    or not related_queries or not related_queries <= queries.keys()
                    or not related_observations or not related_observations <= observed_by_id.keys()
                    or not any(observed_by_id[key] in related_queries for key in related_observations)):
                continue
        pages = [checked_pages[key] for key in support]
        if any(public_url(page["url"]) == page_url for page in pages) and copy_is_evidence_bound(item, pages):
            edits.add(page_url)
    if len(edits) < 2:
        issues.append("Provide copy-ready edits on at least two pages, tied to specific evidenced findings, without unconfirmed facts.")
    limitations = evidence.get("limitations")
    if not isinstance(limitations, list) or not any(text(item) for item in limitations):
        issues.append("Document the measurement limits, evidence gaps and interpretation cautions.")
    return tuple(issues)
