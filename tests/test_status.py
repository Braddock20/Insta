"""Status posts."""

from __future__ import annotations

from ibot.status import StatusPoster, hex_color


def _poster(client, cfg, store, guardrails):
    return StatusPoster(client, cfg, store, guardrails)


def test_the_colour_is_read():
    assert hex_color("#ffffff") == (255, 255, 255)
    assert hex_color("f00") == (255, 0, 0)
    assert hex_color("nonsense", (1, 2, 3)) == (1, 2, 3)


def test_the_card_is_drawn(client, cfg, store, guardrails):
    from PIL import Image

    poster = _poster(client, cfg, store, guardrails)
    path = poster.render("Shipping today")
    assert path.exists()
    assert path.suffix == ".jpg"
    with Image.open(path) as image:
        assert image.size == (1080, 1920)


def test_a_long_status_still_fits(client, cfg, store, guardrails):
    from PIL import Image

    poster = _poster(client, cfg, store, guardrails)
    path = poster.render(
        "We are back on Monday with the new collection and everything you asked "
        "for last week is in stock again"
    )
    with Image.open(path) as image:
        assert image.size == (1080, 1920)


def test_a_status_goes_out_as_a_story(client, cfg, store, guardrails):
    poster = _poster(client, cfg, store, guardrails)
    result = poster.publish("Shipping today")
    assert result["story"]
    assert result["error"] == ""
    assert any(kind == "story" for kind, _, _ in client.published)


def test_a_status_can_go_to_the_feed(client, cfg, store, guardrails):
    poster = _poster(client, cfg, store, guardrails)
    result = poster.publish("Shipping today", target="feed")
    assert result["feed"]
    assert not result["story"]
    assert any(kind == "photo" for kind, _, _ in client.published)


def test_a_status_can_go_to_both(client, cfg, store, guardrails):
    poster = _poster(client, cfg, store, guardrails)
    result = poster.publish("Shipping today", target="both")
    assert result["story"]
    assert result["feed"]


def test_nothing_is_published_without_text(client, cfg, store, guardrails):
    poster = _poster(client, cfg, store, guardrails)
    result = poster.publish("   ")
    assert result["error"]
    assert client.published == []


def test_the_caps_still_apply(client, cfg, store, guardrails):
    cfg.set("behaviour.action_caps.status_post", {"hourly": 0, "daily": 0})
    poster = _poster(client, cfg, store, guardrails)
    result = poster.publish("Shipping today")
    assert result["story"]
