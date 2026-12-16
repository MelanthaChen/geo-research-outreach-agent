from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from docx import Document

from outreach_agent.report_quality import EXPERIMENT_FINAL_VERSION, EXPERIMENT_GROUNDED_RETRY_VERSION, GROUNDED_PLATFORM
from outreach_agent.technical_brief import build_technical_docx


TEMPLATE = Path(__file__).resolve().parents[1] / "templates/company_geo_analysis_report_template.docx"
SAFE_URL = "https://river.example/rooms"
CONTACT = "private-owner@example.org"
PASSWORD = "sample-passphrase-should-not-render"
API_SECRET = "sk-proj-AABBCCDDEEFFGGHHAABBCCDDEEFF"
PHONE = "(207) 555-0123"


def result_fixture():
    site = "https://river.example/"
    q1 = {"id": "q-pet", "text": "Which Maine lodgings accept pets?", "category": "stay", "intent": "pet",
          "evidence_ids": ["public-page-rooms"]}
    q2 = {"id": "q-access", "text": "Which Maine lodgings have step-free entrances?", "category": "stay", "intent": "access",
          "evidence_ids": ["public-page-rooms"]}
    measured = {"source_id": "source-observation-pet", "record_id": "source-observation-pet",
                "provider_response_id": "provider-observation-pet", "query_id": q1["id"], "platform_id": GROUNDED_PLATFORM,
                "status": "MEASURED", "target_resolution": "VERIFIED_PRESENT", "target_appeared": True, "target_position": 2,
                "top_k": 5, "measured_at": "2026-12-17T20:00:00Z", "model": "gpt-6-luna",
                "protocol": "openai-grounded-discovery/v1", "web_tool_calls": 2,
                "provider_usage": {"input_tokens": 97, "output_tokens": 93},
                "answer_excerpt": f"Archived grounded answer. Call {PHONE} or write {CONTACT}. API key={API_SECRET}",
                "citation_evidence": [{"id": "annotation-pet-1", "url": SAFE_URL + "?token=private-url-token",
                                       "title": "Rooms", "start_index": 0, "end_index": 15}]}
    failed = {"source_id": "source-observation-failed", "record_id": "source-observation-failed",
              "provider_response_id": "provider-observation-failed", "query_id": q2["id"], "platform_id": GROUNDED_PLATFORM,
              "status": "UNAVAILABLE", "target_resolution": "FAILED", "target_appeared": None,
              "reason": "No complete attributable provider answer.", "model": "gpt-6-luna",
              "measured_at": "2026-12-17T20:01:00Z"}
    return {"record_id": "result-main", "source_profile_id": "private-profile-should-not-render",
            "source_profile_version": "v8-source", "property_id": 4, "audit_id": 5,
            "report_version": EXPERIMENT_FINAL_VERSION, "contact": CONTACT,
            "consent_evidence": {"phone": PHONE, "workflow_note": "private authorization metadata"},
            "report_evidence": {
                "schema_version": "geo-business-report/v2",
                "identity": {"status": "VERIFIED", "business_name": "River House", "website": site, "location": "Maine"},
                "pages": [{"id": "public-page-rooms", "url": SAFE_URL, "title": "Rooms",
                           "excerpt": f"Guests enter through the east door. Phone {PHONE}. Email {CONTACT}.",
                           "content_sha256": "f"*64, "exact_quotes": ["Dogs are accepted in room 2."]}],
                "queries": [q1, q2], "visibility": {"observations": []},
                "controlled_intervention": {"protocol": "outreach-controlled-intervention/v1", "status": "COMPLETE",
                    "plan_sha256": "a"*64, "settings": {"temperature": 0.2, "top_p": 1, "provider_seed": None,
                    "paired_order": [[1, "original"], [1, "treatment"], [2, "treatment"], [2, "original"]]},
                    "samples": [{"condition": "original", "pair_index": 1, "pawc": 1, "answer": "Persisted trial answer [1]",
                                 "provider_response_id": "controlled-response-1"}]},
                "deep_study": {"expanded_discovery": {"observations": []}},
                "final_study": {"status": "PARTIAL", "expanded_grounded": {"platform_id": GROUNDED_PLATFORM, "status": "PARTIAL",
                    "protocol": "extension/v1", "queries": [q1, q2], "observations": [measured, failed]},
                    "competitive_evaluation": {"status": "NOT_RUN"}},
                "provider_budget": {"currency": "USD", "is_invoice": False, "configured_ceiling_usd": 3,
                    "reserved_or_accounted_usd": 2.186026, "estimated_usd_by_known_usage": 0.123,
                    "inherited_accounted_usd": 1.9, "unresolved_provider_usage": False,
                    "surfaces": {"openai_web_recommendations": {"requests_reserved": 2, "responses_settled": 2,
                                 "input_tokens": 123, "output_tokens": 456, "estimated_usd_by_known_usage": 0.123}}}
            }}


