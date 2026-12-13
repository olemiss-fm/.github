# Semgrep (SAST)

Goal: every deployed app repo gets static security analysis on each pull request, and a weekly
whole-repo scan for the security evidence pack. Tracking issue: olemiss-fm/ops#2041.

## How it works

Workflow: `.github/workflows/semgrep.yml` in this repo (`on: workflow_call`). Each repo calls it
from a thin caller pinned to a commit SHA of this repo. The job runs in the calling repo, on that
repo's runners (`fm-ci` by default, so 0 GitHub minutes).

1. **Rules.** The registry packs in `configs` (default `p/default p/python p/javascript
   p/typescript p/java p/dockerfile`) are fetched from semgrep.dev. That fetch is the only network
   use. `scripts/semgrep/semgrep_ci.py rules` (from this repo, at the same SHA as the
   workflow) merges them into one rule file and drops every secrets rule: each rule id in `p/secrets`
   and every id under `generic.secrets.`. It also drops each rule the pinned Semgrep cannot run
   (its `min-version` is newer, or its `max-version` older), since Semgrep reports such a rule as
   an error, and the log line counts both drops. gitleaks and TruffleHog own secrets; code-pattern
   rules such as a hardcoded JWT key stay: they are SAST rules, not the secrets ruleset.

   The merged rules are a **weekly snapshot**: they are cached under a key made of the ISO week
   (UTC), the image digest, the helper's hash and the pack list. The scheduled scan on main merges
   them early each week and saves them; every PR that week restores them in about a second instead
   of parsing the packs again (about 30 to 50 s on the fm-ci hosts). A run that finds no entry (no
   scheduled run yet this week, or a changed pack list) fetches and merges the packs itself and
   saves the result for its own later runs. A PR's cache entries are visible only to that PR, so
   no PR can change the rules another PR or main uses.

   Only rules Semgrep ran without crashing are saved. If a saved snapshot is bad anyway (every
   PR that week fails on the same rule error), delete it and re-run; the next run merges fresh
   rules:

   ```bash
   gh cache list --repo olemiss-fm/<repo> --key semgrep-rules-
   gh cache delete --repo olemiss-fm/<repo> <key>
   ```

2. **Scan.** A digest-pinned Semgrep image runs in a container with no network (`--network none`):
   no login, no token, no metrics, no version check.
   - **pull_request:** diff-aware. The baseline is the merge base of the PR and its base branch
     (`--baseline-commit`). Semgrep scans only the files the PR changes and reports only the
     findings the baseline does not already have. A changed file of any size is scanned
     (`--max-target-bytes 0`; Semgrep's default skips files over 1 MB unseen), and each rule gets
     900 s per file instead of 5 (a taint rule took 672 s on a large file, olemiss-fm/ops#2121). A
     caller that changes several large files may need a longer `timeout-minutes`.
   - **schedule or workflow_dispatch**, or `full-scan: true`: the whole repository.
   - **Any other event** (push, merge_group, pull_request_target) is refused: the job fails
     rather than run a report-only scan that would always pass.
3. **Verdict.** `semgrep_ci.py report` writes the job summary.
   - On a PR, a new **ERROR** finding (Semgrep's newer names HIGH and CRITICAL too) fails the check.
     WARNING, INFO, MEDIUM and LOW only report. A severity the helper has no rule for counts as
     ERROR, so a new Semgrep name cannot slip through. Each finding is also an annotation on the
     PR's Files tab.
   - On a PR, a Semgrep error also fails the check (a rule timeout, a file it could not parse, a
     rule that did not load): a finding in that file may be unseen. The one exception is
     PartialParsing, where Semgrep still scanned the file. The summary lists each error; fix the
     syntax, or exclude a generated or vendored file.
   - A full scan never fails on findings. It uploads `semgrep.json` and `semgrep.sarif` as the
     artifact `semgrep-full-scan`, kept 30 days.
   - A Semgrep crash, an unreadable rule pack or output that cannot be read fails the job in
     either mode.

GitHub code scanning (the Security tab) is not used: it needs GitHub Advanced Security, which the
org's Free plan does not include (the code-scanning API answers 403 on a private repo).

## Caller

```yaml
name: Semgrep

on:
  pull_request:
  schedule:
    - cron: '17 5 * * 1' # Sunday 23:17 CST (Monday 00:17 CDT), outside 03:30-06:30 and 18:45-21:45 CT
  workflow_dispatch:

permissions:
  contents: read

jobs:
  semgrep:
    permissions:
      contents: read
    uses: olemiss-fm/.github/.github/workflows/semgrep.yml@<sha of this repo> # .github#<PR>
    with:
      exclude: 'archive secrets'
```

Do not give the caller a concurrency group named `semgrep-...`: the shared job has its own, and
the same name would deadlock.

## Inputs

| Input | Default | What it does |
|---|---|---|
| `configs` | `p/default p/python p/javascript p/typescript p/java p/dockerfile` | Registry packs, space-separated, each `p/<name>`. Anything else is refused. |
| `exclude` | empty | Paths or globs Semgrep skips (`--exclude`), on top of the repo's `.semgrepignore`. |
| `full-scan` | `false` | Scan the whole repository even on a pull_request (report only). |
| `runs-on` | `["self-hosted", "fm-ci"]` | Runner labels as JSON. A public repo uses `["ubuntu-latest"]`. |
| `timeout-minutes` | `20` | Job timeout. |

Without a `.semgrepignore`, Semgrep applies its own default ignore list, which skips test
directories, `node_modules` and build output.

## Handling a finding

- **A real bug:** fix it in the PR.
- **A false positive:** add `# nosemgrep: <rule id>` (or `// nosemgrep: <rule id>`) on the line,
  with a short reason after it. Name the rule; a bare `nosemgrep` silences every rule on the line.
- **A path that should never be scanned** (vendored code, generated files): add it to the repo's
  `.semgrepignore` or the caller's `exclude`.

The backlog a full scan finds is counted, not fixed in bulk (ops#2041). Only a real, exploitable
security bug is fixed, with a test, or filed as a tech-debt issue.

## Changing the workflow

A PR to this repo runs `Semgrep (this repo)` (`semgrep-this-repo.yml`): both scan modes, with the
workflow and helper the PR carries, on GitHub-hosted runners (this repo is public), plus
`scripts/semgrep/tests/e2e_scan.py`: fixture repos scanned with the pinned image, proving that
the diff scan reports only new findings, still scans a changed file over 1 MB, and that a full
scan reports everything. The helper's unit tests run in `Quality gates (this repo)`. After merging, move each caller's pin to the new SHA.

Updating Semgrep: pick a release tag of `semgrep/semgrep`, take its digest
(`docker buildx imagetools inspect semgrep/semgrep:<tag>`), replace `SEMGREP_IMAGE`, and set the
`ruamel.yaml` pin in `gates.yml` to the version that image carries
(`docker run --rm --entrypoint python3 semgrep/semgrep:<tag> -c 'import ruamel.yaml; print(ruamel.yaml.__version__)'`).
