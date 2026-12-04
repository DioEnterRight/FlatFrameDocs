"""POST: runs on the slot minutes (Post workflow cron). Instagram and YouTube are decided independently.

Instagram  the slot that is due right now (schedule.py) gets the oldest ready video; missed slots are recorded and
           never posted later (no catch-up bursts); `instagram_daily_cap` successful Reels per rolling 24 h. With no
           video ready the slot waits for the running Make (schedule.waiting) before it counts as missed.
YouTube    every run asks the safety controller (yt_guard.py). With the default cap of 1 per rolling 24 h,
           YouTube gets the best QA-passed video of the last 48 h; uploadLimitExceeded pauses YouTube for >= 24 h.

  python -m flatframe.publish          scheduled run
  python -m flatframe.publish --now    manual button: posts the oldest ready video to Instagram now (still capped);
                                       YouTube is NOT forced: the same guard checks run as always.
State is saved after every step (data/history.json + data/youtube_ledger.json), so a crash never double-posts.

A rejected IG_PAGE_TOKEN (Meta error 190) is not a video's fault: the run ends cleanly (exit 0 + a ::warning::), the
video goes back to the queue unmarked, and the ONE token issue gets a comment at most once a day (reopened if closed).
The first post that goes through closes that issue again, and the queue carries on in slot order.
"""

import datetime as dt
import json
import os
import sys

from . import instagram, schedule, youtube, yt_guard
from .common import OUT, load_config, load_history, log, now_ist, parse_time, run, save_history

IG_DONE = {"posted", "manual_notified", "skipped"}
YT_DONE = {"posted", "private", "manual_notified", "skipped_window", "skipped_mode"}
TOKEN_ISSUE = "⛔ Instagram token expired: replace IG_PAGE_TOKEN"
NO_VIDEO_ISSUE = "⚠️ No video ready for "  # + the day; closed again once a slot gets its video


def find_issue(title, state="open"):
    """-> (number, "OPEN" | "CLOSED") of the newest issue titled exactly `title`, or (None, None)."""
    res = run(["gh", "issue", "list", "--state", state, "--search", f'"{title}" in:title', "--json", "number,title,state"], check=False, capture=True)
    if res.returncode == 0:
        try:
            hits = [i for i in json.loads(res.stdout or "[]") if i.get("title") == title]
        except ValueError:
            hits = []
        if hits:
            top = max(hits, key=lambda i: i.get("number", 0))
            return top.get("number"), top.get("state")
    return None, None


def open_issue_once(title, body):
    if find_issue(title)[0] is None:
        run(["gh", "issue", "create", "--title", title, "--body", body], check=False)


def token_alert(history, now, err):
    """IG_PAGE_TOKEN is rejected: one issue for the cause (never one per video), commented at most once a day and
    reopened if it was closed. Only the owner can replace the token; the queue simply waits for it."""
    waiting = sum(1 for v in history["videos"] if v.get("status") == "queued" and v.get("ig_state") is None)
    print(
        f"::warning::Instagram rejects IG_PAGE_TOKEN (Meta error 190), so nothing is posted to Instagram until the owner "
        f"replaces it. {waiting} queued video(s) wait and post in their slots once it works (issue: {TOKEN_ISSUE}).",
        flush=True,
    )
    day = now.strftime("%Y-%m-%d")
    if history.get("ig_token_alert_day") == day or not os.environ.get("GITHUB_REPOSITORY"):
        return
    history["ig_token_alert_day"] = day
    meta_says = str(err).split("\nHINT:")[0][:600]  # the fix steps are in the issue body already
    answer = f"Meta's answer:\n```\n{meta_says}\n```"
    try:
        num, state = find_issue(TOKEN_ISSUE, "all")
        if num is None:
            body = (
                "Instagram rejects the `IG_PAGE_TOKEN` secret, so no Reel can be posted until it is replaced. Queued videos "
                f"wait (none is marked for manual posting) and post in their slots once it works.\n\n```\n{instagram.TOKEN_FIX}\n```\n\n{answer}"
            )
            run(["gh", "issue", "create", "--title", TOKEN_ISSUE, "--body", body], check=False)
            return
        if state != "OPEN":
            run(["gh", "issue", "reopen", str(num)], check=False)
        note = f"Still rejected on {day} (IST). {waiting} queued video(s) are waiting; they post automatically, one per slot, once the token is replaced."
        run(["gh", "issue", "comment", str(num), "--body", f"{note}\n\n{answer}"], check=False)
    except Exception as e:  # noqa: BLE001  (an issue hiccup must never fail the post run)
        log(f"token issue not updated: {e}", "WARN")


