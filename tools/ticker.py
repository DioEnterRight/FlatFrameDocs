"""Ticker: stands in for GitHub's own cron when it stalls (it went silent on every repo of this account from
2026-12-02 16:45 UTC for a day; dispatched runs kept working). Same file in shorts-bot, roblox-stories-bot, FlatFrameDocs.

Runs inside .github/workflows/ticker.yml for ~5.75 h. Once a minute it looks at each cron time of make-video.yml and
post-video.yml (read from those files, so the times live in one place). When a cron time is GRACE minutes past and that
workflow has not started since (no cron run, no Make chain, no Post nudge, no earlier ticker), it starts it the way the
cron would: Make with chain=true test=false (its gate decides), Post with scheduled=true (posts only a due slot). While
GitHub's cron works, every check finds a run and the ticker starts nothing. Standard library + the runner's `gh` only.

  python3 tools/ticker.py [minutes]   # the loop (env GH_TOKEN, GITHUB_REPOSITORY, GITHUB_REF_NAME); default 345 min
  python3 tools/ticker.py --once      # one check, then exit
"""

import datetime as dt
import os
import pathlib
import re
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
# exactly what the cron does: a plain dispatch would make / post NOW
WORKFLOWS = {"make-video.yml": ("-f", "chain=true", "-f", "test=false"), "post-video.yml": ("-f", "scheduled=true")}
GRACE = dt.timedelta(minutes=10)  # GitHub's cron is often a few minutes late: give it this long first
CRON = re.compile(r"""^\s*-\s*cron:\s*["']([^"']+)["']""", re.MULTILINE)


def minutes(workflow):
    """the minutes past the hour of a workflow's cron lines ("7,37 * * * *" -> [7, 37]); hourly crons only"""
    out = []
    for expr in CRON.findall((ROOT / ".github" / "workflows" / workflow).read_text(encoding="utf-8")):
        f = expr.split()
        if len(f) != 5 or f[1:] != ["*"] * 4 or not all(m.isdigit() and int(m) < 60 for m in f[0].split(",")):
            raise ValueError(f"{workflow}: cron {expr!r} is not hourly ('M[,M] * * * *'): the ticker cannot stand in for it")
        out += [int(m) for m in f[0].split(",")]
    if not out:
        raise ValueError(f"{workflow}: no cron line")
    return sorted(set(out))


def last_due(now, mins):
    """the latest cron time (UTC, whole minute) at or before now - GRACE"""
    t = (now - GRACE).replace(second=0, microsecond=0)
    hour = t.replace(minute=0)
    return max(c for m in mins for c in (hour + dt.timedelta(minutes=m), hour + dt.timedelta(minutes=m - 60)) if c <= t)


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=90, check=False)


def last_start(repo, workflow):
    """when the newest run of this workflow (any event, any state) was created; None if it never ran"""
    r = gh("api", f"repos/{repo}/actions/workflows/{workflow}/runs?per_page=1", "--jq", ".workflow_runs[0].created_at // empty")
    if r.returncode:
        raise RuntimeError(f"runs of {workflow}: {r.stderr.strip()[:300]}")
    s = r.stdout.strip()
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def check(repo, ref, now, done):
    """start every workflow whose last cron time passed with no run since. done = (workflow, cron time) already handled;
    a failed lookup or dispatch stays out of it and is tried again next minute"""
    for wf, inputs in WORKFLOWS.items():
        due = last_due(now, minutes(wf))
        if (wf, due) in done:
            continue
        last = last_start(repo, wf)
        if last is not None and last >= due:  # the cron, a chain, a nudge or an earlier ticker already started it
            done.add((wf, due))
            continue
        r = gh("workflow", "run", wf, "-R", repo, "--ref", ref, *inputs)
        if r.returncode:
            print(f"::warning::{now:%H:%M} UTC: could not start {wf}: {r.stderr.strip()[:200]}", flush=True)
            continue
        done.add((wf, due))
        print(f"{now:%H:%M} UTC: {wf} had no run since its {due:%H:%M} UTC cron time -> started it like the cron", flush=True)


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def main(argv):
    repo, ref = os.environ["GITHUB_REPOSITORY"], os.environ.get("GITHUB_REF_NAME") or "main"
    for wf in WORKFLOWS:
        print(f"{wf}: cron minutes {minutes(wf)}", flush=True)  # fails fast on a cron the ticker cannot read
    once = argv[:1] == ["--once"]
    run_for = dt.timedelta(minutes=0 if once else float(argv[0]) if argv else 345)
    start, done = utcnow(), set()
    while True:
        try:
            check(repo, ref, utcnow(), done)
        except Exception as e:  # noqa: BLE001 - one bad minute (API hiccup) never ends the ticker
            print(f"::warning::check failed: {str(e)[:300]}", flush=True)
        if utcnow() - start >= run_for:
            break
        time.sleep(60)
    print(f"ticker done after {(utcnow() - start).total_seconds() / 60:.0f} min; the queued ticker takes over", flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
