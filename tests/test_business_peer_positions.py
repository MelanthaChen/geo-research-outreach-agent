"""Verify that owner-facing rank comparisons never join different response rows."""

from outreach_agent.business_brief import _same_response_peer_rows
from outreach_agent.report_quality import GROUNDED_PLATFORM


def test_rank_table_must_join_peer_and_business_inside_exact_response():
    site = "https://own.example/"
    q = {"id": "q1", "text": "Which studios teach on weekends?", "intent": "weekend lessons"}
    q2 = dict(q, id="q2")
    peer = {"name": "Peer Studio", "url": "https://peer.example/program",
            "query_id": q["id"], "position": 1, "platform_id": GROUNDED_PLATFORM,
            "evidence_ids": ["peer-cite"], "observed": True}
    header = {"platform_id": GROUNDED_PLATFORM, "query_id": q["id"], "target_position": 2,
              "target_appeared": True}
    peer_lines = {"citation_evidence": [{"id": "peer-cite", "url": peer["url"]}],
                  "recommendation_entries": [{"name": peer["name"], "position": 1,
                                              "evidence_ids": ["peer-cite"], "is_target": False}]}
    assert not _same_response_peer_rows([peer], [], [header, {**header, **peer_lines, "query_id": q2["id"]}],
                                        {"q1": q, "q2": q2}, site)
    assert not _same_response_peer_rows([peer], [], [{**header, **peer_lines, "target_appeared": None}],
                                        {"q1": q}, site)
    result = _same_response_peer_rows([peer], [], [{**header, **peer_lines}], {"q1": q}, site)
    assert len(result) == 1 and result[0]["target_rank"] == "#2" and result[0]["peer_rank"] == "#1"
    absent = _same_response_peer_rows([peer], [], [{**header, **peer_lines,
                                      "target_appeared": False, "target_position": None}], {"q1": q}, site)
    assert absent[0]["target_rank"] == "Not listed"
