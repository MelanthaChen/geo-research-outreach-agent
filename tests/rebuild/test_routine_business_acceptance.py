"""Offline, production-entry acceptance for ordinary Google Forms research."""
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
from io import BytesIO

import pytest
from docx import Document
from sqlalchemy import select

from outreach_agent import technical_brief
from outreach_agent.report_quality import GROUNDED_PLATFORM, SEARCH_PLATFORM
from outreach_v2 import worker
from outreach_v2.db import Database, deliveries, invitations, jobs, reports, report_reviews, submissions
from outreach_v2.integrations import OutcomeUncertain, SheetRead, verified_form_rows
from outreach_v2.migrate import parse
from outreach_v2.report_editions import edition_pair_metadata
from test_platform import _routine_envelope_fixture, candidate, db, invite, response

ROUTINE = "business-v3-routine-v1"
ROUTINE_STAGE = "BUSINESS_ROUTINE_RESEARCH"
EDITION_STAGE = "BUSINESS_REPORT_EDITIONS"
PROPERTY = "property-existing"
AUDIT = "fixture-ordinary-audit"


def _row(database):
    with database.transaction() as connection:
        return dict(connection.execute(select(jobs)).mappings().one())


def _report_rows(database):
    with database.transaction() as connection:
        return [dict(row) for row in connection.execute(select(reports)).mappings()]


def _no_delivery(database):
    with database.transaction() as connection:
        assert not connection.execute(select(report_reviews)).first()
        assert not connection.execute(select(deliveries)).first()


def _forbidden_mail():
    pytest.fail("Routine research must not initialize delivery or send mail.")


def _make_due(database):
    """Move only the isolated scheduler's test clock, not a research checkpoint."""
    with database.transaction(serialized=True) as connection:
        connection.execute(jobs.update().where(jobs.c.stage != worker.BUSINESS_REVIEW_STAGE).values(next_attempt_at=None))


def _fixture_forms(database):
    candidate(database)
    invite(database)
    floor=worker.business_intake_floor(database)
    after=(floor+timedelta(seconds=2)).isoformat()
    before=(floor-timedelta(seconds=2)).isoformat()
    fresh={**response(database),"Timestamp":after}
    fields=[name for name in fresh if name!="Timestamp"]
    schema={
        "settings":{"emailCollectionType":"VERIFIED"},
        "items":[{"title":field,"questionItem":{"question":{"questionId":str(i)}}}
                 for i,field in enumerate(fields)],
    }
    def recorded(ident, created):
        return {"responseId":ident,
            "respondentEmail":fresh["Business Email Address of the Authorized Company Representative"],
            "createTime":created,"lastSubmittedTime":created,
            "answers":{str(i):{"textAnswers":{"answers":[{"value":fresh[field]}]}}
                       for i,field in enumerate(fields)}}
    class Forms:
        reads=0

        def read(self, *, submitted_after):
            assert submitted_after==floor
            self.reads+=1
            records=verified_form_rows(schema,
                [recorded("ignored-before-intake",before),recorded("verified-routine-response",after)],
                list(fresh),submitted_after=submitted_after)
            assert [row.identity["response_id"] for row in records]==["verified-routine-response"]
            return SheetRead(records,"VERIFIED")

    return Forms()


def _routine_result(payload, *, expanded):
    invitation=payload["invitation_id"]
    submission=payload["consent"]["submission_id"]
    result=_routine_envelope_fixture({"invitation_id":invitation,"submission_id":submission})
    result.update(audit_id=AUDIT,property_id=PROPERTY)
    evidence=result["report_evidence"]
    if not expanded:
        return result
    original=evidence["visibility"]["observations"]
    exa=next(row for row in original if row["platform_id"]==SEARCH_PLATFORM)
    ai=next(row for row in original if row["platform_id"]==GROUNDED_PLATFORM and row["query_id"]=="q2")
    questions, web, answers = [], [], []
    for i,intent in enumerate(("after-work availability","materials to bring"),4):
        ident=f"q{i}"
        question={"id":ident,"text":f"Which Cambridge workshops explain {intent}?",
                  "category":"career services","intent":intent,"evidence_ids":["workshops"]}
        questions.append(question)
        evidence["queries"].append(question)
        for surface in (SEARCH_PLATFORM,GROUNDED_PLATFORM):
            original.append({"platform_id":surface,"query_id":ident,"status":"UNAVAILABLE",
                             "target_resolution":"UNSAMPLED"})
        extra=deepcopy(exa)
        extra.update(query_id=ident,source_id=f"expanded-search:{ident}",results=[],
                     target_appeared=False,target_position=None)
        web.append(extra)
        answer=deepcopy(ai)
        answer.update(query_id=ident,source_id=f"expanded-answer:{ident}",provider_response_id=f"answer-id:{ident}")
        answers.append(answer)
    evidence["deep_study"]["expanded_discovery"]={
        "status":"COMPLETE","protocol":"bounded-geo-depth/v1","platform_id":SEARCH_PLATFORM,
        "queries":questions,"observations":web}
    evidence["final_study"]={
        "expanded_grounded":{"status":"COMPLETE","platform_id":GROUNDED_PLATFORM,
                             "queries":questions,"observations":answers},
        "competitive_evaluation":{"status":"NOT_RUN","reason":"No eligible matched comparison was available."}}
    return result


