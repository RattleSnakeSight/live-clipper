"""The other caption language is made only when it is wanted: no translation model is loaded (and nothing
can fail) for a clip whose preset makes the spoken language only, or that has no speech. Synthetic data."""

import pytest

from live_clipper.captions.pipeline import caption_clip

SPEECH = {
    "language": "en",
    "speech_status": "speech",
    "segments": [{"start": 0.0, "end": 2.0, "text": "that was a clean play", "words": []}],
}


class Transcriber:
    def __init__(self, t):
        self.t = t

    def transcribe(self, wav):
        return {**self.t, "segments": [dict(s) for s in self.t["segments"]]}


class MissingModel:
    glossary = None
    calls = 0

    def translate_segments(self, segments, src, tgt):
        MissingModel.calls += 1
        raise RuntimeError("translation model is not installed")


NO_SPEECH = {"language": "en", "speech_status": "no_speech", "segments": []}


@pytest.mark.parametrize(("t", "both"), [(SPEECH, False), (NO_SPEECH, True)])
def test_original_language_only_or_no_speech_never_touches_the_translator(tmp_path, t, both):
    MissingModel.calls = 0
    wanted = lambda tr: both and tr.get("speech_status") == "speech"  # noqa: E731 - as post_cut asks
    res = caption_clip("a.wav", tmp_path, Transcriber(t), MissingModel(), translate=wanted)
    assert MissingModel.calls == 0 and list(res["files"]) == ["en"]
    assert not (tmp_path / "captions" / "es.srt").exists()


def test_both_languages_still_translate_and_report_a_missing_model(tmp_path):
    with pytest.raises(RuntimeError, match="not installed"):
        caption_clip("a.wav", tmp_path, Transcriber(SPEECH), MissingModel(), translate=lambda tr: True)
    assert (tmp_path / "captions" / "en.srt").exists()  # the spoken language was made first
