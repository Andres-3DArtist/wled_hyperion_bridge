"""Helpers for configurable realtime sources."""

from __future__ import annotations

import logging
import re
from typing import Any

from .const import (
    CONF_EXTERNAL_HYPERION,
    CONF_HYPERION,
    CONF_SOURCE_ID,
    CONF_SOURCE_NAME,
    CONF_SOURCES,
    RESERVED_SOURCE_IDS,
)
from .hyperion import normalize_hyperion_config

_LOGGER = logging.getLogger(__name__)

MAX_SOURCE_NAME_LENGTH = 64


def _slugify(value: str) -> str:
    """Return a stable lowercase source id."""
    slug = re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")
    return slug[:MAX_SOURCE_NAME_LENGTH] or "source"


def _unique_id(base: str, used_ids: set[str]) -> str:
    """Return a unique source id."""
    candidate = base
    suffix = 2
    while candidate in used_ids or candidate in RESERVED_SOURCE_IDS:
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def normalize_source(
    data: dict[str, Any], used_ids: set[str] | None = None
) -> dict[str, Any]:
    """Validate a source definition and normalize its Hyperion config."""
    used_ids = set(used_ids or ())
    name = str(data.get(CONF_SOURCE_NAME) or data.get("host") or "").strip()
    if not name or len(name) > MAX_SOURCE_NAME_LENGTH:
        raise ValueError("invalid_source_name")
    if name.casefold() == "free":
        raise ValueError("invalid_source_name")

    raw = {
        "host": data.get("host"),
        "port": data.get("port", 19444),
        "token": data.get("token"),
        "all_instances": data.get("all_instances", False),
        "instance": data.get("instance", 0),
    }
    config = normalize_hyperion_config(raw)
    if config is None:
        raise ValueError("invalid_host")

    requested_id = str(data.get(CONF_SOURCE_ID) or "").strip()
    base_id = _slugify(requested_id or name)
    source_id = _unique_id(base_id, used_ids)
    return {
        **config,
        CONF_SOURCE_ID: source_id,
        CONF_SOURCE_NAME: name,
    }


def sources_from_data(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return normalized sources, migrating legacy Hyperion fields."""
    raw_sources = data.get(CONF_SOURCES)
    if isinstance(raw_sources, list):
        sources: list[dict[str, Any]] = []
        used_ids: set[str] = set()
        used_names: set[str] = set()
        for item in raw_sources:
            if not isinstance(item, dict):
                continue
            try:
                source = normalize_source(item, used_ids)
            except ValueError as err:
                _LOGGER.warning("Skipping invalid realtime source %r: %s", item, err)
                continue
            name_key = source[CONF_SOURCE_NAME].casefold()
            if name_key in used_names:
                _LOGGER.warning(
                    "Skipping realtime source with duplicate name %s",
                    source[CONF_SOURCE_NAME],
                )
                continue
            used_ids.add(source[CONF_SOURCE_ID])
            used_names.add(name_key)
            sources.append(source)
        return sources

    sources = []
    used_ids: set[str] = set()
    for key, name, source_id in (
        (CONF_HYPERION, "Hyperion", "hyperion"),
        (CONF_EXTERNAL_HYPERION, "External", "external"),
    ):
        raw = data.get(key)
        if not isinstance(raw, dict) or not raw.get("host"):
            continue
        try:
            source = normalize_source(
                {**raw, CONF_SOURCE_NAME: name, CONF_SOURCE_ID: source_id},
                used_ids,
            )
        except ValueError as err:
            _LOGGER.warning("Skipping invalid legacy %s source: %s", name, err)
            continue
        used_ids.add(source[CONF_SOURCE_ID])
        sources.append(source)
    return sources


def merge_source(
    sources: list[dict[str, Any]], source: dict[str, Any]
) -> list[dict[str, Any]]:
    """Add or replace one source, preserving ids and unique names."""
    current_id = str(source.get(CONF_SOURCE_ID) or "").strip()
    others = [item for item in sources if item.get(CONF_SOURCE_ID) != current_id]
    used_ids = {str(item.get(CONF_SOURCE_ID)) for item in others}
    normalized = normalize_source(source, used_ids)
    name_key = normalized[CONF_SOURCE_NAME].casefold()
    if any(
        str(item.get(CONF_SOURCE_NAME, "")).casefold() == name_key for item in others
    ):
        raise ValueError("duplicate_source_name")
    return [*others, normalized]


def remove_sources(
    sources: list[dict[str, Any]], source_ids: set[str]
) -> list[dict[str, Any]]:
    """Remove sources by id."""
    return [
        source
        for source in sources
        if str(source.get(CONF_SOURCE_ID)) not in source_ids
    ]