def token_works(history):
    """A Reel went through, so IG_PAGE_TOKEN works: close the token issue (looked up by title) with a comment."""
    history.pop("ig_token_alert_day", None)
    if not os.environ.get("GITHUB_REPOSITORY"):
        return
    try:
        num, _ = find_issue(TOKEN_ISSUE)
        if num is not None:
            note = "Instagram accepted a post again, so `IG_PAGE_TOKEN` works. Closing; the bot reopens this if Meta rejects the token again."
            run(["gh", "issue", "close", str(num), "--comment", note], check=False)
    except Exception as e:  # noqa: BLE001
        log(f"token issue not closed: {e}", "WARN")


def close_no_video_issues():
    """A slot got its video on Instagram, so videos post again: close every open "No video ready" issue. Best
    effort (an issue hiccup never fails a post) and only inside GitHub Actions."""
    if not os.environ.get("GITHUB_REPOSITORY"):
        return
    try:
        res = run(
            ["gh", "issue", "list", "--state", "open", "--search", '"No video ready" in:title', "--json", "number,title", "--limit", "100"],
            check=False,
            capture=True,
        )
        if res.returncode:
            return
        for i in json.loads(res.stdout or "[]"):
            if str(i.get("title", "")).startswith(NO_VIDEO_ISSUE):
                run(["gh", "issue", "close", str(i["number"]), "--comment", "A slot got its video again, so videos post again. Closing."], check=False)
    except Exception as e:  # noqa: BLE001
        log(f"'No video ready' issues not closed: {e}", "WARN")


def back_to_queue(history, v):
    """The video never reached Instagram through no fault of its own: it is ready again (the queue keeps its order,
    oldest first) and its old slot stays recorded as missed, so nothing is posted late in a burst."""
    slot = v.pop("slot", None)
    v.pop("ig_state", None)
    v.pop("ig_attempts", None)
    if slot:
        missed = history.setdefault("missed_slots", [])
        if slot not in missed:
            missed.append(slot)
        history["missed_slots"] = missed[-60:]


def revive_token_victims(history):
    """Before the token fix a dead IG_PAGE_TOKEN counted as a failed upload, so queued videos were handed off for manual
    posting (`manual_notified`) with nothing wrong with them. Every hand-off now records `ig_manual_reason`; a queued
    one without it is such a victim and goes back to the queue. instagram.find_existing still catches one the owner
    did post by hand (same caption), so it is never posted twice."""
    for v in history["videos"]:
        if v.get("status") == "queued" and v.get("ig_state") == "manual_notified" and not v.get("ig_manual_reason") and not v.get("ig_media_id"):
            log(f"{v['id']}: back in the Instagram queue (it was handed off only because of the rejected token)")
            back_to_queue(history, v)


def fetch(v):
    work = OUT / v["id"]
    work.mkdir(parents=True, exist_ok=True)
    if not (work / "final.mp4").exists():
        run(["gh", "release", "download", v["tag"], "-p", "final.mp4", "-p", "meta.json", "-D", work, "--clobber"])
    return work / "final.mp4", json.loads((work / "meta.json").read_text(encoding="utf-8"))


def ig_posts_24h(history, now):
    cut = now - dt.timedelta(hours=24)
    return sum(1 for v in history["videos"] if v.get("ig_posted_at") and parse_time(v["ig_posted_at"]) > cut)


