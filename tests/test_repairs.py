"""Regressions from the 32-minute zero-video Make run: writer JSON crash, false-positive script rules, the rewrite
loop keeping a worse draft, the verifier's silent 5-token replies, slow fallbacks and wasted source fetches."""

import copy
import urllib.error
from typing import ClassVar

import pytest

from flatframe import facts, llm, research, script_check, sources, writer
from flatframe.common import StageError

GOOD_LINE = {"section": "hook", "speaker": "narrator", "text": "In 1932, Australia sent machine guns after birds.", "claims": ["C1"], "card": False}
IDEA = {"title": "t", "question": "q", "hook": "h", "payoff": "p", "wikipedia_title": "Emu War"}


class Replies:
    """A session that answers each json() call with the next reply in the list."""

    def __init__(self, *replies):
        self.replies, self.users = list(replies), []

    def json(self, role, system, user, **kw):
        self.users.append(user)
        return copy.deepcopy(self.replies.pop(0)), "model-x"


@pytest.fixture
def no_lessons(monkeypatch):
    monkeypatch.setattr(writer.lessons, "system", lambda *a, **k: "sys")


# ---------------------------------------------------------------- 1. writer JSON boundary
@pytest.mark.parametrize(
    "bad",
    [
        {"lines": [[GOOD_LINE]]},  # Make #14: nested list -> 'list' object has no attribute 'setdefault'
        {"lines": None},
        {"lines": "a script"},
        [GOOD_LINE],
        {"lines": [{"section": "hook"}]},
        {"lines": [dict(GOOD_LINE, claims="C1")]},
    ],
)
def test_malformed_writer_json_is_asked_again_then_used(cfg, no_lessons, bad):
    s = Replies(bad, {"title": "x", "lines": [GOOD_LINE]})
    obj = writer._draft(cfg, s, IDEA, [])
    assert obj["lines"][0]["text"].startswith("In 1932") and len(s.users) == 2
    assert "could not be used" in s.users[1]


def test_malformed_writer_json_twice_rejects_only_this_topic(cfg, no_lessons):
    with pytest.raises(StageError, match="unusable JSON"):
        writer._draft(cfg, Replies({"lines": [[1]]}, {"lines": [[2]]}), IDEA, [])


def test_bad_critic_json_is_repaired_and_odd_scores_count_as_zero(cfg, no_lessons):
    s = Replies({"scores": ["9"]}, {"scores": {"hook": "9", "suspense": None, "payoff": "great"}, "fixes": "shorter"})
    r = writer._critique(cfg, s, {"lines": []}, [], avoid=())
    assert r["scores"]["hook"] == 9.0 and r["scores"]["payoff"] == 0.0 and r["fixes"] == ["shorter"]


# ---------------------------------------------------------------- 2. script rules: no false positives
def test_capitalised_emphasis_and_quotes_are_not_names():
    assert facts.names('Then came the POISON. He said, "Dust everywhere." It was a race: Midday heat.') == set()
    assert facts.names("They met Colonel Sanders in Ohio.") == {"colonel", "sanders", "ohio"}


def test_the_subject_and_its_year_are_never_unsupported(cfg, sample):
    s = sample["script"]["script"]
    claims = research.verified_claims(sample["research"])
    s["lines"][4]["text"] = "Thomas Midgley Jr. watched in 1904."
    plain = script_check.check(cfg, s, claims)
    assert any("'jr'" in p or "1904" in p for p in plain), plain  # still caught without the topic
    topic = script_check.topic_text({"wikipedia_title": "Thomas Midgley Jr."}, {"article": {"title": "1904 Summer Olympics"}})
    assert not any("facts no cited claim" in p for p in script_check.check(cfg, s, claims, topic))


def test_invented_names_and_numbers_are_still_caught(cfg, sample):
    s = sample["script"]["script"]
    s["lines"][4]["text"] = "General Patton counted 4,000 emus in Perth."
    probs = script_check.check(cfg, s, research.verified_claims(sample["research"]), "Emu War")
    assert any("patton" in p and "4000" in p for p in probs), probs


def test_citing_the_payoff_for_context_is_not_a_spoiler(cfg, sample):
    s = sample["script"]["script"]
    claims = research.verified_claims(sample["research"])
    s["lines"][2]["claims"] = ["C2", "C10"]  # cites the payoff, says nothing of the answer
    assert not any("gives away" in p for p in script_check.check(cfg, s, claims))
    s["lines"][2].update(text="Roughly 20,000 emus. Major Meredith counted 986.")
    assert any("line 3 gives away" in p for p in script_check.check(cfg, s, claims))


