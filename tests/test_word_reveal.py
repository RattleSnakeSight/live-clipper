"""Burned-in captions show no word before it is spoken: each word appears at its onset, is highlighted while
spoken (only when its spoken time is known), then turns white; a cue ends at a sentence end or a pause and
stays short; a trim keeps the spoken times of the words that survive and drops the rest. Synthetic data."""

import re

from live_clipper.captions import subs
from live_clipper.captions.pipeline import load_words, regenerate_from_srt

YELLOW, WHITE, HIDDEN = r"\1c&H0000E6FF&", r"\1c&H00FFFFFF&", r"\alpha&HFF&"


def seg(*words, start=0.0, step=0.5):
    ws = [
        {"start": start + i * step, "end": start + i * step + step * 0.8, "word": w}
        for i, w in enumerate(words)
    ]
    return {"start": ws[0]["start"], "end": ws[-1]["end"], "text": " ".join(words), "words": ws}


def events(cues):
    out = []
    for line in subs.to_ass(cues).splitlines():
        if line.startswith("Dialogue:"):
            _, a, b, *_, text = line.split(",", 9)
            toks = re.findall(r"\{([^}]*)\}([^{\s\\]+)", text.replace(r"\N", " "))
            out.append((a, b, [(tag, tok) for tag, tok in toks]))
    return out


def ts(t):
    return subs._ass_ts(t)


def test_no_future_word_is_ever_visible_and_one_word_is_highlighted_while_spoken():
    s = seg("that", "was", "so", "clean")
    cues = subs.build_cues([s])
    for a, _b, toks in events(cues):
        for (tag, tok), w in zip(toks, s["words"], strict=True):
            visible = HIDDEN not in tag
            assert visible == (ts(w["start"]) <= a), (a, tok)  # shown exactly from its onset on
        assert sum(YELLOW in tag for tag, _ in toks) <= 1
    first = events(cues)[0][2]
    assert YELLOW in first[0][0] and all(HIDDEN in tag for tag, _ in first[1:])
    assert all(WHITE in tag for tag, _ in events(cues)[-1][2])  # after the last word: all white, then clear


def test_overlapping_word_times_never_highlight_two_words():
    s = seg("no", "way", "bro")
    s["words"][0]["end"] = s["words"][1]["start"] + 0.3  # the recogniser's times overlap
    assert all(sum(YELLOW in tag for tag, _ in toks) <= 1 for _, _, toks in events(subs.build_cues([s])))


def test_without_spoken_times_words_still_appear_in_order_but_none_is_highlighted():
    cues = [{"start": 0.0, "end": 3.0, "text": "a translated line\nwith no word times"}]
    evs = events(cues)
    assert all(YELLOW not in tag for _, _, toks in evs for tag, _ in toks)
    assert all(HIDDEN in tag for tag, _ in evs[0][2][1:]) and len(evs) == 7  # one step per word, bounded


def test_a_sentence_end_or_a_pause_ends_the_cue_and_a_short_one_does_not_linger():
    cues = subs.build_cues([seg("Yes.", "Next", "one", "please.", step=0.4)])
    assert [c["text"] for c in cues] == ["Yes.", "Next one please."]
    assert cues[0]["end"] <= cues[1]["start"]  # cleared by the time the next sentence starts
    alone = subs.build_cues([seg("Next!", start=1.78, step=0.4)])  # a short sentence, then silence
    last = events(alone)[-1][1]
    assert last == ts(alone[0]["words"][-1]["end"] + subs.PAD)  # the picture clears right after the word
    assert alone[0]["end"] - alone[0]["start"] >= 0.8 - 1e-6  # the SRT keeps its readable minimum
    paused = subs.build_cues([seg("wait", "for", "it"), seg("there", "it", "goes", start=4.0)])
    assert len(paused) == 2 and paused[0]["end"] < 4.0


def test_every_word_is_shown_even_when_a_cue_runs_long():
    words = [
        {"start": round(i * 0.63, 2), "end": round(i * 0.63 + 0.63, 2), "word": f"w{i}"} for i in range(6)
    ]
    cues = subs.build_cues(
        [{"start": 0.0, "end": 3.78, "text": " ".join(w["word"] for w in words), "words": words}]
    )
    shown = set()
    for c in cues:
        for _a, _b, toks in events([c]):
            shown |= {tok for tag, tok in toks if HIDDEN not in tag}
        assert c["end"] > c["words"][-1]["start"]
    assert shown == {w["word"] for w in words}


