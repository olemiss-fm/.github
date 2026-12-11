#!/usr/bin/env python3
"""Helpers for the shared Semgrep workflow (.github/workflows/semgrep.yml, olemiss-fm/ops#2041).

  rules   merge the registry packs the caller named into one rule file, minus every secrets rule
          (gitleaks and TruffleHog own secrets). Runs in the Semgrep container: it needs
          ruamel.yaml, which that image carries.
  report  read Semgrep's JSON output, write the job summary and the PR annotations, and give the
          verdict: on a diff scan a blocking finding fails the check; a full scan only reports.
          Standard library only, so it runs on the runner's own python3.

Exit codes: 0 pass, 1 a blocking finding on a diff scan, 2 the input could not be read or judged.
"""

from __future__ import annotations

import argparse
import collections
import json
import sys
from pathlib import Path

# Semgrep's legacy and current severity names. ERROR is the legacy name for HIGH.
BLOCKING = frozenset({"ERROR", "HIGH", "CRITICAL"})
REPORTING = frozenset({"WARNING", "MEDIUM", "INFO", "LOW"})
# Registry rules under this prefix are secret detectors even when p/secrets does not list them.
SECRETS_PREFIX = "generic.secrets."
MAX_ROWS = 100
MAX_ANNOTATIONS = 50


def load_pack(path: Path) -> list[dict]:
    """The `rules` list of one registry pack, or SystemExit(2) when the file is not one."""
    from ruamel.yaml import YAML  # only the rules command needs it; the Semgrep image has it

    try:
        doc = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # any parse failure is a refusal, never an empty pack
        raise SystemExit(f"semgrep_ci rules: {path} is not valid YAML: {exc}") from exc
    rules = doc.get("rules") if isinstance(doc, dict) else None
    if not isinstance(rules, list) or not rules:
        raise SystemExit(f"semgrep_ci rules: {path} has no rules list")
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("id"), str) or not rule["id"]:
            raise SystemExit(f"semgrep_ci rules: {path} has a rule without a string id")
    return rules


def is_secrets_rule(rule_id: str, secrets_ids: frozenset[str]) -> bool:
    return rule_id in secrets_ids or rule_id.startswith(SECRETS_PREFIX)


def merge_packs(packs: list[list[dict]], secrets_ids: frozenset[str]) -> tuple[list[dict], int]:
    """Every rule once (first pack wins on a repeated id), secrets rules dropped; and the drop count."""
    seen: set[str] = set()
    kept: list[dict] = []
    dropped: set[str] = set()
    for rules in packs:
        for rule in rules:
            rid = rule["id"]
            if rid in seen or rid in dropped:
                continue
            if is_secrets_rule(rid, secrets_ids):
                dropped.add(rid)
                continue
            seen.add(rid)
            kept.append(rule)
    return kept, len(dropped)


def cmd_rules(args: argparse.Namespace) -> int:
    secrets_ids = frozenset(r["id"] for r in load_pack(args.secrets))
    packs = [load_pack(p) for p in args.packs]
    kept, dropped = merge_packs(packs, secrets_ids)
    if not kept:
        raise SystemExit("semgrep_ci rules: no rules left after dropping the secrets rules")
    # JSON is YAML, so Semgrep reads it as a config file; json.dumps keeps every regex exact.
    args.out.write_text(json.dumps({"rules": kept}), encoding="utf-8")
    print(f"rules: {len(kept)} kept from {len(packs)} pack(s), {dropped} secrets rule(s) dropped")
    return 0


def severity_of(result: dict) -> str:
    sev = result.get("extra", {}).get("severity")
    return sev.upper() if isinstance(sev, str) else "UNKNOWN"


def is_blocking(severity: str) -> bool:
    # fail closed: a severity with no rule here blocks, so a new Semgrep name cannot slip through
    return severity not in REPORTING


def one_line(text: str, limit: int = 160) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def location(result: dict) -> tuple[str, int]:
    start = result.get("start") or {}
    return str(result.get("path", "?")), int(start.get("line") or 0)


