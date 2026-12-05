#!/usr/bin/env python3
"""Select focused regression groups for the required report-quality check."""

import os
import subprocess
from pathlib import Path


def main() -> None:
    base = os.environ.get("PR_BASE_SHA")
    head = os.environ.get("GITHUB_SHA")
    if os.environ.get("GITHUB_EVENT_NAME") == "push":
        before = os.environ.get("PUSH_BEFORE_SHA", "")
        if before and before != "0" * 40:
            base = before
    if not base or not head:
        raise SystemExit("PR_BASE_SHA/PUSH_BEFORE_SHA and GITHUB_SHA are required")

    changed = subprocess.check_output(
        ["git", "diff", "--name-only", f"{base}...{head}"], text=True
    ).splitlines()
    frontend = any(
        path.startswith("src/outreach_v2/static/")
        or path == "tests/rebuild/test_sidebar_cleanup.py"
        for path in changed
    )
    report = any(
        path in {
            "src/outreach_agent/reporting.py",
            "src/outreach_agent/geo_result_delivery.py",
            "src/outreach_agent/research_lifecycle.py",
            "scripts/docx_report_qa.py",
            "scripts/build_report_qa_fixture.py",
            "tests/test_reporting.py",
            "tests/test_geo_result_delivery.py",
            "tests/test_report_content_quality.py",
            "tests/test_report_versioning.py",
        }
        or (path.startswith("templates/") and "report" in path.lower())
        or Path(path).name in {"pyproject.toml", "uv.lock", "setup.py"}
        or any(token in path.lower() for token in ("report", "docx", "geo_result", "delivery"))
        for path in changed
    )
    invitation = any(
        any(token in path.lower() for token in ("invitation", "approve_batch", "generation", "generate", "batch"))
        or path == "src/outreach_v2/template.py"
        or Path(path).name in {"pyproject.toml", "uv.lock", "setup.py"}
        for path in changed
    )
    values = {"frontend": frontend, "report": report, "invitation": invitation}
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as stream:
            for key, value in values.items():
                stream.write(f"{key}={str(value).lower()}\n")
    print("Detected " + " ".join(f"{key}={str(value).lower()}" for key, value in values.items()))


if __name__ == "__main__":
    main()
