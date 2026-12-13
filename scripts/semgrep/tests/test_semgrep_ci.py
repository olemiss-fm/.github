"""Behaviour lock for scripts/semgrep/semgrep_ci.py (olemiss-fm/ops#2041)."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import semgrep_ci  # noqa: E402

SECRETS_PACK = """\
rules:
- id: generic.secrets.security.detected-aws-access-key-id-value.detected-aws-access-key-id-value
  pattern-regex: AKIA[0-9A-Z]{16}
  languages: [regex]
  message: AWS key
  severity: ERROR
- id: python.boto3.security.hardcoded-token.hardcoded-token
  pattern: boto3.client(..., aws_secret_access_key="...")
  languages: [python]
  message: hardcoded token
  severity: WARNING
"""

DEFAULT_PACK = """\
rules:
- id: python.lang.security.audit.eval-detected.eval-detected
  pattern: eval(...)
  languages: [python]
  message: eval
  severity: WARNING
- id: generic.secrets.security.detected-aws-access-key-id-value.detected-aws-access-key-id-value
  pattern-regex: AKIA[0-9A-Z]{16}
  languages: [regex]
  message: AWS key
  severity: ERROR
- id: generic.secrets.security.detected-generic-secret.detected-generic-secret
  pattern-regex: secret
  languages: [regex]
  message: only the prefix marks this one
  severity: ERROR
- id: yaml.example.on-key
  pattern: on
  pattern-regex: '\\d{3}:\\s*[a-z]+'
  languages: [yaml]
  message: YAML 1.2 keeps on a string
  severity: INFO
"""

PYTHON_PACK = """\
rules:
- id: python.lang.security.audit.eval-detected.eval-detected
  pattern: eval(...)
  languages: [python]
  message: eval (second copy)
  severity: WARNING
- id: python.boto3.security.hardcoded-token.hardcoded-token
  pattern: boto3.client(..., aws_secret_access_key="...")
  languages: [python]
  message: hardcoded token
  severity: WARNING
- id: python.flask.security.injection.os-system-injection.os-system-injection
  pattern: os.system(flask.request.$W)
  languages: [python]
  message: os.system with request data
  severity: ERROR