# ---------------------------------------------------------------- Instagram
def instagram_step(cfg, history, now, force):
    p = cfg["publish"]
    revive_token_victims(history)
    queued = sorted((v for v in history["videos"] if v.get("status") == "queued"), key=lambda v: v["created"])
    busy = [v for v in queued if v.get("slot") and v.get("ig_state") not in IG_DONE]
    if busy:
        v = busy[0]
    else:
        slot, missed = (now.strftime("%Y-%m-%d %H:%M") + " manual", []) if force else schedule.due(cfg, schedule.used_slots(history), now)
        if missed:
            history.setdefault("missed_slots", []).extend(missed)
            history["missed_slots"] = history["missed_slots"][-60:]
            log(f"slots missed (not posted later): {missed}")
            save_history(history)
        if not slot:
            return None
        ready = [v for v in queued if not v.get("slot")]
        if not ready and not force and schedule.waiting(cfg, history, slot, now):
            log(f"No video ready for {slot} yet: waiting for the running Make (it starts Post when its video is queued)")
            return None
        if not ready:
            history.setdefault("missed_slots", []).append(slot)
            save_history(history)
            open_issue_once(
                f"{NO_VIDEO_ISSUE}{slot[:10]}",
                f"Nothing was ready for the {slot} slot. Check the latest 'Make video' run (a topic may have failed research or QA, which is by design).",
            )
            return None
        v = ready[0]
        v["slot"] = slot
        save_history(history)
    if not p["instagram"]:
        v["ig_state"] = "skipped"
        return None
    if not (os.environ.get("IG_USER_ID", "").strip() and os.environ.get("IG_PAGE_TOKEN", "").strip()):
        log("Instagram secrets are not set (python tools/add_tokens.py); this video is not posted to Instagram", "WARN")
        v["ig_state"] = "skipped"
        save_history(history)
        return None
    if ig_posts_24h(history, now) >= int(p["instagram_daily_cap"]):
        log("Instagram daily cap reached; this slot stays unposted on Instagram")
        v["ig_state"] = "skipped"
        save_history(history)
        return None
    video, meta = fetch(v)
    try:
        existing = instagram.find_existing(meta["caption"])
        if existing:
            v["ig_media_id"], v["ig_state"] = existing, "posted"
        else:
            url = (
                f"https://github.com/{os.environ['GITHUB_REPOSITORY']}/releases/download/{v['tag']}/final.mp4" if os.environ.get("GITHUB_REPOSITORY") else None
            )
            v["ig_media_id"], v["ig_link"] = instagram.publish(video, meta["caption"], video_url=url, ai_label=meta.get("ai_label_instagram", True))
            v["ig_state"] = "posted"
        v["ig_posted_at"] = now.isoformat(timespec="minutes")
    except instagram.TokenError as e:
        # the token is dead, not the video: no attempt counted, no per-video issue, exit 0. The video waits in the
        # queue and this slot counts as missed, so once the owner replaces the token the queue posts in slot order.
        back_to_queue(history, v)
        token_alert(history, now, e)
        return None
    except Exception as e:  # noqa: BLE001
        v["ig_attempts"] = v.get("ig_attempts", 0) + 1
        if v["ig_attempts"] >= int(p["instagram_max_attempts"]):
            instagram.notify_manual(meta, v["tag"])
            v["ig_state"], v["ig_manual_reason"] = "manual_notified", "upload_failed"
            return f"Instagram failed {v['ig_attempts']}x; manual post requested: {e}"
        return f"Instagram failed (attempt {v['ig_attempts']}): {e}"
    finally:
        save_history(history)
    token_works(history)
    close_no_video_issues()  # a slot got its video: the "No video ready" issues are over
    return None


