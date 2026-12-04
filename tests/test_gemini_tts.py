"""Gemini Flash TTS: one request per video, split at the longest pauses, any failure = the old engine chain."""

import json

import numpy as np
import pytest

from flatframe import gemini_tts, voice

SR = gemini_tts.SR


def _tone(sec):
    t = np.arange(int(sec * SR)) / SR
    return (0.3 * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def _gap(sec):
    return np.zeros(int(sec * SR), dtype=np.float32)


def _script(n=18):
    return {
        "lines": [
            {"section": "build", "speaker": "A" if i == 5 else "narrator", "card": i == 3, "text": f"In 1932 the emus won round {i} again."} for i in range(n)
        ]
    }


@pytest.fixture
def no_ffmpeg(monkeypatch):
    """synthesize resamples to 48 kHz with ffmpeg; here it only has to leave a voice.wav behind. Skit lines (edge-tts,
    even under Gemini) get a quiet 2 s tone instead of a network call."""

    def fake_run(cmd, **kw):
        open(cmd[-1], "wb").close()

    monkeypatch.setattr(voice.subprocess, "run", fake_run)
    monkeypatch.setattr(voice, "edge_line", lambda text, spoken, vp, vcfg: (0.25 * _tone(2.0), [(0.0, 0.1)] * len(text.split())))


def test_split_lines_cuts_at_the_longest_pauses():
    # 3 lines with 0.9 s pauses, plus a short 0.2 s breath inside line 2 that must NOT become a cut
    audio = np.concatenate([_gap(0.3), _tone(1.5), _gap(0.9), _tone(0.8), _gap(0.2), _tone(0.7), _gap(0.9), _tone(1.2), _gap(0.4)])
    spans = gemini_tts.split_lines(audio, 3)
    lens = [(b - a) / SR for a, b in spans]
    assert len(spans) == 3 and abs(lens[0] - 1.5) < 0.05 and abs(lens[1] - 1.7) < 0.06 and abs(lens[2] - 1.2) < 0.05


def _breath(sec):
    rng = np.random.default_rng(1)
    return (0.03 * rng.standard_normal(int(sec * SR))).astype(np.float32)  # soft noise, rms 0.03


TORN = [
    "A torn hundred-dollar bill can be worth zero, or a hundred.",
    "Imagine you're Dana.",
    "At your kitchen table, your hundred-dollar bill rips, and you keep the bigger piece.",
]


def test_a_breath_in_the_line_end_pause_and_a_comma_pause_do_not_move_the_cuts():
    """12-04 torn cash: the 1.2 s pause after line 1 had a breath in it (two 0.5 s halves) while line 1 had a 0.55 s
    comma pause, so 'the longest pauses' cut inside line 1 and merged lines -> captions up to 7 s late"""
    share = gemini_tts.shares(TORN)
    secs = [share[0] * 12 * 1.1, share[1] * 12, share[2] * 12 * 0.9]
    line1 = np.concatenate([_tone(secs[0] * 0.6), _gap(0.55), _tone(secs[0] * 0.4)])
    audio = np.concatenate([_gap(0.2), line1, _gap(0.5), _breath(0.2), _gap(0.5), _tone(secs[1]), _gap(0.8), _tone(secs[2]), _gap(0.3)])
    spans = gemini_tts.split_lines(audio, 3, share)
    lens = [(b - a) / SR for a, b in spans]
    assert abs(lens[0] - (secs[0] + 0.55)) < 0.06 and abs(lens[1] - secs[1]) < 0.06 and abs(lens[2] - secs[2]) < 0.06
    assert len(gemini_tts.cut(audio, TORN)) == 3  # passes the per-line check too


def test_a_reply_whose_pauses_do_not_fit_the_lines_falls_back():
    """a merged line cannot be hidden by the per-word limit any more (1.2 s a word used to pass): raise -> edge-tts"""
    lines = ["One short line.", "This is a much longer second line with many words in it.", "And a third long line with many words as well."]
    audio = np.concatenate([_tone(1.0), _gap(0.9), _tone(5.4), _gap(0.25), _tone(0.5), _gap(0.2)])  # lines 2+3 merged
    with pytest.raises(gemini_tts.GeminiError, match="split failed"):
        gemini_tts.cut(audio, lines)


def test_a_soft_consonant_next_to_a_short_closure_stays_in_its_line():
    """only real pauses (>= PAUSE_SIDE) on both sides join around a breath: 'pause, soft s, 60 ms closure, word' is a
    line start, and cutting the s would clip the word"""
    soft_s = _breath(0.12)
    audio = np.concatenate([_tone(1.5), _gap(0.9), soft_s, _gap(0.06), _tone(1.4), _gap(0.3)])
    spans = gemini_tts.split_lines(audio, 2)
    assert abs((spans[1][1] - spans[1][0]) / SR - (0.12 + 0.06 + 1.4)) < 0.05  # the s is still in line 2


def test_one_line_is_the_whole_speech():
    audio = np.concatenate([_gap(0.2), _tone(1.0), _gap(0.4), _tone(1.0), _gap(0.2)])
    ((a, b),) = gemini_tts.split_lines(audio, 1)
    assert abs((b - a) / SR - 2.4) < 0.05 and len(gemini_tts.cut(audio, ["one two three four five"])) == 1


def test_hindi_shares_count_matras():
    lines = ["ये फ़ोन गैजेट नहीं, आपकी सोशल करेंसी का बैंक है।", "कल्पना कीजिए।"]
    share = gemini_tts.shares(lines)
    assert abs(sum(share) - 1) < 1e-9 and share[0] > 3 * share[1]


def test_split_lines_refuses_when_pauses_are_missing():
    with pytest.raises(gemini_tts.GeminiError):
        gemini_tts.split_lines(np.concatenate([_tone(2.0), _gap(0.5), _tone(2.0)]), 4)


def test_speak_script_checks_the_pace_per_line(monkeypatch):
    lines = ["one two three four", "five six seven", "eight nine"]
    good = np.concatenate([_tone(1.4), _gap(0.9), _tone(1.0), _gap(0.9), _tone(0.7)])
    monkeypatch.setattr(gemini_tts, "_request", lambda *a, **k: good)
    assert len(gemini_tts.speak_script(lines, "Puck", "m", "Calm.", "k")) == 3
    merged = np.concatenate([_tone(1.4), _gap(0.9), _tone(0.3), _gap(0.9), _tone(4.0)])  # last line far too long
    monkeypatch.setattr(gemini_tts, "_request", lambda *a, **k: merged)
    with pytest.raises(gemini_tts.GeminiError):
        gemini_tts.speak_script(lines, "Puck", "m", "Calm.", "k")


def test_key_comes_from_freellmapi_keys(monkeypatch):
    monkeypatch.setenv("FREELLMAPI_KEYS", json.dumps([{"platform": "groq", "key": "g"}, {"platform": "google", "key": "AIza-x"}]))
    assert gemini_tts.api_key() == "AIza-x"
    monkeypatch.setenv("FREELLMAPI_KEYS", json.dumps([{"platform": "groq", "key": "g"}]))
    assert gemini_tts.api_key() is None
    monkeypatch.setenv("FREELLMAPI_KEYS", "not json")
    assert gemini_tts.api_key() is None
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-direct")
    assert gemini_tts.api_key() == "AIza-direct"


def test_config_uses_gemini_puck_first(cfg):
    from flatframe import config_check

    g = cfg["voice"]["gemini"]
    assert cfg["voice"]["engine"] == "gemini" and g["voice"] == "Puck" and g["model"] == "gemini-3.1-flash-tts-preview"
    assert voice.available_engines(cfg)[0] == "edge"  # the old chain, unchanged, after Gemini
    config_check.validate(cfg)
    del cfg["voice"]["gemini"]["voice"]
    with pytest.raises(config_check.ConfigError):
        config_check.validate(cfg)


def test_test_mode_and_missing_key_never_call_gemini(cfg, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gemini_tts, "_request", lambda *a, **k: calls.append(a))
    assert not voice.gemini_allowed(cfg, tmp_path)  # no key
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert not voice.gemini_allowed(cfg, tmp_path, test=True)  # test mode
    assert voice.gemini_allowed(cfg, tmp_path)
    (tmp_path / voice.GEMINI_MARK).write_text("{}")  # this video already spent its request
    assert not voice.gemini_allowed(cfg, tmp_path)
    assert calls == []


def test_gemini_failure_makes_the_whole_video_with_the_old_engine(cfg, tmp_path, monkeypatch, no_ffmpeg):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    calls = []

    def quota(*a, **k):
        calls.append(1)
        raise gemini_tts.GeminiError("HTTP 429")

    monkeypatch.setattr(gemini_tts, "_request", quota)
    seen = []

    def fake_render(cfg_, lines, test=False):
        seen.append(len(lines))
        return "edge", [(np.full(int(SR * 2.2), 0.1, dtype=np.float32), [(0.0, 0.1)] * len(l["text"].split())) for l in lines]

    monkeypatch.setattr(voice, "render_lines", fake_render)
    t = voice.synthesize(cfg, _script(), tmp_path)
    assert t["engine"] == "edge" and seen == [19] and calls == [1]
    assert json.loads((tmp_path / voice.GEMINI_MARK).read_text())["status"] == "failed"
    voice.synthesize(cfg, _script(), tmp_path)  # e.g. the duration rewrite: no second request
    assert calls == [1]


def test_gemini_one_request_builds_the_timeline_and_outro(cfg, tmp_path, monkeypatch, no_ffmpeg):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    sent = []

    def fake_speak(lines, voice_, model, style, key):
        sent.append(lines)
        return [_tone(2.2) for _ in lines[:-2]] + [_tone(3.0), _tone(2.0)]  # question + follow: too long together

    monkeypatch.setattr(gemini_tts, "speak_script", fake_speak)
    monkeypatch.setattr(voice, "render_lines", lambda *a, **k: pytest.fail("edge/Kokoro must not run"))
    script = dict(_script(), comment_hook="Would you have fired again?")
    t = voice.synthesize(cfg, script, tmp_path)
    assert len(sent) == 1 and len(sent[0]) == 19  # 17 narrator lines + question + follow line, ONE request
    assert sent[0][0] == "In nineteen thirty-two the emus won round zero again."
    assert not any("round 5 " in x for x in sent[0])  # the skit line (A) is not in it: its own edge voice
    assert sent[0][-2:] == ["Would you have fired again?", cfg["brand"]["outro_spoken"]]
    assert t["engine"] == "gemini" and len(t["lines"]) == 18
    l0, l1 = t["lines"][0], t["lines"][1]
    assert [w["w"] for w in l0["words"]] == l0["text"].split() and l0["words"][0]["w"] == "In"
    assert l1["start"] > l0["end"] and abs(l0["words"][-1]["e"] - l0["end"]) < 0.01
    assert "env" in t["lines"][5] and "env" not in l0  # skit line still drives a mouth
    assert t["outro"]["question"] == "Would you have fired again?"
    assert t["outro"]["speech_end"] - t["outro"]["start"] < 3.1  # only the question kept, no second request


def test_gemini_duration_miss_falls_back_without_a_rewrite(cfg, tmp_path, monkeypatch, no_ffmpeg):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    sent = []
    monkeypatch.setattr(gemini_tts, "speak_script", lambda lines, *a: sent.append(lines) or [_tone(4.0) for _ in lines])

    def fake_render(cfg_, lines, test=False):
        return "edge", [(np.full(int(SR * 2.2), 0.1, dtype=np.float32), [(0.0, 0.1)] * len(l["text"].split())) for l in lines]

    monkeypatch.setattr(voice, "render_lines", fake_render)
    t = voice.synthesize(cfg, _script(), tmp_path)  # 18 x 4 s is far over 50 s; edge fits
    assert t["engine"] == "edge" and len(sent) == 1 and 40 <= t["narration_end"] <= 51


def test_skit_lines_keep_their_edge_voices_matched_to_the_gemini_narrator(cfg, tmp_path, monkeypatch, no_ffmpeg):
    """Gemini allows 2 voices per request, a video needs 3 (narrator, A, B): A / B stay on their edge voices."""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    voices = []
    monkeypatch.setattr(
        voice, "edge_line", lambda text, spoken, vp, vcfg: voices.append(vp["edge_voice"]) or (0.5 * _tone(2.0), [(0.0, 0.1)] * len(text.split()))
    )
    monkeypatch.setattr(gemini_tts, "speak_script", lambda lines, *a: [_tone(2.2) for _ in lines])
    script = _script()
    script["lines"][6]["speaker"] = "B"
    out = voice.gemini_render(cfg, script["lines"], tmp_path)
    sv = [v["edge_voice"] for v in cfg["voice"]["skit_voices"]]
    assert voices == sv[:2]  # A and B: two different voices
    narr = voice._speech_rms(out[0][0])
    assert abs(voice._speech_rms(out[5][0]) - narr) / narr < 0.05  # the quiet edge line is levelled to the narrator


def test_edge_failure_on_a_skit_line_spends_no_gemini_request(cfg, tmp_path, monkeypatch, no_ffmpeg):
    """edge-tts down and no Kokoro model: nothing can voice the skit, so the Gemini request is not spent"""
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(voice, "MODELS", tmp_path / "no_models")
    calls = []
    monkeypatch.setattr(gemini_tts, "_request", lambda *a, **k: calls.append(1))

    def down(*a, **k):
        raise RuntimeError("edge-tts down")

    monkeypatch.setattr(voice, "edge_line", down)
    monkeypatch.setattr(
        voice,
        "render_lines",
        lambda cfg_, lines, test=False: ("kokoro", [(np.full(int(SR * 2.2), 0.1, dtype=np.float32), [(0.0, 0.1)] * len(l["text"].split())) for l in lines]),
    )
    t = voice.synthesize(cfg, _script(), tmp_path)
    assert t["engine"] == "kokoro" and calls == [] and not (tmp_path / voice.GEMINI_MARK).exists()


def test_edge_down_moves_the_whole_skit_to_kokoro_and_keeps_the_gemini_narrator(cfg, tmp_path, monkeypatch, no_ffmpeg):
    """edge-tts fails in bursts ("No audio was received", Dec 1): the skit goes to Kokoro's skit voices, all of it, and the
    narration still comes from the one Gemini request"""
    import sys
    import types

    monkeypatch.setenv("GEMINI_API_KEY", "k")
    models = tmp_path / "models"
    models.mkdir()
    (models / "kokoro.onnx").write_bytes(b"")
    monkeypatch.setattr(voice, "MODELS", models)
    monkeypatch.setitem(sys.modules, "kokoro_onnx", types.SimpleNamespace(Kokoro=lambda *a: "k"))
    edge_calls = []

    def edge_down(text, spoken, vp, vcfg):
        edge_calls.append(vcfg["edge_retries"])
        raise RuntimeError("No audio was received")

    monkeypatch.setattr(voice, "edge_line", edge_down)
    kv = []
    monkeypatch.setattr(voice, "kokoro_line", lambda k, text, spoken, vp: kv.append(vp["kokoro_voice"]) or (_tone(2.0), [(0.0, 0.1)] * len(text.split())))
    sent = []
    monkeypatch.setattr(gemini_tts, "speak_script", lambda lines, *a: sent.append(lines) or [_tone(2.2) for _ in lines])
    script = _script()
    script["lines"][6]["speaker"] = "B"
    t = voice.synthesize(cfg, script, tmp_path)
    assert t["engine"] == "gemini" and len(sent) == 1 and len(sent[0]) == 17  # 16 narrator lines + the follow line
    assert edge_calls == [2]  # a short try, then the whole skit moves
    assert kv == [v["kokoro_voice"] for v in cfg["voice"]["skit_voices"][:2]]
