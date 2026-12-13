"""The configuration."""

from __future__ import annotations

from ibot.config import load


def test_the_defaults_are_the_follow_graph(tmp_path):
    cfg = load(tmp_path)
    assert cfg.get("unfollow.enabled") is True
    assert cfg.get("follow.enabled") is True
    assert cfg.get("suggestions.every_seconds") == 900
    assert cfg.get("speed.engine") == "auto"
    # The parts of the old bot are gone.
    assert cfg.get("reply.ai") is None
    assert cfg.get("automations") is None
    assert cfg.get("requests") is None


def test_the_shipped_config_is_valid(tmp_path):
    cfg = load(tmp_path)
    assert cfg.get("behaviour.poll_seconds") == 5


def test_a_value_can_be_set(tmp_path):
    cfg = load(tmp_path)
    cfg.set("unfollow.gap_min", 0)
    assert cfg.get("unfollow.gap_min") == 0