"""


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def run_rules(tmp_path, *packs, secrets=SECRETS_PACK):
    sec = write(tmp_path, "secrets.yml", secrets)
    files = [str(write(tmp_path, f"{i:02d}.yml", text)) for i, text in enumerate(packs, 1)]
    out = tmp_path / "rules.json"
    rc = semgrep_ci.main(["rules", "--secrets", str(sec), "--out", str(out), "--semgrep-version", "1.188.0", *files])
    return rc, (json.loads(out.read_text()) if out.exists() else None)


# ---- rules ---------------------------------------------------------------------
def test_rules_drop_secrets_and_dedupe_in_order(tmp_path):
    rc, doc = run_rules(tmp_path, DEFAULT_PACK, PYTHON_PACK)
    assert rc == 0
    ids = [r["id"] for r in doc["rules"]]
    assert ids == [
        "python.lang.security.audit.eval-detected.eval-detected",
        "yaml.example.on-key",
        "python.flask.security.injection.os-system-injection.os-system-injection",
    ]
    # the first pack's copy wins
    assert doc["rules"][0]["message"] == "eval"


def test_rules_parse_as_yaml_1_2_and_keep_regexes_exact(tmp_path):
    _, doc = run_rules(tmp_path, DEFAULT_PACK)
    rule = next(r for r in doc["rules"] if r["id"] == "yaml.example.on-key")
    assert rule["pattern"] == "on"  # YAML 1.1 (PyYAML) would make this True
    assert rule["pattern-regex"] == "\\d{3}:\\s*[a-z]+"


@pytest.mark.parametrize(
    "bad",
    [
        "rules: [",  # not YAML
        "other: 1\n",  # no rules list
        "rules: []\n",  # empty: an empty secrets pack would drop nothing
        "rules:\n- pattern: x\n",  # a rule without an id
        "rules:\n- id: 7\n",  # a non-string id
    ],
)
def test_rules_refuse_a_pack_they_cannot_read(tmp_path, bad, capsys):
    rc, doc = run_rules(tmp_path, bad)
    assert rc == 2 and doc is None
    assert "semgrep_ci rules" in capsys.readouterr().err
    rc, doc = run_rules(tmp_path, DEFAULT_PACK, secrets=bad)
    assert rc == 2 and doc is None


def test_rules_refuse_when_only_secrets_rules_remain(tmp_path):
    rc, doc = run_rules(tmp_path, SECRETS_PACK)
    assert rc == 2 and doc is None


# ---- report --------------------------------------------------------------------
def result(check_id, severity, path="app/x.py", line=3, message="msg"):
    return {
        "check_id": check_id,
        "path": path,
        "start": {"line": line, "col": 1},
        "end": {"line": line, "col": 9},
        "extra": {"severity": severity, "message": message},
    }


def run_report(tmp_path, mode, results, errors=(), raw=None):
    data = (
        raw
        if raw is not None
        else json.dumps({"results": results, "errors": list(errors), "paths": {"scanned": ["app/x.py", "app/y.py"]}})
    )
    inp = write(tmp_path, "semgrep.json", data)
    summary = tmp_path / "summary.md"
    rc = semgrep_ci.main(["report", "--mode", mode, "--input", str(inp), "--summary", str(summary)])
    return rc, (summary.read_text() if summary.exists() else "")


def test_diff_error_fails(tmp_path, capsys):
    rc, summary = run_report(tmp_path, "diff", [result("a.b.c", "ERROR"), result("d.e", "WARNING")])
    assert rc == 1
    assert "FAIL: 1 blocking finding(s)" in summary
    assert "Files scanned: 2. Findings: 2." in summary
    out = capsys.readouterr().out
    assert "::error file=app/x.py,line=3,title=semgrep ERROR a.b.c::msg" in out
    assert "::warning file=app/x.py,line=3,title=semgrep WARNING d.e::msg" in out


@pytest.mark.parametrize("severity", ["HIGH", "CRITICAL", "error"])
def test_diff_high_names_fail(tmp_path, severity):
    rc, _ = run_report(tmp_path, "diff", [result("a.b", severity)])
    assert rc == 1


@pytest.mark.parametrize("severity", ["WARNING", "INFO", "MEDIUM", "LOW"])
def test_diff_reporting_severities_pass(tmp_path, severity):
    rc, summary = run_report(tmp_path, "diff", [result("a.b", severity)])
    assert rc == 0
    assert "**ok.**" in summary


@pytest.mark.parametrize("severity", ["EXPERIMENT", None, 3])
def test_diff_unknown_severity_fails_closed(tmp_path, severity):
    rc, summary = run_report(tmp_path, "diff", [result("a.b", severity)])
    assert rc == 1
    assert "counted as blocking" in summary


def test_diff_clean_passes(tmp_path):
    rc, summary = run_report(tmp_path, "diff", [])
    assert rc == 0
    assert "**ok.**" in summary and "Findings: 0." in summary


def test_full_scan_reports_and_never_fails_on_findings(tmp_path, capsys):
    results = [result("a.b", "ERROR"), result("a.b", "ERROR", line=9), result("c.d", "WARNING")]
    rc, summary = run_report(tmp_path, "full", results, errors=[{"level": "warn", "type": "Timeout"}])
    assert rc == 0
    assert "| ERROR | `a.b` | 2 |" in summary
    assert "| WARNING | `c.d` | 1 |" in summary
    assert "Semgrep errors (files it could not fully parse or rules that timed out): 1." in summary
    assert "::error" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"errors": []}',
        '{"results": {}}',
        '{"results": [{"path": "x"}]}',
    ],
)
def test_report_refuses_output_it_cannot_judge(tmp_path, raw, capsys):
    for mode in ("diff", "full"):
        rc, summary = run_report(tmp_path, mode, [], raw=raw)
        assert rc == 2
        assert summary == ""
    assert "semgrep_ci report" in capsys.readouterr().err


def test_annotation_escapes_workflow_command_characters(tmp_path, capsys):
    res = result("a.b", "ERROR", path="dir,x/a:b.py", message="50% bad\nnext line")
    run_report(tmp_path, "diff", [res])
    out = capsys.readouterr().out
    assert "::error file=dir%2Cx/a%3Ab.py,line=3,title=semgrep ERROR a.b::50%25 bad next line" in out


def test_summary_table_escapes_pipes(tmp_path):
    _, summary = run_report(tmp_path, "diff", [result("a.b", "WARNING", message="a | b")])
    assert "a \\| b" in summary


# ---- Semgrep errors on a diff scan ---------------------------------------------
@pytest.mark.parametrize(
    "error",
    [
        {"level": "warn", "type": "Timeout", "path": "app/x.py", "message": "Timeout when running r on app/x.py"},
        {"level": "warn", "type": "Syntax error", "path": "app/x.py", "message": "Syntax error at line 3"},
        {"level": "error", "type": "Rule parse error", "message": "rule r did not load"},
        {"level": "warn", "type": ["SomeNewKind", [{"path": "app/x.py"}]], "path": "app/x.py"},
        {"level": "warn"},  # no type at all
    ],
)
def test_diff_fails_closed_on_a_semgrep_error(tmp_path, error):
    rc, summary = run_report(tmp_path, "diff", [], errors=[error])
    assert rc == 1
    assert "FAIL: 1 Semgrep error(s) on changed files" in summary
    assert "### Semgrep errors that fail the check" in summary


def test_diff_partial_parsing_only_reports(tmp_path):
    error = {"level": "warn", "type": ["PartialParsing", [{"path": "a.sh"}]], "path": "a.sh", "message": "x"}
    rc, summary = run_report(tmp_path, "diff", [], errors=[error])
    assert rc == 0
    assert (
        "**ok.**" in summary
        and "Semgrep errors (files it could not fully parse or rules that timed out): 1." in summary
    )


def test_diff_names_both_failure_kinds(tmp_path):
    rc, summary = run_report(tmp_path, "diff", [result("a.b", "ERROR")], errors=[{"type": "Timeout", "path": "x"}])
    assert rc == 1
    assert "FAIL: 1 blocking finding(s), 1 Semgrep error(s) on changed files" in summary


def test_full_scan_reports_errors_without_failing(tmp_path):
    rc, summary = run_report(tmp_path, "full", [], errors=[{"type": "Timeout", "path": "x"}])
    assert rc == 0
    assert "Semgrep errors that fail" not in summary


def test_report_refuses_errors_that_are_not_a_list(tmp_path):
    rc, _ = run_report(tmp_path, "diff", [], raw='{"results": [], "errors": {"a": 1}}')
    assert rc == 2


# ---- scan ----------------------------------------------------------------------
def test_scan_refuses_diff_without_baseline(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(semgrep_ci.shutil, "which", lambda _: "/usr/bin/docker")
    args = ["scan", "--image", "img", "--rules", "r.json", "--out", str(tmp_path), "--mode", "diff", "--label", "l"]
    assert semgrep_ci.main(args) == 2
    assert "needs --baseline" in capsys.readouterr().err


def test_scan_refuses_without_docker(tmp_path, monkeypatch):
    monkeypatch.setattr(semgrep_ci.shutil, "which", lambda _: None)
    args = ["scan", "--image", "img", "--rules", "r.json", "--out", str(tmp_path), "--mode", "full", "--label", "l"]
    assert semgrep_ci.main(args) == 2


def test_scan_builds_the_container_command(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, check):
        seen["cmd"] = cmd
        return type("Done", (), {"returncode": 7})()

    monkeypatch.setattr(semgrep_ci.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(semgrep_ci.subprocess, "run", fake_run)
    args = ["scan", "--image", "img@sha256:1", "--rules", "r.json", "--out", str(tmp_path), "--mode", "diff"]
    args += ["--baseline", "abc", "--label", "lab", "--exclude", "archive", "--exclude=-odd"]
    assert semgrep_ci.main(args) == 7  # Semgrep's own exit code passes through
    cmd = seen["cmd"]
    assert cmd[:7] == ["/usr/bin/docker", "run", "--rm", "--network", "none", "--label", "lab"]
    tail = cmd[cmd.index("img@sha256:1") :]
    assert tail[:3] == ["img@sha256:1", "semgrep", "scan"]
    for flag in (["--baseline-commit", "abc"], ["--max-target-bytes", "0"], ["--metrics", "off"]):
        i = tail.index(flag[0])
        assert tail[i : i + 2] == flag
    assert "--exclude=archive" in tail and "--exclude=-odd" in tail
    assert "--sarif-output" not in tail
    i = tail.index("--timeout")
    assert tail[i : i + 2] == ["--timeout", "900"]  # olemiss-fm/ops#2121


def test_full_scan_command_keeps_semgreps_default_timeout(tmp_path, monkeypatch):
    seen = {}

    def fake_run(cmd, check):
        seen["cmd"] = cmd
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(semgrep_ci.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(semgrep_ci.subprocess, "run", fake_run)
    args = ["scan", "--image", "img", "--rules", "r.json", "--out", str(tmp_path), "--mode", "full", "--label", "l"]
    assert semgrep_ci.main(args) == 0
    assert "--timeout" not in seen["cmd"]
    assert "--sarif-output" in seen["cmd"]


def test_diff_rule_timeout_fits_inside_the_default_job_timeout():
    # a runaway rule must end as a named Timeout (which fails the check), not as a killed job
    from ruamel.yaml import YAML

    workflow = os.path.join(os.path.dirname(__file__), "..", "..", "..", ".github", "workflows", "semgrep.yml")
    with open(workflow, encoding="utf-8") as fh:
        doc = YAML(typ="safe", pure=True).load(fh)
    # YAML 1.1 readers turn the key "on" into True; ruamel's YAML 1.2 keeps it as "on"
    triggers = doc.get("on", doc.get(True))
    default_minutes = triggers["workflow_call"]["inputs"]["timeout-minutes"]["default"]
    assert isinstance(default_minutes, int) and default_minutes > 0
    assert default_minutes * 60 > semgrep_ci.DIFF_RULE_TIMEOUT_S


# ---- plan ----------------------------------------------------------------------
def plan(capsys, event="pull_request", full_scan="false", configs="p/default p/python"):
    rc = semgrep_ci.main(["plan", "--event", event, "--full-scan", full_scan, "--configs", configs])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


@pytest.mark.parametrize(
    ("event", "full_scan", "mode"),
    [
        ("pull_request", "false", "diff"),
        ("pull_request", "true", "full"),
        ("schedule", "false", "full"),
        ("workflow_dispatch", "false", "full"),
        ("workflow_dispatch", "true", "full"),
    ],
)
def test_plan_mode_by_event(capsys, event, full_scan, mode):
    rc, out, _ = plan(capsys, event, full_scan)
    assert rc == 0
    assert out.splitlines() == [f"mode={mode}", "packs=default python"]


@pytest.mark.parametrize("event", ["push", "merge_group", "pull_request_target", "", "PULL_REQUEST"])
def test_plan_refuses_an_event_it_has_no_rule_for(capsys, event):
    rc, out, err = plan(capsys, event=event)
    assert rc == 2 and out == ""
    assert "is not one of" in err


@pytest.mark.parametrize("full_scan", ["", "yes", "True", "1"])
def test_plan_refuses_a_full_scan_value_that_is_not_true_or_false(capsys, full_scan):
    rc, out, _ = plan(capsys, full_scan=full_scan)
    assert rc == 2 and out == ""


@pytest.mark.parametrize("configs", ["", "   ", "\n\t"])
def test_plan_refuses_empty_configs(capsys, configs):
    rc, out, err = plan(capsys, configs=configs)
    assert rc == 2 and out == ""
    assert "configs is empty" in err


@pytest.mark.parametrize(
    "configs", ["default", "p/", "p/Python", "p/../x", "p/default ./rules.yml", "https://semgrep.dev/c/p/x", "r/x"]
)
def test_plan_refuses_a_config_that_is_not_a_registry_pack(capsys, configs):
    rc, out, err = plan(capsys, configs=configs)
    assert rc == 2 and out == ""
    assert "is not a registry pack" in err


# ---- rules the pinned Semgrep cannot run ---------------------------------------
VERSIONED_PACK = """\
rules:
- id: a.old-enough
  min-version: 1.100.0
  pattern: eval(...)
  languages: [python]
  message: m
  severity: ERROR
