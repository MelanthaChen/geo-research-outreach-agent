from outreach_agent.business_reporting import _draft_diagnostics


def test_only_allowlisted_diagnostics_from_unresolved_evidence_are_reported():
    e = {"completion_analysis": {"diagnostics": [
        {"code": ["invalid"]}, {"code": "private raw response"},
        {"code": "INVALID_SOURCE_SELECTION"}, {"code": "INVALID_SOURCE_SELECTION"},
    ]}, "visibility": {"observations": [{
        "target_resolution": "VERIFIED_PRESENT",
        "identity_diagnostics": [{"code": "ROBOTS_POLICY_UNAVAILABLE_OR_RESTRICTED"}],
    }]}}
    assert len(_draft_diagnostics(e)) == 1
    assert "factual sources" in _draft_diagnostics(e)[0]
    e["visibility"]["observations"][0]["target_resolution"] = "UNRESOLVED"
    assert len(_draft_diagnostics(e)) == 2
    assert all("private" not in note for note in _draft_diagnostics(e))