def test_a_few_words_short_is_not_a_rejection(cfg, sample):
    s = sample["script"]["script"]
    n = script_check.word_count(s)
    claims = research.verified_claims(sample["research"])
    cfg["writing"]["words_min"] = n + 1  # one word under, like the 99-word Midgley drafts
    assert not any("words; needs" in p for p in script_check.check(cfg, s, claims))
    cfg["writing"]["words_min"] = n + cfg["writing"]["words_slack"] + 1
    assert any("words; needs" in p for p in script_check.check(cfg, s, claims))


def test_curiosity_gap_title_about_the_topic_passes(cfg, sample):
    s = sample["script"]["script"]
    claims = research.verified_claims(sample["research"])
    s["title"] = "The Strangest Race in Olympic History"
    assert any("title must be about" in p for p in script_check.check(cfg, s, claims))
    assert not any("title must be about" in p for p in script_check.check(cfg, s, claims, "1904 Summer Olympics"))


# ---------------------------------------------------------------- 3. rewrite loop
def test_fewer_rule_problems_beat_a_higher_critic_score():
    assert writer.rank_key(["x"], {"overall": 5.0}) > writer.rank_key(list("abcde"), {"overall": 7.86})


def test_rewrites_start_from_the_best_draft_and_patch_small_problems(cfg, monkeypatch):
    # Lake Peigneur: round 2 had 5 errors + critic 7.86, round 3 had 1 error + critic 7.2, round 4 collapsed
    rounds = [(list("abcde"), 7.86), (["last line should be shortest"], 7.2), (list("wxyz"), 8.5), (list("wxyz"), 8.5)]
    calls = []

    def draft(cfg, session, idea, claims, fixes=None, previous=None, avoid=(), surgical=False):
        calls.append({"previous": previous and previous["n"], "surgical": surgical, "fixes": fixes})
        return {"n": len(calls), "lines": [], "written_by": "w"}

    monkeypatch.setattr(writer, "_draft", draft)
    monkeypatch.setattr(writer, "tidy", lambda s, c: s)
    monkeypatch.setattr(script_check, "check", lambda cfg, s, c, t="": rounds[s["n"] - 1][0])
    monkeypatch.setattr(
        writer, "_critique", lambda cfg, ses, s, c, avoid: {"overall": rounds[s["n"] - 1][1], "fixes": ["rewrite everything"], "accuracy_flags": [], "by": "c"}
    )
    with pytest.raises(StageError, match="last line should be shortest"):  # the 1-problem draft is the one kept
        writer.write(cfg, None, IDEA, [])
    assert calls[2] == {"previous": 2, "surgical": True, "fixes": ["last line should be shortest"]}
    assert calls[3]["previous"] == 2  # round 3's collapse never becomes the base


# ---------------------------------------------------------------- 4. verifier
def _verify_setup():
    claims = [{"id": "C1", "text": "Meredith reported 986 emus killed.", "role": "payoff", "wiki_quote": "x", "support": [], "conflicts": []}]
    srcs = [{"id": "S1", "site": "a.com", "ok": True, "text": "x"}]
    items = [
        {
            "claim_id": "C1",
            "claim": claims[0]["text"],
            "passages": [
                {"source": "S1", "passage": "Something unrelated about wheat farming in the area."},
                {"source": "S1", "passage": "According to Major Meredith, 986 emus were killed by the guns."},
            ],
        }
    ]
    return claims, srcs, items


def test_a_truncated_verifier_reply_is_asked_again_not_scored_as_no_support():
    claims, srcs, items = _verify_setup()
    s = Replies({}, {"verdicts": {"P1": "no", "P2": "yes"}})  # Tunguska: 'out 5' == "{}" then a real answer
    assert research._verify_batch(s, claims, srcs, items)
    assert len(s.users) == 2 and "P1, P2" in s.users[1]
    assert [x["quote"][:20] for x in claims[0]["support"]] == ["According to Major M"]


def test_best_passages_come_from_every_source():
    filler = "Wheat farmers in the district complained about many different pests that year. " * 5
    exact = "Major Meredith reported that 986 emus were killed during the operation."
    srcs = [
        {
            "id": f"S{i}",
            "site": f"s{i}.com",
            "ok": True,
            "text": filler + " ".join(f"The emus near farm {k} were reported by farmers to Meredith." for k in range(6)),
        }
        for i in range(1, 6)
    ] + [{"id": "S6", "site": "s6.com", "ok": True, "text": filler + exact}]
    claim = {"text": "Meredith reported 986 emus killed.", "wiki_quote": exact, "support": []}
    got = research.passages_for(claim, srcs)
    assert got[0] == {"source": "S6", "passage": exact} and len(got) <= 8
    assert max(sum(p["source"] == s["id"] for p in got) for s in srcs) <= 2


