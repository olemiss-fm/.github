#!/usr/bin/env python3
"""End-to-end check of semgrep_ci.py scan + report with the pinned Semgrep image (ops#2041).

Builds fixture git repos the way a PR checkout looks (a base commit, then the PR's commit) and runs
the same scan and report the workflow runs, so the diff-aware path ("only new findings", Semgrep's
baseline pass) is proven, not assumed. Needs docker. The image is read from semgrep.yml, so the
check always runs the image the workflow pins.

    python3 scripts/semgrep/tests/e2e_scan.py

Exit 0 when every case behaves as stated, 1 otherwise.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
HELPER = HERE.parent / "semgrep_ci.py"
WORKFLOW = HERE.parents[2] / ".github" / "workflows" / "semgrep.yml"

RULES = {
    "rules": [
        {
            "id": "e2e.eval",
            "pattern": "eval(...)",
            "languages": ["python"],
            "message": "eval",
            "severity": "ERROR",
        },
        {
            "id": "e2e.exec",
            "pattern": "exec(...)",
            "languages": ["python"],
            "message": "exec",
            "severity": "WARNING",
        },
    ]
}

BASE_APP = "import sys\n\nx = sys.argv[1]\neval(x)\n"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "e2e",
    "GIT_AUTHOR_EMAIL": "e2e@example.invalid",
    "GIT_COMMITTER_NAME": "e2e",
    "GIT_COMMITTER_EMAIL": "e2e@example.invalid",
}


def pinned_image() -> str:
    found = re.findall(r"^\s*SEMGREP_IMAGE:\s*(\S+)", WORKFLOW.read_text(encoding="utf-8"), flags=re.M)
    if len(found) != 1 or "@sha256:" not in found[0]:
        raise SystemExit(f"e2e: expected one digest-pinned SEMGREP_IMAGE in {WORKFLOW}, found {found}")
    return found[0]


def git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    # git from PATH, as on the runner
    cmd = ["git", "-C", str(repo), *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True, env=env).stdout.strip()  # noqa: S603


def fixture(root: Path, name: str, head_files: dict[str, str]) -> tuple[Path, str]:
    """A repo with the base commit, then one PR commit writing head_files; returns (repo, base sha)."""
    repo = root / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text(BASE_APP, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    for path, text in head_files.items():
        (repo / path).write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "pr")
    return repo, base


def run(repo: Path, out: Path, image: str, rules: Path, mode: str, base: str) -> tuple[int, int, dict]:
    """(scan exit, report exit, semgrep JSON)."""
    out.mkdir()
    scan = subprocess.run(  # noqa: S603 - our own helper, fixed arguments
        [
            sys.executable,
            str(HELPER),
            "scan",
            "--image",
            image,
            "--rules",
            str(rules),
            "--out",
            str(out),
            "--mode",
            mode,
            "--baseline",
            base,
            "--label",
            "fm.semgrep-e2e",
        ],
        cwd=repo,
        check=False,
    )
    report = subprocess.run(  # noqa: S603 - our own helper, fixed arguments
        [sys.executable, str(HELPER), "report", "--mode", mode, "--input", str(out / "semgrep.json")],
        check=False,
        capture_output=True,
        text=True,
    )
    print(report.stdout[-1500:])
    doc = json.loads((out / "semgrep.json").read_text()) if (out / "semgrep.json").exists() else {}
    return scan.returncode, report.returncode, doc


def found(doc: dict) -> list[tuple[str, str, int]]:
    return sorted((r["check_id"], r["path"], r["start"]["line"]) for r in doc.get("results", []))


def main() -> int:
    image = pinned_image()
    failures = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        rules = root / "rules.json"
        rules.write_text(json.dumps(RULES), encoding="utf-8")
        shifted = "# one\n# two\n" + BASE_APP
        big_pad = "# padding line to push this file past Semgrep's 1 MB default target limit\n" * 15000
        cases = [
            # name, files the PR writes, mode, expected report exit, expected findings
            ("new-finding-and-shift", {"app.py": shifted + "eval(x + '1')\n"}, "diff", 1, [("e2e.eval", "app.py", 7)]),
            ("shift-only", {"app.py": shifted}, "diff", 0, []),
            ("warning-only", {"app.py": BASE_APP + "exec(x)\n"}, "diff", 0, [("e2e.exec", "app.py", 5)]),
            ("changed-file-over-1mb", {"big.py": big_pad + "eval(y)\n"}, "diff", 1, [("e2e.eval", "big.py", 15001)]),
            ("docs-only", {"README.md": "docs\n"}, "diff", 0, []),
            (
                "full-scan-reports-all",
                {"app.py": BASE_APP + "eval(x)\n"},
                "full",
                0,
                [("e2e.eval", "app.py", 4), ("e2e.eval", "app.py", 5)],
            ),
        ]
        for name, files, mode, want_rc, want in cases:
            repo, base = fixture(root, name, files)
            out = root / f"{name}-out"
            scan_rc, rc, doc = run(repo, out, image, rules, mode, base)
            got = found(doc)
            sarif_ok = mode == "diff" or (out / "semgrep.sarif").is_file()
            ok = scan_rc == 0 and rc == want_rc and got == want and sarif_ok
            print(
                f"{'PASS' if ok else 'FAIL'} {name}: scan {scan_rc}, report {rc} (want {want_rc}), "
                f"findings {got} (want {want}){'' if sarif_ok else ', no SARIF'}"
            )
            if not ok:
                failures.append(name)
    print(
        f"e2e: {len(cases) - len(failures)} of {len(cases)} cases pass" + (f"; failed: {failures}" if failures else "")
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