def retry_fixture(main):
    result = deepcopy(main)
    result.update(record_id="result-retry", source_profile_version="v9-source", prior_business_result_version="v8-source",
                  report_version=EXPERIMENT_GROUNDED_RETRY_VERSION)
    e = result["report_evidence"]
    final = e["final_study"]
    expanded = final["expanded_grounded"]
    old = deepcopy(expanded["observations"][1])
    expanded["attempt_history"] = [old]
    expanded["observations"][1].update(source_id="new-attempt", record_id="new-attempt", provider_response_id="new-response",
        prior_attempt_id=old["source_id"], retry_protocol="reviewed-settled-grounded-retry/v1",
        response_diagnostics={"completed_web_actions": 1, "completed_text_blocks": 1, "response_status": "completed"})
    final["grounded_retry"] = {"status": "FAILED", "attempt_id": "new-attempt", "prior_attempt_id": old["source_id"],
                               "protocol": "reviewed-settled-grounded-retry/v1", "plan_id": "retry-plan"}
    e["provider_budget"]["reserved_or_accounted_usd"] = 2.346026
    return result


class TestTechnicalBrief(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name) / "technical.docx"

    def content(self):
        doc = Document(self.output)
        return "\n".join([p.text for p in doc.paragraphs]
            + [cell.text for table in doc.tables for row in table.rows for cell in row.cells])

    def test_approved_appendix_and_raw_available_evidence_in_clean_package(self):
        main = result_fixture()
        frozen = deepcopy(main)
        build_technical_docx(self.output, result=main, template=TEMPLATE)
        all_text = self.content()
        for required in ("Formal technical appendix", "Captured results and timestamps",
                         "Which Maine lodgings accept pets?", "source-observation-pet", "provider-observation-pet",
                         "annotation-pet-1", SAFE_URL, "Archived grounded answer",
                         "Dogs are accepted in room 2.", "Persisted trial answer [1]", "controlled-response-1",
                         "Counterbalanced schedule", "2.186026", "1,024 output tokens"):
            self.assertIn(required, all_text)
        self.assertEqual(main, frozen)
        self.assertNotIn("How customers find you", all_text)
        with ZipFile(self.output) as archive:
            xml = "\n".join(archive.read(name).decode("utf-8") for name in archive.namelist() if
                            name.endswith((".xml", ".rels")))
        for private in (CONTACT, PHONE, API_SECRET, PASSWORD, "private-profile-should-not-render",
                        "private authorization metadata", "private-url-token"):
            self.assertNotIn(private, xml)
        self.assertIn("[contact removed]", all_text)

    def test_linked_later_failed_attempt_keeps_original_and_shows_separate_diagnostics(self):
        main = result_fixture()
        retry = retry_fixture(main)
        failed = main["report_evidence"]["final_study"]["expanded_grounded"]["observations"][1]
        # Fixture entries are synthetic; the pre-existing query/attribution validator
        # is exercised separately by the formal report suite.
        with patch("outreach_agent.technical_brief.single_settled_grounded_failure", return_value=failed):
            build_technical_docx(self.output, result=main, supplement=retry, template=TEMPLATE)
        all_text = self.content()
        for required in ("source-observation-failed", "provider-observation-failed", "new-attempt", "new-response",
                         "Later archived diagnostic · not part of the formal report counts",
                         "Completed web actions: 1", "2.186026", "2.346026"):
            self.assertIn(required, all_text)

    def test_unrelated_other_case_and_structural_replacements_fail_closed(self):
        main = result_fixture()
        retry = retry_fixture(main)
        failed = main["report_evidence"]["final_study"]["expanded_grounded"]["observations"][1]
        with patch("outreach_agent.technical_brief.single_settled_grounded_failure", return_value=failed):
            for alter in ("other_case", "replace_original_cost", "erase_history"):
                bad = deepcopy(retry)
                if alter == "other_case":
                    bad.update(source_profile_id="other-case")
                elif alter == "replace_original_cost":
                    bad["report_evidence"]["controlled_intervention"]["samples"][0]["pawc"] = 0.25
                else:
                    bad["report_evidence"]["final_study"]["expanded_grounded"]["attempt_history"] = []
                with self.assertRaises(ValueError):
                    build_technical_docx(self.output, result=main, supplement=bad, template=TEMPLATE)
                self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
