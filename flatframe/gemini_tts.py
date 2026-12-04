"""Gemini Flash TTS (ported from shorts-bot/pipeline/gemini_tts.py): the WHOLE script in ONE request (the free tier
allows only ~10 requests a day, shared with other repos), split back into lines at the pauses that best fit
each line's share of the words (a misfit raises GeminiError). Returns plain audio per line; voice.py lays the
lines out and estimates the word times (like Kokoro).

The key is the Google AI Studio key inside the FREELLMAPI_KEYS secret (or GEMINI_API_KEY). Any problem raises
GeminiError and voice.py makes the whole video with edge-tts / Kokoro instead (one voice per video, never mixed). A 429
(daily quota used up) is never retried: only Google resets it. Your own free AI Studio key, no paid API.
"""

import base64
import json
import os
import time
import unicodedata
import urllib.error
import urllib.request

import numpy as np

from .common import log

SR = 24000  # Gemini returns 24 kHz mono 16-bit PCM = voice.SR
API = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
GOOGLE = ("google", "gemini", "google-ai-studio", "googleaistudio", "aistudio")


class GeminiError(RuntimeError):
    pass


def api_key():
    """GEMINI_API_KEY, else the Google AI Studio key inside FREELLMAPI_KEYS ([{platform, key}, ...]); None if neither"""
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return os.environ["GEMINI_API_KEY"].strip()
    try:
        keys = json.loads(os.environ.get("FREELLMAPI_KEYS") or "[]")
    except ValueError:
        return None
    if not isinstance(keys, list):
        return None
    return next((k.get("key") for k in keys if isinstance(k, dict) and str(k.get("platform", "")).lower() in GOOGLE and k.get("key")), None)


def _request(text, voice, model, key, timeout=180):
    body = {
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}},
    }
    req = urllib.request.Request(
        API.format(model), data=json.dumps(body).encode(), method="POST", headers={"Content-Type": "application/json", "x-goog-api-key": key}
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                res = json.load(r)
            data = res["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
            return np.frombuffer(base64.b64decode(data), dtype="<i2").astype(np.float32) / 32768.0
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:300]
            if e.code == 429 or e.code < 500 or attempt == 2:  # quota / bad request: retrying never helps
                raise GeminiError(f"HTTP {e.code}: {msg}") from None
        except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError) as e:
            if attempt == 2:
                raise GeminiError(f"no audio: {e}") from None
        time.sleep(5 * (attempt + 1))
    raise GeminiError("no audio")


def _frames_quiet(x, frame=0.02, thresh=0.012):
    n = int(frame * SR)
    k = len(x) // n
    rms = np.sqrt((x[: k * n].reshape(k, n) ** 2).mean(axis=1))
    return rms < thresh, n, rms


BREATH_RMS = 0.2  # x the speech's median level: a sound this soft and short between two quiet runs is a breath
BREATH_SEC = 0.35
PAUSE_SIDE = 0.15  # only real pauses on both sides join: a stop closure next to a soft s/t never does
MIN_SHARE, MAX_SHARE = 0.5, 2.0  # a line may take 0.5x-2x its expected seconds; outside = the split is wrong


def pauses(audio, min_gap=0.18):
    """-> [(a, b)] frame spans of the pauses inside the speech (quiet runs; two runs with only a breath between them
    are one pause and the breath is cut out), and (first, last) loud frame, and the frame length in samples"""
    quiet, n, rms = _frames_quiet(audio)
    loud = np.where(~quiet)[0]
    if len(loud) == 0:
        raise GeminiError("silent audio")
    first, last = int(loud[0]), int(loud[-1])
    breath = BREATH_RMS * float(np.median(rms[loud]))
    runs, i = [], first
    while i <= last:
        if quiet[i]:
            j = i
            while j <= last and quiet[j]:
                j += 1
            runs.append([i, j])
            i = j
        else:
            i += 1
    merged, side = [], PAUSE_SIDE * SR / n
    for r in runs:
        prev = merged[-1] if merged else None
        if prev and prev[3] >= side and r[1] - r[0] >= side and (r[0] - prev[1]) * n / SR <= BREATH_SEC and rms[prev[1] : r[0]].max() < breath:
            prev[1], prev[2], prev[3] = r[1], prev[2] + 1, r[1] - r[0]
        else:
            merged.append([r[0], r[1], 0, r[1] - r[0]])  # start, end, breaths inside, length of the last quiet run
    if any(m[2] for m in merged):
        log(f"Gemini pauses: {sum(m[2] for m in merged)} breath(s) inside pauses joined")
    merged = [(a, b) for a, b, _, _ in merged]
    return [(a, b) for a, b in merged if (b - a) * n / SR >= min_gap], (first, last), n


