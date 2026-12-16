from copy import deepcopy
from hashlib import sha256

from outreach_agent.report_quality import (
    EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION, GROUNDED_PLATFORM,
)
from outreach_v2.report_editions import read_retry_supplement
from test_technical_brief import result_fixture, retry_fixture


def test_read_retry_supplement_binds_exact_unchanged_failed_attempt(monkeypatch):
    source = result_fixture()
    inv = "inv-synthetic"
    source.update(source_profile_version=f"{inv}:{EXPERIMENT_FINAL_VERSION}",
                  consent_evidence={"invitation_id": inv, "scope_website": "https://river.example/",
                                    "submission_id": "synthetic-consent"})
    old = source["report_evidence"]["final_study"]["expanded_grounded"]["observations"][1]
    old["protocol"] = "openai-grounded-discovery/v1"
    monkeypatch.setattr("outreach_agent.report_quality.single_settled_grounded_failure", lambda *args: old)
    retry = retry_fixture(source)
    target_version = f"{inv}:{EXPERIMENT_GROUNDED_RETRY_VERSION}"
    retry.update(record_id=f"research-result:{source['source_profile_id']}:{target_version}",
                 source_profile_version=target_version, prior_business_result_version=source["source_profile_version"])
    key = f"outreach-v2:{target_version}"
    prefix = "outreach-grounded:" + sha256(key.encode()).hexdigest()[:24]
    final = retry["report_evidence"]["final_study"]
    final["grounded_retry"].update(query_id=old["query_id"], plan_id=prefix + ":retry-plan", attempt_id=prefix + ":1")
    final["expanded_grounded"]["observations"][1].update(record_id=prefix + ":1", source_id=prefix + ":1")
    budget = retry["report_evidence"]["provider_budget"]
    budget.update(reused_earlier_checkpoint=True, inherited_accounted_usd=2.186026)
    budget["surfaces"][GROUNDED_PLATFORM].update(requests_reserved=3, responses_settled=3)
    state = {"job_id": key, "status": "COMPLETED", "result": retry}
    seen = []

    class ReadOnlyEngine:
        def reconcile(self, requested_key):
            seen.append(requested_key)
            return state

    initial = deepcopy(source)
    assert read_retry_supplement(ReadOnlyEngine, source) == retry
    assert seen == [key] and source == initial
    assert read_retry_supplement(ReadOnlyEngine, dict(source, report_version="business-v3-experiment-v3")) is None
    assert seen == [key]
    state["result"] = deepcopy(retry)
    state["result"]["report_evidence"]["visibility"]["observations"].append({"corrupt": True})
    assert read_retry_supplement(ReadOnlyEngine, source) is None
    state["result"] = deepcopy(retry)
    state["result"]["report_evidence"]["provider_budget"]["surfaces"][GROUNDED_PLATFORM]["requests_reserved"] += 1
    assert read_retry_supplement(ReadOnlyEngine, source) is None
    state["result"] = deepcopy(retry)
    state["result"]["report_evidence"]["final_study"]["expanded_grounded"]["observations"][1]["target_resolution"] = "VERIFIED_ABSENT"
    assert read_retry_supplement(ReadOnlyEngine, source) is None