- id: a.too-new
  min-version: 1.189.0
  pattern: eval(...)
  languages: [python]
  message: m
  severity: ERROR
- id: a.retired
  max-version: 1.187.9
  pattern: eval(...)
  languages: [python]
  message: m
  severity: ERROR
- id: a.exact
  min-version: 1.188.0
  max-version: 1.188.0
  pattern: eval(...)
  languages: [python]
  message: m
  severity: ERROR
"""


def run_versioned(tmp_path, pack, version="1.188.0"):
    sec = write(tmp_path, "secrets.yml", SECRETS_PACK)
    src = write(tmp_path, "01.yml", pack)
    out = tmp_path / "rules.json"
    rc = semgrep_ci.main(["rules", "--secrets", str(sec), "--out", str(out), "--semgrep-version", version, str(src)])
    return rc, (json.loads(out.read_text()) if out.exists() else None)


def test_rules_drop_what_the_pinned_semgrep_cannot_run(tmp_path, capsys):
    rc, doc = run_versioned(tmp_path, VERSIONED_PACK)
    assert rc == 0
    assert [r["id"] for r in doc["rules"]] == ["a.old-enough", "a.exact"]
    assert "2 rule(s) dropped that Semgrep 1.188.0 cannot run" in capsys.readouterr().out


@pytest.mark.parametrize("bad", ["1.x", "", "latest", "v1.2"])
def test_rules_refuse_a_version_they_cannot_read(tmp_path, bad):
    if bad:  # an empty min-version is YAML null: no constraint, so only the version argument is tried
        rc, doc = run_versioned(tmp_path, VERSIONED_PACK.replace("1.189.0", f"'{bad}'", 1))
        assert rc == 2 and doc is None
    rc, doc = run_versioned(tmp_path, DEFAULT_PACK, version=bad)
    assert rc == 2 and doc is None


def test_rules_refuse_without_a_semgrep_version(tmp_path, monkeypatch, capsys):
    from importlib import metadata

    def missing(_):
        raise metadata.PackageNotFoundError("semgrep")

    monkeypatch.setattr(metadata, "version", missing)
    sec = write(tmp_path, "secrets.yml", SECRETS_PACK)
    src = write(tmp_path, "01.yml", DEFAULT_PACK)
    rc = semgrep_ci.main(["rules", "--secrets", str(sec), "--out", str(tmp_path / "r.json"), str(src)])
    assert rc == 2
    assert "pass --semgrep-version" in capsys.readouterr().err
