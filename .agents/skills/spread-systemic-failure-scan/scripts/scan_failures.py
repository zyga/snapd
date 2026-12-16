#!/usr/bin/env python3
"""Find Spread tests that fail across unrelated PRs and nightly runs.

The collect command downloads job metadata and full logs of failed Spread
jobs from recent failed "Tests" runs and recent nightly runs into a session
directory. The report command parses those logs offline and ranks failing
tests by how many distinct PR branches and nightly days they failed on.
The excerpt command prints the failure block of one test from one job.

Only the standard library is used. GitHub access goes through the
authenticated `gh` CLI and is read-only.
"""

import argparse
import collections
import fnmatch
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

DEFAULT_REPO = "canonical/snapd"
PR_WORKFLOW = "Tests"
NIGHTLY_WORKFLOW = "Nightly spread executions"
SPREAD_JOB_MARKER = "run-spread"

# A re-run command listing more selectors than this is treated as a full
# run, not as the failed-tests subset of an earlier attempt.
MAX_RERUN_SELECTORS = 40
# A job with at least this many aborted tasks, or with a failed suite or
# project prepare, died as a whole: its individual failures are collateral.
MASS_ABORT_THRESHOLD = 30

_GH_LINE_PREFIX = re.compile(r"^[^\t]*\t[^\t]*\t")
_TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ")
_SUMMARY = re.compile(
    r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d "
    r"((?:Successful|Aborted|Skipped|Failed)[a-z ]*): (\d+)$"
)
_ITEM = re.compile(r"^- (\S+)")
_GRAFANA = re.compile(r"^GRAFANA FAILED:\s+(\S+)\s+(\S+:\S+:\S+)")
_RUNNING = "Running command: spread "


# Log parsing


def clean_line(raw: str) -> str:
    """Strip the `gh run view --log` columns and the Actions timestamp."""
    line = raw.rstrip("\n")
    if "\t" in line:
        line = _GH_LINE_PREFIX.sub("", line, count=1)
    return _TIMESTAMP.sub("", line, count=1)


def is_selector(word: str) -> bool:
    parts = word.split(":", 2)
    return len(parts) == 3 and parts[2].startswith("tests/")


@dataclass
class JobLog:
    """The facts extracted from one Spread job log."""

    counts: Dict[str, int] = field(default_factory=dict)
    items: Dict[str, List[str]] = field(default_factory=dict)
    commands: List[List[str]] = field(default_factory=list)
    grafana: List[Tuple[str, str]] = field(default_factory=list)

    def failed(self) -> Set[str]:
        """Selectors that failed (not aborted) in this attempt."""
        out: Set[str] = set()
        for key in ("Failed tasks", "Failed task prepare"):
            out.update(self.items.get(key, []))
        out.update(
            sel for phase, sel in self.grafana if phase in ("executing", "preparing")
        )
        return out

    def rerun_subset(self) -> Set[str]:
        """Selectors of an explicit, short spread command line."""
        out: Set[str] = set()
        for cmd in self.commands:
            sels = [w for w in cmd if is_selector(w)]
            if 0 < len(sels) <= MAX_RERUN_SELECTORS:
                out.update(sels)
        return out

    def mass_death(self) -> Optional[str]:
        """Describe why the whole job died, or return None."""
        reasons = []
        aborted = self.counts.get("Aborted tasks", 0)
        if aborted >= MASS_ABORT_THRESHOLD:
            reasons.append(f"{aborted} aborted")
        for key in ("Failed suite prepare", "Failed project prepare"):
            if self.counts.get(key, 0):
                reasons.append(f"{key.lower()}: {self.counts[key]}")
        return ", ".join(reasons) or None


def parse_log(lines: Iterable[str]) -> JobLog:
    log = JobLog()
    block: Optional[str] = None
    for raw in lines:
        line = clean_line(raw)
        m = _SUMMARY.match(line)
        if m:
            block = m.group(1)
            log.counts[block] = log.counts.get(block, 0) + int(m.group(2))
            log.items.setdefault(block, [])
            continue
        if block is not None:
            m = _ITEM.match(line)
            if m:
                log.items[block].append(m.group(1))
                continue
            block = None
        if line.startswith(_RUNNING):
            log.commands.append(line[len(_RUNNING) :].split())
            continue
        m = _GRAFANA.match(line)
        if m:
            log.grafana.append((m.group(1), m.group(2)))
    return log


