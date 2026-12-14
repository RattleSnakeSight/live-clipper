"""Speech recognition: faster-whisper wrapper, loaded once, thread-safe."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from pathlib import Path

from ..proc import BACKGROUND
from ..render import INPUT_THREADS

log = logging.getLogger(__name__)
LANGS = ("en", "es")
MIN_WORD_S = 0.05       # a recognised word shorter than this has a collapsed time (often 0 s long)
SHOW_S = 0.067          # what a re-timed word gets when there is room: two frames at 30 fps


def speech_spans(audio) -> list[tuple[float, float]]:
    """(start, end) seconds where the speech detector hears speech; [] when it cannot run."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
        ts = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=300, speech_pad_ms=0))
    except Exception:                                 # noqa: BLE001 - word times then stay as recognised
        return []
    return [(s["start"] / 16000.0, s["end"] / 16000.0) for s in ts]


def snap_onsets(segments: list[dict], spans: list[tuple[float, float]]) -> list[dict]:
    """A recognised word can start in the silence before a phrase (captions would show it before it is said):
    such a start moves to where speech begins inside that word. Nothing moves later than the word's end."""
    for seg in segments:
        for w in seg.get("words") or []:
            if not spans or any(a <= w["start"] < b for a, b in spans):
                continue
            onset = next((a for a, _ in spans if w["start"] < a < w["end"]), None)
            if onset is not None:
                w["start"] = round(onset, 3)
    return segments


def spread_collapsed(segments: list[dict], spans: list[tuple[float, float]] | None = None) -> list[dict]:
    """The recogniser can give a run of words one shared instant (going/to/show all at 0.34 s): captions would
    show them at once. Such a run is re-timed over the span from the word touching it before to the word
    touching it after, by word length, so each gets its own onset. Re-timed words are marked est (still from
    the speech, but estimated). A run with no word touching it after may use the silence that follows, up to
    the next word, the end of the speech the detector hears there, and 0.25 s a word."""
    ws = [w for s in segments for w in (s.get("words") or [])]
    short = [w["end"] - w["start"] < MIN_WORD_S for w in ws]
    i = 0
    while i < len(ws):
        if not short[i]:
            i += 1
            continue
        j = i
        while j + 1 < len(ws) and short[j + 1] and ws[j + 1]["start"] - ws[j]["end"] < MIN_WORD_S:
            j += 1                                   # a run is words said together: it never crosses a pause
        lo = i - 1 if i and ws[i]["start"] - ws[i - 1]["end"] < MIN_WORD_S else i
        hi = j + 1 if j + 1 < len(ws) and ws[j + 1]["start"] - ws[j]["end"] < MIN_WORD_S else j
        run, a, b = ws[lo:hi + 1], ws[lo]["start"], ws[hi]["end"]
        if hi == j and b - a < MIN_WORD_S * len(run):  # nothing to share after it: the pause that follows
            nxt = ws[j + 1]["start"] if j + 1 < len(ws) else b + 0.25 * len(run)
            heard = next((e for s0, e in (spans or []) if s0 <= a < e), nxt)
            b = max(b, min(nxt, heard, a + 0.25 * len(run)))
        if b - a >= MIN_WORD_S * len(run) / 2:
            weights = [len(w["word"].strip()) + 1 for w in run]
            floor = min(SHOW_S, (b - a) / len(run))  # short words ("I", "to") still get a moment
            t, total, spare = a, float(sum(weights)), (b - a) - floor * len(run)
            for w, wt in zip(run, weights):
                w["start"], t = round(t, 3), t + floor + spare * wt / total
                w["end"], w["est"] = round(t, 3), True
        i = j + 1
    return segments


def _key(word: str) -> str:
    return re.sub(r"[^\w']+", "", word.lower())


