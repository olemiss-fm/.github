#!/usr/bin/env python3
"""Helpers for the shared Semgrep workflow (.github/workflows/semgrep.yml, olemiss-fm/ops#2041).

  plan    validate the caller's event, full-scan and configs inputs and print the scan mode and
          the registry pack names; anything it has no rule for is refused.
  rules   merge the registry packs the caller named into one rule file, minus every secrets rule
          (gitleaks and TruffleHog own secrets) and minus every rule the pinned Semgrep cannot
          run (min-version, max-version). Runs in the Semgrep container: it needs ruamel.yaml,
          which that image carries, and reads the Semgrep version installed there.
  scan    run the pinned Semgrep image on the checkout in the current directory, in a container
          with no network: diff-aware against a baseline commit, or the whole repository.
  report  read Semgrep's JSON output, write the job summary and the PR annotations, and give the
          verdict: on a diff scan a blocking finding, or a Semgrep error on a changed file, fails
          the check; a full scan only reports.
scan and report use the standard library only, so they run on the runner's own python3.

Exit codes: 0 pass, 1 a blocking finding or Semgrep error on a diff scan, 2 the input could not be
read or judged; scan passes Semgrep's own exit code through.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# Semgrep's legacy and current severity names. ERROR is the legacy name for HIGH.
BLOCKING = frozenset({"ERROR", "HIGH", "CRITICAL"})
REPORTING = frozenset({"WARNING", "MEDIUM", "INFO", "LOW"})
# Registry rules under this prefix are secret detectors even when p/secrets does not list them.
SECRETS_PREFIX = "generic.secrets."
# Semgrep error types that still leave the file scanned. Any other error (a timeout, a syntax error,
# a rule that did not load, a type Semgrep adds later) means a changed file may hold a finding no
# one saw, so it fails a diff scan.
SCANNED_DESPITE = frozenset({"PartialParsing"})
# Per rule and file, in seconds, on a diff scan (Semgrep's default is 5): only changed files are
# scanned, and a timeout fails the check, so a large changed file gets room instead of a red check.
# 900 s covers the slowest taint rule measured on a large ops file (672 s, olemiss-fm/ops#2121) and
# stays under the job's default timeout-minutes (20), so a single runaway rule still ends as a named
# Timeout (several on one file can outlast the job, which is killed and still fails the check).
DIFF_RULE_TIMEOUT_S = 900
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


def parse_version(text: object, what: str) -> tuple[int, ...]:
    if not isinstance(text, str) or not re.fullmatch(r"\d+(\.\d+)*", text.strip()):
        raise SystemExit(f"semgrep_ci rules: {what} {text!r} is not a version like 1.188.0")
    return tuple(int(part) for part in text.strip().split("."))


def runnable(rules: list[dict], semgrep: tuple[int, ...]) -> tuple[list[dict], int]:
    """The rules this Semgrep version can run, and how many it cannot. Semgrep reports a rule outside
    its min-version/max-version as an error, which would fail every diff scan, so such a rule is
    dropped here and counted instead (registry packs are not pinned; the image is)."""
    kept = []
    for rule in rules:
        low, high = rule.get("min-version"), rule.get("max-version")
        if low is not None and parse_version(low, f"min-version of {rule['id']}") > semgrep:
            continue
        if high is not None and parse_version(high, f"max-version of {rule['id']}") < semgrep:
            continue
        kept.append(rule)
    return kept, len(rules) - len(kept)


def installed_semgrep() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("semgrep")
    except PackageNotFoundError as exc:
        raise SystemExit("semgrep_ci rules: Semgrep is not installed here; pass --semgrep-version") from exc


def cmd_rules(args: argparse.Namespace) -> int:
    given = args.semgrep_version
    # an empty --semgrep-version is refused by parse_version, never read as "use the installed one"
    semgrep = parse_version(installed_semgrep() if given is None else given, "Semgrep version")
    secrets_ids = frozenset(r["id"] for r in load_pack(args.secrets))
    packs = [load_pack(p) for p in args.packs]
    merged, dropped = merge_packs(packs, secrets_ids)
    kept, too_new = runnable(merged, semgrep)
    if not kept:
        raise SystemExit("semgrep_ci rules: no rules left to run after the drops")
    # JSON is YAML, so Semgrep reads it as a config file; json.dumps keeps every regex exact.
    args.out.write_text(json.dumps({"rules": kept}), encoding="utf-8")
    print(
        f"rules: {len(kept)} kept from {len(packs)} pack(s), {dropped} secrets rule(s) dropped, "
        f"{too_new} rule(s) dropped that Semgrep {'.'.join(map(str, semgrep))} cannot run"
    )
    return 0


EVENT_MODES = {"pull_request": "diff", "schedule": "full", "workflow_dispatch": "full"}
PACK_NAME = re.compile(r"p/[a-z0-9][a-z0-9-]*")


def cmd_plan(args: argparse.Namespace) -> int:
    """mode=<diff|full> and packs=<names> lines for $GITHUB_OUTPUT, or a refusal."""
    if args.event not in EVENT_MODES:
        # a report-only full scan always passes, so an event this has no rule for must not get one
        raise SystemExit(f"semgrep_ci plan: event {args.event!r} is not one of {', '.join(EVENT_MODES)}")
    if args.full_scan not in ("true", "false"):
        raise SystemExit(f"semgrep_ci plan: full-scan {args.full_scan!r} is not true or false")
    packs = args.configs.split()
    if not packs:
        raise SystemExit("semgrep_ci plan: configs is empty: name at least one registry pack")
    for pack in packs:
        if not PACK_NAME.fullmatch(pack):
            raise SystemExit(f"semgrep_ci plan: config {pack!r} is not a registry pack (p/<name>)")
    mode = "full" if args.full_scan == "true" else EVENT_MODES[args.event]
    print(f"mode={mode}")
    print("packs=" + " ".join(p.removeprefix("p/") for p in packs))
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    docker = shutil.which("docker")
    if docker is None:
        raise SystemExit("semgrep_ci scan: docker is not on PATH")
    if args.mode == "diff" and not args.baseline:
        raise SystemExit("semgrep_ci scan: a diff scan needs --baseline")
    semgrep = ["--config", "/semgrep-rules.json", "--metrics", "off", "--disable-version-check"]
    semgrep += ["--json", "--output", "/out/semgrep.json"]
    # one argument each, so a glob that starts with "-" is never read as an option
    semgrep += [f"--exclude={glob}" for glob in args.exclude]
    if args.mode == "diff":
        # no size cap: a changed file over Semgrep's default 1 MB would otherwise be skipped unseen
        semgrep += ["--baseline-commit", args.baseline, "--max-target-bytes", "0"]
        semgrep += ["--timeout", str(DIFF_RULE_TIMEOUT_S)]
    else:
        semgrep += ["--sarif-output", "/out/semgrep.sarif"]
    cmd = [docker, "run", "--rm", "--network", "none", "--label", args.label]
    cmd += ["--user", f"{os.getuid()}:{os.getgid()}", "--tmpfs", "/tmp:exec,mode=1777"]  # noqa: S108 the container's own /tmp
    cmd += ["-e", "HOME=/tmp"]
    cmd += ["-e", "SEMGREP_SEND_METRICS=off", "-v", f"{Path.cwd()}:/src", "-w", "/src"]
    # the rules sit at / so Semgrep does not prefix each rule id with their directory
    cmd += ["-v", f"{args.rules.resolve()}:/semgrep-rules.json:ro", "-v", f"{args.out.resolve()}:/out"]
    cmd += [args.image, "semgrep", "scan", *semgrep]
    print("+ " + " ".join(cmd), flush=True)
    # an argument list, no shell: the caller's inputs reach Semgrep as single arguments
    return subprocess.run(cmd, check=False).returncode  # noqa: S603


def severity_of(result: dict) -> str:
    sev = result.get("extra", {}).get("severity")
    return sev.upper() if isinstance(sev, str) else "UNKNOWN"


def is_blocking(severity: str) -> bool:
    # fail closed: a severity with no rule here blocks, so a new Semgrep name cannot slip through
    return severity not in REPORTING


def one_line(text: str, limit: int = 160) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def error_type(error: dict) -> str:
    """Semgrep gives some error types as a string, others as [name, details]."""
    kind = error.get("type") if isinstance(error, dict) else None
    if isinstance(kind, list) and kind:
        kind = kind[0]
    return kind if isinstance(kind, str) else "unknown"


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
    if not isinstance(doc.get("errors", []), list):
        raise SystemExit(f"semgrep_ci report: {path} has an errors field that is not a list")
    for res in doc["results"]:
        if not isinstance(res, dict) or not isinstance(res.get("check_id"), str):
            raise SystemExit(f"semgrep_ci report: {path} has a result without a check_id")
    return doc


def errors_section(unjudged: list[dict]) -> list[str]:
    if not unjudged:
        return []
    lines = [
        "### Semgrep errors that fail the check",
        "",
        "Semgrep could not fully scan these changed files, so a finding in them may be unseen. Fix the "
        "syntax, or exclude a generated or vendored file (`.semgrepignore` or the caller's `exclude`).",
        "",
    ]
    for err in unjudged[:MAX_ROWS]:
        where = err.get("path") or "(no file: a rule or engine error)"
        lines.append(f"- {error_type(err)}: `{where}` {one_line(err.get('message', ''))}")
    return [*lines, ""]


def count_table(header: str, counts: collections.Counter) -> list[str]:
    """A markdown table of counts, largest first; each key is a tuple of cells."""
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [header, "|" + "---|" * (header.count("|") - 1), *(f"| {' | '.join(k)} | {n} |" for k, n in ordered), ""]


def findings_table(results: list[dict]) -> list[str]:
    ordered = sorted(results, key=lambda r: (not is_blocking(severity_of(r)), location(r)))
    lines = ["### Findings", "", "| Severity | Where | Rule | Message |", "|---|---|---|---|"]
    for res in ordered[:MAX_ROWS]:
        path, line = location(res)
        msg = one_line(res.get("extra", {}).get("message", "")).replace("|", "\\|")
        lines.append(f"| {severity_of(res)} | `{path}:{line}` | `{res['check_id']}` | {msg} |")
    if len(ordered) > MAX_ROWS:
        lines.append(f"\n{len(ordered) - MAX_ROWS} more not shown; the step log has every finding.")
    return [*lines, ""]


def annotations_for(results: list[dict]) -> list[str]:
    out = []
    for res in sorted(results, key=lambda r: not is_blocking(severity_of(r)))[:MAX_ANNOTATIONS]:
        path, line = location(res)
        level = "error" if is_blocking(severity_of(res)) else "warning"
        title = escape_property(f"semgrep {severity_of(res)} {res['check_id']}")
        msg = escape_data(one_line(res.get("extra", {}).get("message", ""), 500))
        out.append(f"::{level} file={escape_property(path)},line={line},title={title}::{msg}")
    return out


def render(doc: dict, mode: str) -> tuple[list[str], int, list[str]]:
    """The summary lines, the count of what fails a diff scan, and the annotation commands."""
    results = doc["results"]
    by_sev = collections.Counter((severity_of(r),) for r in results)
    blocking = [r for r in results if is_blocking(severity_of(r))]
    scanned = len((doc.get("paths") or {}).get("scanned") or [])
    errors = doc.get("errors") or []
    diff = mode == "diff"
    # on a diff scan, an error that may have hidden a finding fails the check like one
    unjudged = [e for e in errors if error_type(e) not in SCANNED_DESPITE] if diff else []
    unknown = sorted(s for (s,) in by_sev if s not in BLOCKING | REPORTING)

    lines = [f"## Semgrep ({'files this PR changes, new findings only' if diff else 'whole repository'})", ""]
    if diff:
        fails = [f"{len(blocking)} blocking finding(s)"] if blocking else []
        fails += [f"{len(unjudged)} Semgrep error(s) on changed files"] if unjudged else []
        verdict = "FAIL: " + ", ".join(fails) if fails else "ok"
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
    lines += errors_section(unjudged)
    if results:
        lines += count_table("| Severity | Findings |", by_sev)
        if diff:
            lines += findings_table(results)
        else:
            by_rule = collections.Counter((severity_of(r), f"`{r['check_id']}`") for r in results)
            lines += ["### By rule", "", *count_table("| Severity | Rule | Findings |", by_rule)]
    return lines, len(blocking) + len(unjudged), annotations_for(results) if diff else []


def cmd_report(args: argparse.Namespace) -> int:
    doc = load_results(args.input)
    lines, failing, annotations = render(doc, args.mode)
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
    return 1 if args.mode == "diff" and failing else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("rules", help="merge registry packs into one rule file, secrets rules dropped")
    r.add_argument("--secrets", type=Path, required=True, help="the p/secrets pack, whose rule ids are dropped")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--semgrep-version", help="default: the Semgrep installed where this runs")
    r.add_argument("packs", type=Path, nargs="+")
    pl = sub.add_parser("plan", help="validate the caller's inputs; print the scan mode and the pack names")
    pl.add_argument("--event", required=True, help="github.event_name")
    pl.add_argument("--full-scan", required=True, help="the full-scan input: true or false")
    pl.add_argument("--configs", required=True, help="the configs input: space-separated p/<name>")
    s = sub.add_parser("scan", help="run the pinned Semgrep image on the checkout in the current directory")
    s.add_argument("--image", required=True, help="the Semgrep image, by digest")
    s.add_argument("--rules", type=Path, required=True, help="the merged rule file (from rules)")
    s.add_argument("--out", type=Path, required=True, help="directory for semgrep.json (and semgrep.sarif)")
    s.add_argument("--mode", choices=("diff", "full"), required=True)
    s.add_argument("--baseline", default="", help="the merge base commit (diff mode)")
    s.add_argument("--exclude", action="append", default=[], help="a path or glob Semgrep skips (repeatable)")
    s.add_argument("--label", required=True, help="docker label, so a cancelled run's container can be removed")
    p = sub.add_parser("report", help="summary, annotations and verdict from Semgrep's JSON output")
    p.add_argument("--input", type=Path, required=True)
    p.add_argument("--mode", choices=("diff", "full"), required=True)
    p.add_argument("--summary", type=Path, help="append the markdown here ($GITHUB_STEP_SUMMARY)")
    args = ap.parse_args(argv)
    try:
        commands = {"plan": cmd_plan, "rules": cmd_rules, "scan": cmd_scan, "report": cmd_report}
        return commands[args.cmd](args)
    except SystemExit as exc:
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
            return 2
        raise


if __name__ == "__main__":
    sys.exit(main())
