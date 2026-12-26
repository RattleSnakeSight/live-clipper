"""Pages: which set of accounts a clip belongs to, decided once and kept with the clip."""
import pytest
from publish_util import World, make_clip, no_keyring, sb, world  # noqa: F401 - fixtures

from live_clipper.publish import pages


def page(pid="p1", creators=(), formats=(), **kw):
    return {"id": pid, "name": f"Page {pid}", "brand": f"b-{pid}", "accounts": {"tiktok": "example_clips"},
            "creators": list(creators), "formats": list(formats), "enabled": True, "rights_ack_at": 1.0,
            "created_at": 1.0, **kw}


def clip(**kw):
    return {"clip_id": 5, "channel_id": 7, "language": "en", "source_lang": "en", "format_id": "fortnite",
            "destinations": None, **kw}


def test_the_most_specific_page_wins():
    both, creator, fmt = page("both", [7], ["fortnite"]), page("creator", [7]), page("format", [], ["fortnite"])
    everything = [fmt, creator, both]
    assert [pages.match(everything, 7, "fortnite")[0]["id"], pages.match(everything, 7, "gta-vi")[0]["id"],
            pages.match(everything, 8, "fortnite")[0]["id"]] == ["both", "creator", "format"]
    assert pages.match(everything, 7, "fortnite")[1] == ["creator", "format"]
    assert pages.match(everything, 8, "gta-vi") is None


def test_an_off_page_is_passed_over_for_the_next_match():
    found, by = pages.match([page("creator", [7], enabled=False), page("format", [], ["fortnite"])], 7, "fortnite")
    assert (found["id"], by) == ("format", ["format"])
    assert pages.match([page("creator", [7], enabled=False)], 7, "fortnite") is None


def test_a_channel_id_matches_as_number_or_text():
    assert pages.match([page(creators=["7"])], 7, None) and pages.match([page(creators=[7])], "7", None)


def test_only_pages_with_the_same_kind_of_match_conflict():
    first = page("first", [7, 8])
    assert "Page first" in pages.conflict([first], page("second", [8, 9]))
    assert pages.conflict([{**first, "enabled": False}], page("second", [8]))          # an off page still counts
    assert pages.conflict([first], page("second", [8], ["fortnite"])) is None          # more specific: allowed
    assert pages.conflict([first], page("second", [9])) is None
    assert pages.conflict([first], page("first", [7])) is None                         # itself
    pair = page("pair", [7], ["fortnite"])
    assert pages.conflict([pair], page("other", [7], ["gta-vi"])) is None
    assert pages.conflict([pair], page("other", [7], ["fortnite", "gta-vi"]))


def test_a_matching_english_clip_is_given_to_the_page_and_no_other_destination():
    got = pages.assign({pages.KEY: [page(creators=[7])]}, None, clip(destinations=["youtube", "tiktok"]))
    assert got["page"] == {"id": "p1", "name": "Page p1", "by": ["creator"], "only": ["youtube", "tiktok"]}
    assert got["destinations"] == []


@pytest.mark.parametrize("other", [{"language": "es"}, {"source_lang": "es"}])
def test_another_language_goes_where_it_goes_today(other):
    c = clip(**other)
    assert pages.assign({pages.KEY: [page(creators=[7])]}, None, c) == c


@pytest.mark.parametrize("now", [[], [page(creators=[7], enabled=False)], [page("p2", [7])]])
def test_a_clip_rendered_again_keeps_the_page_it_had(now):
    first = pages.assign({pages.KEY: [page(creators=[7])]}, None, clip())
    again = pages.assign({pages.KEY: now}, first, clip(destinations=["tiktok"]))
    assert again["page"]["id"] == "p1" and again["destinations"] == []
    assert again["page"]["only"] == ["tiktok"]                      # what it may go to is today's answer


def test_a_clip_made_before_the_page_never_moves_to_it():
    c = clip()
    assert pages.assign({pages.KEY: [page(creators=[7])]}, clip(), c) == c


@pytest.mark.parametrize("broken", ["broken", None, 5, {}, [1], [{"id": "p1"}], [{**page(), "creators": "7"}],
                                    [page(creators=[1], accounts=None)], [{**page(), "formats": [[]]}]])
def test_a_damaged_setting_routes_as_if_there_were_no_pages(broken):
    c = clip()
    assert pages.assign({pages.KEY: broken}, None, c) == c
    assert pages.load({pages.KEY: broken}) == []


def test_the_app_never_uploads_a_page_clip_itself(sb):  # noqa: F811
    w = World(sb)
    yt = w.dest(provider="youtube")
    w.ctx.settings.set(pages.KEY, [page(creators=["streamer_alpha"])])
    mine, other = make_clip(w.ctx), make_clip(w.ctx, channel_id="streamer_beta")
    assert w.pub.enqueue_clip(mine) == [] and len(w.pub.enqueue_clip(other)) == 1
    with pytest.raises(PermissionError, match="Page p1"):
        w.pub.enqueue(mine["clip_id"], yt)


def test_without_pages_the_stored_clip_is_exactly_what_arrived(sb):  # noqa: F811
    w = World(sb)
    c = make_clip(w.ctx)
    w.pub.enqueue_clip(c)
    assert w.store.clip(c["clip_id"]) == c


def test_the_clip_page_names_its_page_and_why(world):  # noqa: F811
    from types import SimpleNamespace

    from live_clipper.edit_service import EditService

    svc = EditService()
    svc.engine = SimpleNamespace(store=world.store)
    world.ctx.settings.set(pages.KEY, [page(creators=["streamer_alpha"])])
    mine, other = make_clip(world.ctx), make_clip(world.ctx, channel_id="streamer_beta")
    world.pub.enqueue_clip(mine)
    world.pub.enqueue_clip(other)
    assert svc._page(mine["clip_id"]) == {"name": "Page p1", "by": ["creator"]}
    svc.ctx = world.ctx
    assert svc._page(other["clip_id"]) == {"name": "", "by": []} and svc._page(99_999) is None
    world.ctx.settings.set(pages.KEY, [])
    assert svc._page(other["clip_id"]) is None                       # no pages: nothing new to say
    assert svc._page(mine["clip_id"])["name"] == "Page p1"