def repeat_groups(ws: list[dict]) -> list[list[list[int]]]:
    """Runs of the same short phrase said again and again (phrases end at . ! ? or a 0.3 s pause), where at least
    one copy has collapsed word times: the pattern of a recogniser repeating itself. Indexes into ws."""
    phrases, cur = [], []
    for i, w in enumerate(ws):
        cur.append(i)
        nxt = ws[i + 1] if i + 1 < len(ws) else None
        if w["word"].strip()[-1:] in ".!?" or nxt is None or nxt["start"] - w["end"] >= 0.3:
            phrases.append(cur)
            cur = []
    groups, run = [], []
    for ph in phrases:
        same = run and [_key(ws[i]["word"]) for i in ph] == [_key(ws[i]["word"]) for i in run[-1]]             and ws[ph[0]]["start"] - ws[run[-1][-1]]["end"] < 3.0
        run = run + [ph] if same else [ph]
        if same and len(run) == 2:
            groups.append(run)
        elif same:
            groups[-1] = run
    return [g for g in groups if len(g[0]) <= 6
            and any(ws[i]["end"] - ws[i]["start"] < MIN_WORD_S for ph in g for i in ph)]


def recheck_repeats(segments: list[dict], spans: list[tuple[float, float]], heard_alone) -> list[dict]:
    """A second listen for repeat_groups(): heard_alone(start, end) transcribes that stretch on its own (list of
    words, None when it cannot). Copies it does not hear are removed, the least supported first (outside the
    speech the detector hears, then the most compressed); genuine repetition stays. When the second listen
    hears as many or cannot run, nothing is removed and the result is flagged for a person to look at."""
    ws = [w for s in segments for w in (s.get("words") or [])]
    flags, drop = [], set()
    for g in repeat_groups(ws):
        phrase = [_key(ws[i]["word"]) for i in g[0]]
        lo, hi = ws[g[0][0]]["start"], ws[g[-1][-1]]["end"]
        try:
            alone = heard_alone(max(0.0, lo - 1.0), hi + 1.0)
        except Exception:                             # noqa: BLE001 - flagged below, nothing removed
            alone = None
        heard = None
        if alone is not None:
            toks, heard, k = [_key(x) for x in alone], 0, 0
            while k + len(phrase) <= len(toks):
                if toks[k:k + len(phrase)] == phrase:
                    heard, k = heard + 1, k + len(phrase)
                else:
                    k += 1
        text = " ".join(ws[i]["word"].strip() for i in g[0])
        if heard is None or heard >= len(g):
            flags.append({"phrase": text, "start": round(lo, 2), "copies": len(g), "heard_alone": heard,
                          "action": "kept; the timing of these repeats could not be confirmed"})
            continue

        def silent(ph):                               # the detector hears no speech anywhere in this copy
            s0, e0 = ws[ph[0]]["start"], ws[ph[-1]]["end"]
            return bool(spans) and not any(a < e0 and s0 < b for a, b in spans)

        def squeezed(ph):                             # faster than anyone speaks
            return (ws[ph[-1]]["end"] - ws[ph[0]]["start"]) / len(ph) < 0.06

        # each removed copy needs its own evidence besides the lower count: no speech heard in it, or squeezed
        # while the second listen still heard the phrase
        evident = [ph for ph in g if silent(ph) or (heard and squeezed(ph))]
        gone = sorted(evident, key=lambda ph: (not silent(ph), ws[ph[-1]]["end"] - ws[ph[0]]["start"]))
        gone = gone[:len(g) - heard]
        drop |= {id(ws[i]) for ph in gone for i in ph}
        left = len(g) - heard - len(gone)
        action = f"removed {len(gone)} repeat(s) not heard on a second listen" if gone else "kept"
        if left:
            action += f"; {left} more not heard again but kept (not enough evidence to remove)"
        flags.append({"phrase": text, "start": round(lo, 2), "copies": len(g), "heard_alone": heard,
                      "action": action})
    for s in segments:
        if s.get("words") and any(id(w) in drop for w in s["words"]):
            s["words"] = [w for w in s["words"] if id(w) not in drop]
            s["text"] = " ".join(w["word"].strip() for w in s["words"])
    segments[:] = [s for s in segments if s.get("text")]
    return flags


GTA_PROMPT = {
    "en": "GTA, Los Santos, LSPD, heist, Zentorno, Oppressor, wanted level, Maze Bank, Vinewood, Sandy Shores.",
    "es": "GTA, Los Santos, LSPD, atraco, Zentorno, Oppressor, nivel de búsqueda, Maze Bank, Vinewood, Sandy Shores.",
}


