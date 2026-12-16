"""Presentation-only editions of one saved research result; never replace the source."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import or_, select

from .db import candidates, invitations, jobs, now, report_edition_pairs, reports, submissions
from .integrations import ConfigurationBlocked
from .migrate import dump, parse

PRESENTATION_VERSION = "paired-editions-v4"
# These presentation generations share an unchanged technical renderer.
TECHNICAL_COMPATIBLE_REVISIONS = ("paired-editions-v3", "paired-editions-v2", "paired-editions-v1")
BUSINESS_EDITION = "business"
TECHNICAL_EDITION = "technical"


def _read(c, table, ident):
    row = c.execute(select(table).where(table.c.id == ident)).mappings().first()
    return dict(row) if row is not None else None


def _renderer(version, kind):
    return f"{version}:{kind}"


def _digest(value):
    return sha256(dump(value).encode()).hexdigest()


def _edition_id(source, version, kind):
    return "edition-" + _digest([source["id"], source["sha256"], version, kind])[:32]


class _CurrentTransaction:
    """Reuse the enclosing transaction when checking saved consent evidence."""
    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def transaction(self):
        yield self.connection


def _checked_source(c, source_id, *, expected_sha256=None, allow_delivery=False):
    from .worker import (
        BUSINESS_RENDERER, BUSINESS_REVIEW_STAGE, BUSINESS_EDITION_STAGE, ROUTINE_VERSION, _business_report_id, _business_result_binding,
        _valid_report_artifact, _verified_research_submission,
    )

    source = _read(c, reports, source_id)
    if not source:
        raise LookupError("Source report not found")
    if expected_sha256 is not None and (not isinstance(expected_sha256, str)
            or not compare_digest(expected_sha256, str(source["sha256"] or ""))):
        raise ConfigurationBlocked("The source DOCX changed; reload the report before rendering editions")
    job = _read(c, jobs, source["job_id"])
    invitation = _read(c, invitations, job["invitation_id"])
    candidate = _read(c, candidates, invitation["candidate_id"])
    submission = _read(c, submissions, job["submission_id"])
    result = parse(job.get("result"))
    stage_ok = (job["stage"] == BUSINESS_REVIEW_STAGE and job["status"] in {"COMPLETED", "DRAFT_INCOMPLETE"}
                or not allow_delivery and job["stage"] == BUSINESS_EDITION_STAGE
                and result.get("report_version") == ROUTINE_VERSION
                or allow_delivery and job["stage"] == "DELIVERY"
                and job["status"] in {"COMPLETED", "BLOCKED_CONFIGURATION", "RETRY_PENDING"})
    if not source["is_active"] or source["renderer_version"] != BUSINESS_RENDERER or not stage_ok:
        raise ConfigurationBlocked("Editions require the intact current administrator review report")
    _business_result_binding(result, invitation, job)
    if (source["id"] != _business_report_id(job["id"], result)
            or job["result_id"] != result["record_id"] or source["recipient"] != invitation["recipient"]
            or not _valid_report_artifact(source, result["record_id"])):
        raise ConfigurationBlocked("Source report or research checkpoint does not match the saved evidence")
    if (not candidate or candidate["fixture"] or candidate["suppressed"] or not submission
            or invitation["consent_status"] != "AUTHORIZED" or submission["invitation_id"] != invitation["id"]
            or not _verified_research_submission(_CurrentTransaction(c), invitation, submission)):
        raise PermissionError("The business and original scoped authorization are not eligible")
    return source, job, invitation, result


def _manifest(c, source_id):
    row = c.execute(select(report_edition_pairs).where(
        report_edition_pairs.c.source_report_id == source_id,
        report_edition_pairs.c.presentation_version == PRESENTATION_VERSION)).mappings().first()
    return dict(row) if row is not None else None


def _public_pair(pair):
    return {
        "source_report_id": pair["source_report_id"], "source_sha256": pair["source_sha256"],
        "presentation_version": pair["presentation_version"],
        "business": {"id": pair["business_report_id"], "sha256": pair["business_sha256"], "kind": BUSINESS_EDITION},
        "technical": {"id": pair["technical_report_id"], "sha256": pair["technical_sha256"], "kind": TECHNICAL_EDITION},
    }


def edition_pair_metadata(c, source_report_id, *, current_only=False):
    """Keep the case's prior edition usable until a new edition actually exists."""
    pair = _manifest(c, source_report_id)
    if pair is None and not current_only:
        pair = c.execute(select(report_edition_pairs).where(
            report_edition_pairs.c.source_report_id == source_report_id).order_by(
            report_edition_pairs.c.created_at.desc(), report_edition_pairs.c.presentation_version.desc()).limit(1)
            ).mappings().first()
    return _public_pair(pair) if pair is not None else None