class _OfflineEngine:
    """The only transport boundary in these tests; the worker runs unchanged."""

    def __init__(self, *, expanded=False, lose_completion_reply=False, mutate_result=None):
        self.mutate_result=mutate_result
        self.expanded=expanded
        self.lose_completion_reply=lose_completion_reply
        self.payload=None
        self.key=None
        self.state=None
        self.submits=0
        self.advances=0

    def reconcile(self,key):
        if self.key is not None:
            assert key==self.key
        return deepcopy(self.state)

    def start_business(self,key,payload):
        assert self.key is None, "The same Engine job must never be submitted twice"
        assert payload["report_version"]==ROUTINE
        assert payload["consent"]["research_authorization"]=="YES"
        assert payload["consent"]["submission_id"]
        assert payload["identity"]["website"]=="https://geo-ai-resume.vercel.app"
        assert key=="outreach-v2:"+payload["invitation_id"]+":"+ROUTINE
        assert "case_budget_ceiling_usd" not in payload
        self.payload=deepcopy(payload)
        self.key=key
        self.submits+=1
        self.state={"job_id":key,"status":"QUEUED","property_id":PROPERTY}
        return deepcopy(self.state)

    def start_versioned(self,*args,**kwargs):
        pytest.fail("Routine depth must execute within the first Engine job, never as an admin follow-up.")

    def advance(self,key):
        assert self.key==key
        assert self.advances==0, "A saved terminal result is never advanced, even after a lost reply"
        self.advances+=1
        self.state={"job_id":key,"status":"COMPLETED","property_id":PROPERTY,"audit_id":AUDIT,
                    "result":_routine_result(self.payload,expanded=self.expanded)}
        if self.mutate_result:
            self.mutate_result(self.state["result"]["report_evidence"])
        if self.lose_completion_reply:
            self.lose_completion_reply=False
            raise OutcomeUncertain("The simulated transport lost a reply after Engine durably completed.")
        return deepcopy(self.state)


def _tick(database, engine, *, forms=None):
    return worker.tick(database,sheets=forms,ingest_forms=forms is not None,
                       engine_factory=engine,mail_factory=_forbidden_mail,
                       business_queue=True,max_jobs=1)


def _assert_review_pair(database, result_id, *, expanded):
    job=_row(database)
    assert job["stage"]==worker.BUSINESS_REVIEW_STAGE and job["status"]=="COMPLETED"
    assert job["result_id"]==result_id and parse(job["result"])["report_version"]==ROUTINE
    all_docs=_report_rows(database)
    assert len(all_docs)==3 and {row["result_id"] for row in all_docs}=={result_id}
    original=next(row for row in all_docs if row["is_active"])
    with database.transaction() as connection:
        pair=edition_pair_metadata(connection,original["id"])
        assert pair and pair["source_report_id"]==original["id"]
        assert pair["business"]["kind"]=="business" and pair["technical"]["kind"]=="technical"
        assert worker.report_admission(connection,job["id"],original["id"])["admission_mode"]=="ordinary"
    assert len({item["sha256"] for item in all_docs})==3
    for kind in ("business","technical"):
        row=next(doc for doc in all_docs if doc["id"]==pair[kind]["id"])
        assert row["sha256"]==sha256(row["document"]).hexdigest()==pair[kind]["sha256"]
        doc=Document(BytesIO(row["document"]))
        visible="\n".join([paragraph.text for paragraph in doc.paragraphs] +
                         [cell.text for table in doc.tables for tr in table.rows for cell in tr.cells])
        if kind=="business":
            assert "Website improvement plan" in visible
            assert ("Which Cambridge workshops explain materials to bring?" in visible) is expanded
        else:
            assert "Technical" in visible
    _no_delivery(database)