def pick_language(probs: dict[str, float]) -> tuple[str, float]:
    """Restrict to en/es: choose the more probable of the two."""
    en, es = probs.get("en", 0.0), probs.get("es", 0.0)
    lang = "en" if en >= es else "es"
    total = en + es
    return lang, (max(en, es) / total if total > 0 else 0.5)


def classify_speech(probs: dict[str, float], lang: str, speech_s: float, duration: float,
                    no_speech_prob: float) -> tuple[str, str]:
    """Separate 'no speech' and 'unknown language' from real (possibly weak) English/Spanish speech.

    Returns (status, note). status: "speech" | "uncertain" | "no_speech". The en/es choice is always reported with
    its GLOBAL Whisper probability (over all ~100 languages), never the en-vs-es renormalised share."""
    g = probs.get(lang, 0.0)
    top, top_p = max(probs.items(), key=lambda kv: kv[1]) if probs else ("", 0.0)
    if speech_s < 0.6 or (duration and speech_s / duration < 0.04) or no_speech_prob > 0.6:
        return "no_speech", (f"no reliable speech (voiced {speech_s:.1f}s of {duration:.0f}s, "
                             f"no-speech probability {no_speech_prob:.2f}); likely music, game audio or silence")
    if top not in LANGS and top_p > g:
        return "uncertain", f"most likely language is '{top}' ({top_p:.2f}); {lang} only {g:.2f}"
    if g < 0.5:
        return "uncertain", f"weak {lang} detection (global probability {g:.2f})"
    return "speech", f"{lang} speech, global probability {g:.2f}"


def cpu_threads(requested: int) -> int:
    """Leave room for overlapping renders when speech recognition or translation runs on the CPU."""
    return max(1, min(requested, 4, (os.cpu_count() or 1) // 4))


def load_audio(path) -> "np.ndarray":  # noqa: F821
    """Decode any media to 16 kHz mono float32 via ffmpeg (avoids PyAV version coupling)."""
    import subprocess

    import numpy as np
    raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", *INPUT_THREADS, "-i", str(path), "-vn", "-ac", "1",
                          "-ar", "16000", "-f", "f32le", "-"], capture_output=True, check=True, **BACKGROUND).stdout
    return np.frombuffer(raw, dtype=np.float32)