# ---------------------------------------------------------------- 5. models: order and timeouts
def test_fusion_is_the_last_resort_for_every_text_role(cfg):
    for role, rc in cfg["freellm"]["roles"].items():
        if "models" in rc:
            assert rc["models"][-1] == "fusion" and rc["models"].index("auto") < rc["models"].index("fusion"), role


def test_a_timed_out_alias_is_not_retried(cfg, monkeypatch):
    monkeypatch.setenv("FREELLM_BASE_URL", "http://fake/v1")
    monkeypatch.setenv("FREELLM_API_KEY", "k" * 20)
    calls, timeouts = [], []

    def api(f, path, body=None, timeout=60):
        if path.startswith("/models"):
            return {"data": [{"id": "gemini-2.5-flash"}]}, None
        calls.append(body["model"])
        timeouts.append(timeout)
        if body["model"] == "auto:smart":
            raise urllib.error.URLError(TimeoutError("timed out"))
        return {"choices": [{"message": {"content": '{"ok": true}'}}], "usage": {}}, "gemini-2.5-flash"

    s = llm.Session(cfg, 0, http=api)
    obj, _ = s.json("critic", "sys", "user")
    assert obj == {"ok": True} and calls == ["auto:smart", "auto"]
    assert timeouts == [cfg["freellm"]["timeout_seconds"]] * 2
    assert s.timeout("fusion") == cfg["freellm"]["fusion_timeout_seconds"]


# ---------------------------------------------------------------- 6. sources
def test_images_and_repeated_urls_are_never_fetched(cfg):
    assert not sources.usable_source("https://www.nasa.gov/img/tunguska.JPG")
    assert sources.usable_source("https://www.nasa.gov/history/tunguska/")
    fetched = []

    class Web:
        def fetch_text(self, url):
            fetched.append(url)
            return f"A real page about {url} with plenty of words. " * 60

    links = ["https://a.com/p", "http://www.a.com/p/", "https://web.archive.org/web/2020/https://a.com/p#x", "https://b.com/photo.png", "https://b.com/story"]
    sources.fetch_sources(Web(), links, 10)
    assert fetched == ["https://a.com/p", "https://b.com/story"]


def test_image_content_type_is_refused_before_download(cfg):
    class Resp:
        headers: ClassVar[dict] = {"Content-Type": "image/jpeg"}
        closed = False

        def raise_for_status(self):
            pass

        def close(self):
            Resp.closed = True

        @property
        def raw(self):
            raise AssertionError("body must not be read")

    web = sources.Web(cfg)
    web.s.get = lambda *a, **k: Resp()
    with pytest.raises(ValueError, match="not a text page"):
        web.fetch_text("https://x.com/page")
    assert Resp.closed


def test_unconfirmed_accuracy_flags_do_not_cap_the_score():
    from flatframe import writer

    review = {"overall": 5.0, "raw_overall": 7.6, "accuracy_flags": ["maybe wrong"], "fixes": []}
    assert writer.confirm_flags(review, [])["overall"] == 7.6  # code found no fact problem
    assert writer.confirm_flags(review, ["line 3 has facts no cited claim supports: number 9"])["overall"] == 5.0


def test_a_too_short_draft_is_rewritten_whole_with_a_length_target(cfg, monkeypatch):
    calls = []

    def draft(cfg, session, idea, claims, fixes=None, previous=None, avoid=(), surgical=False):
        calls.append({"surgical": surgical, "fixes": fixes})
        return {"n": len(calls), "lines": [], "written_by": "w"}

    monkeypatch.setattr(writer, "_draft", draft)
    monkeypatch.setattr(writer, "tidy", lambda s, c: s)
    monkeypatch.setattr(script_check, "check", lambda cfg, s, c, t="": ["80 words; needs 100-138 for 40-50 seconds"])
    monkeypatch.setattr(writer, "_critique", lambda cfg, ses, s, c, avoid: {"overall": 8.0, "fixes": [], "accuracy_flags": [], "by": "c"})
    with pytest.raises(StageError):
        writer.write(cfg, None, IDEA, [])
    assert calls[1]["surgical"] is False  # one length problem is NOT a line patch
    assert any(f.startswith("LENGTH:") for f in calls[1]["fixes"])
