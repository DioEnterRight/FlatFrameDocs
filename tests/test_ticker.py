"""tools/ticker.py + ticker.yml: stand in for GitHub's cron when it stalls (no network here). Same file in all 3 bots."""

import datetime as dt
import importlib.util
import pathlib

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("ticker", ROOT / "tools" / "ticker.py")
ticker = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ticker)
UTC = dt.timezone.utc


def at(h, m, day=3):
    return dt.datetime(2026, 12, day, h, m, tzinfo=UTC)


class Res:
    def __init__(self, rc=0, err=""):
        self.returncode, self.stderr, self.stdout = rc, err, ""


def test_reads_the_cron_minutes_from_the_workflows():
    assert ticker.minutes("post-video.yml") == [2, 32, 50]
    assert len(ticker.minutes("make-video.yml")) == 1


def test_post_cron_follows_the_slots():
    """each slot gets a cron GRACE before it (while GitHub's cron stalls, the ticker then starts Post on the slot minute)
    and one 0-5 min after it (for when the cron works), so no slot posts late because of the cron times"""
    from flatframe import schedule
    from flatframe.common import IST, load_config

    grace = int(ticker.GRACE.total_seconds() // 60)
    slot_min = sorted({schedule.slot_start(f"2026-12-04 {t}", IST).astimezone(UTC).minute for t in schedule.times(load_config())})
    crons = ticker.minutes("post-video.yml")
    before = sorted({(m - grace) % 60 for m in slot_min})  # slot - GRACE
    after = sorted({(m + 2) % 60 for m in slot_min})  # any minute 0-5 after the slot does; +2 is the suggestion
    hint = f"post-video.yml cron is {crons}; the slots (config.yaml schedule) are at UTC :{slot_min}, so it needs the minutes {before} and {after}"
    assert set(before) <= set(crons), hint
    assert all(any((c - m) % 60 <= 5 for c in crons) for m in slot_min), hint


def test_a_cron_it_cannot_stand_in_for_fails_loudly(tmp_path, monkeypatch):
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "x.yml").write_text('on:\n  schedule:\n    - cron: "0 9 * * 1"\n')
    monkeypatch.setattr(ticker, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="not hourly"):
        ticker.minutes("x.yml")


def test_last_due_waits_the_grace_and_wraps_the_hour():
    assert ticker.last_due(at(10, 16, 3), [7, 37]) == at(9, 37)  # 10:07 + 10 min grace not reached yet
    assert ticker.last_due(at(10, 17, 3), [7, 37]) == at(10, 7)
    assert ticker.last_due(at(0, 5, 3), [13]) == at(23, 13, 2)  # across midnight


def test_starts_only_what_nothing_started_since_its_cron_time_exactly_like_the_cron(monkeypatch):
    calls = []
    last = {"make-video.yml": at(10, 20), "post-video.yml": at(9, 40)}  # Make ran (a chain); Post nothing since 09:40
    monkeypatch.setattr(ticker, "minutes", lambda wf: {"make-video.yml": [13], "post-video.yml": [7, 37]}[wf])
    monkeypatch.setattr(ticker, "last_start", lambda repo, wf: last[wf])
    monkeypatch.setattr(ticker, "gh", lambda *a: calls.append(a) or Res())
    done = set()
    ticker.check("o/r", "main", at(10, 30), done)
    assert calls == [("workflow", "run", "post-video.yml", "-R", "o/r", "--ref", "main", "-f", "scheduled=true")]
    ticker.check("o/r", "main", at(10, 31), done)  # the same cron time is handled once
    assert len(calls) == 1
    last.update({"make-video.yml": at(10, 50), "post-video.yml": at(11, 10)})
    ticker.check("o/r", "main", at(11, 24), done)  # 11:13 make cron: nothing since -> Make like the cron
    assert calls[1:] == [("workflow", "run", "make-video.yml", "-R", "o/r", "--ref", "main", "-f", "chain=true", "-f", "test=false")]


def test_a_failed_dispatch_is_tried_again(monkeypatch):
    calls = []
    monkeypatch.setattr(ticker, "minutes", lambda wf: [7, 37] if wf == "post-video.yml" else [13])
    monkeypatch.setattr(ticker, "last_start", lambda repo, wf: at(10, 20) if wf == "make-video.yml" else None)
    monkeypatch.setattr(ticker, "gh", lambda *a: calls.append(a) or Res(1, "HTTP 502"))
    done = set()
    ticker.check("o/r", "main", at(10, 30), done)
    ticker.check("o/r", "main", at(10, 31), done)
    assert len(calls) == 2 and not any(wf == "post-video.yml" for wf, _ in done)


def test_ticker_workflow_queues_its_successor_and_keeps_least_privilege():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "ticker.yml").read_text(encoding="utf-8"))
    assert wf["permissions"] == {} and wf["concurrency"] == {"group": "ticker", "cancel-in-progress": False}
    assert "pull_request" not in wf[True] and "workflow_dispatch" in wf[True]
    job = wf["jobs"]["tick"]
    assert job["permissions"] == {"contents": "read", "actions": "write"} and job["timeout-minutes"] <= 360
    assert "GH_TOKEN" not in (job.get("env") or {})
    steps = job["steps"]
    assert steps[0]["with"]["persist-credentials"] is False and "@" in steps[0]["uses"]
    assert "gh workflow run ticker.yml" in steps[1]["run"]  # successor queued first
    assert "python3 tools/ticker.py" in steps[2]["run"]
    assert steps[-1]["if"] == "always()" and "gh workflow run ticker.yml" in steps[-1]["run"]  # and again if lost
    default = int(wf[True]["workflow_dispatch"]["inputs"]["minutes"]["default"])
    assert default + 10 <= job["timeout-minutes"]  # ends green before the timeout
    assert not any("pip install" in s.get("run", "") or "npm" in s.get("run", "") for s in steps)


def test_make_and_post_restart_a_dead_ticker():
    """the ticker and its queued successor both gone (an outage, a cancel): the next Make or Post run starts one,
    and that step never fails its run"""
    for name in ("make-video.yml", "post-video.yml"):
        wf = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))
        hits = [(j, s) for j in wf["jobs"].values() for s in j["steps"] if "gh workflow run ticker.yml" in s.get("run", "")]
        assert len(hits) == 1, name
        job, step = hits[0]
        assert job["steps"][0] is step, name  # first, so nothing before it can skip it
        assert step["continue-on-error"] is True and step["if"] == "github.ref_name == 'main'", name
        assert 'select(.status != "completed")' in step["run"] and '[ "$alive" = "0" ]' in step["run"], name
        assert (job.get("permissions") or wf["permissions"]).get("actions") == "write", name
