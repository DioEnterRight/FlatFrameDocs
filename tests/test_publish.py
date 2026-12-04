"""Publishing flow with fake platforms: slots, no catch-up bursts, uploadLimitExceeded handling, --now cannot force."""

import copy
import datetime as dt
import json

import pytest

from flatframe import common, publish, yt_guard

IST = common.IST


class LimitError(Exception):
    def __init__(self):
        self.resp = type("R", (), {"status": 400})()
        self.content = json.dumps({"error": {"errors": [{"reason": "uploadLimitExceeded"}]}}).encode()


@pytest.fixture
def fakes(monkeypatch, tmp_path):
    monkeypatch.setenv("IG_USER_ID", "1789")
    monkeypatch.setenv("IG_PAGE_TOKEN", "t" * 30)
    calls = {"upload": 0, "ig": 0, "issues": []}
    monkeypatch.setattr(
        publish, "fetch", lambda v: (tmp_path / "f.mp4", {"title": v["title"], "caption": "c " + v["id"], "description": "d", "hashtags": ["#x"]})
    )
    monkeypatch.setattr(publish, "open_issue_once", lambda t, b: calls["issues"].append(t))
    monkeypatch.setattr(publish.instagram, "find_existing", lambda c: None)

    def ig(video, caption, video_url=None, ai_label=True):
        calls["ig"] += 1
        return "m" + str(calls["ig"]), "link"

    monkeypatch.setattr(publish.instagram, "publish", ig)
    monkeypatch.setattr(publish.youtube, "client", lambda: object())
    monkeypatch.setattr(publish.youtube, "channel_state", lambda yt: ("UC" + "x" * 22, []))
    return calls


def hist(n=3, created=None):
    created = created or dt.datetime(2026, 11, 26, 9, 0, tzinfo=IST)
    return {
        "videos": [
            {
                "id": f"v{i}",
                "tag": f"doc-v{i}",
                "title": f"Video {i}",
                "status": "queued",
                "created": (created + dt.timedelta(minutes=i)).isoformat(),
                "qa": {"passed": True, "score": 9 - i * 0.1},
            }
            for i in range(n)
        ]
    }


def test_due_slot_posts_one_video(cfg, fakes):
    h = hist()
    now = dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST)  # slot 10:30
    publish.instagram_step(cfg, h, now, False)
    assert fakes["ig"] == 1 and h["videos"][0]["slot"] == "2026-11-26 10:30"


def test_outage_never_bursts(cfg, fakes):
    h = hist(5)
    h["videos"][0]["slot"] = "2026-11-26 01:30"
    h["videos"][0]["ig_state"] = "posted"
    now = dt.datetime(2026, 11, 26, 13, 45, tzinfo=IST)  # 04:30, 07:30, 10:30 missed; 13:30 due
    publish.instagram_step(cfg, h, now, False)
    assert fakes["ig"] == 1
    assert set(h["missed_slots"]) >= {"2026-11-26 04:30", "2026-11-26 07:30", "2026-11-26 10:30"}
    assert h["videos"][1]["slot"] == "2026-11-26 13:30"
    publish.instagram_step(cfg, h, now + dt.timedelta(minutes=30), False)  # next run: nothing due
    assert fakes["ig"] == 1


def test_upload_limit_stops_youtube_and_keeps_video(cfg, fakes, monkeypatch):
    cfg["publish"]["youtube_mode"] = "api"
    h = hist(2, created=dt.datetime(2026, 11, 26, 9, 0, tzinfo=IST))

    def boom(yt, path, meta):
        fakes["upload"] += 1
        raise LimitError()

    monkeypatch.setattr(publish.youtube, "upload", boom)
    now = dt.datetime(2026, 11, 26, 10, 0, tzinfo=IST)
    err = publish.youtube_step(cfg, h, now)
    assert "uploadLimitExceeded" in err and fakes["upload"] == 1
    assert any("upload limit" in t for t in fakes["issues"])
    assert h["videos"][0]["status"] == "queued" and h["videos"][0].get("yt_state") is None
    led = yt_guard.load()
    assert led["pause"]["reason"] == "uploadLimitExceeded"
    for k in range(1, 48):  # every post run for the next day: no further insert call
        publish.youtube_step(cfg, h, now + dt.timedelta(minutes=30 * k))
    assert fakes["upload"] == 1