def edition_record(c, edition_id, *, require_current=True):
    """Validate before using a document. Historical mode is admin read-only at caller."""
    from .worker import _valid_report_artifact

    pair = c.execute(select(report_edition_pairs).where(or_(
        report_edition_pairs.c.business_report_id == edition_id,
        report_edition_pairs.c.technical_report_id == edition_id))).mappings().first()
    if pair is None:
        return None
    pair = dict(pair)
    kind = BUSINESS_EDITION if pair["business_report_id"] == edition_id else TECHNICAL_EDITION
    source, report = _read(c, reports, pair["source_report_id"]), _read(c, reports, edition_id)
    if (not source or not report or not source["result_id"] or
            source["sha256"] != pair["source_sha256"] or not _valid_report_artifact(source, source["result_id"])
            or report["sha256"] != pair[f"{kind}_sha256"]
            or report["renderer_version"] != _renderer(pair["presentation_version"], kind)
            or report["id"] != _edition_id(source, pair["presentation_version"], kind)
            or report["job_id"] != source["job_id"] or report["recipient"] != source["recipient"]
            or report["regenerated_from"] != source["id"] or report["is_active"]
            or not _valid_report_artifact(report, source["result_id"])):
        raise ConfigurationBlocked("The edition or its source failed the saved artifact integrity check")
    if require_current:
        _, job, invitation, result = _checked_source(
            c, source["id"], expected_sha256=pair["source_sha256"], allow_delivery=True)
        if pair["source_result_sha256"] != _digest(result):
            raise ConfigurationBlocked("The edition no longer belongs to the current immutable research result")
    else:
        job = _read(c, jobs, source["job_id"])
        invitation = _read(c, invitations, job["invitation_id"])
    return {"report": report, "source": source, "job": job, "invitation": invitation,
            "kind": kind, "manifest": pair}


def edition_approval_issues(c, record):
    from .worker import BUSINESS_REVIEW_STAGE, business_approval_issues

    if record["kind"] != BUSINESS_EDITION:
        return ("The technical edition is restricted to internal documentation.",)
    current = edition_pair_metadata(c, record["source"]["id"])
    if not current or current["business"]["id"] != record["report"]["id"]:
        return ("This presentation version is archived and cannot be approved.",)
    try:
        checked = edition_record(c, record["report"]["id"])
    except (LookupError, PermissionError, ConfigurationBlocked):
        return ("The edition no longer matches a current authorized source report.",)
    if checked is None:
        return ("The edition does not belong to a saved pair.",)
    return business_approval_issues(checked["source"], {**checked["job"], "stage": BUSINESS_REVIEW_STAGE},
                                    checked["invitation"])