def test_long_speech_is_split_into_compact_cues():
    words = "we went all the way around the back and then straight up the stairs to the top".split()
    cues = subs.build_cues([seg(*words, step=0.3)])
    assert len(cues) > 1 and all(len(c["text"].split()) <= 8 for c in cues)
    assert all(c["end"] - c["start"] <= 3.0 + 1e-6 for c in cues)


def test_a_trim_through_a_cue_drops_the_cut_words_and_keeps_the_rest_across_two_edits(tmp_path):
    out = tmp_path / "clip"
    s = seg("one", "two", "three", "four", "five", start=10.0)  # 10.0 .. 12.4
    from live_clipper.captions.pipeline import _write

    _write(out, "en", subs.build_cues([s]), None, (720, 1280))
    for shift, survivors in ((11.0, ["three", "four", "five"]), (0.5, ["four", "five"])):
        cues = subs.parse_srt((out / "captions" / "en.srt").read_text(encoding="utf-8"))
        cues = subs.shift_cues(subs.attach_words(cues, load_words(out / "captions", "en")), -shift, 30.0)
        assert cues[0]["text"].split() == survivors
        srt = tmp_path / "in.srt"
        srt.write_text(subs.to_srt(cues), encoding="utf-8")
        regenerate_from_srt(srt, out, "en", words=[w for c in cues for w in c["words"]])
        kept = load_words(out / "captions", "en")
        assert [w["word"] for w in kept] == survivors  # spoken times survive; cut words are never replayed
        first = events(subs.attach_words(subs.parse_srt(srt.read_text(encoding="utf-8")), kept))[0][2]
        assert YELLOW in first[0][0]
    assert (
        abs(kept[0]["start"] - (10.0 + 3 * 0.5 - 11.0 - 0.5)) < 1e-6
    )  # "four" at 0.0 on the twice-trimmed clock


def test_saving_the_same_srt_keeps_the_spoken_times(tmp_path):
    from live_clipper.captions.pipeline import _write

    _write(tmp_path, "en", subs.build_cues([seg("that", "was", "clean.")]), None, (720, 1280))
    before = load_words(tmp_path / "captions", "en")
    regenerate_from_srt(tmp_path / "captions" / "en.srt", tmp_path, "en", words=before)
    assert load_words(tmp_path / "captions", "en") == before and before


def test_the_pipeline_highlights_only_genuine_spoken_times(tmp_path):
    from live_clipper.captions.pipeline import caption_clip
    from live_clipper.captions.translate import distribute_words

    class Recogniser:
        def transcribe(self, wav):
            return {"language": "en", "segments": [seg("that", "was", "so", "clean.")]}

    class Translator:  # like the real one: translated words get spread-out times
        glossary = None

        def translate_segments(self, segments, src, tgt):
            return [
                {
                    **s,
                    "text": "eso fue limpio.",
                    "words": distribute_words("eso fue limpio.", s["start"], s["end"]),
                }
                for s in segments
            ]

    caption_clip("a.wav", tmp_path, Recogniser(), Translator(), translate=lambda t: True)
    cap = tmp_path / "captions"
    assert YELLOW in (cap / "en.ass").read_text(encoding="utf-8")
    assert YELLOW not in (cap / "es.ass").read_text(
        encoding="utf-8"
    )  # translated: shown in order, not highlighted
    assert len(load_words(cap, "en")) == 4 and load_words(cap, "es") == []


def test_speech_without_word_times_is_not_highlighted():
    s = seg("that", "was", "clean.")
    s.pop("words")
    assert all(YELLOW not in tag for _, _, toks in events(subs.build_cues([s])) for tag, _ in toks)


