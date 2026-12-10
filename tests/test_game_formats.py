"""The optional Fortnite and Marvel Rivals selection formats: seeding next to GTA VI without touching what is
there, game matching, titles, post text and speech words without GTA leftovers, a clip keeping the format it
was captured with, the format's words reaching speech recognition, and publishing holds while a clip is
edited. Synthetic data only."""

from __future__ import annotations

import json
import time

from monitor_env import env

from live_clipper import formats, postprocess, titles
from live_clipper.captions import asr
from live_clipper.db import Database
from live_clipper.pipeline import Selection

NEW = ("fortnite", "marvel-rivals", "rainbow-six-siege", "just-chatting", "league-of-legends")


def _db(tmp_path):
    d = Database(tmp_path / "select.sqlite3")
    d.migrate()
    return d


def test_both_formats_are_offered_and_gta_vi_stays_the_default(tmp_path):
    d = _db(tmp_path)
    formats.seed(d)
    assert [f["id"] for f in formats.list_formats(d)] == ["fortnite", "gta-vi", "just-chatting",
                                                       "league-of-legends", "marvel-rivals",
                                                       "rainbow-six-siege"]
    assert formats.active_id(d) == "gta-vi"


def test_seeding_into_an_existing_install_keeps_custom_data_and_the_active_format(tmp_path):
    d = _db(tmp_path)
    d.execute(
        "INSERT INTO select_formats(id, data_json, builtin, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
        ("gta-vi", json.dumps(formats.builtin_doc("gta-vi")), time.time(), time.time()),
    )
    formats.update_format(d, "gta-vi", {"scoring": {"min_score": 2.0}})
    before = formats.active_id(d)
    assert sorted(formats.seed(d)) == sorted((*NEW, "unrouted"))  # new built-ins only (unrouted is hidden)
    assert formats.get_format(d, "gta-vi")["scoring"]["min_score"] == 2.0
    assert formats.active_id(d) == before == "gta-vi"
    assert formats.seed(d) == []  # never twice


def test_each_game_is_matched_by_its_name_only():
    fn, mr = (formats.validate_format(formats.builtin_doc(f)) for f in NEW[:2])
    assert formats.category_matches("Fortnite", fn) and not formats.category_matches("Fortnite", mr)
    assert formats.category_matches("Marvel Rivals", mr) and not formats.category_matches("Just Chatting", mr)
    assert formats.title_matches("Marvel Rivals ranked grind", mr) and not formats.title_matches(
        "GTA 6 RP", mr
    )
    for fmt, yes in ((fn, "this fortnite match"), (mr, "marvel rivals is back")):
        strong = formats.rx(fmt.keywords.strong)
        assert strong.search(yes)
        for no in (
            "We should team up tomorrow",
            "I played duelist all night",
            "The storm circle is closing",
            "gta 6 trailer",
        ):
            assert not strong.search(no), (fmt.id, no)


def test_siege_is_matched_by_its_name_only_never_by_other_rainbow_six_games_or_the_word_siege():
    r6, fn = (formats.validate_format(formats.builtin_doc(f)) for f in ("rainbow-six-siege", "fortnite"))
    for cat in ("Tom Clancy's Rainbow Six Siege", "Rainbow Six Siege X", "Tom Clancy's Rainbow Six: Siege",
                "Rainbow 6 Siege", "R6 Siege"):
        assert formats.category_matches(cat, r6) and not formats.category_matches(cat, fn), cat
    for cat in ("Tom Clancy's Rainbow Six Extraction", "Tom Clancy's Rainbow Six Vegas 2",
                "Rainbow Six Mobile", "Fortnite", "Just Chatting", "Siege Survival"):
        assert not formats.category_matches(cat, r6), cat
    assert formats.title_matches("R6 Siege ranked to champ", r6) and formats.title_matches("r6s grind", r6)
    for title in ("GTA 6 RP", "Rainbow Six Extraction with the boys", "rainbow six vegas nostalgia"):
        assert not formats.title_matches(title, r6), title
    strong = formats.rx(r6.keywords.strong)
    assert strong.search("back on rainbow six siege") and strong.search("r6 tonight")
    for no in ("the siege of the castle", "rainbow six extraction later", "fortnite later", "gta 6 trailer",
               "we should team up tomorrow"):
        assert not strong.search(no), no
    post = r6.posting.caption_template + " ".join(r6.posting.hashtags)
    assert "#RainbowSixSiege" in post and "Fortnite" not in post and "GTA" not in post