def test_one_upload_per_rolling_day(cfg, fakes, monkeypatch):
    cfg["publish"]["youtube_mode"] = "api"
    h = hist(3)
    monkeypatch.setattr(
        publish.youtube, "upload", lambda yt, p, m: (fakes.__setitem__("upload", fakes["upload"] + 1), ("vid" + str(fakes["upload"]), "public"))[1]
    )
    now = dt.datetime(2026, 11, 26, 10, 0, tzinfo=IST)
    for k in range(0, 40):
        publish.youtube_step(cfg, h, now + dt.timedelta(minutes=30 * k))
    assert fakes["upload"] == 1
    best = max(h["videos"], key=lambda v: v["qa"]["score"])
    assert best.get("yt_state") == "posted"


def test_now_button_cannot_force_youtube(cfg, fakes, monkeypatch, tmp_data):
    h = hist(2)
    led = yt_guard.empty_ledger()
    led["pause"] = {"until": "2099-01-01T00:00:00+00:00", "reason": "uploadLimitExceeded", "set_at": "x", "detail": ""}
    yt_guard.save(led)
    monkeypatch.setattr(publish.youtube, "upload", lambda *a: pytest.fail("upload must not be called"))
    common.save_history(h)
    monkeypatch.setattr(publish.sys, "argv", ["publish", "--now"])
    monkeypatch.setattr(publish, "finalize", lambda *a: None)
    publish.main()
    assert fakes["ig"] == 1


def test_instagram_daily_cap(cfg, fakes):
    cfg["publish"]["instagram_daily_cap"] = 1
    h = hist(3)
    h["videos"][0].update(slot="2026-11-26 07:30", ig_state="posted", ig_posted_at="2026-11-26T07:31+05:30")
    publish.instagram_step(cfg, h, dt.datetime(2026, 11, 26, 10, 35, tzinfo=IST), False)
    assert fakes["ig"] == 0 and h["videos"][1]["ig_state"] == "skipped"


def test_instagram_cap_leaves_room_for_a_slot_posted_earlier_than_yesterday(cfg, fakes):
    """cap == slots per day skipped a slot whenever its post ran a few minutes earlier than yesterday's same slot"""
    per_day = 1440 // int(cfg["schedule"]["every_minutes"])
    assert int(cfg["publish"]["instagram_daily_cap"]) > per_day
    h = hist(per_day + 1)
    first = dt.datetime(2026, 11, 26, 7, 40, tzinfo=IST)  # yesterday's 07:30 slot went up at 07:40
    for i, v in enumerate(h["videos"][:per_day]):
        v.update(slot=f"day-{i}", ig_state="posted", ig_posted_at=(first + dt.timedelta(minutes=i * int(cfg["schedule"]["every_minutes"]))).isoformat())
    publish.instagram_step(cfg, h, dt.datetime(2026, 11, 27, 7, 34, tzinfo=IST), False)  # today's: 07:34
    assert fakes["ig"] == 1


def test_manual_youtube_mode_opens_a_post_issue_and_never_calls_the_api(cfg, fakes, monkeypatch):
    cfg["publish"]["youtube_mode"] = "manual"
    h = hist(1)
    notes = []
    monkeypatch.setattr(publish.youtube, "notify_manual", lambda meta, tag: notes.append(tag))
    monkeypatch.setattr(publish.youtube, "client", lambda: (_ for _ in ()).throw(AssertionError("API used in manual mode")))
    assert publish.youtube_step(cfg, h, dt.datetime(2026, 11, 26, 10, 0, tzinfo=IST)) is None
    assert len(notes) == 1 and h["videos"][0]["yt_state"] == "manual_notified"


def test_missing_instagram_secrets_skip_instead_of_crashing(cfg, fakes, monkeypatch):
    monkeypatch.delenv("IG_USER_ID")
    h = hist(1)
    assert publish.instagram_step(cfg, h, dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST), False) is None
    assert fakes["ig"] == 0 and h["videos"][0]["ig_state"] == "skipped"


class _Resp:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self):
        return self._data


EXPIRED = {
    "error": {
        "message": "Error validating access token: Session has expired on Thursday, 26-Nov-26 14:00:00 PST.",
        "type": "OAuthException",
        "code": 190,
        "error_subcode": 463,
    }
}


