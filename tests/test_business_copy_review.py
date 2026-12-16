"""Copy-review page actions, source preservation and native Word markup."""

from copy import deepcopy
from pathlib import Path
from zipfile import ZipFile
from xml.etree import ElementTree

from outreach_agent.business_brief import _copy_brief_card, _copy_brief_diff, _copy_brief_operation, _document


def _edit(placement, proposed="This room accepts one dog."):
    return {"id": "local-fixture", "section": "Room options", "page_url": "https://example.org/rooms",
            "original_quote": "The Garden Room looks over the courtyard.",
            "proposed_copy": proposed, "placement": placement,
            "implementation": "Keep the links and surrounding text.",
            "evidence_ids": ["rooms", "policy"]}


def _para_text(node):
    return "".join(n.text or "" for n in node.findall(".//{*}t"))


def test_insert_before_or_after_has_copy_ready_paragraph_and_editable_context(tmp_path):
    case = _edit("Insert immediately after the quoted sentence.")
    before = deepcopy(case)
    doc = _document("Example")
    _copy_brief_card(doc, case, "Review first", {"policy": {"url": "https://example.org/policies"}})
    path = Path(tmp_path) / "review.docx"
    doc.save(path)
    assert case == before
    with ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))
        rels = archive.read("word/_rels/document.xml.rels")
    assert b"https://example.org/rooms" in rels and b"https://example.org/policies" in rels
    after = root.findall(".//{*}tbl")[-1].findall("./{*}tr")[-1].findall("./{*}tc")[1]
    assert [_para_text(p) for p in after.findall("./{*}p")] == [case["original_quote"], case["proposed_copy"]]
    assert not after.findall("./{*}p")[0].findall(".//{*}u")
    assert after.findall("./{*}p")[1].findall(".//{*}u")
    assert not root.findall(".//{*}strike")
    assert _copy_brief_operation(_edit("Insert before the existing quote."),"Untested") == "before"


def test_replacements_mark_additions_and_removals_and_hold_overrides_action(tmp_path):
    before, after = _copy_brief_diff("Select the north entrance.", "Select the south entrance.")
    assert [(part,state) for part,state in before if state == "remove"] == [("north","remove")]
    assert [(part,state) for part,state in after if state == "add"] == [("south","add")]
    case = _edit("Replace the quoted sentence.", "The Garden Room looks over the stream.")
    assert _copy_brief_operation(case, "Defer") == "hold"
    assert _copy_brief_operation(_edit("Add a paragraph to this section."),"Untested") == "confirm"
    doc = _document("Example")
    _copy_brief_card(doc, case, "Defer", {})
    path = Path(tmp_path) / "hold.docx"
    doc.save(path)
    with ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    assert root.findall(".//{*}strike")
    assert "Reference only" in _para_text(root)
    assert "Paste the full passage" not in _para_text(root)
