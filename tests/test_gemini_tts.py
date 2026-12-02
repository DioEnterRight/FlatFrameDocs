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
    return {"lines": [{"section": "build", "speaker": "A" if i == 5 else "narrator", "card": i == 3,
                       "text": f"In 1932 the emus won round {i} again."} for i in range(n)]}


@pytest.fixture
def no_ffmpeg(monkeypatch):
    """synthesize resamples to 48 kHz with ffmpeg; here it only has to leave a voice.wav behind"""
    def fake_run(cmd, **kw):
        open(cmd[-1], "wb").close()
    monkeypatch.setattr(voice.subprocess, "run", fake_run)


def test_split_lines_cuts_at_the_longest_pauses():
    # 3 lines with 0.9 s pauses, plus a short 0.2 s breath inside line 2 that must NOT become a cut
    audio = np.concatenate([_gap(0.3), _tone(1.5), _gap(0.9), _tone(0.8), _gap(0.2), _tone(0.7), _gap(0.9), _tone(1.2), _gap(0.4)])
    spans = gemini_tts.split_lines(audio, 3)
    lens = [(b - a) / SR for a, b in spans]
    assert len(spans) == 3 and abs(lens[0] - 1.5) < 0.05 and abs(lens[1] - 1.7) < 0.06 and abs(lens[2] - 1.2) < 0.05


def test_split_lines_refuses_when_pauses_are_missing():
    with pytest.raises(gemini_tts.GeminiError):
        gemini_tts.split_lines(np.concatenate([_tone(2.0), _gap(0.5), _tone(2.0)]), 4)


def test_speak_script_checks_the_pace_per_line(monkeypatch):
    lines = ["one two three four", "five six seven", "eight nine"]
    good = np.concatenate([_tone(1.4), _gap(0.9), _tone(1.0), _gap(0.9), _tone(0.7)])
    monkeypatch.setattr(gemini_tts, "_request", lambda *a, **k: good)
    assert len(gemini_tts.speak_script(lines, "Puck", "m", "Calm.", "k")) == 3
    merged = np.concatenate([_tone(1.4), _gap(0.9), _tone(0.3), _gap(0.9), _tone(4.0)])   # last line far too long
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
    assert voice.available_engines(cfg)[0] == "edge"     # the old chain, unchanged, after Gemini
    config_check.validate(cfg)
    del cfg["voice"]["gemini"]["voice"]
    with pytest.raises(config_check.ConfigError):
        config_check.validate(cfg)


def test_test_mode_and_missing_key_never_call_gemini(cfg, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(gemini_tts, "_request", lambda *a, **k: calls.append(a))
    assert not voice.gemini_allowed(cfg, tmp_path)                 # no key
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    assert not voice.gemini_allowed(cfg, tmp_path, test=True)      # test mode
    assert voice.gemini_allowed(cfg, tmp_path)
    (tmp_path / voice.GEMINI_MARK).write_text("{}")                 # this video already spent its request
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
    voice.synthesize(cfg, _script(), tmp_path)                     # e.g. the duration rewrite: no second request
    assert calls == [1]


def test_gemini_one_request_builds_the_timeline_and_outro(cfg, tmp_path, monkeypatch, no_ffmpeg):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    sent = []

    def fake_speak(lines, voice_, model, style, key):
        sent.append(lines)
        return [_tone(2.2) for _ in lines[:-2]] + [_tone(3.0), _tone(2.0)]   # question + follow: too long together
    monkeypatch.setattr(gemini_tts, "speak_script", fake_speak)
    monkeypatch.setattr(voice, "render_lines", lambda *a, **k: pytest.fail("edge/Kokoro must not run"))
    script = dict(_script(), comment_hook="Would you have fired again?")
    t = voice.synthesize(cfg, script, tmp_path)
    assert len(sent) == 1 and len(sent[0]) == 20                    # 18 lines + question + follow line, ONE request
    assert sent[0][0] == "In nineteen thirty-two the emus won round zero again."
    assert sent[0][-2:] == ["Would you have fired again?", cfg["brand"]["outro_spoken"]]
    assert t["engine"] == "gemini" and len(t["lines"]) == 18
    l0, l1 = t["lines"][0], t["lines"][1]
    assert [w["w"] for w in l0["words"]] == l0["text"].split() and l0["words"][0]["w"] == "In"
    assert l1["start"] > l0["end"] and abs(l0["words"][-1]["e"] - l0["end"]) < 0.01
    assert "env" in t["lines"][5] and "env" not in l0                # skit line still drives a mouth
    assert t["outro"]["question"] == "Would you have fired again?"
    assert t["outro"]["speech_end"] - t["outro"]["start"] < 3.1      # only the question kept, no second request


def test_gemini_duration_miss_falls_back_without_a_rewrite(cfg, tmp_path, monkeypatch, no_ffmpeg):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    sent = []
    monkeypatch.setattr(gemini_tts, "speak_script", lambda lines, *a: sent.append(lines) or [_tone(4.0) for _ in lines])

    def fake_render(cfg_, lines, test=False):
        return "edge", [(np.full(int(SR * 2.2), 0.1, dtype=np.float32), [(0.0, 0.1)] * len(l["text"].split())) for l in lines]
    monkeypatch.setattr(voice, "render_lines", fake_render)
    t = voice.synthesize(cfg, _script(), tmp_path)                 # 18 x 4 s is far over 50 s; edge fits
    assert t["engine"] == "edge" and len(sent) == 1 and 40 <= t["narration_end"] <= 51