def test_expired_instagram_token_stops_before_any_upload_work(monkeypatch, tmp_path):
    """Meta's code 190 (dead IG_PAGE_TOKEN) fails every upload way: stop at once, no re-encode/media branch/upload."""
    from flatframe import instagram

    monkeypatch.setenv("IG_USER_ID", "1789")
    monkeypatch.setenv("IG_PAGE_TOKEN", "t" * 30)
    monkeypatch.setattr(instagram.requests, "get", lambda *a, **k: _Resp(400, EXPIRED))
    monkeypatch.setattr(instagram.requests, "post", lambda *a, **k: pytest.fail("no upload with a dead token"))
    monkeypatch.setattr(instagram, "_ig_copy", lambda p: pytest.fail("no re-encode with a dead token"))
    monkeypatch.setattr(instagram, "_branch_public_url", lambda p: pytest.fail("no media branch with a dead token"))
    with pytest.raises(instagram.TokenError, match="IG_PAGE_TOKEN"):
        instagram.publish(tmp_path / "f.mp4", "caption", video_url="https://x/final.mp4")


def test_token_error_mid_way_skips_the_other_ways(monkeypatch, tmp_path):
    from flatframe import instagram

    monkeypatch.setenv("IG_USER_ID", "1789")
    monkeypatch.setenv("IG_PAGE_TOKEN", "t" * 30)
    monkeypatch.setattr(instagram.requests, "get", lambda *a, **k: _Resp(200, {"id": "1789"}))  # token check passes
    posts = []
    monkeypatch.setattr(instagram.requests, "post", lambda *a, **k: posts.append(a) or _Resp(400, EXPIRED))
    monkeypatch.setattr(instagram, "_ig_copy", lambda p: p)
    monkeypatch.setattr(instagram, "_branch_public_url", lambda p: "https://raw/x.mp4")
    monkeypatch.setattr(instagram, "_temp_public_url", lambda p: pytest.fail("other ways must not run"))
    monkeypatch.setattr(instagram, "_delete_media_branch", lambda: None)
    monkeypatch.setattr(instagram.time, "sleep", lambda s: None)
    with pytest.raises(instagram.TokenError):
        instagram.publish(tmp_path / "f.mp4", "caption", video_url="https://x/final.mp4")
    assert len(posts) == 1


def test_other_graph_errors_are_not_token_errors():
    from flatframe import instagram

    with pytest.raises(RuntimeError) as e:
        instagram._check(_Resp(400, {"error": {"message": "Unsupported post request", "code": 100}}), "x")
    assert not isinstance(e.value, instagram.TokenError)


def dead_token(*a, **k):
    raise publish.instagram.TokenError("Instagram token check failed (400): {'error': {'code': 190}}\nHINT: replace IG_PAGE_TOKEN")


class FakeGH:
    """Stands in for publish.run: records every command; `gh issue list` answers from `issues`."""

    def __init__(self, issues):
        self.issues, self.calls = issues, []

    def __call__(self, cmd, check=True, capture=False, **kw):
        cmd = [str(c) for c in cmd]
        self.calls.append(cmd)
        out = ""
        if cmd[:3] == ["gh", "issue", "list"]:
            state = cmd[cmd.index("--state") + 1]
            out = json.dumps([i for i in self.issues if state == "all" or i["state"] == state.upper()])
        return type("Res", (), {"returncode": 0, "stdout": out, "stderr": ""})()

    def did(self, *verb):
        return [c for c in self.calls if c[1 : 1 + len(verb)] == list(verb)]


@pytest.fixture
def gh(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    fake = FakeGH([{"number": 22, "title": publish.TOKEN_ISSUE, "state": "OPEN"}])
    monkeypatch.setattr(publish, "run", fake)
    return fake


def test_dead_token_keeps_the_video_queued_and_comments_once_a_day(cfg, fakes, gh, monkeypatch, capsys):
    monkeypatch.setattr(publish.instagram, "publish", dead_token)
    monkeypatch.setattr(publish.instagram, "notify_manual", lambda *a: pytest.fail("no per-video issue for a dead token"))
    h = hist(2)
    assert publish.instagram_step(cfg, h, dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST), False) is None  # exit 0
    v = h["videos"][0]
    assert v["status"] == "queued" and not {"slot", "ig_state", "ig_attempts"} & set(v)  # waits, unmarked
    assert "2026-11-26 10:30" in h["missed_slots"]  # the slot itself is never posted late
    assert "::warning::" in capsys.readouterr().out
    assert [c[3] for c in gh.did("issue", "comment")] == ["22"] and not gh.did("issue", "create") and not fakes["issues"]
    for hour in (13, 16, 19, 22):  # every later slot that day: still no per-video issue, no second comment
        publish.instagram_step(cfg, h, dt.datetime(2026, 11, 26, hour, 40, tzinfo=IST), False)
    assert len(gh.did("issue", "comment")) == 1
    publish.instagram_step(cfg, h, dt.datetime(2026, 11, 27, 1, 40, tzinfo=IST), False)  # next day: one more
    assert len(gh.did("issue", "comment")) == 2
    assert all(x["status"] == "queued" and x.get("ig_state") is None and not x.get("slot") for x in h["videos"])
    assert not gh.did("issue", "close")


