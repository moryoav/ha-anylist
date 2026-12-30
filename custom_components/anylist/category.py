"""Category resolution helpers for AnyList shopping list items."""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .client import FavouriteItem, ItemCategoryAssignment, ShoppingList

_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class CategoryResolution:
    """Resolved category data for an item."""

    category: str
    category_assignment: Any | None = None


def normalize_item_name(name: str | None) -> str:
    """Normalize an AnyList name for comparison."""
    if name is None:
        return ""
    return _WHITESPACE_RE.sub(" ", str(name).strip()).casefold()


def resolve_category_for_item(
    item_name: str | None,
    list_id: str,
    shopping_lists: Iterable[Any],
    favourites: Iterable[Any],
) -> CategoryResolution | None:
    """Resolve a known category for an item on a shopping list."""
    normalized_name = normalize_item_name(item_name)
    if not normalized_name:
        return None

    shopping_list = next(
        (value for value in shopping_lists if getattr(value, "id", None) == list_id),
        None,
    )
    if shopping_list is not None:
        found, resolution = _resolve_from_assignments(normalized_name, shopping_list)
        if found:
            return resolution

        found, resolution = _resolve_from_items(
            normalized_name, getattr(shopping_list, "items", [])
        )
        if found:
            return resolution

    return _resolve_from_favourites(normalized_name, list_id, shopping_list, favourites)


def favourite_category_assignment(
    shopping_list: ShoppingList, item: FavouriteItem
) -> ItemCategoryAssignment | None:
    """Resolve the first saved assignment that matches the list's category catalog."""
    for assignment in item.category_assignments:
        if not assignment.category_id or assignment.list_id not in (None, shopping_list.id):
            continue
        for category in shopping_list.categories:
            if (
                category.list_id == shopping_list.id
                and category.category_group_id == assignment.category_group_id
                and category.id == assignment.category_id
            ):
                return replace(
                    assignment,
                    category_name=category.name,
                    category_match_id=category.match_id,
                )
    return None


def _resolve_from_assignments(
    normalized_name: str, shopping_list: Any
) -> tuple[bool, CategoryResolution | None]:
    """Resolve a category from AnyList's learned item assignment table."""
    matches: dict[str, CategoryResolution] = {}
    for assignment in getattr(shopping_list, "category_assignments", []):
        if normalize_item_name(getattr(assignment, "item_name", None)) != normalized_name:
            continue

        # An empty ID is an explicit clear, not a missing learned rule.
        # Do not restore an older category from an item or a favourite.
        if getattr(assignment, "category_id", None) == "":
            return True, None

        category = getattr(assignment, "category_match_id", None)
        if category is None:
            category = getattr(assignment, "category_name", None)
        if category is None:
            continue

        category = str(category).strip()
        if category:
            matches.setdefault(
                category.casefold(),
                CategoryResolution(category, assignment),
            )
    return _resolve_matches(matches.values())


def _resolve_from_favourites(
    normalized_name: str,
    list_id: str,
    shopping_list: ShoppingList | None,
    favourites: Iterable[Any],
) -> CategoryResolution | None:
    """Resolve a category from favourites linked to the target shopping list."""
    matches: dict[str | tuple[str, str], CategoryResolution] = {}
    for favourite_list in favourites:
        if getattr(favourite_list, "shopping_list_id", None) != list_id:
            continue
        for item in getattr(favourite_list, "items", []):
            if normalize_item_name(getattr(item, "name", None)) != normalized_name:
                continue
            if getattr(item, "category_assignments", ()):
                assignment = (
                    favourite_category_assignment(shopping_list, item)
                    if shopping_list is not None
                    else None
                )
                if assignment is not None:
                    matches.setdefault(
                        (assignment.category_group_id, assignment.category_id),
                        CategoryResolution(
                            assignment.category_match_id or "other", assignment
                        ),
                    )
                continue
            category = str(getattr(item, "category", None) or "").strip()
            if category:
                matches.setdefault(category.casefold(), CategoryResolution(category))
    return _resolve_matches(matches.values())[1]


def _resolve_from_items(
    normalized_name: str,
    items: Iterable[Any],
) -> tuple[bool, CategoryResolution | None]:
    """Resolve a category from a collection of AnyList items."""
    matches: dict[str, CategoryResolution] = {}
    for item in items:
        if normalize_item_name(getattr(item, "name", None)) != normalized_name:
            continue

        category = getattr(item, "category", None)
        if category is None:
            continue

        category = str(category).strip()
        if category:
            matches.setdefault(
                category.casefold(),
                CategoryResolution(category, getattr(item, "category_assignment", None)),
            )
    return _resolve_matches(matches.values())


def _resolve_matches(
    matches: Collection[CategoryResolution],
) -> tuple[bool, CategoryResolution | None]:
    """Return the only category match, or None for no/conflicting matches."""
    if not matches:
        return False, None
    if len(matches) == 1:
        return True, next(iter(matches))
    return True, None
