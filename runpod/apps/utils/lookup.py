"""shared name-or-id resolution for named platform resources."""

from collections.abc import Callable
from typing import Any


def find_by_id_or_name(
    items: list[dict[str, Any]],
    ref: str,
    *,
    noun: str,
    error: Callable[[str], Exception],
) -> dict[str, Any] | None:
    """find the item whose id equals ref, else the unique name match.

    returns None when nothing matches. raises error(message) when a
    name matches more than one item, since the id is then needed to
    disambiguate.
    """
    for item in items:
        if item["id"] == ref:
            return item
    matches = [item for item in items if item.get("name") == ref]
    if len(matches) > 1:
        ids = ", ".join(match["id"] for match in matches)
        raise error(f"multiple {noun} named '{ref}' ({ids}); reference by id")
    return matches[0] if matches else None