def split_selector(selector: str) -> Tuple[str, str, str]:
    backend, system, test = selector.split(":", 2)
    return backend, system, test


def excerpt(lines: Iterable[str], test: str, context: int = 40) -> List[str]:
    """Return the "Error ... <selector>" block(s) of one test.

    The block runs from the error header to the second "-----" separator,
    which encloses the failed command output. At most `context` lines
    are kept from each block.
    """
    out: List[str] = []
    grab = 0
    seps = 0
    kept = 0
    for raw in lines:
        line = clean_line(raw)
        if grab == 0:
            if re.search(
                r"Error (?:executing|preparing|restoring) \S+:"
                + re.escape(test)
                + r" ",
                line,
            ):
                grab, seps, kept = 1, 0, 0
                out.append(line)
            continue
        if line.strip() == "-----":
            seps += 1
            out.append(line)
            if seps == 2:
                grab = 0
                out.append("")
            continue
        if kept < context:
            out.append(line)
        kept += 1
    return out


# Aggregation


@dataclass
class Source:
    kind: str  # "pr" or "nightly"
    label: str  # head branch, or nightly title
    day: str  # YYYY-MM-DD
    run_id: str
    job_id: str
    job_name: str
    attempt: int


@dataclass
class Evidence:
    source: Source
    system: str
    how: str  # "failed" or "rerun" (failed in an earlier attempt)


@dataclass
class TestStats:
    test: str
    evidence: List[Evidence] = field(default_factory=list)

    def branches(self) -> Set[str]:
        return {e.source.label for e in self.evidence if e.source.kind == "pr"}

    def nights(self) -> Set[str]:
        return {e.source.day for e in self.evidence if e.source.kind == "nightly"}

    def systems(self) -> Set[str]:
        return {e.system for e in self.evidence}

    def score(self) -> int:
        return 2 * len(self.branches()) + len(self.nights())


def job_url(repo: str, src: Source) -> str:
    return f"https://github.com/{repo}/actions/runs/{src.run_id}/job/{src.job_id}"


def aggregate(jobs: Sequence[Tuple[Source, JobLog]]):
    stats: Dict[str, TestStats] = {}
    mass: List[Tuple[Source, str]] = []
    for src, log in jobs:
        why = log.mass_death()
        if why:
            mass.append((src, why))
            continue
        failed = log.failed()
        rerun: Set[str] = set()
        # Nightlies pass explicit selector lists, so only a PR re-run
        # attempt identifies the failures of the previous attempt.
        if src.kind == "pr" and src.attempt > 1:
            rerun = log.rerun_subset() - failed
        for how, sels in (("failed", failed), ("rerun", rerun)):
            for sel in sels:
                _, system, test = split_selector(sel)
                st = stats.setdefault(test, TestStats(test))
                st.evidence.append(Evidence(src, system, how))
    return stats, mass


def load_known(path: Optional[Path]) -> List[Tuple[str, str]]:
    """Read "<glob> [# reason]" lines of already-handled tests."""
    if path is None:
        return []
    out = []
    for line in path.read_text().splitlines():
        pattern, _, reason = line.partition("#")
        pattern = pattern.strip()
        if pattern:
            out.append((pattern, reason.strip()))
    return out


def known_reason(test: str, known: List[Tuple[str, str]]) -> Optional[str]:
    for pattern, reason in known:
        if fnmatch.fnmatchcase(test, pattern):
            return reason or pattern
    return None