def shares(lines, words_of=lambda s: s.split()):
    """each line's expected share of the speaking time: letters + about 2 letters a word (voice._word_weights' shape)"""
    w = [sum(unicodedata.category(c)[0] in "LMN" for c in x) + 2.2 * max(1, len(words_of(x))) for x in lines]  # matras count
    return [v / sum(w) for v in w]


def split_lines(audio, count, share=None, min_gap=0.18):
    """-> [(a, b)] sample spans of `count` lines. share: expected share per line (default equal). The count-1 cuts are
    the pauses whose spacing best matches the shares (dynamic programming), longer pauses winning a close call."""
    gaps, (first, last), n = pauses(audio, min_gap)
    if count == 1:
        return [(first * n, (last + 1) * n)]
    if len(gaps) < count - 1:
        raise GeminiError(f"found {len(gaps)} pauses for {count} lines")
    share = share or [1 / count] * count
    lens = sorted(((b - a) for a, b in gaps), reverse=True)
    speech = max(1, last + 1 - first - sum(lens[: count - 1]))  # frames of speech once the cuts are out
    cum = np.concatenate([[0], np.cumsum(share)]) * speech
    INF = float("inf")

    def seg_cost(k, a, b):  # line k spans frames a..b
        return np.log(max(b - a, 1) / max(cum[k + 1] - cum[k], 1)) ** 2

    def bonus(g):
        return 0.5 * min((g[1] - g[0]) * n / SR, 1.2)

    m = len(gaps)
    best = [[INF] * m for _ in range(count - 1)]
    back = [[-1] * m for _ in range(count - 1)]
    for j in range(m):
        best[0][j] = seg_cost(0, first, gaps[j][0]) - bonus(gaps[j])
    for k in range(1, count - 1):
        for j in range(k, m):
            for i in range(k - 1, j):
                if best[k - 1][i] < INF:
                    c = best[k - 1][i] + seg_cost(k, gaps[i][1], gaps[j][0]) - bonus(gaps[j])
                    if c < best[k][j]:
                        best[k][j], back[k][j] = c, i
    j = min(range(m), key=lambda j: best[count - 2][j] + seg_cost(count - 1, gaps[j][1], last + 1))
    cuts = [j]
    for k in range(count - 2, 0, -1):
        j = back[k][j]
        cuts.append(j)
    cuts = [gaps[j] for j in reversed(cuts)]
    edges = [first] + [x for a, b in cuts for x in (a, b)] + [last + 1]
    return [(edges[2 * k] * n, edges[2 * k + 1] * n) for k in range(count)]


def speak_script(lines, voice, model, style, key, words_of=lambda s: s.split()):
    """-> [samples per line]. One request for every line; checks each line's length against its word count."""
    text = (
        f"{style.strip()} Read the {len(lines)} lines below exactly as written, one after another, with a clear "
        "pause of about one second after each line. Do not read these instructions.\n\n" + "\n\n".join(lines)
    )
    audio = _request(text, voice, model, key)
    return cut(audio, lines, words_of)


def cut(audio, lines, words_of=lambda s: s.split()):
    """the one Gemini reply -> [samples per line], every line checked against its expected share (see split_lines)"""
    share = shares(lines, words_of)
    spans = split_lines(audio, len(lines), share)
    speech = sum(b - a for a, b in spans)
    out, report = [], []
    for i, (a, b) in enumerate(spans):
        seg, words = audio[a:b], max(1, len(words_of(lines[i])))
        per_word, ratio = len(seg) / SR / words, (b - a) / (share[i] * speech)
        report.append(f"{i + 1}:{len(seg) / SR:.1f}s/{words}w x{ratio:.2f}")
        if not 0.12 <= per_word <= 1.3 or not MIN_SHARE <= ratio <= MAX_SHARE:  # a merged, split or skipped line
            log(f"Gemini lines: {' '.join(report)}", "WARN")
            raise GeminiError(f"line {i + 1}: {len(seg) / SR:.1f} s for {words} words ({ratio:.2f}x its share): split failed")
        out.append(seg)
    log(f"Gemini lines (seconds/words x expected): {' '.join(report)}")
    total_words = sum(max(1, len(words_of(x))) for x in lines)
    wpm = total_words / (sum(len(s) for s in out) / SR / 60)
    if not 90 <= wpm <= 280:
        raise GeminiError(f"pace {wpm:.0f} wpm is off (instructions read aloud or lines dropped)")
    return out