def test_a_word_timed_into_the_silence_before_a_phrase_starts_where_speech_does():
    from live_clipper.captions.asr import snap_onsets

    segs = [
        {
            "start": 24.99,
            "end": 26.5,
            "words": [
                {"start": 24.99, "end": 25.39, "word": "They"},
                {"start": 25.39, "end": 25.53, "word": "have"},
            ],
        }
    ]
    snap_onsets(segs, [(20.0, 23.9), (25.34, 26.6)])
    assert [w["start"] for w in segs[0]["words"]] == [25.34, 25.39]
    still = [{"start": 1.0, "end": 2.0, "words": [{"start": 1.0, "end": 1.4, "word": "hey"}]}]
    assert (
        snap_onsets(still, [(3.0, 4.0)])[0]["words"][0]["start"] == 1.0
    )  # no onset inside the word: unchanged
    assert snap_onsets(still, [])[0]["words"][0]["start"] == 1.0  # no speech detector: unchanged


def test_quick_repeated_sentences_never_overlap_on_screen():
    ws = [
        {"start": s, "end": e, "word": w}
        for s, e, w in [
            (12.6, 12.7, "I"),
            (12.7, 12.7, "fell."),
            (12.7, 12.8, "I"),
            (12.8, 12.8, "fell."),
            (12.8, 12.8, "I"),
            (12.8, 12.82, "fell."),  # four quick repeats, as the recogniser timed them in a real clip
        ]
    ]
    cues = subs.build_cues([{"start": 12.6, "end": 12.82, "text": "x", "words": ws}])
    evs = [(ts_s(a), ts_s(b)) for c in cues for a, b, _ in events([c])]
    assert all(b2 >= a1 - 1e-6 for (_, a1), (b2, _) in zip(evs, evs[1:], strict=False))
    assert all(c["end"] > c["start"] for c in cues)


def ts_s(x):
    h, m, s = x.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def test_words_given_one_shared_instant_each_get_their_own_onset_and_highlight():
    from live_clipper.captions.asr import spread_collapsed

    raw = [
        (0.0, 0.34, "I'm"),
        (0.34, 0.34, "going"),
        (0.34, 0.34, "to"),
        (0.34, 0.34, "show"),
        (0.34, 0.48, "you"),
        (0.48, 0.54, "what"),
    ]
    segs = spread_collapsed(
        [{"start": 0.0, "end": 0.54, "words": [{"start": a, "end": b, "word": w} for a, b, w in raw]}]
    )
    ws = segs[0]["words"]
    assert [w["start"] for w in ws] == sorted(w["start"] for w in ws) and ws[0]["start"] == 0.0
    assert (
        all(w["end"] - w["start"] >= 0.05 for w in ws[:5]) and ws[4]["end"] == 0.48
    )  # span kept, order kept
    assert ws[5] == {"start": 0.48, "end": 0.54, "word": "what"}  # a reliable word is untouched
    seg_ = {"start": 0.0, "end": 0.54, "text": " ".join(w["word"] for w in ws), "words": ws}
    lit = {}
    for c in subs.build_cues([seg_]):
        for a, b, toks in events([c]):
            for tag, tok in toks:
                if YELLOW in tag:
                    lit[tok] = lit.get(tok, 0) + ts_s(b) - ts_s(a)
    assert all(lit.get(w, 0) >= 0.033 for w in ["I'm", "going", "to", "show", "you"])  # at least a frame each


def test_a_collapsed_run_with_a_pause_after_it_uses_the_pause_within_the_heard_speech():
    from live_clipper.captions.asr import spread_collapsed

    raw = [
        (16.26, 16.28, "Get"),
        (16.28, 16.28, "on"),
        (16.28, 16.28, "the"),
        (16.28, 16.28, "wall."),
        (16.8, 16.86, "Wait."),
    ]
    ws = spread_collapsed(
        [{"words": [{"start": a, "end": b, "word": w} for a, b, w in raw]}], [(15.9, 16.6)]
    )[0]["words"]
    assert (
        all(w["end"] - w["start"] >= 0.05 for w in ws[:4]) and ws[3]["end"] <= 16.6
    )  # inside the heard speech
    assert ws[4]["start"] == 16.8  # the next phrase is untouched


def test_collapsed_words_separated_by_silence_are_never_joined():
    from live_clipper.captions.asr import spread_collapsed

    segs = [
        {"words": [{"start": 0.10, "end": 0.10, "word": "hey"}]},
        {"words": [{"start": 5.00, "end": 5.00, "word": "now"}]},
    ]
    ws = [w for s in spread_collapsed(segs) for w in s["words"]]
    assert ws[1]["start"] == 5.00 and ws[0]["start"] == 0.10  # the second word never starts in the silence


