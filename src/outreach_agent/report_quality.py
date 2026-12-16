"""Fail-closed checks for the business report evidence contract.

These deterministic checks cannot certify the truth of a marketing claim or
replace an administrator's review of the exact DOCX. They reject missing,
unbound, inconsistent and obviously unusable data before that review.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from hashlib import sha256
from math import isclose, isfinite
import re
import unicodedata
from urllib.parse import urlsplit

SCHEMA = "geo-business-report/v2"
EXPERIMENT_V1 = "business-v3-experiment-v1"
EXPERIMENT_V2 = "business-v3-experiment-v2"
EXPERIMENT_VERSION = "business-v3-experiment-v3"
EXPERIMENT_REFINEMENT_VERSION = "business-v3-experiment-v4"
EXPERIMENT_DEPTH_VERSION = "business-v3-experiment-v5"
EXPERIMENT_SOURCE_VERSION = "business-v3-experiment-v6"
EXPERIMENT_LOCKED_VERSION = "business-v3-experiment-v7"
EXPERIMENT_FINAL_VERSION = "business-v3-experiment-v8"
EXPERIMENT_GROUNDED_RETRY_VERSION = "business-v3-experiment-v9"
ROUTINE_VERSION = "business-v3-routine-v1"
EXPERIMENT_VERSIONS = (EXPERIMENT_V1, EXPERIMENT_V2, EXPERIMENT_VERSION, EXPERIMENT_REFINEMENT_VERSION,
EXPERIMENT_SOURCE_VERSION, EXPERIMENT_LOCKED_VERSION, EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION, ROUTINE_VERSION)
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


# Never surface historical AI ranking assertions as narrative facts. The
# renderer instead cites re-adjudicated observation rows for these statements.
_RANK = r"(?:#\s*\d+|(?:no\.?|number|position|rank|result|spot)\s*#?\s*\d+|\d+(?:st|nd|rd|th)|first|second|third|fourth|fifth|top[ -]?\d+)"
_DISCOVERY_ASSERTION = re.compile(
    rf"(?:\b(?:rank(?:ed|s|ing)?|recommend(?:ed|s|ation)?|"
    rf"appear(?:ed|s|ance)?|plac(?:ed|es|ement)|list(?:ed|s|ing)?|"
    rf"position(?:ed)?|cited|feature[ds]|mention(?:ed|s)?|"
    rf"result|option|choice)\b[^.!?;\n]{{0,64}}{_RANK}|"
    rf"{_RANK}[^.!?;\n]{{0,44}}\b(?:rank(?:ed|ing)?|recommend(?:ation|ed)?|"
    rf"result|option|choice|position|mention|cite|citation|answer|listing|pick)\b|"
    rf"\b(?:recommended|ranked|placed|listed|featured)\s+(?:in|among)\s+(?:the\s+)?top\b|"
    rf"\b(?:was(?:n't|\s+not)?|is(?:n't|\s+not)?|were(?:n't|\s+not)?|"
    rf"did(?:n't|\s+not)|does(?:n't|\s+not)|never|not)\s+"
    rf"(?:appear|shown|found|ranked|recommended|listed|mentioned|cited|surfaced)\b|"
    rf"\b(?:ai|openai|chatgpt|gemini|google|exa|answer|"
    rf"the\s+results|the\s+sample)\b[^.!?;\n]{{0,50}}"
    rf"\b(?:recommended|ranked|omitted|cited|placed|surfaced|excluded|mentioned)\b|"
    rf"\b(?:appeared|ranked|recommended|listed|mentioned|cited)\b[^.!?;\n]{{0,25}}"
    rf"\b(?:\d+\s*(?:of|out\s+of)\s*\d+|\d+\s*%)|"
    rf"\b(?:gained|lost|rose|fell|increased|decreased|improved|boosted)\b"
    rf"[^.!?;\n]{{0,40}}\b(?:ranking|visibility|recommendations|citations|pawc)\b)",
    re.IGNORECASE,
)
_NARRATIVE_BOUNDARY = re.compile(r"(?<=[.!?;])\s+|[\r\n]+")


def website_narrative(value):
    """Keep descriptive prose, not unverified rank/visibility assertions.

    This deliberately excludes measurement-like prose even when a supported
    observation is available. Its citation, scope, and entity adjudication
    come from the structured row, never free text from an older run.
    """
    fragments = [part.strip() for part in _NARRATIVE_BOUNDARY.split(text(value)) if part.strip()]
    # Check the full clause too, catching rank claims that use 'No. 2'.
    if not _DISCOVERY_ASSERTION.search(text(value)):
        return text(value), False
    suppressed = set()
    for index, fragment in enumerate(fragments):
        if _DISCOVERY_ASSERTION.search(fragment):
            suppressed.add(index)
        if index+1<len(fragments) and fragment.lower().endswith("no.") and re.match(r"^\d", fragments[index+1]):
            if _DISCOVERY_ASSERTION.search(fragment+" "+fragments[index+1]):
                suppressed.update((index,index+1))
    if not suppressed:  # An assertion spans an unexpected boundary.
        return "", True
    return " ".join(fragment for index,fragment in enumerate(fragments) if index not in suppressed), True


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


def fingerprint(value):
    return bool(re.fullmatch(r"[a-fA-F0-9]{64}",text(value)))


_ADDRESS_ALIASES = {
    "rd": "road", "st": "street", "ave": "avenue", "blvd": "boulevard",
    "dr": "drive", "ln": "lane", "ct": "court", "cir": "circle",
    "pl": "place", "pkwy": "parkway", "hwy": "highway", "trl": "trail",
}
_US_STATES = dict(item.split(":", 1) for item in (
    "al:alabama|ak:alaska|az:arizona|ar:arkansas|ca:california|co:colorado|ct:connecticut|de:delaware|dc:district of columbia|"
    "fl:florida|ga:georgia|hi:hawaii|id:idaho|il:illinois|in:indiana|ia:iowa|ks:kansas|ky:kentucky|la:louisiana|"
    "me:maine|md:maryland|ma:massachusetts|mi:michigan|mn:minnesota|ms:mississippi|mo:missouri|mt:montana|"
    "ne:nebraska|nv:nevada|nh:new hampshire|nj:new jersey|nm:new mexico|ny:new york|nc:north carolina|"
    "nd:north dakota|oh:ohio|ok:oklahoma|or:oregon|pa:pennsylvania|ri:rhode island|sc:south carolina|sd:south dakota|"
    "tn:tennessee|tx:texas|ut:utah|vt:vermont|va:virginia|wa:washington|wv:west virginia|wi:wisconsin|wy:wyoming"
).split("|"))


def _location_key(value):
    return " ".join(_ADDRESS_ALIASES.get(word, _US_STATES.get(word, word)) for word in normalized(value).split())


def _entity_heading(value, target):
    """Exclude roundup/mention headlines; allow ordinary entity descriptors."""
    first = re.split(r"\s+[|—–]\s+|\s+[-:]\s+", str(value or ""), maxsplit=1)[0].rstrip(":")
    page, name = (normalized(item).removeprefix("the ") for item in (first, target))
    if not name:
        return False
    if page == name:
        return True
    suffix = page.removeprefix(name + " ") if page.startswith(name + " ") else ""
    return suffix in {"bed and breakfast", "bed breakfast", "lodging", "inn", "hotel",
                      "restaurant", "destination listing", "official website"}


def _citation_locator(value):
    return public_url(value).split("?",1)[0].rstrip("/")


def _exa_listing_identity(item, obs, links, identity, search, *, cached=False):
    """Only re-use a verified same-query placement row and its exact listing excerpt."""
    if (not search or search.get("query_id") != obs.get("query_id")
            or not search.get("provider_request_id") or search["provider_request_id"] != item.get("exa_request_id")
            or search["source_id"] != item.get("exa_observation_id")
            or (not cached and search["measured_at"] != item.get("captured_at"))
            or item.get("official_website") is not None):
        return False
    listing = _citation_locator(item.get("url"))
    if not listing.startswith("https://") or listing not in {_citation_locator(url) for url in links}:
        return False
    candidates = [candidate for candidate in rows(search.get("results"))
                  if _citation_locator(candidate.get("url")) == listing]
    if len(candidates) != 1:
        return False
    matched = candidates[0]
    if cached:
        # A dated cache capture corroborates identity, not a new recommendation.
        snapshot = text(item.get("snapshot_record_id"))
        if (item.get("content_scope") != "EXA_CONTENTS_CACHE_ONLY"
                or not re.fullmatch(r"outreach-entity-snapshot:[0-9a-f]{32}",snapshot)
                or item.get("id") != snapshot.replace("entity-snapshot", "entity-proof")
                or not text(item.get("contents_request_id"))
                or item["contents_request_id"] == search["provider_request_id"]
                or not _entity_heading(matched.get("title"), identity.get("business_name"))):
            return False
    excerpt = text(item.get("excerpt") if cached else matched.get("snippet"))
    witness = text(item.get("address_evidence"))
    locality = normalized(str(identity.get("location") or "").split(",")[0])
    address = _location_key(identity.get("address"))
    # Allow recognized postal aliases, not missing or approximate address data.
    return bool(excerpt and witness and witness in excerpt
                and re.match(r"^\d+\b", address) and re.search(r"\b\d{5}(?: \d{4})?\b", address)
                and address == _location_key(witness) == _location_key(item.get("observed_address"))
                and locality == normalized(item.get("observed_locality"))
                and locality and f" {locality} " in f" {normalized(witness)} "
                and not matched["is_target"] and matched.get("source_id") == item.get("exa_result_id")
                and (cached or matched.get("title") == item.get("name_evidence"))
                and _entity_heading(item.get("name_evidence"), identity.get("business_name"))
                and sha256(excerpt.encode()).hexdigest() == item.get("excerpt_sha256" if cached else "content_sha256"))


def _corroborated_target(obs, entry, links, identity, site, search=None):
    resolution=entry.get("identity_resolution")
    if not isinstance(resolution,dict) or resolution.get("basis")!="CORROBORATED_THIRD_PARTY_ENTITY":
        return False
    sources=refs(resolution)
    business=normalized(identity.get("business_name")).removeprefix("the ")
    source_id=text(obs.get("source_observation_id")) or text(obs.get("source_id"))
    indexed={text(item.get("id")):item for item in rows(obs.get("identity_evidence"))}
    if (not sources or not sources <= indexed.keys() or not source_id or not business
            or normalized(entry.get("name")).removeprefix("the ")!=business):
        return False
    annotations = {item.get("id"): item.get("url") for item in rows(obs.get("citation_evidence"))}
    for key in sources:
        item=indexed[key]
        website=item.get("official_website")
        address=_location_key(item.get("observed_address"))
        expected_address=_location_key(identity.get("address"))
        if (text(item.get("source_observation_id"))!=source_id
                or text(item.get("citation_id")) not in refs(entry)
                or _citation_locator(item.get("url")) != _citation_locator(annotations.get(item.get("citation_id")))
                or business not in normalized(item.get("name_evidence"))
                or normalized(item.get("observed_name")).removeprefix("the ")!=business
                or not fingerprint(item.get("content_sha256")) or not parsed_time(item.get("captured_at"))):
            continue
        if item.get("verification")=="CACHED_EXA_EXACT_LISTING_NAME_FULL_ADDRESS_LOCALITY":
            if _exa_listing_identity(item, obs, links, identity, search, cached=True):
                return True
        elif item.get("verification")=="ARCHIVED_EXA_EXACT_LISTING_NAME_FULL_ADDRESS_LOCALITY":
            if _exa_listing_identity(item, obs, links, identity, search):
                return True
        elif (item.get("verification")=="INDEPENDENT_NAME_FULL_ADDRESS_LOCALITY_OFFICIAL_LINK"
                and any(_citation_locator(item.get("url"))==_citation_locator(url) for url in links)
                and text(item.get("observed_locality")) and address
                and same_business_site(site,website) and address==expected_address):
            return True
    return False


def _grounded_answer_valid(obs, site, identity, *, experimental=False, search=None):
    if (obs.get("measurement_type") != "web_grounded_recommendation"
            or obs.get("protocol")!="openai-grounded-discovery/v1"
            or type(obs.get("web_tool_calls")) is not int
            or obs.get("web_tool_calls") not in ({1,2} if experimental else {1})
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
    corroborated_target = False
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
            direct=any(same_business_site(site,url) for url in links)
            corroborated=experimental and _corroborated_target(obs,entry,links,identity,site,search)
            if not direct and not corroborated:
                return False
            if experimental and not normalized(entry["name"]).removeprefix("the ")==normalized(
                    identity.get("business_name")).removeprefix("the "):
                return False
            corroborated_target |= corroborated
            target_positions.append(position)
    appeared, recommended = obs.get("target_appeared"), obs.get("target_recommended")
    mentions = obs.get("mentions")
    if not all(value is None or type(value) is bool for value in (appeared,recommended)):
        return False
    if mentions is not None and (type(mentions) is not int or mentions < 0):
        return False
    if (appeared is True or target_positions or (mentions or 0)>0) and not any(
            same_business_site(site,url) for url in annotation_urls.values()) and not corroborated_target:
        return False
    if experimental:
        resolution=obs.get("target_resolution")
        expected="VERIFIED_PRESENT" if appeared is True else "VERIFIED_ABSENT" if appeared is False else "UNRESOLVED"
        if resolution!=expected or (expected=="UNRESOLVED" and recommended is not None):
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


def supported_observations(evidence, site, query_ids, *, experimental=False):
    visibility = evidence.get("visibility")
    visibility = visibility if isinstance(visibility, dict) else {}
    platforms = {
        text(item.get("id")): item for item in rows(visibility.get("platforms"))
        if (text(item.get("id")),item.get("measurement_type")) in {
            (SEARCH_PLATFORM,"search_result_placement"),(GROUNDED_PLATFORM,"web_grounded_recommendation")}
        and item.get("status") in {"MEASURED", "PARTIAL"}
    }
    identity=evidence.get("identity")
    identity=identity if isinstance(identity,dict) else {}
    valid = []
    seen = set()
    saved = rows(visibility.get("observations"))
    for obs in sorted(saved, key=lambda item: item.get("platform_id") != SEARCH_PLATFORM):
        platform, query = text(obs.get("platform_id")), text(obs.get("query_id"))
        key = (platform, query)
        if (key in seen or platform not in platforms or query not in query_ids
                or obs.get("status") != "MEASURED" or not parsed_time(obs.get("measured_at"))
                or not text(obs.get("source_id"))):
            continue
        if platform == GROUNDED_PLATFORM:
            search = next((item for item in valid if item["platform_id"] == SEARCH_PLATFORM
                           and item["query_id"] == query), None)
            if _grounded_answer_valid(obs,site,identity,experimental=experimental,search=search):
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
    # Preserve persisted rendering order even though Exa is validated first.
    return [obs for obs in saved if any(obs is item for item in valid)]


def controlled_evidence(evidence, site):
    """Accept the Engine certificate only if actual paired records and their bindings agree."""
    experiment=evidence.get("controlled_intervention")
    if (not isinstance(experiment,dict) or experiment.get("status")!="COMPLETE"
            or experiment.get("protocol")!="outreach-controlled-intervention/v1"
            or experiment.get("environment")!="controlled_fixed_document_context"
            or not (text(experiment.get("experiment_id")) or type(experiment.get("experiment_id")) is int
                    and experiment["experiment_id"]>0) or not text(experiment.get("model"))
            or not isinstance(experiment.get("settings"),dict) or not experiment["settings"]
            or not all(fingerprint(experiment.get(key)) for key in (
                "plan_sha256","original_sha256","treatment_sha256","proposed_copy_sha256"))
            or experiment["original_sha256"]==experiment["treatment_sha256"]
            or not same_business_site(site,experiment.get("target_url"))):
        return None
    query=next((item for item in rows(evidence.get("queries"))
                if item.get("id")==experiment.get("query_id") and text(item.get("text"))==text(experiment.get("query_text"))),None)
    edit=next((item for item in rows(evidence.get("recommendations"))
                if item.get("id")==experiment.get("recommendation_id") and public_url(item.get("page_url"))==public_url(
                    experiment.get("target_url")) and isinstance(item.get("proposed_copy"),str)
                and sha256(item["proposed_copy"].encode()).hexdigest()==experiment["proposed_copy_sha256"]),None)
    if not query or not edit:
        return None
    reference_rows=rows(experiment.get("references"))
    if (not reference_rows or len({text(row.get("evidence_id")) for row in reference_rows})!=len(reference_rows)
            or any(not text(row.get("evidence_id")) or not public_url(row.get("url"))
                   or not fingerprint(row.get("content_sha256")) or not parsed_time(row.get("captured_at"))
                   for row in reference_rows)
            or not any(public_url(page.get("url"))==public_url(experiment["target_url"])
                       and fingerprint(page.get("content_sha256")) for page in rows(evidence.get("pages")))):
        return None
    samples=rows(experiment.get("samples"))
    pairs={};response_ids=set()
    for sample in samples:
        condition,index=text(sample.get("condition")),sample.get("pair_index")
        if type(index) is not int or index not in (1,2) or condition not in ("original","treatment"):
            return None
        key=(condition,index)
        identifier=text(sample.get("provider_response_id"))
        if (key in pairs or not identifier or identifier in response_ids
                or not text(sample.get("answer")) or not parsed_time(sample.get("captured_at"))
                or type(sample.get("citation_count")) is not int or sample["citation_count"] != sum(
                    int(index)==1 for index in re.findall(r"\[(\d{1,2})\]",sample["answer"]))
                or any(type(sample.get(metric)) not in (int,float) or not isfinite(sample[metric])
                       or not 0<=sample[metric]<=1 for metric in ("pawc","visibility_score"))
                or not isclose(sample["pawc"],sample["visibility_score"],abs_tol=1e-6)):
            return None
        pairs[key]=sample
        response_ids.add(identifier)
    if len(pairs)!=4:
        return None
    delta_rows=rows(experiment.get("paired_deltas"))
    deltas={item["pair_index"]:item for item in delta_rows if type(item.get("pair_index")) is int}
    if len(delta_rows)!=2 or set(deltas)!={1,2}:
        return None
    for index in (1,2):
        for metric in ("citation_count","pawc","visibility_score"):
            value=deltas[index].get(metric)
            expected=pairs["treatment",index][metric]-pairs["original",index][metric]
            if type(value) not in (int,float) or not isfinite(value) or not isclose(value,expected,abs_tol=1e-6):
                return None
    return experiment


DEPTH_PROTOCOL = "bounded-geo-depth/v1"
SOURCE_PROTOCOL = "bounded-geo-source-only/v1"
SOURCE_METRICS = ("target_source_cited","fact_quote_support","required_fact_coverage")
DEPTH_METRICS = ("target_listed","target_position","target_reciprocal_rank","target_source_cited",
                 "fact_quote_support","required_fact_coverage")


def depth_discovery(evidence, site):
    """An expanded retrieval row never replaces a previously measured baseline row."""
    depth=evidence.get("deep_study")
    extra=depth.get("expanded_discovery") if isinstance(depth,dict) else None
    if not isinstance(extra,dict) or extra.get("protocol")!=DEPTH_PROTOCOL or extra.get("platform_id")!=SEARCH_PLATFORM:
        return (), ()
    queries={q["id"]:q for q in rows(evidence.get("queries")) if text(q.get("id"))}
    sampled={r.get("query_id") for r in rows((evidence.get("visibility") or {}).get("observations"))
             if r.get("platform_id")==SEARCH_PLATFORM and r.get("status")=="MEASURED"}
    accepted=[]
    for row in rows(extra.get("queries"))[:2]:
        key=row.get("id")
        if (key in queries and key not in sampled and row.get("text")==queries[key].get("text")
                and row.get("intent")==queries[key].get("intent") and row not in accepted):
            accepted.append(row)
    visibility=evidence.get("visibility") or {}
    return accepted,supported_observations({**evidence,"visibility":{**visibility,"observations":[
        r for r in rows(extra.get("observations")) if r.get("platform_id")==SEARCH_PLATFORM]}},
        site,{row["id"] for row in accepted},experimental=True)


def depth_evaluation(evaluation, evidence, site):
    """Only promote a complete evaluation that is bound to four unique matched responses."""
    if not isinstance(evaluation,dict):
        return None
    source_only=evaluation.get("protocol")==SOURCE_PROTOCOL
    metric_keys=SOURCE_METRICS if source_only else DEPTH_METRICS
    if (evaluation.get("protocol") not in (DEPTH_PROTOCOL,SOURCE_PROTOCOL)
            or evaluation.get("sampling_protocol")!="outreach-controlled-intervention/v1"
            or evaluation.get("status")!="COMPLETE"
            or evaluation.get("environment")!=("controlled_single_first_party_context" if source_only
                                                else "controlled_fixed_document_context")
            or (source_only and evaluation.get("mode")!="source_only_fact_extraction")
            or not text(evaluation.get("evaluation_record_id")) or not text(evaluation.get("model"))
            or not all(fingerprint(evaluation.get(key)) for key in (
                "plan_sha256","original_sha256","treatment_sha256","proposed_copy_sha256"))
            or evaluation["original_sha256"]==evaluation["treatment_sha256"]
            or not isinstance(evaluation.get("settings"),dict) or not evaluation["settings"]
            or not same_business_site(site,evaluation.get("target_url"))):
        return None
    edit=next((r for r in rows(evidence.get("recommendations")) if r.get("id")==evaluation.get("recommendation_id")
               and public_url(r.get("page_url"))==public_url(evaluation.get("target_url"))
               and isinstance(r.get("proposed_copy"),str)
               and sha256(r["proposed_copy"].encode()).hexdigest()==evaluation["proposed_copy_sha256"]),None)
    if not edit or not any(r.get("id")==evaluation.get("query_id") and r.get("text")==evaluation.get("query_text")
                          for r in rows(evidence.get("queries"))):
        return None
    refs=rows(evaluation.get("references"))
    if source_only:
        source=evaluation.get("target_source")
        indexed=page_index(evidence,site)
        if (evaluation.get("references")!=[] or not isinstance(source,dict)
                or public_url(source.get("url"))!=public_url(evaluation.get("target_url"))
                or source.get("content_sha256")!=evaluation["original_sha256"]
                or not fingerprint(source.get("snapshot_sha256")) or not parsed_time(source.get("captured_at"))
                or source.get("evidence_id") not in indexed
                or public_url(indexed[source["evidence_id"]].get("url"))!=public_url(source.get("url"))):
            return None
        gold=rows(evaluation.get("fact_checks"))
        if not gold or len({text(row.get("id")) for row in gold})!=len(gold):
            return None
        for row in gold:
            quote=normalized(row.get("quote"))
            criterion=normalized(row.get("criterion") or row.get("quote"))
            if (not text(row.get("id")) or not quote or not criterion or criterion not in quote
                    or row.get("page_id") not in (edit.get("evidence_ids") or [])
                    or quote not in normalized(page_copy(indexed.get(row.get("page_id"),{})))
                    or criterion not in normalized(edit["proposed_copy"])):
                return None
    elif not refs or any(not public_url(r.get("url")) or not fingerprint(r.get("content_sha256"))
                         or not parsed_time(r.get("captured_at")) for r in refs):
        return None
    pairs={};used=set()
    for row in rows(evaluation.get("samples")):
        arm,index=row.get("condition"),row.get("pair_index")
        key=(arm,index)
        provider_id=text(row.get("provider_response_id"))
        metrics=row.get("metrics")
        if (arm not in ("original","treatment") or type(index) is not int or index not in (1,2) or key in pairs
                or not provider_id or provider_id in used or not parsed_time(row.get("captured_at"))
                or not text(row.get("answer")) or not isinstance(metrics,dict)):
            return None
        if source_only:
            if (any(name in metrics for name in DEPTH_METRICS if name not in SOURCE_METRICS)
                    or any(name not in metrics for name in SOURCE_METRICS)):
                return None
            emitted,supported=metrics.get("emitted_fact_quotes"),metrics.get("supported_fact_quotes")
            matched=metrics.get("required_facts_recovered")
            if (type(emitted) is not int or type(supported) is not int or not 0<=supported<=emitted
                    or not isinstance(matched,list) or any(not text(value) for value in matched)
                    or len(set(matched))!=len(matched) or not set(matched)<={row["id"] for row in gold}
                    or metrics["target_source_cited"]!=int(bool(supported))
                    or metrics["fact_quote_support"]!=(supported/emitted if emitted else None)
                    or metrics["required_fact_coverage"]!=len(matched)/len(gold)):
                return None
        for name in metric_keys:
            val=metrics.get(name)
            if val is None and name in ("target_position","fact_quote_support","required_fact_coverage"):
                continue
            if type(val) not in (int,float) or not isfinite(val):
                return None
            if ((name=="target_position" and (type(val) is not int or not 1<=val<=3))
                    or (name in ("target_listed","target_source_cited") and val not in (0,1))
                    or (name!="target_position" and not 0<=val<=1)):
                return None
        position=metrics.get("target_position")
        if not source_only and (metrics["target_listed"]!=(1 if position else 0)
                or not isclose(metrics["target_reciprocal_rank"],1/position if position else 0,abs_tol=1e-6)):
            return None
        pairs[key]=metrics
        used.add(provider_id)
    deltas={row.get("pair_index"):row for row in rows(evaluation.get("paired_deltas"))}
    arms=evaluation.get("arms")
    if len(pairs)!=4 or set(deltas)!={1,2} or not isinstance(arms,dict):
        return None
    for name in metric_keys:
        for arm in ("original","treatment"):
            aggregate=arms.get(arm)
            block=aggregate.get(name) if isinstance(aggregate,dict) else None
            values=[pairs[arm,i].get(name) for i in (1,2) if pairs[arm,i].get(name) is not None]
            if not isinstance(block,dict) or aggregate.get("valid_samples")!=2 or block.get("scored_samples")!=len(values):
                return None
            mean=block.get("mean")
            if (not values and mean is not None) or (values and (
                    type(mean) not in (float,int) or not isclose(mean,sum(values)/len(values),abs_tol=1e-6))):
                return None
        for i in (1,2):
            a,b=(pairs[arm,i].get(name) for arm in ("original","treatment"))
            delta=deltas[i].get(name)
            if a is None or b is None:
                if delta is not None:
                    return None
            elif type(delta) not in (int,float) or not isclose(delta,b-a,abs_tol=1e-6):
                return None
    return evaluation


def final_grounded_evidence(evidence, site):
    """Admit only new responses for the exact previously excluded expanded intents."""
    final=evidence.get("final_study")
    grounded=final.get("expanded_grounded") if isinstance(final,dict) else None
    if not isinstance(grounded,dict) or grounded.get("platform_id")!=GROUNDED_PLATFORM:
        return (), ()
    eligible,expanded_exa=depth_discovery(evidence,site)
    by_id={row["id"]:row for row in eligible}
    requested={}
    for row in rows(grounded.get("queries")):
        key=row.get("id")
        match=by_id.get(key)
        if match and all(row.get(field)==match.get(field) for field in ("text","intent")):
            requested[key]=match
    visibility=evidence.get("visibility") or {}
    old=rows(visibility.get("observations"))
    old_grounded=[row for row in old if row.get("platform_id")==GROUNDED_PLATFORM]
    if any(row.get("status")=="MEASURED" and row.get("query_id") in requested for row in old_grounded):
        return (), ()
    known_responses={text(row.get("provider_response_id")) for row in old_grounded}
    known_sources={text(row.get("source_id")) for row in old}
    fresh=[]
    for row in rows(grounded.get("observations")):
        ident=text(row.get("source_id"))
        response=text(row.get("provider_response_id"))
        if (row.get("platform_id")!=GROUNDED_PLATFORM or row.get("query_id") not in requested
                or not response or response in known_responses or not ident or ident in known_sources):
            continue
        fresh.append(row)
        known_responses.add(response)
        known_sources.add(ident)
    combined={**visibility, "observations":[*expanded_exa,*fresh],
              "platforms":[{"id":SEARCH_PLATFORM,"measurement_type":"search_result_placement","status":"MEASURED"},
                           {"id":GROUNDED_PLATFORM,"measurement_type":"web_grounded_recommendation","status":"MEASURED"}]}
    validated=supported_observations({**evidence,"visibility":combined},site,requested,experimental=True)
    return list(requested.values()),[row for row in validated if row["platform_id"]==GROUNDED_PLATFORM]


def single_settled_grounded_failure(evidence, site):
    """Select only a persisted failed capture, never an absent or unresolved business."""
    if not isinstance(evidence,dict) or (evidence.get("provider_budget") or {}).get("unresolved_provider_usage"):
        return None
    expanded=((evidence.get("final_study") or {}).get("expanded_grounded") or {})
    if expanded.get("status")!="PARTIAL" or expanded.get("attempt_history"):
        return None
    queries,usable=final_grounded_evidence(evidence,site)
    usable_ids={row["query_id"] for row in usable}
    active=rows(expanded.get("observations"))
    failed=[row for row in active if row.get("target_resolution")=="FAILED"
            and row.get("status") in ("UNAVAILABLE","FAILED") and row.get("platform_id")==GROUNDED_PLATFORM
            and text(row.get("source_id")) and row.get("record_id")==row.get("source_id")
            and text(row.get("provider_response_id"))]
    if (not usable or len(failed)!=1 or len(active)!=len(queries) or len(usable)+1!=len(queries)
            or failed[0].get("query_id") not in {row["id"] for row in queries}
            or failed[0].get("query_id") in usable_ids
            or failed[0]["provider_response_id"] in {row["provider_response_id"] for row in usable}
            or failed[0]["source_id"] in {row["source_id"] for row in usable}):
        return None
    return failed[0]


def exact_grounded_recovery(before, after, site):
    """One fresh usable answer; all prior attempts and unrelated evidence stay intact."""
    prior=single_settled_grounded_failure(before,site)
    if prior is None:
        return False
    initial=before["final_study"]
    latest=after.get("final_study") or {}
    old=initial["expanded_grounded"]
    new=latest.get("expanded_grounded") or {}
    if (new.get("status")!="COMPLETE" or new.get("queries")!=old.get("queries")
            or new.get("attempt_history")!=[prior]
            or any(latest.get(key)!=value for key,value in initial.items() if key not in ("status","expanded_grounded"))):
        return False
    queries,active=final_grounded_evidence(after,site)
    ident=prior["query_id"]
    if (len(queries)!=len(active) or len(rows(new.get("observations")))!=len(queries)
            or [row for row in active if row["query_id"]!=ident]!=[row for row in old["observations"] if row["query_id"]!=ident]):
        return False
    replacement=next((row for row in active if row["query_id"]==ident),{})
    return bool(replacement and text(replacement.get("record_id"))
                and replacement.get("source_id")!=prior["source_id"]
                and replacement.get("provider_response_id")!=prior["provider_response_id"])


def final_competitive_evidence(evidence,site):
    final=evidence.get("final_study")
    cert=final.get("competitive_evaluation") if isinstance(final,dict) else None
    if not isinstance(cert,dict) or cert.get("protocol")!=DEPTH_PROTOCOL or cert.get("mode")!="competitive_multidocument":
        return None
    prior=next((row for row in rows((evidence.get("deep_study") or {}).get("evaluations"))
                if row.get("protocol")==SOURCE_PROTOCOL and row.get("recommendation_id")==cert.get("recommendation_id")
                and row.get("plan_sha256")==cert.get("prior_plan_sha256")
                and row.get("experiment_id")==cert.get("prior_experiment_id")),None)
    if not prior or not depth_evaluation(prior,evidence,site) or not depth_evaluation(cert,evidence,site):
        return None
    if (any(cert.get(k)!=prior.get(k) for k in ("query_id","query_text","target_url","proposed_copy_sha256",
                                               "original_sha256","treatment_sha256"))
            or any(same_business_site(site,row.get("url")) for row in rows(cert.get("references")))):
        return None
    if cert.get("target_source")!=prior.get("target_source") or any(
            not text(row.get("verified_intent_passage")) or not isinstance(row.get("provider_evidence_ids"),list)
            or not row["provider_evidence_ids"] or not all(text(ref) for ref in row["provider_evidence_ids"])
            for row in cert["references"]):
        return None
    history={row["provider_response_id"] for row in prior["samples"]}
    return None if any(row["provider_response_id"] in history for row in cert["samples"]) else cert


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
    version=result.get("report_version")
    routine=version==ROUTINE_VERSION
    experiment=version in EXPERIMENT_VERSIONS
    v3=experiment or result.get("report_version")=="business-v3"
    guard_narrative=routine or version in (EXPERIMENT_V2, EXPERIMENT_VERSION, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_SOURCE_VERSION, EXPERIMENT_LOCKED_VERSION, EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION)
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

    observations = supported_observations(evidence,site,queries.keys(),experimental=experiment)
    if routine:
        # Use only separately validated rows, not raw statuses or an edited frozen cohort.
        _, extra_search = depth_discovery(evidence,site)
        _, extra_answers = final_grounded_evidence(evidence,site)
        observations = [*observations, *extra_search, *extra_answers]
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

    competitors = rows(evidence.get("competitors"))
    competitor_pages = rows(evidence.get("competitor_evidence"))
    if routine:
        expanded_study = evidence.get("deep_study")
        extra_discovery = expanded_study.get("expanded_discovery") if isinstance(expanded_study,dict) else None
        if isinstance(extra_discovery,dict):
            competitors += rows(extra_discovery.get("competitors"))
            competitor_pages += rows(extra_discovery.get("competitor_evidence"))
    if not any(text(item.get("content_excerpt")) and observed_competitor(item,observations,site)
               for item in competitors):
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
        competitor_page_ids={item["id"] for item in competitor_pages
            if _competitor_page_matches(item,competitors,observations,site)}
        if not competitor_page_ids:
            issues.append("Capture first-party competitor content linked to an actual discovery result or answer citation.")
        progress=evidence.get("research_progress")
        budget=evidence.get("provider_budget")
        if ((isinstance(progress,dict) and progress.get("unsettled_provider"))
                or (isinstance(budget,dict) and budget.get("unresolved_provider_usage"))):
            issues.append("Reconcile the unresolved provider request from its saved checkpoint before approval.")
        if routine:
            accounted = budget.get("reserved_or_accounted_usd") if isinstance(budget,dict) else None
            cap = budget.get("configured_ceiling_usd") if isinstance(budget,dict) else None
            if (type(accounted) not in (int,float) or type(cap) not in (int,float)
                    or not isfinite(accounted) or not isfinite(cap) or not 0 <= accounted <= cap
                    or cap <= 0 or budget.get("currency")!="USD"
                    or budget.get("unresolved_provider_usage") is not False):
                issues.append("Verify the explicitly settled cumulative research budget within its authorized ceiling.")

    findings = set()
    uses_competitor_page=False
    for item in rows(evidence.get("findings")):
        page_url = public_url(item.get("page_url"))
        support = refs(item)
        description=website_narrative(item.get("observation"))[0] if guard_narrative else text(item.get("observation"))
        if (page_url in page_urls and text(item.get("section")) and description
                and support and support <= checked_pages.keys()
                and any(public_url(checked_pages[key]["url"]) == page_url for key in support)):
            findings.add((page_url, normalized(item["section"])))
            refs_for_comparison=item.get("competitor_evidence_ids")
            if isinstance(refs_for_comparison,list):
                uses_competitor_page |= bool({text(key) for key in refs_for_comparison} & competitor_page_ids)
    if v3 and competitor_page_ids and not uses_competitor_page:
        issues.append("Ground at least one substantive finding in independently verified competitor page evidence.")
    edits = set()
    eligible_edit_ids=set()
    additional=depth_discovery(evidence,site)[1] if version in (EXPERIMENT_DEPTH_VERSION, EXPERIMENT_SOURCE_VERSION, EXPERIMENT_LOCKED_VERSION, EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION) else ()
    observed_by_id={text(obs.get("source_id")):obs["query_id"] for obs in [*observations,*additional]}
    for item in rows(evidence.get("recommendations")):
        page_url = public_url(item.get("page_url"))
        support = refs(item)
        needed = ("section", "problem", "proposed_copy", "rationale", "priority", "effort", "validation")
        if ((page_url, normalized(item.get("section"))) not in findings or any(not text(item.get(key)) for key in needed)
                or not support or not support <= checked_pages.keys() or pending_confirmation(item.get("owner_confirmation"))):
            continue
        if routine or version in (EXPERIMENT_VERSION, EXPERIMENT_REFINEMENT_VERSION, EXPERIMENT_DEPTH_VERSION, EXPERIMENT_SOURCE_VERSION, EXPERIMENT_LOCKED_VERSION, EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION):
            quote=normalized(item.get("original_quote"))
            if not quote or not any(public_url(checked_pages[key]["url"])==page_url
                                    and quote in normalized(page_copy(checked_pages[key])) for key in support):
                continue
        if guard_narrative and (website_narrative(item.get("proposed_copy"))[1]
                or not all(website_narrative(item.get(field))[0] for field in (
                    "problem","rationale","validation","placement","implementation"))):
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
            eligible_edit_ids.add(text(item.get("id")))
    if len(edits) < 2:
        issues.append("Provide copy-ready edits on at least two pages, tied to specific evidenced findings, without unconfirmed facts.")
    if experiment:
        certificate=controlled_evidence(evidence,site)
        valid_trial = bool(certificate and certificate["recommendation_id"] in eligible_edit_ids)
        if routine and not valid_trial:
            depth = evidence.get("deep_study")
            valid_trial = isinstance(depth,dict) and any(
                trial.get("recommendation_id") in eligible_edit_ids and depth_evaluation(trial,evidence,site)
                for trial in rows(depth.get("evaluations")))
        if not valid_trial:
            issues.append("Complete a traceable paired controlled experiment tied to one exact eligible edit. Untested ideas remain hypotheses.")
    if routine or version in (EXPERIMENT_DEPTH_VERSION, EXPERIMENT_SOURCE_VERSION, EXPERIMENT_LOCKED_VERSION, EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION):
        depth=evidence.get("deep_study")
        if not isinstance(depth,dict):
            issues.append("Document the additional research and disclose which proposed edits were not tested.")
        else:
            ids=depth.get("new_candidate_ids")
            if not isinstance(ids,list) or any(not text(i) or i not in eligible_edit_ids for i in ids):
                issues.append("Every new owner edit must be traceable to exact wording, source pages and observed evidence.")
            if any(row.get("status")=="COMPLETE" and depth_evaluation(row,evidence,site) is None
                   for row in rows(depth.get("evaluations"))):
                issues.append("An additional claimed test lacks valid responses or a verified exact-edit binding.")
    if routine or version in (EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION):
        final=evidence.get("final_study")
        if not isinstance(final,dict):
            issues.append("The final study must document expanded answer coverage and any competitive comparison separately.")
        else:
            grounded=final.get("expanded_grounded")
            if not isinstance(grounded,dict):
                issues.append("The final study must record attempted or excluded expanded answer coverage.")
            elif grounded.get("status")=="COMPLETE":
                requested,verified=final_grounded_evidence(evidence,site)
                if not requested or len(verified)!=len(requested):
                    issues.append("A complete expanded answer cohort must contain the exact verified provider responses.")
            if result.get("report_version")==EXPERIMENT_GROUNDED_RETRY_VERSION and isinstance(grounded,dict):
                history=rows(grounded.get("attempt_history"))
                if (len(history)!=1 or history[0].get("target_resolution")!="FAILED"
                        or not text(history[0].get("source_id")) or not text(history[0].get("provider_response_id"))
                        or not any(row.get("query_id")==history[0].get("query_id")
                                   and row.get("source_id")!=history[0].get("source_id")
                                   and row.get("provider_response_id")!=history[0].get("provider_response_id")
                                   for row in final_grounded_evidence(evidence,site)[1])):
                    issues.append("The recovered baseline requires a fresh answer and its separate archived failed attempt.")
            cert=final.get("competitive_evaluation")
            if not isinstance(cert,dict):
                issues.append("The final study must record whether the separate competitive comparison ran.")
            elif cert.get("status")=="COMPLETE" and final_competitive_evidence(evidence,site) is None:
                issues.append("A claimed completed competitive comparison lacks the matched source, samples or approved edit binding.")
    limitations = evidence.get("limitations")
    if not isinstance(limitations, list) or not any(text(item) for item in limitations):
        issues.append("Document the measurement limits, evidence gaps and interpretation cautions.")
    return tuple(issues)
