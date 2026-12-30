"""Category resolution helpers for AnyList shopping list items."""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .client import FavouriteItem, ItemCategoryAssignment, ListCategory, ShoppingList

_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class CategoryResolution:
    """Resolved category data for an item."""

    category: str
    category_assignments: tuple[ItemCategoryAssignment, ...] = ()

    @property
    def category_assignment(self) -> ItemCategoryAssignment | None:
        """Return the primary assignment used for the legacy category match ID."""
        return self.category_assignments[0] if self.category_assignments else None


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


def legacy_category_matches(
    category: str | None, categories: Collection[ListCategory]
) -> list[ListCategory]:
    """Find matching categories for a legacy value, which may span several sets."""
    value = str(category or "").strip()
    if not value or value == "other":
        return []
    for attribute in ("id", "match_id", "name"):
        matches = [
            candidate
            for candidate in categories
            if getattr(candidate, attribute, None) == value
        ]
        if matches:
            return matches
    return []


def favourite_category_name(
    shopping_list: ShoppingList | None, item: FavouriteItem
) -> str | None:
    """Return the display name of the favourite's saved category."""
    if shopping_list is None:
        return None
    catalog = _favourite_category_catalog(shopping_list)
    if item.category_assignments:
        assignments = _favourite_assignments(item, shopping_list.id, catalog)
        return assignments[0].category_name if assignments else None
    matches = legacy_category_matches(item.category, catalog.values())
    return (matches[0].name or None) if matches else None


def _favourite_category_catalog(
    shopping_list: ShoppingList,
) -> dict[tuple[str, str], ListCategory]:
    """Index current categories for the target shopping list by set and ID."""
    return {
        (category.category_group_id, category.id): category
        for category in getattr(shopping_list, "categories", ())
        if category.list_id == shopping_list.id and category.category_group_id and category.id
    }


def _favourite_assignments(
    item: FavouriteItem,
    list_id: str,
    catalog: dict[tuple[str, str], ListCategory],
) -> tuple[ItemCategoryAssignment, ...]:
    """Resolve the last saved assignment in each set against the current catalog."""
    by_set = {
        assignment.category_group_id: assignment
        for assignment in item.category_assignments
        if assignment.list_id in (None, list_id)
    }
    assignments = []
    for set_id, assignment in by_set.items():
        category = catalog.get((set_id, assignment.category_id))
        if category is not None:
            assignments.append(
                replace(
                    assignment,
                    category_name=category.name,
                    category_match_id=category.match_id,
                )
            )
    return tuple(assignments)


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
                CategoryResolution(category, (assignment,)),
            )
    return _resolve_matches(matches.values())


def _resolve_from_favourites(
    normalized_name: str,
    list_id: str,
    shopping_list: ShoppingList | None,
    favourites: Iterable[Any],
) -> CategoryResolution | None:
    """Resolve a category from favourites linked to the target shopping list."""
    if shopping_list is None:
        return None
    catalog = _favourite_category_catalog(shopping_list)
    exact_by_set: dict[str, dict[str, ItemCategoryAssignment]] = {}
    legacy_matches: dict[frozenset[tuple[str, str]], str] = {}
    for favourite_list in favourites:
        if getattr(favourite_list, "shopping_list_id", None) != list_id:
            continue
        for item in getattr(favourite_list, "items", []):
            if normalize_item_name(getattr(item, "name", None)) != normalized_name:
                continue
            if getattr(item, "category_assignments", ()):
                for assignment in _favourite_assignments(item, list_id, catalog):
                    by_category = exact_by_set.setdefault(assignment.category_group_id, {})
                    by_category.setdefault(assignment.category_id, assignment)
                continue
            legacy = str(getattr(item, "category", None) or "").strip()
            if candidates := legacy_category_matches(legacy, catalog.values()):
                legacy_matches.setdefault(
                    frozenset((category.category_group_id, category.id) for category in candidates),
                    legacy,
                )

    if not exact_by_set:
        if len(legacy_matches) == 1:
            return CategoryResolution(next(iter(legacy_matches.values())))
        return None

    # A legacy alias that matches more than one category cannot identify a
    # conflicting assignment in a particular set.
    legacy_ids_by_set: dict[str, set[str]] = {}
    for category_keys in legacy_matches:
        if len(category_keys) == 1:
            set_id, category_id = next(iter(category_keys))
            legacy_ids_by_set.setdefault(set_id, set()).add(category_id)

    assignments = []
    for set_id, exact in exact_by_set.items():
        legacy_ids = legacy_ids_by_set.get(set_id, set())
        if len(exact) == 1 and legacy_ids.issubset(exact):
            assignments.append(next(iter(exact.values())))
    if not assignments:
        return None
    return CategoryResolution(assignments[0].category_match_id or "other", tuple(assignments))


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
            assignment = getattr(item, "category_assignment", None)
            matches.setdefault(
                category.casefold(),
                CategoryResolution(category, (assignment,) if assignment is not None else ()),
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
