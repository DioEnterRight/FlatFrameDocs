"""Gemini Flash TTS (ported from shorts-bot/pipeline/gemini_tts.py): the WHOLE script in ONE request (the free tier
allows only ~10 requests a day, shared with other repos), split back into lines at the longest pauses. Returns plain
audio per line; voice.py lays the lines out and estimates the word times (like Kokoro).

The key is the Google AI Studio key inside the FREELLMAPI_KEYS secret (or GEMINI_API_KEY). Any problem raises
GeminiError and voice.py makes the whole video with edge-tts / Kokoro instead (one voice per video, never mixed). A 429
(daily quota used up) is never retried: only Google resets it. Your own free AI Studio key, no paid API.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request

import numpy as np

SR = 24000            # Gemini returns 24 kHz mono 16-bit PCM = voice.SR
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
    return next((k.get("key") for k in keys if isinstance(k, dict) and str(k.get("platform", "")).lower() in GOOGLE
                 and k.get("key")), None)


def _request(text, voice, model, key, timeout=180):
    body = {"contents": [{"parts": [{"text": text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"],
                                 "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    req = urllib.request.Request(API.format(model), data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": key})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                res = json.load(r)
            data = res["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
            return np.frombuffer(base64.b64decode(data), dtype="<i2").astype(np.float32) / 32768.0
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:300]
            if e.code == 429 or e.code < 500 or attempt == 2:   # quota / bad request: retrying never helps
                raise GeminiError(f"HTTP {e.code}: {msg}") from None
        except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError) as e:
            if attempt == 2:
                raise GeminiError(f"no audio: {e}") from None
        time.sleep(5 * (attempt + 1))
    raise GeminiError("no audio")


def _frames_quiet(x, frame=0.02, thresh=0.012):
    n = int(frame * SR)
    k = len(x) // n
    rms = np.sqrt((x[:k * n].reshape(k, n) ** 2).mean(axis=1))
    return rms < thresh, n


def split_lines(audio, count, min_gap=0.18):
    """-> [(a, b)] sample spans of `count` lines: cut at the count-1 longest pauses inside the speech"""
    quiet, n = _frames_quiet(audio)
    loud = np.where(~quiet)[0]
    if len(loud) == 0:
        raise GeminiError("silent audio")
    first, last = loud[0], loud[-1]
    gaps, i = [], first
    while i <= last:                     # runs of quiet frames between the first and last loud frame
        if quiet[i]:
            j = i
            while j <= last and quiet[j]:
                j += 1
            if (j - i) * n / SR >= min_gap:
                gaps.append((j - i, i, j))
            i = j
        else:
            i += 1
    if len(gaps) < count - 1:
        raise GeminiError(f"found {len(gaps)} pauses for {count} lines")
    cuts = sorted(sorted(gaps, reverse=True)[:count - 1], key=lambda g: g[1])
    edges = [first] + [x for _, a, b in cuts for x in (a, b)] + [last + 1]
    return [(edges[2 * k] * n, edges[2 * k + 1] * n) for k in range(count)]


def speak_script(lines, voice, model, style, key, words_of=lambda s: s.split()):
    """-> [samples per line]. One request for every line; checks each line's length against its word count."""
    text = (f"{style.strip()} Read the {len(lines)} lines below exactly as written, one after another, with a clear "
            "pause of about one second after each line. Do not read these instructions.\n\n" + "\n\n".join(lines))
    audio = _request(text, voice, model, key)
    out = []
    for i, (a, b) in enumerate(split_lines(audio, len(lines))):
        seg, words = audio[a:b], max(1, len(words_of(lines[i])))
        per_word = len(seg) / SR / words
        if not 0.12 <= per_word <= 1.3:        # a merged, split or skipped line shows up here
            raise GeminiError(f"line {i + 1}: {per_word:.2f} s per word (split failed)")
        out.append(seg)
    total_words = sum(max(1, len(words_of(x))) for x in lines)
    wpm = total_words / (sum(len(s) for s in out) / SR / 60)
    if not 90 <= wpm <= 280:
        raise GeminiError(f"pace {wpm:.0f} wpm is off (instructions read aloud or lines dropped)")
    return out