def render_report(repo, stats, mass, known, min_score=2, max_links=3) -> str:
    rows = sorted(stats.values(), key=lambda s: (-s.score(), s.test))
    lines = []

    def table(items, with_reason=False):
        head = "| Test | PR branches | Nightly days | Systems | Evidence |"
        sep = "|---|---|---|---|---|"
        if with_reason:
            head += " Known |"
            sep += "---|"
        lines.extend([head, sep])
        for st in items:
            ev = sorted(st.evidence, key=lambda e: e.source.day, reverse=True)
            links = ", ".join(
                f"[{e.source.day} {e.source.kind}{'*' if e.how == 'rerun' else ''}]"
                f"({job_url(repo, e.source)})"
                for e in ev[:max_links]
            )
            row = (
                f"| `{st.test}` | {len(st.branches())} | {len(st.nights())} | "
                f"{', '.join(sorted(st.systems()))} | {links} |"
            )
            if with_reason:
                row += f" {known_reason(st.test, known)} |"
            lines.append(row)
        lines.append("")

    fresh = [
        s for s in rows if s.score() >= min_score and not known_reason(s.test, known)
    ]
    handled = [
        s for s in rows if s.score() >= min_score and known_reason(s.test, known)
    ]
    single = [s for s in rows if s.score() < min_score]

    lines.append("## Candidates (recur across PR branches or nightly days)")
    lines.append("")
    lines.append(
        "Score = 2 x distinct PR branches + distinct nightly days. "
        "`*` marks evidence from a re-run command (failed in an earlier attempt)."
    )
    lines.append("")
    table(fresh)
    if handled:
        lines.append("## Already handled (matched the known list)")
        lines.append("")
        table(handled, with_reason=True)
    lines.append("## Whole-job deaths (individual failures not counted)")
    lines.append("")
    for src, why in sorted(mass, key=lambda m: m[0].day):
        lines.append(
            f"- {src.day} {src.kind} `{src.label}` {src.job_name}: {why} "
            f"({job_url(repo, src)})"
        )
    lines.append("")
    lines.append(f"## Single occurrences: {len(single)} tests (see report.json)")
    lines.append("")
    return "\n".join(lines)


# GitHub access (read-only)


def gh_json(args: List[str], retries: int = 4) -> object:
    """Run gh and decode JSON, retrying the frequent 5xx/TLS failures."""
    delay = 3.0
    for attempt in range(retries):
        proc = subprocess.run(["gh"] + args, capture_output=True, text=True)
        if proc.returncode == 0:
            return json.loads(proc.stdout or "null")
        if attempt + 1 < retries:
            time.sleep(delay)
            delay *= 2
    raise RuntimeError(f"gh {' '.join(args)}: {proc.stderr.strip()}")


def gh_text(args: List[str], retries: int = 3) -> str:
    for attempt in range(retries):
        proc = subprocess.run(
            ["gh"] + args, capture_output=True, text=True, errors="replace"
        )
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
        if attempt + 1 < retries:
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"gh {' '.join(args)}: {proc.stderr.strip()}")


def list_runs(repo: str, workflow: str, limit: int, failed_only: bool) -> list:
    args = [
        "run",
        "list",
        "-R",
        repo,
        "--workflow",
        workflow,
        "--limit",
        str(limit),
        "--json",
        "databaseId,displayTitle,headBranch,createdAt,attempt,conclusion,event",
    ]
    if failed_only:
        args += ["--status", "failure"]
    return gh_json(args)


def list_jobs(repo: str, run_id: int) -> list:
    """List the latest attempt of every job, 50 per page.

    filter=latest avoids hundreds of superseded jobs on runs with many
    attempts, and per_page=50 avoids the 502s that larger pages hit.
    """
    jobs: list = []
    for page in range(1, 40):
        data = gh_json(
            [
                "api",
                f"repos/{repo}/actions/runs/{run_id}/jobs"
                f"?per_page=50&filter=latest&page={page}",
            ]
        )
        batch = data.get("jobs", [])
        jobs.extend(batch)
        if len(batch) < 50:
            break
    return jobs


