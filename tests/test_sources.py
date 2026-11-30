"""Tests for realtime source normalization and migration."""

from __future__ import annotations

import pytest

from custom_components.wled_hyperion_bridge.const import (
    CONF_EXTERNAL_HYPERION,
    CONF_HYPERION,
    CONF_SOURCES,
)
from custom_components.wled_hyperion_bridge.sources import (
    merge_source,
    normalize_source,
    remove_sources,
    sources_from_data,
)


def _hyperion(host: str) -> dict:
    return {
        "host": host,
        "port": 19444,
        "token": None,
        "all_instances": False,
        "instance": 0,
    }


def test_legacy_sources_are_migrated() -> None:
    """The old managed and external endpoints become two sources."""
    sources = sources_from_data(
        {
            CONF_HYPERION: _hyperion("192.168.1.204"),
            CONF_EXTERNAL_HYPERION: _hyperion("192.168.1.202"),
        }
    )

    assert [source["id"] for source in sources] == ["hyperion", "external"]
    assert [source["name"] for source in sources] == ["Hyperion", "External"]
    assert sources[0]["instances"] == [0]


def test_raw_sources_are_normalized() -> None:
    """A sources list is normalized and keeps user names."""
    sources = sources_from_data(
        {
            CONF_SOURCES: [
                {"name": "RPi", "host": "192.168.1.204", "port": 19444},
                {"name": "PC", "host": "192.168.1.202", "port": 19444},
            ]
        }
    )

    assert [source["id"] for source in sources] == ["rpi", "pc"]
    assert [source["name"] for source in sources] == ["RPi", "PC"]


def test_free_is_not_a_valid_source_name() -> None:
    """Free is reserved for the dropdown option."""
    with pytest.raises(ValueError, match="invalid_source_name"):
        normalize_source({"name": "Free", "host": "x", "port": 19444})


def test_duplicate_names_are_skipped() -> None:
    """Duplicate names are ignored on load."""
    sources = sources_from_data(
        {
            CONF_SOURCES: [
                {"name": "RPi", "host": "a", "port": 19444},
                {"name": "rpi", "host": "b", "port": 19444},
            ]
        }
    )

    assert len(sources) == 1
    assert sources[0]["host"] == "a"


def test_merge_and_remove_sources() -> None:
    """Sources can be renamed and removed."""
    sources = sources_from_data(
        {CONF_SOURCES: [{"name": "RPi", "host": "a", "port": 19444}]}
    )
    renamed = merge_source(
        sources,
        {
            **sources[0],
            "name": "Salon RPi",
        },
    )

    assert renamed[0]["name"] == "Salon RPi"
    assert renamed[0]["id"] == "rpi"
    assert remove_sources(renamed, {"rpi"}) == []


def test_legacy_invalid_host_is_skipped() -> None:
    """An invalid legacy endpoint is ignored."""
    sources = sources_from_data({CONF_HYPERION: {"host": "http://bad", "port": 19444}})

    assert sources == []