def _validated_retry_supplement(source, state):
    """Project a saved v9 failure as a technical note, never as a valid observation."""
    from outreach_agent.report_quality import (
        EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION, GROUNDED_PLATFORM, parsed_time,
        report_evidence, rows, single_settled_grounded_failure,
    )
    from .worker import _test_only_result

    if not isinstance(state, dict) or state.get("status") != "COMPLETED":
        return None
    consent = source.get("consent_evidence") or {}
    inv, site = consent.get("invitation_id"), consent.get("scope_website")
    target_version = EXPERIMENT_GROUNDED_RETRY_VERSION
    key = f"outreach-v2:{inv}:{target_version}"
    result = state.get("result")
    if (not inv or not site or source.get("report_version") != EXPERIMENT_FINAL_VERSION
            or source.get("source_profile_version") != f"{inv}:{EXPERIMENT_FINAL_VERSION}"
            or not isinstance(result, dict) or state.get("job_id") != key or _test_only_result(result)
            or result.get("report_version") != target_version
            or result.get("prior_business_result_version") != source["source_profile_version"]
            or result.get("source_profile_version") != f"{inv}:{target_version}"
            or result.get("record_id") != f"research-result:{source.get('source_profile_id')}:{inv}:{target_version}"
            or any(result.get(k) != source.get(k) for k in (
                "consent_evidence", "source_profile_id", "contract_version", "property_id", "audit_id",
                "audit_reference", "site", "research_scope", "baseline_reference", "question_set_reference",
                "controlled_intervention_reference"))):
        return None
    before, after = report_evidence(source), report_evidence(result)
    changed = {"provider_budget", "research_progress", "final_study"}
    if not before or not after or any(before.get(k) != after.get(k) for k in (before.keys() | after.keys()) - changed):
        return None
    primary = single_settled_grounded_failure(before, site)
    old, new = before.get("final_study") or {}, after.get("final_study") or {}
    orig, expanded = old.get("expanded_grounded") or {}, new.get("expanded_grounded") or {}
    retry = new.get("grounded_retry") or {}
    if (not primary or orig.get("status") != "PARTIAL" or new.get("status") != old.get("status")
            or expanded.get("status") != orig["status"] or retry.get("status") != "FAILED"
            or retry.get("protocol") != "reviewed-settled-grounded-retry/v1"
            or any(new.get(k) != old.get(k) for k in (new.keys() | old.keys()) - {"expanded_grounded", "grounded_retry"})
            or any(orig.get(k) != expanded.get(k) for k in (orig.keys() | expanded.keys())
                   - {"observations", "attempt_history", "reason"})
            or expanded.get("attempt_history") != [primary]):
        return None
    query_id, first = primary["query_id"], primary["source_id"]
    old_rows, new_rows = rows(orig.get("observations")), rows(expanded.get("observations"))
    queries = [q for q in rows(orig.get("queries")) if q.get("id") == query_id]
    attempts = [row for row in new_rows if row.get("query_id") == query_id]
    if (len(queries) != 1 or len(attempts) != 1 or len(old_rows) != len(new_rows)
            or [r for r in new_rows if r.get("query_id") != query_id] != [r for r in old_rows if r.get("query_id") != query_id]
            or retry.get("query_id") != query_id or retry.get("prior_attempt_id") != first):
        return None
    record = attempts[0]
    prefix = "outreach-grounded:" + sha256(key.encode()).hexdigest()[:24]
    attempt_id = prefix + ":1"
    stamp, earlier = record.get("measured_at"), primary.get("measured_at")
    if (retry.get("plan_id") != prefix + ":retry-plan" or retry.get("attempt_id") != attempt_id
            or record.get("record_id") != attempt_id or record.get("source_id") != attempt_id
            or record.get("prior_attempt_id") != first or record.get("retry_protocol") != retry.get("protocol")
            or record.get("platform_id") != GROUNDED_PLATFORM or record.get("protocol") != primary.get("protocol")
            or record.get("model") != primary.get("model") or record.get("target_resolution") != "FAILED"
            or record.get("status") not in {"FAILED", "UNAVAILABLE"}
            or any(record.get(k) is not None for k in ("target_position", "target_appeared", "target_recommended"))
            or not record.get("provider_response_id")
            or record["provider_response_id"] in {row.get("provider_response_id") for row in old_rows}
            or not parsed_time(stamp) or not parsed_time(earlier)
            or datetime.fromisoformat(stamp.replace("Z", "+00:00")) < datetime.fromisoformat(earlier.replace("Z", "+00:00"))):
        return None
    prior_budget, budget = before.get("provider_budget") or {}, after.get("provider_budget") or {}
    old_counts, new_counts = prior_budget.get("surfaces") or {}, budget.get("surfaces") or {}
    old_web, new_web = old_counts.get(GROUNDED_PLATFORM) or {}, new_counts.get(GROUNDED_PLATFORM) or {}
    counts = ("requests_reserved", "responses_settled")
    if (budget.get("unresolved_provider_usage") is not False or budget.get("reused_earlier_checkpoint") is not True
            or budget.get("inherited_accounted_usd") != prior_budget.get("reserved_or_accounted_usd")
            or any(type(old_web.get(k)) is not int or type(new_web.get(k)) is not int
                   or new_web[k] != old_web[k] + 1 for k in counts)
            or any(old_counts.get(k) != new_counts.get(k)
                   for k in (old_counts.keys() | new_counts.keys()) - {GROUNDED_PLATFORM})):
        return None
    return deepcopy(result)


def read_retry_supplement(engine, source_result):
    """Consult exactly one already-existing completed successor; never start or advance it."""
    from outreach_agent.report_quality import EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION
    consent = source_result.get("consent_evidence") or {}
    if engine is None or source_result.get("report_version") != EXPERIMENT_FINAL_VERSION or not consent.get("invitation_id"):
        return None
    key = f"outreach-v2:{consent['invitation_id']}:{EXPERIMENT_GROUNDED_RETRY_VERSION}"
    client = engine if not isinstance(engine, type) and hasattr(engine, "reconcile") else engine()
    return _validated_retry_supplement(source_result, client.reconcile(key))