def collect(args) -> int:
    d = Path(args.session_dir)
    (d / "jobs").mkdir(parents=True, exist_ok=True)
    (d / "logs").mkdir(exist_ok=True)
    runs = []
    for r in list_runs(args.repo, PR_WORKFLOW, args.pr_runs, failed_only=True):
        r["kind"] = "pr"
        runs.append(r)
    for r in list_runs(
        args.repo, args.nightly_workflow, args.nightly_runs, failed_only=False
    ):
        if r.get("conclusion") == "success":
            continue
        r["kind"] = "nightly"
        runs.append(r)
    (d / "runs.json").write_text(json.dumps(runs, indent=1))
    for r in runs:
        rid = r["databaseId"]
        jf = d / "jobs" / f"{rid}.json"
        if not jf.exists():
            try:
                jf.write_text(json.dumps(list_jobs(args.repo, rid)))
            except RuntimeError as err:
                print(f"skip run {rid}: {err}", file=sys.stderr)
                continue
        for job in json.loads(jf.read_text()):
            if job.get("conclusion") != "failure" or SPREAD_JOB_MARKER not in job.get(
                "name", ""
            ):
                continue
            lf = d / "logs" / f"{job['id']}.log"
            if lf.exists() and lf.stat().st_size:
                continue
            # The raw job log endpoint returns the full log; `gh run view
            # --log` silently truncates large Spread logs.
            try:
                lf.write_text(
                    gh_text(["api", f"repos/{args.repo}/actions/jobs/{job['id']}/logs"])
                )
            except RuntimeError as err:
                print(f"skip job {job['id']}: {err}", file=sys.stderr)
    print(f"collected {len(runs)} runs into {d}")
    return 0


def load_session(d: Path) -> List[Tuple[Source, JobLog]]:
    runs = {str(r["databaseId"]): r for r in json.loads((d / "runs.json").read_text())}
    out = []
    for jf in sorted((d / "jobs").glob("*.json")):
        run = runs.get(jf.stem)
        if run is None:
            continue
        for job in json.loads(jf.read_text()):
            lf = d / "logs" / f"{job['id']}.log"
            if not lf.exists():
                continue
            label = (
                run.get("headBranch", "")
                if run["kind"] == "pr"
                else run.get("displayTitle", "")
            )
            src = Source(
                run["kind"],
                label,
                run["createdAt"][:10],
                str(run["databaseId"]),
                str(job["id"]),
                job.get("name", ""),
                int(job.get("run_attempt") or 1),
            )
            with lf.open(errors="replace") as fh:
                out.append((src, parse_log(fh)))
    return out


def report(args) -> int:
    d = Path(args.session_dir)
    stats, mass = aggregate(load_session(d))
    known = load_known(Path(args.known) if args.known else None)
    text = render_report(args.repo, stats, mass, known, min_score=args.min_score)
    (d / "report.md").write_text(text)
    (d / "report.json").write_text(
        json.dumps(
            {
                t: {
                    "branches": sorted(s.branches()),
                    "nights": sorted(s.nights()),
                    "systems": sorted(s.systems()),
                    "evidence": [
                        [
                            e.source.day,
                            e.source.kind,
                            e.source.label,
                            e.system,
                            e.how,
                            job_url(args.repo, e.source),
                        ]
                        for e in s.evidence
                    ],
                }
                for t, s in stats.items()
            },
            indent=1,
        )
    )
    print(text)
    return 0


def excerpt_cmd(args) -> int:
    lf = Path(args.session_dir) / "logs" / f"{args.job}.log"
    with lf.open(errors="replace") as fh:
        print("\n".join(excerpt(fh, args.test, args.context)))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--repo", default=DEFAULT_REPO)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="download failed Spread job logs")
    c.add_argument("--session-dir", required=True)
    c.add_argument("--pr-runs", type=int, default=40)
    c.add_argument("--nightly-runs", type=int, default=21)
    c.add_argument("--nightly-workflow", default=NIGHTLY_WORKFLOW)
    c.set_defaults(func=collect)
    r = sub.add_parser("report", help="rank tests that fail across sources")
    r.add_argument("--session-dir", required=True)
    r.add_argument("--known", help="file of '<test glob> # reason' lines")
    r.add_argument("--min-score", type=int, default=2)
    r.set_defaults(func=report)
    e = sub.add_parser("excerpt", help="print one test's failure block from one job")
    e.add_argument("--session-dir", required=True)
    e.add_argument("--job", required=True)
    e.add_argument(
        "--test", required=True, help="test path with variant, e.g. tests/main/try"
    )
    e.add_argument("--context", type=int, default=40)
    e.set_defaults(func=excerpt_cmd)
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
