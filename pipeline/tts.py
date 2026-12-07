"""Sarvam Bulbul TTS. Chunks long scripts, concatenates, writes one WAV per beat."""
import base64, io, json, wave, requests
from . import config as C

def _synth(text: str, speaker: str = None, pace: float = None) -> bytes:
    # Current schema: `text` (a string) + `language_code`. The older shape was
    # `inputs` (a list) + `target_language_code`; if a call 400s, check the docs.
    r = requests.post(
        C.SARVAM_URL,
        headers={"api-subscription-key": C.SARVAM_KEY, "Content-Type": "application/json"},
        json={"text": text, "language_code": C.LANG,
              "speaker": speaker or C.SPEAKER, "model": C.SARVAM_MODEL,
              "pace": pace or C.PACE, "speech_sample_rate": 22050},
        timeout=90,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Sarvam {r.status_code}: {r.text[:400]}")
    return base64.b64decode(r.json()["audios"][0])

def _chunks(text, n):
    out, cur = [], ""
    for part in text.replace("।", "।|").replace("। ", "।|").split("|"):
        if len(cur) + len(part) > n and cur:
            out.append(cur.strip()); cur = part
        else:
            cur += part
    if cur.strip(): out.append(cur.strip())
    return out

def speak(text: str, dest, speaker: str = None, pace: float = None) -> "pathlib.Path":
    """Synthesize text to a mono WAV at dest. Cached by the TEXT, not the path.

    It used to be `if dest.exists(): return dest`, and dest is only the beat's
    index — 00.wav, 01.wav. So editing a script's wording and re-rendering
    silently reused the old audio. Four reels were trimmed to get under the
    duration gate and came back byte-for-byte the same length as before, which
    is the harmless way to find this out; the harmful way is correcting a wrong
    claim in a line, watching a fresh MP4 appear, and shipping the old words.
    Every `avoid` rule in a script is decoration if a fix cannot reach the voice.

    A cached WAV with no .txt beside it is treated as a miss: it predates this
    and its text cannot be checked. Says so out loud rather than re-spending
    quietly. The tagline is never routed here once recorded — make_video only
    calls speak() for it when brand/tagline.wav is absent — so the one-voice-
    forever rule is untouched by this.
    """
    # The stamp carries the chunk size too. TTS_CHUNK decides how the text is
    # cut up before it reaches Sarvam, and Sarvam delivers less of a long
    # request than a short one — so the same sentence at a different chunk size
    # is a different take, and a cache keyed on text alone would hand back the
    # old damaged audio after the setting was fixed.
    stamp = dest.with_suffix(".txt")
    key = f"chunk={C.TTS_CHUNK}\n{text}"
    if dest.exists():
        if stamp.exists() and stamp.read_text(encoding="utf-8") == key:
            return dest
        print(f"  re-synthesising {dest.name}: "
              + ("text changed" if stamp.exists() else "no cached text to compare"))
    parts = [_synth(c, speaker, pace) for c in _chunks(text, C.TTS_CHUNK)]
    frames, params = [], None
    for p in parts:
        with wave.open(io.BytesIO(p)) as w:
            params = params or w.getparams()
            frames.append(w.readframes(w.getnframes()))
    with wave.open(str(dest), "wb") as out:
        out.setparams(params)
        for f in frames: out.writeframes(f)
    stamp.write_text(key, encoding="utf-8")
    return dest