def test_league_is_matched_by_its_official_category_only_never_wild_rift_tft_or_another_league():
    lol = formats.validate_format(formats.builtin_doc("league-of-legends"))
    for cat in ("League of Legends", "league of legends"):
        assert formats.category_matches(cat, lol), cat
    for cat in ("League of Legends: Wild Rift", "Teamfight Tactics", "Legends of Runeterra", "Rocket League",
                "Fortnite", "Just Chatting", "Rainbow Six Siege", ""):
        assert not formats.category_matches(cat, lol), cat
    for fid in ("gta-vi", "fortnite", "marvel-rivals", "rainbow-six-siege", "just-chatting"):
        other = formats.validate_format(formats.builtin_doc(fid))
        assert not formats.category_matches("League of Legends", other), fid  # routing finds one match only
    assert formats.title_matches("League of Legends ranked to master", lol)
    for title in ("Rocket League grind", "premier league watch party", "lol chill stream",
                  "League of Legends Wild Rift mobile"):
        assert not formats.title_matches(title, lol), title
    strong = formats.rx(lol.keywords.strong)
    assert strong.search("back on league of legends tonight") and strong.search("one more league game")
    for no in ("lol that was funny", "premier league tonight", "rocket league later", "we should team up"):
        assert not strong.search(no), no


def test_league_game_words_are_speech_evidence_and_titles_use_league_wording_only():
    from live_clipper import editorial

    lol = formats.validate_format(formats.builtin_doc("league-of-legends"))
    def said(text):
        return {"segments": [{"start": 0, "end": 6, "text": text}]}

    sp = editorial.speech_evidence(said("they gank mid, I flash ult, we win the teamfight and take baron, "
                                        "then dive the inhib tower"), lol)
    assert sp["game_terms"] >= 7 and sp["league_mentions"] == []  # vocabulary hints; only the name identifies
    named = editorial.speech_evidence(said("league of legends"), lol)
    assert [m["term"] for m in named["league_mentions"]] == ["league of legends"]
    for text, expect in (("we stole the baron with smite", "stolen"), ("outplayed him one v two", "outplay"),
                         ("huge teamfight at dragon", "teamfight"), ("they keep ganking top", "gank"),
                         ("we tower dive their support", "tower dive")):
        title = titles.make_title(said(text), ["lol", "kekw"], "chat_spike", lang="en", fmt=lol)
        assert expect in title.lower(), (text, title)
    for lang in lol.titles.languages:
        words = " ".join(" ".join(t) for t in lol.titles.templates[lang].values()).lower()
        words += " " + lol.posting.caption_template.lower() + " " + " ".join(lol.posting.hashtags).lower()
        words += " " + lol.language.speech_prompt[lang].lower()
        for leak in ("gta", "los santos", "fortnite", "victory royale", "storm", "siege", "defuse", "marvel"):
            assert leak not in words, (lang, leak)
    assert lol.posting.hashtags == ["#LeagueOfLegends", "#GamingClips"]


def test_league_is_review_only_a_person_decides_every_clip():
    lol = formats.validate_format(formats.builtin_doc("league-of-legends"))
    assert lol.output.decision == "hold"  # the category alone cannot tell League from the game switched to
    qualified = {"state": "approved", "source": "category", "detail": "League of Legends gameplay"}
    assert formats.apply_decision(qualified, lol)["state"] == "unknown"
    assert lol.window.pre == 18.0 and lol.window.post == 12.0 and lol.scoring.min_score == 3.0


def test_titles_post_text_and_speech_words_carry_no_gta_leftovers():
    for fid, said, expect in (
        ("fortnite", "we got the victory royale chat", "Victory Royale"),
        ("marvel-rivals", "full team wipe with that ult", "team wipe"),
        ("rainbow-six-siege", "chat i just aced the whole round", "ace"),
        ("league-of-legends", "chat that was a pentakill", "penta"),
    ):
        fmt = formats.validate_format(formats.builtin_doc(fid))
        tr = {"segments": [{"start": 0, "end": 3, "text": said}]}
        title = titles.make_title(tr, ["lol", "lol", "no way"], "chat_spike", lang="en", fmt=fmt)
        assert expect.lower() in title.lower(), title
        for text in (
            title,
            fmt.posting.caption_template,
            " ".join(fmt.posting.hashtags),
            " ".join(fmt.language.speech_prompt.values()),
            fmt.labels.game,
        ):
            assert "gta" not in text.lower() and "los santos" not in text.lower(), (fid, text)
        assert titles.make_title(tr, [], "chat_spike", lang="es", fmt=fmt)
    gta = formats.validate_format(formats.builtin_doc("gta-vi"))
    assert gta.language.speech_prompt == asr.GTA_PROMPT  # GTA VI keeps exactly the words it used