def _repeats(times, phrase=("I", "fell.")):
    words = []
    for a, b in times:
        step = (b - a) / len(phrase)
        words += [
            {"start": round(a + k * step, 3), "end": round(a + (k + 1) * step, 3), "word": w}
            for k, w in enumerate(phrase)
        ]
    return [{"start": words[0]["start"], "end": words[-1]["end"], "text": "x", "words": words}]


def test_repeats_a_second_listen_does_not_hear_are_removed_least_supported_first():
    from live_clipper.captions.asr import recheck_repeats

    segs = _repeats([(10.8, 11.2), (11.3, 11.7), (12.0, 12.4), (12.5, 12.53), (12.6, 12.62)])
    flags = recheck_repeats(segs, [(10.7, 12.45)], lambda a, b: "I fell, I fell, I fell.".split())
    kept = [w["start"] for w in segs[0]["words"] if w["word"] == "I"]
    assert kept == [10.8, 11.3, 12.0]  # the two squeezed copies outside the heard speech are gone
    assert (
        flags[0]["copies"] == 5
        and flags[0]["heard_alone"] == 3
        and flags[0]["action"].startswith("removed 2")
    )


def test_genuine_repetition_stays_and_an_unconfirmed_one_is_flagged_not_removed():
    from live_clipper.captions.asr import recheck_repeats

    times = [(1.0, 1.4), (1.5, 1.52), (1.6, 2.0)]
    segs = _repeats(times)
    assert recheck_repeats(segs, [], lambda a, b: "I fell I fell I fell".split())[0]["action"].startswith(
        "kept"
    )
    assert len(segs[0]["words"]) == 6
    failed = _repeats(times)

    def broken(a, b):
        raise RuntimeError("no model")

    flags = recheck_repeats(failed, [], broken)
    assert (
        len(failed[0]["words"]) == 6
        and flags[0]["heard_alone"] is None
        and flags[0]["action"].startswith("kept")
    )


def test_ordinary_speech_is_never_listened_to_twice():
    from live_clipper.captions.asr import recheck_repeats

    calls = []
    segs = _repeats([(0.0, 0.5), (1.0, 1.5)], phrase=("nice", "shot."))  # repeated, but nothing collapsed
    assert recheck_repeats(segs, [], lambda a, b: calls.append(1)) == [] and calls == []


def test_voiced_repeats_are_kept_when_the_second_listen_disagrees():
    from live_clipper.captions.asr import recheck_repeats

    times = [(1.0, 1.4), (1.5, 1.52), (1.6, 2.0)]  # one copy is squeezed, all inside heard speech
    for alone in ([], "I fall I fall".split(), None):
        segs = _repeats(times)
        flags = recheck_repeats(segs, [(0.9, 2.1)], (lambda a, b, x=alone: x))
        assert len(segs[0]["words"]) == 6, alone  # different spelling, nothing heard, or no second listen
        assert "kept" in flags[0]["action"]
    segs = _repeats(times)
    flags = recheck_repeats(segs, [], lambda a, b: "I fell I fell".split())  # no detector, phrase heard twice
    assert len(segs[0]["words"]) == 4 and flags[0]["action"].startswith("removed 1")  # only the squeezed copy


def test_every_word_of_a_dense_run_of_short_sentences_gets_a_yellow_frame():
    import math

    raw = [
        (12.578, 12.634, "fell."),
        (12.634, 12.689, "I"),
        (12.689, 12.744, "fell."),
        (12.744, 12.783, "I"),
        (12.783, 12.821, "fell."),
        (12.821, 12.86, "I"),
        (12.86, 13.02, "fell."),
    ]  # as in a real clip
    ws = [{"start": a, "end": b, "word": w} for a, b, w in raw]
    cues = subs.build_cues([{"start": 12.578, "end": 13.02, "text": "x", "words": ws}])
    for fps in (30, 24):
        for c in cues:
            lit = {}  # word position -> its yellow intervals
            for a, b, toks in events([c]):
                for k, (tag, _) in enumerate(toks):
                    if YELLOW in tag:
                        lit.setdefault(k, []).append((ts_s(a), ts_s(b)))
            for k in range(len(c["text"].split())):
                frames = [math.ceil(a * fps - 1e-9) / fps < b for a, b in lit.get(k, [])]
                assert any(frames), (fps, c["text"], k, lit)
