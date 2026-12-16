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


def supported_observations(evidence, site, query_ids):
    visibility = evidence.get("visibility")
    visibility = visibility if isinstance(visibility, dict) else {}
    platforms = {
        text(item.get("id")): item for item in rows(visibility.get("platforms"))
        if normalized(item.get("id")) == "exa"
        and item.get("measurement_type") == "search_result_placement"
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


def assess_report(result, *, expected_website=None, expected_business=None):
    evidence = report_evidence(result)
    if evidence is None:
        return (LEGACY_ISSUE,)
    issues = []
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
    search_sources = {}
    for obs in observations:
        measured_queries[obs["platform_id"]].add(obs["query_id"])
        for found in rows(obs.get("results")):
            search_sources[obs["query_id"], found["source_id"]] = found
    if not any(len(covered) >= 3 for covered in measured_queries.values()):
        issues.append("Capture actual, dated search observations for at least three discovery queries on one supported platform.")
    visibility = evidence.get("visibility")
    visibility = visibility if isinstance(visibility, dict) else {}
    platforms = rows(visibility.get("platforms"))
    unsupported_labels = " ".join(normalized(item.get("label")) for item in platforms
                                  if item.get("status") == "UNAVAILABLE" and text(item.get("reason")))
    if not all(label in unsupported_labels for label in ("chatgpt", "gemini", "google")):
        issues.append("Explicitly identify and explain unavailable ChatGPT, Gemini and Google measurements.")

    competitor = False
    for item in rows(evidence.get("competitors")):
        competitor_url = public_url(item.get("url"))
        query = text(item.get("query_id"))
        if (competitor_url and not same_business_site(site, competitor_url) and text(item.get("name"))
                and item.get("observed") is True and text(item.get("content_excerpt")) and any(
                    (found := search_sources.get((query, key))) and not found["is_target"]
                    and public_url(found["url"]) == competitor_url and found["rank"] == item.get("position")
                    for key in refs(item)
                )):
            competitor = True
    if not competitor:
        issues.append("Identify at least one genuine same-query competitor with a public content excerpt tied to the recorded observations.")

    findings = set()
    for item in rows(evidence.get("findings")):
        page_url = public_url(item.get("page_url"))
        support = refs(item)
        if (page_url in page_urls and text(item.get("section")) and text(item.get("observation"))
                and support and support <= checked_pages.keys()
                and any(public_url(checked_pages[key]["url"]) == page_url for key in support)):
            findings.add((page_url, normalized(item["section"])))
    edits = set()
    for item in rows(evidence.get("recommendations")):
        page_url = public_url(item.get("page_url"))
        support = refs(item)
        needed = ("section", "problem", "proposed_copy", "rationale", "priority", "effort", "validation")
        if ((page_url, normalized(item.get("section"))) not in findings or any(not text(item.get(key)) for key in needed)
                or not support or not support <= checked_pages.keys() or pending_confirmation(item.get("owner_confirmation"))):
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