@pytest.mark.parametrize("expanded",[False,True],ids=["valid-stopping-point","deeper-result"])
def test_verified_forms_to_one_routine_job_and_two_report_editions(db,expanded):
    forms=_fixture_forms(db)
    engine=_OfflineEngine(expanded=expanded,lose_completion_reply=True)
    interrupted=_tick(db,lambda:engine,forms=forms)
    assert interrupted["invocation_status"]=="ATTENTION_REQUIRED"
    assert _row(db)["stage"]==ROUTINE_STAGE
    assert engine.submits==engine.advances==1 and not _report_rows(db)
    for _ in range(6):
        _make_due(db)
        _tick(db,lambda:engine,forms=forms)
        if _row(db)["stage"]==worker.BUSINESS_REVIEW_STAGE:
            break
    result_id=engine.state["result"]["record_id"]
    _assert_review_pair(db,result_id,expanded=expanded)
    assert engine.submits==engine.advances==1
    saved=parse(_row(db)["result"])["report_evidence"]["final_study"]["expanded_grounded"]
    assert saved["status"]==("COMPLETE" if expanded else "UNAVAILABLE")
    assert len(saved["observations"])==(2 if expanded else 0)
    assert forms.reads>=2
    with db.transaction() as connection:
        records=connection.execute(select(submissions)).mappings().all()
        assert len(records)==1 and records[0]["status"]=="AUTHORIZED"
    idle=_tick(db,lambda:pytest.fail("A ready report must not re-enter Engine research."),forms=forms)
    assert idle["processed_stages"]==0
    assert len(_report_rows(db))==3


def test_routine_presentation_failure_recovers_same_result_after_restart(db,monkeypatch):
    forms=_fixture_forms(db)
    engine=_OfflineEngine(expanded=True)
    original_renderer=technical_brief.build_technical_docx
    attempted=[]
    def interrupt(*args,**kwargs):
        attempted.append(kwargs["result"]["record_id"])
        raise RuntimeError("isolated test: presentation renderer failed")
    monkeypatch.setattr(technical_brief,"build_technical_docx",interrupt)
    for turn in range(5):
        _make_due(db)
        _tick(db,lambda:engine,forms=forms if turn==0 else None)
        if attempted:
            break
    assert engine.submits==engine.advances==1
    result_id=engine.state["result"]["record_id"]
    assert attempted==[result_id]
    saved=_row(db)
    assert saved["result_id"]==result_id and saved["stage"]==EDITION_STAGE
    assert saved["status"]=="RETRY_PENDING"
    assert all(row["result_id"]==result_id for row in _report_rows(db))
    assert len(_report_rows(db))<=1, "A failed technical render must not expose one unpaired sibling"
    _no_delivery(db)

    monkeypatch.setattr(technical_brief,"build_technical_docx",original_renderer)
    uri=str(db.engine.url)
    db.engine.dispose()
    restarted=Database(uri)
    restarted.initialize()
    for _ in range(5):
        _make_due(restarted)
        _tick(restarted,lambda:pytest.fail("Presentation retry must use the persisted result only."))
        if _row(restarted)["stage"]==worker.BUSINESS_REVIEW_STAGE:
            break
    _assert_review_pair(restarted,result_id,expanded=True)
    _no_delivery(restarted)


def test_revoked_consent_stops_routine_resume_before_any_action(db):
    forms=_fixture_forms(db)
    engine=_OfflineEngine(expanded=True,lose_completion_reply=True)
    _tick(db,lambda:engine,forms=forms)
    assert _row(db)["stage"]==ROUTINE_STAGE and not _report_rows(db)
    with db.transaction(serialized=True) as connection:
        connection.execute(invitations.update().values(consent_status="WITHDRAWN"))
    _make_due(db)
    idle=_tick(db,lambda:pytest.fail("Revoked consent must block even read-only routine resume."))
    assert idle["processed_stages"]==0
    assert not _report_rows(db)
    _no_delivery(db)



@pytest.mark.parametrize("defect",["unsettled-ledger","missing-ledger-status","over-ceiling","duplicate-paired-response"])
def test_routine_keeps_invalid_ledger_or_certificate_out_of_release_queue(db,defect):
    def mutate(evidence):
        budget=evidence["provider_budget"]
        if defect=="unsettled-ledger":
            budget["unresolved_provider_usage"]=True
        elif defect=="missing-ledger-status":
            budget.pop("unresolved_provider_usage")
        elif defect=="over-ceiling":
            budget["reserved_or_accounted_usd"]=budget["configured_ceiling_usd"]+.01
        else:
            samples=evidence["deep_study"]["evaluations"][0]["samples"]
            samples[-1]["provider_response_id"]=samples[0]["provider_response_id"]

    forms=_fixture_forms(db)
    engine=_OfflineEngine(expanded=True,mutate_result=mutate)
    result=_tick(db,lambda:engine,forms=forms)
    saved=_row(db)
    assert result["business_report"]["quality_status"]=="INCOMPLETE_DRAFT"
    assert saved["status"]=="DRAFT_INCOMPLETE"
    assert "traceable paired" in saved["error"] if defect=="duplicate-paired-response" else "cumulative research budget" in saved["error"]
    artifacts=_report_rows(db)
    assert len(artifacts)==1 and artifacts[0]["result_id"]==saved["result_id"]
    with db.transaction() as connection:
        assert edition_pair_metadata(connection,artifacts[0]["id"]) is None
    idle=_tick(db,lambda:pytest.fail("An incomplete routine draft must not trigger another Engine run."))
    assert idle["processed_stages"]==0 and engine.submits==engine.advances==1
    _no_delivery(db)