def test_dead_token_reopens_a_closed_token_issue_or_opens_one(cfg, fakes, gh, monkeypatch):
    monkeypatch.setattr(publish.instagram, "publish", dead_token)
    gh.issues[0]["state"] = "CLOSED"
    publish.instagram_step(cfg, hist(1), dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST), False)
    assert gh.did("issue", "reopen") == [["gh", "issue", "reopen", "22"]] and len(gh.did("issue", "comment")) == 1
    gh.issues.clear()
    publish.instagram_step(cfg, hist(1), dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST), False)
    created = gh.did("issue", "create")
    assert len(created) == 1 and created[0][created[0].index("--title") + 1] == publish.TOKEN_ISSUE


def test_renewed_token_posts_the_queue_in_slot_order_and_closes_the_token_issue(cfg, fakes, gh, monkeypatch):
    dead, posted = [True], []

    def ig(video, caption, video_url=None, ai_label=True):
        if dead[0]:
            dead_token()
        posted.append(caption)
        return "m" + caption, "link"

    monkeypatch.setattr(publish.instagram, "publish", ig)
    h = hist(3)
    day = dt.datetime(2026, 11, 26, tzinfo=IST)
    for hour in (10, 13):
        publish.instagram_step(cfg, h, day.replace(hour=hour, minute=40), False)
    assert not posted and "ig_token_alert_day" in h
    dead[0] = False  # the owner replaced IG_PAGE_TOKEN
    publish.instagram_step(cfg, h, day.replace(hour=16, minute=40), False)
    assert posted == ["c v0"] and h["videos"][0]["slot"] == "2026-11-26 16:30" and h["videos"][0]["ig_state"] == "posted"
    assert gh.did("issue", "close") and gh.did("issue", "close")[0][3] == "22" and "ig_token_alert_day" not in h
    publish.instagram_step(cfg, h, day.replace(hour=17, minute=10), False)  # no slot due: no burst
    publish.instagram_step(cfg, h, day.replace(hour=19, minute=40), False)
    assert posted == ["c v0", "c v1"] and h["videos"][1]["slot"] == "2026-11-26 19:30"


def test_videos_handed_off_only_because_of_the_dead_token_go_back_to_the_queue(cfg, fakes):
    h = hist(4)
    # what the old code left behind: queued, slot used, `manual_notified` after two token-rejected attempts
    h["videos"][0].update(slot="2026-11-26 04:30", ig_state="manual_notified", ig_attempts=2)
    h["videos"][1].update(slot="2026-11-26 07:30", ig_state="manual_notified", ig_attempts=2)
    # a real hand-off (the upload itself failed) stays with the owner; published videos are left alone
    h["videos"][2].update(slot="2026-11-26 01:30", ig_state="manual_notified", ig_attempts=2, ig_manual_reason="upload_failed")
    h["videos"].append({**h["videos"][3], "id": "old", "status": "published", "ig_state": "manual_notified", "slot": "2026-11-25 22:30"})
    publish.instagram_step(cfg, h, dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST), False)
    v0, v1, v2, _, old = h["videos"]
    assert fakes["ig"] == 1 and v0["ig_state"] == "posted" and v0["slot"] == "2026-11-26 10:30"  # oldest first
    assert v1.get("ig_state") is None and not {"slot", "ig_attempts"} & set(v1)  # ready for the next slot
    assert {"2026-11-26 04:30", "2026-11-26 07:30"} <= set(h["missed_slots"])  # old slots never posted late
    assert v2["ig_state"] == "manual_notified" and v2["slot"] == "2026-11-26 01:30"
    assert old["ig_state"] == "manual_notified" and old["status"] == "published"


