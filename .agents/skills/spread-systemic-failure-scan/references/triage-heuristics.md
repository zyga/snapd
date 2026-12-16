# Triage heuristics for systemic Spread failures

These lessons come from surveying snapd CI and fixing the failures found
there. Each one either removes a false positive or exposes a real cause that
a naive count misses.

## Reading the evidence correctly

- **Use the full log.** `gh run view --log` silently truncates large Spread
  logs. The scan script fetches `repos/<repo>/actions/jobs/<id>/logs`, which
  is complete. A job that looks clean in a truncated log can hide its
  failures.
- **Re-run attempts hide the original failures.** With `filter=latest` the
  job list shows the latest attempt, often a re-run of only the failed
  tests. Those attempts may print no `GRAFANA FAILED` lines. The
  `Running command: spread <selectors>` line of a PR re-run lists exactly the
  tests that failed in the previous attempt, and the `Failed tasks:` and
  `Aborted tasks:` summaries give the totals. A failed job with no failure
  lines is not automatically infrastructure noise.
- **Aborted is not failed.** A task that was `Aborted` (never `Executing`)
  is collateral, e.g. it was scheduled on a worker whose previous task
  failed. Blame only the failed task.
- **Whole-job deaths.** Hundreds of aborted tasks, or a `Failed suite
  prepare` / `Failed project prepare`, mean the system or suite died. Report
  the prepare failure and its cause (store or proxy connectivity, image
  defect), not the hundreds of tests. Many unrelated tests failing in the
  same one or two minutes with `connection timed out` to the worker is an
  infrastructure outage window; exclude that window from flake statistics.
- **Look at the sibling tests.** When a test fails with a cryptic symptom,
  grep the same job for other tests failing with a shared error. The real
  message often appears in a neighbour: shell completion tests printing only
  a terminal bell while an interface test in the same job printed the
  snap-confine error behind it.
- **Watch for swallowed stderr.** Helpers using `2>/dev/null` or expect
  scripts turn real errors into meaningless symptoms (bells, glob
  mismatches, EOF timeouts). Find the command that hides the error before
  theorising.

## Telling systemic from PR-caused

- The same test failing on two or more unrelated branches, or on PR runs and
  nightlies, is systemic or infrastructure.
- A failure that occurs only on one branch, at an assertion that branch
  added or changed, is PR-caused, even if every system fails. A typical
  case is a new `MATCH` against output that is split over lines.
- **Fixes that already merged.** If a fix merged at time T, failures on
  branches created before T are expected until those branches rebase. Check
  `mergedAt` against each failing run before calling a failure new.
- **Skip lists hide breadth.** `canonical/snapd-testing-skip` can hide a
  whole family of tests on a system, so the one visible failure (often a
  nightly-only test) may be the tip of a wider regression.

## Finding the cause behind a recurring failure

- **About 50 % flakiness often means two nearly equal durations.** Look for
  a timeout racing a retry interval or an operation's typical duration:
  for example a 60 s wait racing a 60 s retry, a 5 s client timeout racing
  a store query that sometimes takes longer, or expect's default 10 s
  timeout racing slow GPG operations. Timestamps in the per-task debug
  logs expose the race.
- **Use the system distribution as a diagnostic.** Failures only on
  xenial/focal but not newer releases suggest cgroup v1 vs v2; a single
  new release suggests a kernel or toolchain change (compare kernel
  versions); openSUSE Leap vs Tumbleweed suggests AppArmor vs SELinux
  policy. Note which systems never fail.
- **Archive skew.** `apt install ...:<arch>` failing with `Multi-Arch:
  same` version mismatches is transient Ubuntu archive publication skew.
  Compare per-arch versions before calling it a bug.
- **Proxied store traffic.** When CI routes store traffic through a caching
  proxy, look at the response headers in snapd's debug log. A proxy that
  answers on the store's behalf while the store is overloaded or
  unreachable can turn an outage into wrong answers that look like test
  bugs ("no newer revision", missing assertions, "All snaps up to date").
  The fix then belongs in the proxy or its configuration, not in the tests.
- **Memory limits.** snapd runs under a test memory limit. Page cache dirtied
  by large writes counts against it, so an out-of-memory kill during heavy
  I/O need not mean snapd leaked memory.
- **Kernel regressions.** If snapd sends the right reply and the kernel
  still denies, reproduce on the affected and previous kernel with a
  minimal probe, and write a kernel bug report instead of a snapd patch.

## Verifying fixes for intermittent failures

- Show "master fails, fix passes" under the same conditions. When the
  failure does not reproduce naturally, inject the fault (a delay wrapper,
  a fault-returning fake command, kernel log pressure, a slow proxy) in a
  temporary, uncommitted test copy, and say so in the PR.
- Also show that a genuinely broken system still fails with the fix: a retry
  or longer timeout must not hide a real defect.
- Use the prebuilt master snap (`./run-spread -d`) for test-only changes and
  build from the branch for product changes.

## Working on a shared machine

- Run one local Spread invocation at a time; several agents fixing
  candidates in parallel must wait for each other.
- A wait loop like `pgrep -f 'run-spread|qemu-system'` inside `bash -c`
  matches its own command line and never ends. Match process names instead:
  `pgrep -x 'run-spread|spread|qemu-system-x86'`. Process names are cut to
  15 characters, so `pgrep -x qemu-system-x86_64` never matches anything.
