"""Publishing flow with fake platforms: slots, no catch-up bursts, uploadLimitExceeded handling, --now cannot force."""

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


def test_expired_token_opens_one_clear_issue(cfg, fakes, monkeypatch):
    def dead(*a, **k):
        raise publish.instagram.TokenError("Instagram token check failed (400): code 190")

    monkeypatch.setattr(publish.instagram, "publish", dead)
    h = hist(1)
    err = publish.instagram_step(cfg, h, dt.datetime(2026, 11, 26, 10, 40, tzinfo=IST), False)
    assert "code 190" in err and h["videos"][0]["ig_attempts"] == 1
    assert any("IG_PAGE_TOKEN" in t for t in fakes["issues"])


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
