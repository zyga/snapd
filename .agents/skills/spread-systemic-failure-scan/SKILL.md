---
name: spread-systemic-failure-scan
description: Scan recent snapd PR and nightly CI runs to find Spread tests that fail across unrelated PRs and nights, and rank them as fix candidates. Use to decide WHICH tests to triage and fix; to fix ONE known failing test, use spread-failure-workflow instead.
argument-hint: "[number of PR runs] [number of nightly runs] [known-issues file]"
metadata:
  project: snapd
  task-type: ci-failure-survey
  execution-time: medium
---

# Find systemic Spread failures across PRs and nightlies

This skill answers "which Spread tests are broken for everyone right now, and
why?" It surveys many CI runs, separates systemic failures from PR-caused
ones and from infrastructure noise, and produces a ranked list of candidates
with evidence. It does not fix anything. Hand each confirmed candidate to
[`spread-failure-workflow`](../spread/spread-failure-workflow/SKILL.md), which
investigates, reproduces, fixes and verifies one test.

| Skill | Question it answers | Input | Output |
|---|---|---|---|
| `spread-systemic-failure-scan` (this) | Which tests fail across unrelated PRs and nights? | Recent CI history | Ranked candidate table with evidence |
| `spread-failure-workflow` | Why does this test fail, and what fixes it? | One `BACKEND:SYSTEM:TEST_PATH` and job URLs | A verified fix or a diagnosis |

## CI access boundary

This skill is the one Spread skill that discovers runs by itself: it lists
recent runs and downloads job logs with the authenticated `gh` CLI, through
the bundled script only. Access is read-only. Do not re-run jobs, comment,
label, or otherwise write to GitHub while scanning. For per-task debug logs
and artifacts of a selected job, use
`tests/utils/spread-log/fetch_spread_ci_logs.py` as described in the
[shared CI evidence procedure](../spread/references/common-procedures.md#ci-evidence-and-session-directory).

Create the session directory as in that procedure (use the
`spread-systemic-failure-scan-XXXXXX` template) and keep all downloads in it.

## Procedure

1. **Collect.** From the repository root:

   ```bash
   S=.agents/skills/spread-systemic-failure-scan/scripts/scan_failures.py
   python3 "$S" collect --session-dir "$SESSION_DIR" --pr-runs 40 --nightly-runs 21
   ```

   It lists the most recent failed `Tests` runs and the recent non-green
   `Nightly spread executions` runs, lists their jobs, and downloads the full
   log of every failed `run-spread` job. It is resumable: re-running skips
   what is already downloaded. Expect GitHub API 5xx and TLS errors; the
   script retries them and reports runs or jobs it had to skip. Re-run
   `collect` to fill those gaps before drawing conclusions.

2. **Report.**

   ```bash
   python3 "$S" report --session-dir "$SESSION_DIR" --known known.txt
   ```

   `known.txt` holds `<test glob> # reason` lines for failures that are
   already explained or have a fix in flight, for example
   `tests/main/interfaces-libvirt # fixed by #18178, merged 12-15`. Matching
   tests move to an "Already handled" section instead of being dropped, so
   a known entry that keeps failing after its fix merged stays visible. The
   report ranks tests by `2 x distinct PR branches + distinct nightly days`,
   lists jobs that died as a whole separately, and writes `report.md` and
   `report.json` into the session directory.

3. **Inspect each candidate**, from the top of the table, with
   `python3 "$S" excerpt --session-dir "$SESSION_DIR" --job JOB_ID --test TEST_PATH`
   for the failing command and its output in each evidence job. Then apply
   [the triage heuristics](references/triage-heuristics.md). For each
   candidate, decide:
   - is the signature the same across sources (one cause), or several?
   - is it caused by the PRs (only on branches that touch the test or
     what it exercises), systemic, infrastructure, or already fixed?
   - does a merged fix predate the failing runs, or are those branches
     simply not rebased?

4. **Cross-check** chronicity with the test-predictor report: the latest run
   of the `ci-tests-report.yaml` workflow in `canonical/snapd-testing-jobs`
   has `test-predictor-failing-generic-report` and
   `test-predictor-flaky-generic-report` artifacts with per-test success
   rates. Weeks of history mean a chronic flake; no history means new.
   Also check `canonical/snapd-testing-skip` for skip entries: a skipped
   sibling test can hide that a failure is wider than it looks.

5. **Search for existing fixes** before reporting:
   `gh pr list -R canonical/snapd --state all --search "<test name>"` and
   compare each fix's `mergedAt` with the failing runs' dates.

## Deliverable

A markdown table ranked by strength of evidence, capped at about ten rows:

| Test | Systems/backends | Dates and run/job links | Failure phase and signature | In nightlies? | Fix PR in flight? | Verdict |

Use one of these verdicts: systemic test defect, product defect, image
defect, external service/infrastructure, already fixed (not rebased), or
likely PR-caused. Quote the decisive log line for each row and link every
claim to a job URL. Put single occurrences, PR-caused failures and whole-job
deaths in a short appendix. Keep verified facts and hypotheses visibly
separate.

## Handing candidates to fixers

Pass each confirmed systemic candidate to `spread-failure-workflow` with its
selector and two or three evidence job URLs from different branches or
nights. When fixing several candidates in parallel on one machine, follow
the shared-host rules in the heuristics reference: one local Spread run at a
time, and a wait check that cannot match itself.

Changes to snap-confine or other confinement code can have a security
aspect. Ask the user before publishing any non-test change there.