def _reusable_technical(c, source, result):
    """Business-only typography/content releases keep the existing technical bytes."""
    for version in TECHNICAL_COMPATIBLE_REVISIONS:
        prior = c.execute(select(report_edition_pairs).where(
            report_edition_pairs.c.source_report_id == source["id"],
            report_edition_pairs.c.presentation_version == version)).mappings().first()
        if prior is None:
            continue
        if (prior["source_sha256"] != source["sha256"] or prior["source_result_sha256"] != _digest(result)):
            raise ConfigurationBlocked("The existing technical report does not match this source")
        technical = edition_record(c, prior["technical_report_id"], require_current=False)
        if not technical or technical["kind"] != TECHNICAL_EDITION:
            raise ConfigurationBlocked("The existing technical report failed its integrity check")
        return technical["report"]["document"], prior["supplement_result_id"], prior["supplement_sha256"]
    return None


def create_report_editions(db, source_report_id, *, business_renderer, technical_renderer,
                           expected_source_sha256=None, engine=None, supplement=None):
    """Persist two editions in one transaction. Idempotent for this source and renderer revision."""
    from .worker import _document_has_simulation_marker

    def existing_pair(c, result):
        existing = edition_pair_metadata(c, source_report_id, current_only=True)
        if existing:
            if _manifest(c, source_report_id)["source_result_sha256"] != _digest(result):
                raise ConfigurationBlocked("The saved pair belongs to a different result")
            for kind in (BUSINESS_EDITION, TECHNICAL_EDITION):
                edition_record(c, existing[kind]["id"], require_current=False)
        return existing

    with db.transaction() as c:
        source, job, _, result = _checked_source(c, source_report_id, expected_sha256=expected_source_sha256)
        if existing := existing_pair(c, result):
            return existing
        reused = _reusable_technical(c, source, result) if supplement is None else None
    # Explicit supplements still require validation before rendering.
    retry = None if reused else (read_retry_supplement(engine, result) if supplement is None else
                                 _validated_retry_supplement(result, supplement))
    if supplement is not None and retry is None:
        raise ConfigurationBlocked("The supplemental retry is not an exact saved failed successor")
    children = {}
    with TemporaryDirectory() as folder:
        business_path, technical_path = (Path(folder) / name for name in ("business.docx", "technical.docx"))
        business_renderer(deepcopy(result), business_path)
        if reused:
            technical_bytes, supplement_id, supplement_digest = reused
        else:
            technical_renderer(technical_path, result=deepcopy(result), supplement=deepcopy(retry))
            technical_bytes = technical_path.read_bytes()
            supplement_id = retry["record_id"] if retry else None
            supplement_digest = _digest(retry) if retry else None
        for kind, doc in ((BUSINESS_EDITION, business_path.read_bytes()), (TECHNICAL_EDITION, technical_bytes)):
            if _document_has_simulation_marker(doc):
                raise ConfigurationBlocked("Edition rendering did not produce a genuine DOCX")
            children[kind] = (_edition_id(source, PRESENTATION_VERSION, kind), sha256(doc).hexdigest(), doc)
    if children[BUSINESS_EDITION][1] == children[TECHNICAL_EDITION][1]:
        raise ConfigurationBlocked("The business and technical editions must be distinct artifacts")

    with db.transaction(serialized=True) as c:
        current, saved_job, _, fresh = _checked_source(c, source_report_id, expected_sha256=source["sha256"])
        digest = _digest(result)
        if (current["result_id"] != source["result_id"] or saved_job["submission_id"] != job["submission_id"]
                or digest != _digest(fresh)):
            raise ConfigurationBlocked("The source research changed while the editions were being rendered")
        if existing := existing_pair(c, fresh):
            return existing
        stamp = now()
        manifest = {"source_report_id": source_report_id, "source_sha256": source["sha256"],
                    "source_result_sha256": digest, "presentation_version": PRESENTATION_VERSION,
                    "supplement_result_id": supplement_id,
                    "supplement_sha256": supplement_digest, "created_at": stamp}
        for kind, (ident, hashvalue, raw) in children.items():
            c.execute(reports.insert().values(
                id=ident, job_id=job["id"], recipient=source["recipient"], result_id=source["result_id"],
                document=raw, sha256=hashvalue, created_at=stamp, is_active=False, regenerated_from=source_report_id,
                renderer_version=_renderer(PRESENTATION_VERSION, kind)))
            manifest.update({f"{kind}_report_id": ident, f"{kind}_sha256": hashvalue})
        c.execute(report_edition_pairs.insert().values(**manifest))
        return _public_pair(manifest)