class Transcriber:
    def __init__(self, model: str = "base", device: str = "auto", threads: int = 4,
                 download_root: str | Path = "data/models/whisper", beam_size: int = 2,
                 compute_type: str | None = None):
        self.model_name = model
        self.download_root = str(download_root)
        self.beam_size = beam_size
        self.device = self._resolve_device(device)
        self.threads = cpu_threads(threads) if self.device == "cpu" else threads
        if self.device == "cpu" and compute_type == "float16":     # the precision that belongs to the graphics card
            compute_type = None
        self.compute_type = compute_type or ("float16" if self.device == "cuda" else "int8")
        self._model = None
        self._lock = threading.Lock()
        self.load_s: float | None = None

    @staticmethod
    def _resolve_device(device: str) -> str:
        """"cuda" only when the engine finds a card it can use on this computer; otherwise the processor, also
        for a saved "cuda" from another computer or from before the setting stopped offering it everywhere."""
        if device not in ("auto", "cuda"):
            return device
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() > 0:
                return "cuda"
        except Exception:
            pass
        if device == "cuda":
            log.warning("speech recognition is set to the graphics card, but none this engine can use was found; "
                        "using the processor")
        return "cpu"

    def load(self):
        with self._lock:
            return self._load_locked()

    def _load_locked(self):
        if self._model is None:
            from faster_whisper import WhisperModel
            t0 = time.perf_counter()
            self._model = WhisperModel(self.model_name, device=self.device,
                                       compute_type=self.compute_type, cpu_threads=self.threads,
                                       download_root=self.download_root)
            self.load_s = time.perf_counter() - t0
        return self._model

    def transcribe(self, wav_path, language: str | None = None, prompts: dict | None = None) -> dict:
        """language: skip detection (used for the tail pass of a split transcription). prompts: the clip's
        selection-format words per language (None keeps the original GTA VI words)."""
        with self._lock:
            model = self._load_locked()
            t0 = time.perf_counter()
            audio = load_audio(wav_path)
            duration = len(audio) / 16000.0
            if language:
                lang, prob, probs = language, 1.0, {}
            else:
                lang, prob, probs = self._detect(model, audio)
            segs, _info = model.transcribe(
                audio, language=lang, beam_size=self.beam_size, word_timestamps=True,
                vad_filter=True, initial_prompt=(prompts.get(lang) if prompts is not None else GTA_PROMPT.get(lang)),
                condition_on_previous_text=False)
            segments = []
            nsp = []
            for s in segs:
                text = s.text.strip()
                nsp.append(float(getattr(s, "no_speech_prob", 0.0) or 0.0))
                if not text:
                    continue
                segments.append({
                    "start": round(s.start, 3), "end": round(s.end, 3), "text": text,
                    "words": [{"start": round(w.start, 3), "end": round(w.end, 3), "word": w.word}
                              for w in (s.words or [])]})
            spans = speech_spans(audio)
            snap_onsets(segments, spans)

            def heard_alone(a: float, b: float) -> list[str]:  # the stretch on its own, searched wider
                part, _ = model.transcribe(audio[int(a * 16000):int(b * 16000)], language=lang, beam_size=5,
                                           temperature=0.0,  # no random retries: the same audio, the same answer
                                           condition_on_previous_text=False, vad_filter=False)
                return [x for s in part for x in s.text.split()]
            timing_review = recheck_repeats(segments, spans, heard_alone)
            spread_collapsed(segments, spans)
            dt = time.perf_counter() - t0
        speech_s = sum(max(0.0, x["end"] - x["start"]) for x in segments)
        no_speech = (sum(nsp) / len(nsp)) if nsp else 1.0
        status, note = classify_speech(probs, lang, speech_s, duration, no_speech) if probs else ("speech", "language given")
        top = max(probs.items(), key=lambda kv: kv[1]) if probs else (lang, None)
        return {"language": lang,
                "language_probability": round(probs.get(lang, prob), 4) if probs else None,   # GLOBAL probability
                "language_share_en_es": round(prob, 4),           # en-vs-es share only; not a certainty
                "top_language": top[0], "top_language_probability": round(top[1], 4) if top[1] is not None else None,
                "speech_s": round(speech_s, 2), "no_speech_prob": round(no_speech, 3),
                "speech_status": status, "speech_note": note, "duration": duration,
                "segments": segments, "timing_review": timing_review,
                "timing": {"load_s": self.load_s, "transcribe_s": dt}}

    def window_languages(self, wav_path, segments: list[dict], window: float = 10.0, min_voiced: float = 2.0) -> dict:
        """Detect the language of each ~10 s window that actually contains speech, to catch clips that mix
        languages (e.g. English game dialogue + Spanish streamer). Returns {"windows": [...], "mixed": bool}."""
        with self._lock:
            model = self._load_locked()
            audio = load_audio(wav_path)
            dur = len(audio) / 16000.0
            wins, t = [], 0.0
            while t < dur - 1.0:
                e = min(dur, t + window)
                voiced = sum(max(0.0, min(e, s["end"]) - max(t, s["start"])) for s in segments)
                if voiced >= min_voiced:
                    try:
                        _l, _p, allp = model.detect_language(audio[int(t * 16000):int(e * 16000)])
                        top, p = max(dict(allp).items(), key=lambda kv: kv[1])
                    except Exception:
                        top, p = "", 0.0
                    wins.append({"start": round(t, 1), "end": round(e, 1), "lang": top, "prob": round(p, 3),
                                 "voiced_s": round(voiced, 1)})
                t = e
        confident = {w["lang"] for w in wins if w["prob"] >= 0.5}
        return {"windows": wins, "mixed": len(confident) > 1}

    def _detect(self, model, audio) -> tuple[str, float, dict]:
        try:
            _l, _p, all_probs = model.detect_language(audio, vad_filter=True)
            probs = dict(all_probs)
        except Exception:
            probs = {}
        if not probs:
            return "en", 0.5, {}
        lang, share = pick_language(probs)
        return lang, share, probs
