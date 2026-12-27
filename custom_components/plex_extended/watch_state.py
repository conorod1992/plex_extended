"""Safe Plex viewing-state mutations."""

from __future__ import annotations

from typing import Any

from .client import (
    PlexExtendedClient,
    PlexExtendedError,
    episode_watch_state,
    positive_rating_key,
)
from .user_context import resolve_user_context

_CASCADE_TYPES = {"show", "season"}


def _played_state(item: Any) -> bool | None:
    """Return a Plex item's played state when the object exposes it."""
    if getattr(item, "type", None) in _CASCADE_TYPES:
        state = episode_watch_state(item)
        if state is None or state == "in_progress":
            return None
        return state == "watched"
    for attribute in ("isWatched", "isPlayed"):
        try:
            if hasattr(item, attribute):
                return bool(getattr(item, attribute))
        except Exception:
            continue
    return None


def _set_watch_state(
    client: PlexExtendedClient,
    criteria: dict[str, Any],
    *,
    watched: bool,
) -> dict[str, Any]:
    """Set one Plex item's watched state in the selected/default user context."""
    rating_key = positive_rating_key(criteria["rating_key"])
    context = resolve_user_context(
        client,
        criteria.get("user"),
        criteria.get("user_id"),
    )
    item = context.server.fetchItem(rating_key)

    method_name = "markWatched" if watched else "markUnwatched"
    method = getattr(item, method_name, None)
    if not callable(method):
        item_type = getattr(item, "type", None) or "unknown"
        raise PlexExtendedError(
            f"Plex item {rating_key} ({item_type}) does not support watched-state changes"
        )

    previous = _played_state(item)
    item_type = getattr(item, "type", None)
    # A show's/season's aggregate watched state is not sufficient to establish
    # the state of every child. Always execute cascading mutations.
    changed = not (item_type not in _CASCADE_TYPES and previous is watched)
    if changed:
        method()

    # Do not repeat a scrobble for a leaf already in the requested state.
    # Verify actual writes against a fresh server object.
    refreshed = context.server.fetchItem(rating_key) if changed else item
    if getattr(refreshed, "type", None) != item_type:
        raise PlexExtendedError("Plex returned a different media type after the update")
    current = _played_state(refreshed)
    if current is None:
        raise PlexExtendedError(
            f"Plex did not return a verifiable watched state for item {rating_key}"
        )
    if current is not watched:
        state = "watched" if watched else "unwatched"
        raise PlexExtendedError(
            f"Plex did not confirm item {rating_key} as {state} after the update"
        )

    item_type = getattr(refreshed, "type", None) or getattr(item, "type", None)
    result: dict[str, Any] = {
        "success": True,
        "changed": changed,
        "operation": "mark_watched" if watched else "mark_unwatched",
        "rating_key": str(rating_key),
        "type": item_type,
        "title": getattr(refreshed, "title", None) or getattr(item, "title", None),
        "previous_watched": previous,
        "watched": current,
        "scope": "item_and_children" if item_type in _CASCADE_TYPES else "item",
    }
    result.update(context.response_fields())
    return {key: value for key, value in result.items() if value is not None}


async def async_mark_watched(
    client: PlexExtendedClient,
    criteria: dict[str, Any],
) -> dict[str, Any]:
    """Mark one Plex item watched for the selected/default user."""
    return await client._async_run(
        _set_watch_state,
        client,
        dict(criteria),
        watched=True,
    )


async def async_mark_unwatched(
    client: PlexExtendedClient,
    criteria: dict[str, Any],
) -> dict[str, Any]:
    """Mark one Plex item unwatched for the selected/default user."""
    return await client._async_run(
        _set_watch_state,
        client,
        dict(criteria),
        watched=False,
    )