def test_a_real_upload_failure_still_goes_to_manual_and_stays_there(cfg, fakes, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("all Instagram ways failed")

    notes = []
    monkeypatch.setattr(publish.instagram, "publish", broken)
    monkeypatch.setattr(publish.instagram, "notify_manual", lambda meta, tag: notes.append(tag))
    h = hist(2)
    now = dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST)
    assert "attempt 1" in publish.instagram_step(cfg, h, now, False)
    assert "manual post requested" in publish.instagram_step(cfg, h, now + dt.timedelta(minutes=30), False)
    v = h["videos"][0]
    assert notes == ["doc-v0"] and v["ig_state"] == "manual_notified" and v["ig_manual_reason"] == "upload_failed"
    publish.instagram_step(cfg, h, now + dt.timedelta(minutes=60), False)
    assert v["ig_state"] == "manual_notified" and v["slot"] == "2026-11-26 10:30" and notes == ["doc-v0"]


def test_dead_token_run_exits_zero(fakes, monkeypatch):
    monkeypatch.setattr(publish.instagram, "publish", dead_token)
    monkeypatch.setattr(publish, "youtube_step", lambda *a: None)
    monkeypatch.setattr(publish, "finalize", lambda *a: None)
    monkeypatch.setattr(publish.sys, "argv", ["publish", "--now"])
    common.save_history(hist(1))
    publish.main()  # no SystemExit(1)
    v = common.load_history()["videos"][0]
    assert v["status"] == "queued" and v.get("ig_state") is None and "ig_attempts" not in v


def test_make_waits_while_unposted_videos_cover_the_next_slots(cfg, fakes, monkeypatch):
    from flatframe import gate

    monkeypatch.setattr(publish.instagram, "publish", dead_token)
    now = dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST)
    h = hist(int(cfg["schedule"]["make_ahead"]))
    publish.instagram_step(cfg, h, now, False)
    assert not gate.make_gate(cfg, h, now)  # the token-rejected video still counts as ready
    old = hist(4)  # the old marking: two ready videos hidden behind used slots + manual_notified
    for v, slot in zip(old["videos"][:2], ("2026-11-26 04:30", "2026-11-26 07:30")):
        v.update(slot=slot, ig_state="manual_notified", ig_attempts=2)
    old["videos"] = old["videos"][:2]
    assert gate.make_gate(cfg, old, now)
    publish.instagram_step(cfg, old, now, False)  # the next Post run puts them back in the queue
    assert not gate.make_gate(cfg, old, now)


def test_a_slot_with_nothing_ready_waits_for_make_then_reports_the_miss(cfg, fakes):
    from flatframe import gate, schedule

    h = hist(1)
    h["videos"][0].update(slot="2026-11-26 07:30", ig_state="posted")  # still queued (for YouTube), but not ready
    t = dt.datetime(2026, 11, 26, 10, 30, tzinfo=IST)  # the 10:30 IST slot = :00 UTC
    for after in (0, 2, 32):  # the ticker's run on the slot, then the :02 and :32 crons: the running Make may finish
        assert publish.instagram_step(cfg, h, t + dt.timedelta(minutes=after), False) is None
    assert "2026-11-26 10:30" not in h["missed_slots"] and not fakes["issues"] and fakes["ig"] == 0
    cfg["publish"]["youtube_mode"] = "off"  # only the Instagram slot decides the gate here
    assert not gate.post_gate(cfg, h, t + dt.timedelta(minutes=32))
    made = copy.deepcopy(h)  # Make queues a video during the wait and starts Post: it posts in the slot
    made["videos"].append(hist(2)["videos"][1])
    assert gate.post_gate(cfg, made, t + dt.timedelta(minutes=20))
    publish.instagram_step(cfg, made, t + dt.timedelta(minutes=20), False)
    assert made["videos"][1]["slot"] == "2026-11-26 10:30" and fakes["ig"] == 1
    assert gate.post_gate(cfg, h, t + dt.timedelta(minutes=50))  # the :50 run: past the 45 min wait
    publish.instagram_step(cfg, h, t + dt.timedelta(minutes=50), False)
    assert "2026-11-26 10:30" in h["missed_slots"] and fakes["issues"] == ["⚠️ No video ready for 2026-11-26"]
    assert not schedule.waiting(cfg, hist(1), "2026-11-26 10:30", t)  # a ready video (e.g. back_to_queue) never waits


