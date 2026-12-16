"""Owner brief: safe evidence display and explicit non-deployment outcomes."""

from copy import deepcopy
from pathlib import Path
from runpy import run_path
from xml.etree import ElementTree
from zipfile import ZipFile

from docx import Document

from outreach_agent.business_brief import generate_business_brief
from outreach_agent.report_quality import (
    EXPERIMENT_FINAL_VERSION, GROUNDED_PLATFORM, SOURCE_METRICS, SOURCE_PROTOCOL,
)


def representative():
    fixtures=run_path(str(Path(__file__).with_name("rebuild")/"test_platform.py"))
    job={"invitation_id":"fixture-invitation","submission_id":"fixture-submission"}
    result,certificate=fixtures["_depth_case"](job)
    result["report_version"]=EXPERIMENT_FINAL_VERSION
    evidence=result["report_evidence"]
    site=evidence["identity"]["website"]
    original=evidence["controlled_intervention"]
    for r in original["samples"]:
        r.update(answer="Saved fixture answer [1]",citation_count=1,pawc=1,visibility_score=1)
    for r in original["paired_deltas"]:
        r.update(citation_count=0,pawc=0,visibility_score=0)
    tested=evidence["recommendations"][-1]
    page=next(row for row in evidence["pages"] if row["id"]==tested["evidence_ids"][0])
    certificate.update(protocol=SOURCE_PROTOCOL,mode="source_only_fact_extraction",
        environment="controlled_single_first_party_context",references=[],
        fact_checks=[{"id":"gold","page_id":page["id"],"quote":tested["original_quote"],
                      "criterion":"in Cambridge, Massachusetts"}],
        target_source={"evidence_id":page["id"],"url":tested["page_url"],"content_sha256":certificate["original_sha256"],
                        "snapshot_sha256":page["content_sha256"],"captured_at":"2026-12-16T14:30:00+00:00"})
    for sample in certificate["samples"]:
        treatment=sample["condition"]=="treatment"
        sample["metrics"]={"target_source_cited":int(treatment),"fact_quote_support":1 if treatment else None,
            "required_fact_coverage":int(treatment),"required_facts_recovered":["gold"] if treatment else [],
            "emitted_fact_quotes":int(treatment),"supported_fact_quotes":int(treatment)}
    for arm, block in certificate["arms"].items():
        for key in set(block)-set(SOURCE_METRICS)-{"valid_samples"}:
            del block[key]
        if arm=="original":
            block["target_source_cited"]["mean"]=0
            block["fact_quote_support"]={"mean":None,"scored_samples":0}
    for delta in certificate["paired_deltas"]:
        delta.update(target_source_cited=1,fact_quote_support=None)
        for key in set(delta)-set(SOURCE_METRICS)-{"pair_index"}:
            del delta[key]

    known=deepcopy(tested)
    known.update(id="third-proposal",section="What to bring",
                 related_query_ids=["q2"],proposed_copy=tested["proposed_copy"]+" Review your current draft before visiting.")
    evidence["recommendations"].append(known)
    evidence["findings"].append(dict(evidence["findings"][-1],id="third-finding",section="What to bring"))
    baseline=evidence["visibility"]["observations"]
    for row in baseline:
        if row["platform_id"]=="exa":
            row["results"].append({"rank":2,"title":"Official site","url":site,
                                   "source_id":row["source_id"]+":site","is_target":True})
            row.update(target_appeared=True,target_position=2)
    exa=next(row for row in baseline if row["platform_id"]=="exa")
    ai=next(row for row in baseline if row["platform_id"]==GROUNDED_PLATFORM and row["query_id"]=="q2")
    queries,expanded,live=[],[],[]
    for index in (4,5):
        ident=f"q{index}"
        query={"id":ident,"text":f"Which studios offer an evening workshop option {index}?",
               "category":"workshop","intent":f"follow-up {index}","evidence_ids":["home"]}
        evidence["queries"].append(query)
        queries.append(query)
        more=deepcopy(exa)
        more.update(query_id=ident,source_id=f"exa-extra:{ident}")
        if index==5:
            more.update(results=[],target_appeared=False,target_position=None)
        expanded.append(more)
        baseline.append({"platform_id":GROUNDED_PLATFORM,"query_id":ident,"status":"UNAVAILABLE","target_resolution":"UNSAMPLED"})
        row=deepcopy(ai)
        row.update(query_id=ident,source_id=f"live:{ident}",provider_response_id=f"response:{ident}")
        if index==5:
            row.update(status="UNAVAILABLE",target_resolution="FAILED",target_appeared=None)
        live.append(row)
    evidence["deep_study"]["expanded_discovery"]={"status":"COMPLETE","protocol":"bounded-geo-depth/v1",
        "platform_id":"exa","queries":queries,"observations":expanded}
    evidence["final_study"]={"expanded_grounded":{"status":"PARTIAL","platform_id":GROUNDED_PLATFORM,
        "queries":queries,"observations":live},
        "competitive_evaluation":{"status":"NOT_RUN","reason":"No first-party peer passage supports the same question."}}
    return result


def test_business_brief_shows_five_sections_without_merging_evidence(tmp_path):
    result=representative()
    before=deepcopy(result)
    path=generate_business_brief(result,tmp_path/"owner.docx")
    assert result==before
    doc=Document(path)
    root=ElementTree.fromstring(ZipFile(path).read("word/document.xml"))
    all_text="\n".join(e.text or "" for e in root.findall(".//{*}t"))
    lower=" ".join(all_text.casefold().split())
    for phrase in ("start here","consider next","keep as is","no usable response","cites official site",
                   "what the wording tests found","website copy and placement","for the business owner",
                   "for the research team","position when stated"):
        assert phrase in lower, phrase
    assert any(coverage in lower for coverage in ("4/5","4 of 5","4 out of 5"))
    assert "recommended in usable ai answers 4 of 4" in lower
    assert "website pages analyzed 2" in lower
    assert "completed experiments 2" in lower
    assert "case budget" not in lower and "response record" not in lower
    # Four paragraph-level boundaries, without blank break paragraphs that
    # can spill onto an otherwise empty page when a preceding table is full.
    breaks=[node for node in root.findall(".//{*}pageBreakBefore") if "0" not in node.attrib.values()]
    assert len(breaks)==4
    assert "Website" in doc.core_properties.title


def test_business_brief_does_not_call_unvalidated_pair_tested(tmp_path):
    result=representative()
    result["report_evidence"]["deep_study"]["evaluations"][0]["samples"][-1]["provider_response_id"]="depth-1-original"
    path=generate_business_brief(result,tmp_path/"rejected.docx")
    root=ElementTree.fromstring(ZipFile(path).read("word/document.xml"))
    strings=" ".join((e.text or "").casefold() for e in root.findall(".//{*}t"))
    assert "start here" not in strings
    assert "single-page test" not in strings
    assert "consider next" in strings
