#!/usr/bin/env python3
"""Classify changed files for the required report-quality check."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys


REPORT_SCOPE = re.compile(r"report|docx|geo_result|delivery", re.I)
INVITATION_SCOPE = re.compile(r"invitation|approve_batch|generation|generate|batch", re.I)
DEPENDENCY_FILES = re.compile(r"(^|/)(pyproject\.toml|uv\.lock|requirements[^/]*\.txt|setup\.py)$")
REPORT_DEPENDENCY_TOKENS = re.compile(
    r"/api/reports|report_step|report_delivery|validate_report_template|report_reviews|"
    r"report_id|reports\.|REPORT_|document_sha256|GraphReports|outreach_agent\.reporting|"
    r"OUTREACH_REPORT_TEMPLATE",
    re.I,
)
DIRECT_REPORT_PATHS = {
    "src/outreach_agent/reporting.py",
    "src/outreach_agent/geo_result_delivery.py",
    "src/outreach_agent/research_lifecycle.py",
    "scripts/docx_report_qa.py",
    "scripts/build_report_qa_fixture.py",
    "scripts/build_company_geo_report_template.py",
    "scripts/generate_geo_integration_report.py",
    "scripts/generate_whisker_haven_report.py",
    "tests/test_reporting.py",
    "tests/test_geo_result_delivery.py",
    "tests/test_report_content_quality.py",
    "tests/test_report_versioning.py",
}


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True)


def changed_hunks(base: str, head: str, path: str) -> list[tuple[int, int, int, int]]:
    diff = git("diff", "--unified=0", f"{base}...{head}", "--", path)
    hunks = []
    for line in diff.splitlines():
        match = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if match:
            old_start, old_count, new_start, new_count = match.groups()
            hunks.append((int(old_start), 1 if old_count is None else int(old_count),
                          int(new_start), 1 if new_count is None else int(new_count)))
    return hunks


def source_at(revision: str, path: str) -> str:
    try:
        return git("show", f"{revision}:{path}")
    except subprocess.CalledProcessError:
        return ""


def callable_at(source: str, line: int) -> str:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ""
    candidates: list[tuple[int, str]] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
            end = getattr(node, "end_lineno", node.lineno)
            if start <= line <= end:
                candidates.append((end - start, node.name))
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return min(candidates)[1] if candidates else ""


def hunk_text(base: str, head: str, path: str, hunks: list[tuple[int, int, int, int]]) -> str:
    old_source, new_source = source_at(base, path).splitlines(), source_at(head, path).splitlines()
    snippets: list[str] = []
    for old_start, old_count, new_start, new_count in hunks:
        if new_count:
            snippets.extend(new_source[new_start - 1 : new_start - 1 + new_count])
        if old_count:
            snippets.extend(old_source[old_start - 1 : old_start - 1 + old_count])
    return "\n".join(snippets)


def classify_scope(base: str, head: str, path: str) -> tuple[bool, bool]:
    """Return (report-related, Outreach invitation regression-related)."""
    if path in DIRECT_REPORT_PATHS or (path.startswith("templates/") and "report" in path.lower()):
        return True, False
    if DEPENDENCY_FILES.search(path) or path.startswith("config/report"):
        return True, True
    if path == ".github/workflows/report-quality.yml" or path.startswith(".github/scripts/"):
        return False, False

    python_scope = path.endswith(".py") and (
        path.startswith(("src/outreach_v2/", "src/outreach_agent/", "tests/"))
    )
    if not python_scope:
        return False, False

    hunks = changed_hunks(base, head, path)
    old_source, new_source = source_at(base, path), source_at(head, path)
    report = invitation = False
    for old_start, old_count, new_start, new_count in hunks:
        for source, start, count in ((old_source, old_start, old_count), (new_source, new_start, new_count)):
            for line in range(start, start + max(count, 1)):
                symbol = callable_at(source, line)
                if REPORT_SCOPE.search(symbol) or (path == "src/outreach_v2/worker.py" and symbol == "tick"):
                    report = True
                if INVITATION_SCOPE.search(symbol):
                    invitation = True
        snippet = hunk_text(base, head, path, [(old_start, old_count, new_start, new_count)])
        if REPORT_DEPENDENCY_TOKENS.search(snippet):
            report = True
        if path == "src/outreach_v2/integrations.py" and re.search(r"\breport\b", snippet, re.I):
            report = True
        if path in {"src/outreach_v2/db.py", "src/outreach_v2/service.py"}:
            if re.search(r"\b(reports|report_reviews|deliveries|report_id|document_sha256|GraphReports)\b", snippet, re.I):
                report = True
    return report, invitation


def main() -> None:
    base = os.environ.get("PR_BASE_SHA")
    head = os.environ.get("GITHUB_SHA")
    event = os.environ.get("GITHUB_EVENT_NAME")
    if event == "push":
        before = os.environ.get("PUSH_BEFORE_SHA", "")
        if before and before != "0" * 40:
            base = before
    if not base or not head:
        raise SystemExit("PR_BASE_SHA/PUSH_BEFORE_SHA and GITHUB_SHA are required")

    files = git("diff", "--name-only", f"{base}...{head}").splitlines()
    frontend = any(path.startswith("src/outreach_v2/static/") or path == "tests/rebuild/test_sidebar_cleanup.py" for path in files)
    report = False
    invitation = False
    for path in files:
        report_change, invitation_change = classify_scope(base, head, path)
        report |= report_change
        invitation |= invitation_change

    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as stream:
            stream.write(f"frontend={str(frontend).lower()}\n")
            stream.write(f"report={str(report).lower()}\n")
            stream.write(f"invitation={str(invitation).lower()}\n")
    print(f"Detected frontend={str(frontend).lower()} report={str(report).lower()} invitation={str(invitation).lower()}")


if __name__ == "__main__":
    main()