def escape_data(text: str) -> str:
    """A GitHub workflow command's message: %, CR and LF escaped."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def escape_property(text: str) -> str:
    return escape_data(text).replace(":", "%3A").replace(",", "%2C")


def load_results(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"semgrep_ci report: cannot read Semgrep output {path}: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("results"), list):
        raise SystemExit(f"semgrep_ci report: {path} has no results list")
    for res in doc["results"]:
        if not isinstance(res, dict) or not isinstance(res.get("check_id"), str):
            raise SystemExit(f"semgrep_ci report: {path} has a result without a check_id")
    return doc


def render(doc: dict, mode: str) -> tuple[list[str], int, list[str]]:
    """The summary lines, the blocking count, and the annotation commands."""
    results = doc["results"]
    by_sev = collections.Counter(severity_of(r) for r in results)
    blocking = [r for r in results if is_blocking(severity_of(r))]
    scanned = len((doc.get("paths") or {}).get("scanned") or [])
    errors = doc.get("errors") or []
    unknown = sorted(s for s in by_sev if s not in BLOCKING | REPORTING)

    scope = "files this PR changes, new findings only" if mode == "diff" else "whole repository"
    lines = [f"## Semgrep ({scope})", ""]
    if mode == "diff":
        verdict = f"FAIL: {len(blocking)} blocking finding(s)" if blocking else "ok"
        lines.append(f"**{verdict}.** ERROR (HIGH, CRITICAL) fails the check; WARNING and INFO only report.")
    else:
        lines.append("Report only: a full scan never fails on findings.")
    lines += [
        "",
        f"Files scanned: {scanned}. Findings: {len(results)}. Semgrep errors (files it could not "
        f"fully parse or rules that timed out): {len(errors)}.",
        "",
    ]
    if unknown:
        lines += [f"Unknown severity, counted as blocking: {', '.join(unknown)}.", ""]
    if results:
        lines += ["| Severity | Findings |", "|---|---|"]
        lines += [f"| {sev} | {n} |" for sev, n in sorted(by_sev.items(), key=lambda kv: (-kv[1], kv[0]))]
        lines.append("")
    if mode == "full" and results:
        by_rule = collections.Counter((severity_of(r), r["check_id"]) for r in results)
        lines += ["### By rule", "", "| Severity | Rule | Findings |", "|---|---|---|"]
        lines += [
            f"| {sev} | `{rule}` | {n} |" for (sev, rule), n in sorted(by_rule.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        lines.append("")
    if mode == "diff" and results:
        ordered = sorted(results, key=lambda r: (not is_blocking(severity_of(r)), location(r)))
        lines += ["### Findings", "", "| Severity | Where | Rule | Message |", "|---|---|---|---|"]
        for res in ordered[:MAX_ROWS]:
            path, line = location(res)
            msg = one_line(res.get("extra", {}).get("message", "")).replace("|", "\\|")
            lines.append(f"| {severity_of(res)} | `{path}:{line}` | `{res['check_id']}` | {msg} |")
        if len(ordered) > MAX_ROWS:
            lines.append(f"\n{len(ordered) - MAX_ROWS} more not shown; the step log has every finding.")
        lines.append("")

    annotations = []
    if mode == "diff":
        for res in sorted(results, key=lambda r: not is_blocking(severity_of(r)))[:MAX_ANNOTATIONS]:
            path, line = location(res)
            level = "error" if is_blocking(severity_of(res)) else "warning"
            title = escape_property(f"semgrep {severity_of(res)} {res['check_id']}")
            msg = escape_data(one_line(res.get("extra", {}).get("message", ""), 500))
            annotations.append(f"::{level} file={escape_property(path)},line={line},title={title}::{msg}")
    return lines, len(blocking), annotations


def cmd_report(args: argparse.Namespace) -> int:
    doc = load_results(args.input)
    lines, blocking, annotations = render(doc, args.mode)
    text = "\n".join(lines) + "\n"
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as fh:
            fh.write(text)
    print(text)
    for res in doc["results"]:
        path, line = location(res)
        print(f"{severity_of(res)} {path}:{line} {res['check_id']}")
    for cmd in annotations:
        print(cmd)
    return 1 if args.mode == "diff" and blocking else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rules", help="merge registry packs into one rule file, secrets rules dropped")
    r.add_argument("--secrets", type=Path, required=True, help="the p/secrets pack, whose rule ids are dropped")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("packs", type=Path, nargs="+")
    p = sub.add_parser("report", help="summary, annotations and verdict from Semgrep's JSON output")
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--mode", choices=("diff", "full"), required=True)
    p.add_argument("--summary", type=Path, help="append the markdown here ($GITHUB_STEP_SUMMARY)")
    args = ap.parse_args(argv)
    try:
        return cmd_rules(args) if args.cmd == "rules" else cmd_report(args)
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())
