"""Use balanced same-query positions from complete saved answers, not a curated shortlist."""
from outreach_agent.business_brief import _comparison_snapshot
from outreach_agent.report_quality import GROUNDED_PLATFORM, SEARCH_PLATFORM

SITE = "https://own.example/"

def observed(qid, own, order):
    annotations = [{"id": f"{qid}-c{n}", "url": "https://peer.example/"+str(n)}
                   for n,_ in order]
    return {"query_id":qid, "platform_id":GROUNDED_PLATFORM, "target_position":own,
            "target_appeared":own is not None, "citation_evidence":annotations,
            "recommendation_entries":[{"position":n, "name":name, "is_target":False,
                "evidence_ids":[f"{qid}-c{n}"], "citation_urls":[f"https://peer.example/{n}"]}
                for n,name in order]}


def test_every_recorded_ai_position_across_queries_survives_absent_curated_peers():
    queries={key:{"id":key,"text":key} for key in ("general","breakfast","history","pets","access")}
    captures=[observed("general",1,[(2,"Other Inn"),(3,"Third Inn")])]
    captures.extend(observed(key,2,[(3,"Third Inn"),(1,"Other Inn")])
                    for key in ("breakfast","history","pets"))
    displayed=_comparison_snapshot([],captures,queries,SITE)
    assert set(displayed)==set(queries)-{"access"}
    assert displayed["general"][GROUNDED_PLATFORM]==[("#1",[(2,"Other Inn"),(3,"Third Inn")])]
    for key in ("breakfast","history","pets"):
        assert displayed[key][GROUNDED_PLATFORM]==[("#2",[(1,"Other Inn"),(3,"Third Inn")])]


def test_search_peer_requires_exact_query_and_source_while_ai_comes_from_answer():
    queries={"q":{"id":"q","text":"same question"}}
    search={"query_id":"q","platform_id":SEARCH_PLATFORM,"target_position":1,"target_appeared":True,
            "results":[{"rank":2,"url":"https://peer.example/2","source_id":"exact","is_target":False}]}
    ai=observed("q",2,[(1,"Other Inn")])
    ai["recommendation_entries"].append({"position":3,"name":"Invented","is_target":False,
                                        "citation_urls":["https://wrong.example"],"evidence_ids":["absent"]})
    peer={"position":2,"name":"Other Inn","url":"https://peer.example/2","observed":True,
          "evidence_ids":["exact"],"platform_id":SEARCH_PLATFORM,"query_id":"q"}
    cross={**peer,"name":"Wrong query","query_id":"other"}
    wrong_source={**peer,"name":"Wrong source","evidence_ids":["not this result"]}
    ai["recommendation_entries"].append({"position":4,"name":"Uncited Inn","is_target":False,
                                        "evidence_ids":[],"citation_urls":[]})
    displayed=_comparison_snapshot([cross,wrong_source,peer],[ai,search],queries,SITE)
    assert displayed["q"][GROUNDED_PLATFORM]==[("#2",[(1,"Other Inn"),(4,"Uncited Inn (not cited)")])]
    assert displayed["q"][SEARCH_PLATFORM]==[("#1",[(2,"Other Inn")])]