def test_a_posted_slot_closes_the_no_video_issues(cfg, fakes, gh, monkeypatch):
    gh.issues += [
        {"number": 24, "title": "⚠️ No video ready for 2026-12-01", "state": "OPEN"},
        {"number": 26, "title": "⚠️ No video ready for 2026-12-02", "state": "OPEN"},
        {"number": 20, "title": "⚠️ No video ready for 2026-11-30", "state": "CLOSED"},
    ]
    now = dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST)
    h = hist(2)
    h["videos"][1].update(slot="2026-11-26 07:30", ig_state="posted", yt_state="manual_notified")
    publish.finalize(cfg, h, now)  # an older video finishing YouTube is no proof that videos are ready again
    assert h["videos"][1]["status"] == "published" and not gh.did("issue", "close")
    publish.instagram_step(cfg, h, now, False)  # the 10:30 slot gets its video
    closed = [c[3] for c in gh.did("issue", "close")]
    assert fakes["ig"] == 1 and {"24", "26"} <= set(closed) and "20" not in closed
    monkeypatch.setattr(publish, "run", lambda *a, **k: 1 / 0)
    publish.close_no_video_issues()  # best effort: an issue hiccup never fails the post
    monkeypatch.delenv("GITHUB_REPOSITORY")
    monkeypatch.setattr(publish, "run", lambda *a, **k: pytest.fail("no gh outside GitHub Actions"))
    publish.close_no_video_issues()


def test_add_tokens_refuses_tokens_that_expire():
    import importlib.util

    spec = importlib.util.spec_from_file_location("add_tokens", common.ROOT / "tools" / "add_tokens.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    never = {"data": {"is_valid": True, "type": "PAGE", "expires_at": 0}}
    assert tool.ig_token_problem("t", get=lambda u: never) is None
    explorer = {"data": {"is_valid": True, "type": "USER", "expires_at": 1795730400}}
    assert "USER" in tool.ig_token_problem("t", get=lambda u: explorer)
    short_page = {"data": {"is_valid": True, "type": "PAGE", "expires_at": 1795730400}}
    assert "expires" in tool.ig_token_problem("t", get=lambda u: short_page)
    assert "Meta rejects" in tool.ig_token_problem("t", get=lambda u: EXPIRED)
    assert "not valid" in tool.ig_token_problem("t", get=lambda u: {"data": {"is_valid": False, "type": "PAGE"}})
    # Meta refusing to inspect a token is not a verdict on it: saved unchecked, never blocked
    refused = {"error": {"message": "(#100) You must provide an app access token", "code": 100}}
    assert tool.ig_token_problem("t", get=lambda u: refused) is None

    def offline(u):
        raise OSError("offline")

    assert tool.ig_token_problem("t", get=offline) is None


def test_short_script_gets_a_full_rewrite_with_a_length_target():
    from flatframe import writer

    w = {"words_min": 100, "words_max": 138}
    short = {"lines": [{"section": "hook", "speaker": "narrator", "text": "one two three four five six"}] * 13}  # 78 words
    fix = writer.length_fix(w, short)
    assert fix and "78 words" in fix and "100-138" in fix and "more short lines" in fix
    ok = {"lines": [{"section": "hook", "speaker": "narrator", "text": "one two three four five six"}] * 18}  # 108
    assert writer.length_fix(w, ok) is None


def test_manual_youtube_mode_runs_post_only_when_a_hand_off_is_allowed(cfg, fakes, monkeypatch):
    """manual YouTube mode used to pass the Post gate on every cron run while any queued video waited for YouTube,
    though youtube_step hands over at most youtube_channel_daily_cap videos per rolling 24 h"""
    from flatframe import gate

    cfg["publish"]["youtube_mode"] = "manual"
    h = hist(1)
    h["videos"][0].update(slot="2026-11-26 07:30", ig_state="posted")  # no Instagram slot work left
    now = dt.datetime(2026, 11, 26, 9, 0, tzinfo=IST)
    monkeypatch.setattr(gate.schedule, "due", lambda cfg, used, now: (None, []))  # no Instagram slot work either
    monkeypatch.setattr(gate.yt_guard.Guard, "successes_24h", lambda self: [])
    assert gate.post_gate(cfg, h, now)
    cap = int(cfg["publish"]["youtube_channel_daily_cap"])
    monkeypatch.setattr(gate.yt_guard.Guard, "successes_24h", lambda self: [{}] * cap)
    assert not gate.post_gate(cfg, h, now)