# ---------------------------------------------------------------- YouTube (through the guard, always)
def youtube_step(cfg, history, now):
    p = cfg["publish"]
    mode = p["youtube_mode"]
    if mode == "off":
        for v in history["videos"]:
            if v.get("status") == "queued" and v.get("yt_state") is None:
                v["yt_state"] = "skipped_mode"
        return None
    utc_now = now.astimezone(dt.timezone.utc)
    guard = yt_guard.Guard(cfg, now=utc_now, repo=os.environ.get("GITHUB_REPOSITORY", "local"))
    cand = yt_guard.pick_candidate(cfg, history, utc_now)
    save_history(history)
    if cand is None:
        return None
    if mode == "manual":
        if len(guard.successes_24h()) >= int(p["youtube_channel_daily_cap"]):
            return None
        _, meta = fetch(cand)
        youtube.notify_manual(meta, cand["tag"])
        cand["yt_state"] = "manual_notified"
        guard.led["uploads"].append({"ts": yt_guard._iso(utc_now), "video_id": "manual:" + cand["id"], "local_id": cand["id"], "source": "manual issue"})
        yt_guard.save(guard.led)
        save_history(history)
        return None
    if guard.paused() or not guard.quick_ok():
        log("YouTube: " + "; ".join(guard.clearance(cand)[1]))
        return None
    try:
        yt = youtube.client()
        channel_id, recent = youtube.channel_state(yt)
        guard.reconcile(channel_id, recent, history)
    except PermissionError as e:
        yt_guard.save(guard.led)
        open_issue_once("⛔ YouTube channel mismatch", str(e))
        return f"YouTube refused: {e}"
    except Exception as e:  # noqa: BLE001  (no reconciliation = no upload this run)
        log(f"YouTube reconciliation failed, not uploading this run: {e}", "WARN")
        return None
    finally:
        save_history(history)
    ok, reasons = guard.clearance(cand)
    if not ok:
        guard.reject(cand, reasons)
        yt_guard.save(guard.led)
        log("YouTube not cleared: " + "; ".join(reasons))
        return None
    video, meta = fetch(cand)
    guard.begin(cand)
    yt_guard.save(guard.led)  # the pending marker is on disk before the insert call
    try:
        vid, privacy = youtube.upload(yt, video, meta)
        guard.success(cand, vid)
        cand["yt_video_id"], cand["yt_state"] = vid, ("posted" if privacy == "public" else "private")
        cand["yt_posted_at"] = utc_now.isoformat(timespec="minutes")
        if privacy != "public":
            open_issue_once(
                "⚠️ YouTube API uploads are staying private",
                f"Video `{vid}` was uploaded but YouTube kept it **{privacy}** (usually: the Google API audit is not approved yet). "
                "Make it public in YouTube Studio, or set `publish.youtube_mode: manual` until the audit passes.",
            )
        log(f"YouTube uploaded {vid} ({privacy})")
        return None
    except Exception as e:  # noqa: BLE001
        kind = yt_guard.classify(e)
        pause = guard.failure(cand, kind, e)
        if kind == "upload_limit":
            open_issue_once(
                "⛔ YouTube daily upload limit reached: publishing paused",
                f"YouTube answered `uploadLimitExceeded` at {utc_now:%Y-%m-%d %H:%M} UTC. Uploads are paused until "
                f"**{pause['until']}** (at least 24 h). The video `{cand['id']}` stays queued. Nothing will be retried "
                "or uploaded another way. If this keeps happening, lower `publish.youtube_channel_daily_cap`.",
            )
            return "YouTube: uploadLimitExceeded, paused"
        if kind == "quota":
            log(f"YouTube API quota exhausted; paused until {pause['until']} (next Pacific quota day)", "WARN")
            return None
        cand["yt_attempts"] = cand.get("yt_attempts", 0) + 1
        if cand["yt_attempts"] >= int(p["youtube_max_attempts"]):
            youtube.notify_manual(meta, cand["tag"])
            cand["yt_state"] = "manual_notified"
        return f"YouTube upload failed ({kind}): {str(e)[:300]}"
    finally:
        guard.prune(int(cfg["retention"]["ledger_days"]))
        yt_guard.save(guard.led)
        save_history(history)


def finalize(cfg, history, now):
    for v in history["videos"]:
        if v.get("status") == "queued" and v.get("ig_state") in IG_DONE and v.get("yt_state") in YT_DONE:
            v["status"] = "published"
            v["published_at"] = now.isoformat(timespec="minutes")
    cutoff = now - dt.timedelta(days=int(cfg["retention"]["keep_releases_days"]))
    for v in history["videos"]:
        if (
            v.get("status") == "published"
            and not v.get("release_deleted")
            and parse_time(v.get("published_at", v["created"])) < cutoff
            and run(["gh", "release", "delete", v["tag"], "--yes", "--cleanup-tag"], check=False).returncode == 0
        ):
            v["release_deleted"] = True
    history["videos"] = history["videos"][-int(cfg["retention"]["history_max_videos"]) :]
    save_history(history)


def main():
    cfg = load_config()
    if cfg.get("paused"):
        log("Paused in config.yaml: not posting.")
        return
    history, now = load_history(), now_ist()
    errors = [e for e in (instagram_step(cfg, history, now, "--now" in sys.argv), youtube_step(cfg, history, now)) if e]
    finalize(cfg, history, now)
    for e in errors:
        log(e, "ERROR")
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