def test_a_title_comes_from_what_was_said_not_from_a_word_in_chat():
    fmt = formats.validate_format(formats.builtin_doc("fortnite"))
    tr = {"segments": [{"start": 0, "end": 3, "text": "let me search for a new skin"}]}
    reason = "Chat spike: peak 3.00x the baseline 3.0 msgs/10s; top: storm is coming x4, gg x3"
    assert "storm" not in titles.make_title(tr, [], reason, lang="en", fmt=fmt).lower()
    said = {"segments": [{"start": 0, "end": 3, "text": "the storm is closing in, run"}]}
    assert "storm" in titles.make_title(said, [], reason, lang="en", fmt=fmt).lower()  # said: still used


def test_a_clip_keeps_the_format_it_was_captured_with(tmp_path):
    s, store, _sec = env(tmp_path)
    sel = Selection(store.db, store)
    ch = store.add_channel("twitch", "streamer_alpha", format_id="fortnite")
    cid = store.create_clip(
        ch,
        f"{ch}:k:1",
        "chat_spike",
        {"kind": "chat_spike", "format_id": "fortnite"},
        action_time=time.time(),
        window_start=time.time() - 18,
        window_end=time.time() + 12,
        status="ready",
    )
    store.update("channels", ch, format_id="marvel-rivals")  # the channel changes after the capture
    clip = store.clip(cid)
    assert sel.fmt(clip).id == "fortnite"
    assert sel.fmt(None).id == "gta-vi"
    store.merge_json("clips", cid, "trigger", {"format_id": "deleted-format"})  # gone: the channel's applies
    assert sel.fmt(store.clip(cid)).id == "marvel-rivals"


def test_the_formats_words_reach_speech_recognition_only_where_accepted():
    class Old:
        def transcribe(self, wav, language=None):
            return {"wav": wav, "language": language}

    class New:
        def transcribe(self, wav, language=None, prompts=None):
            return {"wav": wav, "language": language, "prompts": prompts}

    words = {"en": "Fortnite, Victory Royale"}
    assert postprocess._tx(Old(), "a.wav", prompts=words) == {"wav": "a.wav", "language": None}
    assert postprocess._tx(New(), "a.wav", "en", prompts=words)["prompts"] == words
    assert (
        "prompts" not in postprocess._tx(New(), "a.wav") or postprocess._tx(New(), "a.wav")["prompts"] is None
    )


def test_presets_and_formats_saved_by_an_earlier_version_show_the_new_settings_off(tmp_path):
    from live_clipper.presets import PresetStore, validate

    d = _db(tmp_path)
    old = validate({"id": "default", "name": "Default", "description": "My own description"})
    old.pop("framing")  # as 0.4.7 saved it
    custom = {
        **old,
        "id": "mine",
        "name": "Mine",
        "framing": {"auto_preview": True},
    }  # an earlier draft or import
    for p in (old, custom):
        d.execute("INSERT INTO edit_presets VALUES (?, ?, ?, 0, 1, 1)", (p["id"], p["name"], json.dumps(p)))
    store = PresetStore(d)
    got = store.get("default")
    assert got["description"] == "My own description"
    assert got["framing"] == {
        "posting": False,
        "auto_preview": False,
        "headline_s": 5.0,
    }  # nothing switched on
    assert store.get("mine")["framing"] == {"posting": False, "auto_preview": True, "headline_s": 5.0}
    assert {p["id"]: p["framing"]["posting"] for p in store.list()} == {"default": False, "mine": False}
    saved = store.update("default", {"framing": {"headline_s": 3.0}})
    assert saved["description"] == "My own description" and saved["framing"]["posting"] is False

    gta = formats.builtin_doc("gta-vi")
    gta["language"].pop("speech_prompt")
    gta.update(id="my-gta", name="Renamed GTA")
    formats.create_format(d, gta)
    shown = formats.get_format(d, "my-gta")
    assert shown["name"] == "Renamed GTA" and shown["language"]["speech_prompt"] == asr.GTA_PROMPT
