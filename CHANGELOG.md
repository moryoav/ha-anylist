# Changelog

## 0.17.0 - 2027-01-01

- Choose which AnyList category set groups a shopping list on your Home
  Assistant dashboard. The dashboard uses that set's saved assignments and
  category order. Each list keeps its current grouping by default.

Thanks to @jkidd1066 for pointing out AnyList's category sets and suggesting
this feature. [Issue #31](https://github.com/moryoav/ha-anylist/issues/31)

## 0.16.0 - 2026-12-30

- Read a shopping list's favourites with `anylist.get_favourites`. Each one
  includes its name, quantity, notes, and category, so a dashboard or
  automation can offer them as quick adds.
- Treat `null` optional inputs to `anylist.add_item` as omitted so dashboards
  can pass favourite details directly.
- Preserve a favourite's valid saved categories across all category sets when
  it supplies the categories for a new item. A requested store is assigned
  in the same add.
- Read the quantity and exact category that current AnyList apps save on
  favourites. Exclude removed categories and show uncategorized favourites
  without a category.

Special thanks to @t0mmm for suggesting the favourites action and for the
coffee! [Discussion #28](https://github.com/moryoav/ha-anylist/discussions/28)

## 0.15.1 - 2026-12-03

- Fixed the device registration warning on Home Assistant 2026.12 and later.
- Updated the README with Home Assistant Marketplace installation and removal steps.

## 0.15.0 - 2026-11-30

- Return the item's UID and a `created` flag when an automation requests a
  response from `anylist.add_item`. The flag distinguishes a new item from a
  checked item that was reopened.
- Show filter names, assigned stores, and whether a filter includes unassigned
  items or shows all items in the to-do entity's `available_filters` attribute.
- Set or clear product UPCs with `anylist.add_item` and `anylist.update_item`.
  Read saved barcodes in `items_by_category` with leading zeros preserved.

Do you find this integration useful? Please [star it on GitHub](https://github.com/moryoav/ha-anylist) to make it easier for other users to find it.

## 0.14.0 - 2026-11-28

- Assign stores with `anylist.add_item` and `anylist.update_item`. Pass a single
  name or a list from `available_stores`, or pass an empty list to clear the
  assignments. View each item's stores in `items_by_category`.
- Create a store and its matching AnyList filter on the selected shopping list
  with `anylist.create_store`.
- Resume interrupted store creation and store-aware item adds for up to 24
  hours, including across Home Assistant restarts. Confirm saved changes and
  preserve filter edits made in AnyList.

## 0.13.0 - 2026-11-11

- Replace repeated full-account downloads with conditional shopping-list,
  recipe, favourite, and settings requests. Keep the 60-second shopping-list
  polling default and merge incremental changes without losing unchanged data.
- Cache recipes and favourites separately for up to five minutes and reuse
  recipe data between searches and detail reads. Revalidate item changes
  immediately and refresh secondary caches on the next read after
  `anylist.refresh`.
- Honour AnyList's HTTP 429 retry delay across polling, actions, and setup.
  Save cooldowns and coherent snapshots across reloads and restarts, and expose
  request counts and cache status in diagnostics. Keep account state when its
  email changes, retain cooldown checks after unfinished setup or removal, and
  prevent queued actions from starting after their timeout.
- Recover rejected incremental updates with one full fetch of the affected
  resource instead of retaining unusable cursors across polls and restarts.
- Retain timestamps for unnamed lists while skipping them from visible lists,
  so they cannot interrupt syncing or cause repeated full downloads.
- Send recipe ingredients in one shopping-list update, preserving ingredient
  order, quantities and notes without a timeout between individual writes.
- Keep credential-validation snapshots in memory until the integration is
  configured, so abandoning setup leaves no cached list contents on disk.
- Remove the unused full-account download method from the bundled client.
- Log rejected sync responses and recovery attempts so repeated full fetches
  are visible in Home Assistant logs without exposing account contents.
- Stabilize queued-action timeout regression coverage on busy test runners.

## 0.12.0 - 2026-11-02

- Return recipe ingredient headings in place in the `ingredients` of
  `get_recipe`, `get_recipes`, `create_recipe`, and `update_recipe` responses.
  Each entry now includes `is_heading` and AnyList's `id`.
- Accept headings (`is_heading: true`) and `id` in `create_recipe` and
  `update_recipe` ingredients. Supplied IDs are kept; entries without one get a
  new ID, as in the AnyList apps. A heading with a quantity, note, or raw
  ingredient is rejected.
- Fix `update_recipe` turning ingredient headings into plain ingredients when
  the ingredients from `get_recipe` are passed back, and fix `create_recipe`
  and `update_recipe` saving ingredients without AnyList IDs.
- `add_recipe_to_list` no longer adds ingredient headings to the shopping list.
- `search_recipes` with `include_ingredients` no longer matches words in
  ingredient headings.

## 0.11.0 - 2026-10-25

- Add collection names and IDs to recipes returned by `get_recipe`, `get_recipes`,
  and `search_recipes`.
- Add `anylist.get_collections` with collection names, IDs, and recipe IDs,
  including empty collections.
- Add collection ID or unique-name filters to `get_recipes` and `search_recipes`.
- Add `anylist.add_recipe_to_collection` and `anylist.remove_recipe_from_collection`
  with targeted membership changes and confirmation from a fresh AnyList read.
- Document collection test helpers and regression cases for selection, membership
  updates, and failure handling.
- Document an optional AI Task automation for classifying uncategorized shopping
  list items, including AI Task setup, complete YAML, and testing guidance.

## 0.10.0 - 2026-10-22

- Add `anylist.get_categories` with category names, IDs, category set details,
  and optional item counts, including empty categories.
- Expose the category catalog and counts in the `available_categories`
  attribute of each AnyList to-do entity, excluding the catalog from recorder
  history and reusing category set data while counting items.
- Add `anylist.create_category` to create custom categories in a selected set
  and return their IDs after reading them back from AnyList.
- Apply explicitly supplied categories in `anylist.add_item`, including when
  reusing checked items, and support category changes in `anylist.update_item`.
  Reject invalid or ambiguous selections before writing and preserve other
  category sets and unrelated item metadata.
- Read custom category aliases and repeated item assignments using AnyList's
  native format and preserve explicitly cleared learned categories. Thanks to
  [@JoaSel](https://github.com/JoaSel) for suggesting
  category support in [#11](https://github.com/moryoav/ha-anylist/pull/11).

## 0.9.0 - 2026-10-20

- Add `anylist.add_item` and `anylist.update_item` actions with separate quantity
  and notes fields. Target an AnyList to-do entity in automations or scripts.
- Preserve omitted fields, item categories, and checked states during updates.
  Empty strings clear fields, and adding a checked item reuses it.
- Read current AnyList quantity data, including units, while keeping the combined
  description read only in the Home Assistant to-do editor. Thanks to
  [@KyleLichtenberg](https://github.com/KyleLichtenberg) for suggesting
  [#9](https://github.com/moryoav/ha-anylist/issues/9).

## 0.8.2 - 2026-10-20

- Refresh shopping list data immediately after changes so consecutive actions,
  such as adding an item and marking it completed, use the updated list.
- Report failed post-change refreshes instead of returning stale shopping list
  data as if the change had been read back successfully.

## 0.8.1 - 2026-10-19

- Preserve the existing meal plan calendar subscription URL when Home Assistant
  starts or the integration reloads. Enable calendar sharing only when it is
  confirmed disabled.
- Read the calendar ID from its response field so household member IDs cannot
  produce an invalid calendar URL. Thanks to [@doctorkb](https://github.com/doctorkb)
  for reporting [#7](https://github.com/moryoav/ha-anylist/issues/7).

## 0.8.0 - 2026-10-02

- Honour the list's **Insert New Items** setting when Home Assistant adds an
  item, so new items land at the top of lists set to **At Top**, as they do in
  the AnyList app ([#5](https://github.com/moryoav/ha-anylist/issues/5)).
- Add **Item sort order** and **Insert new items** select entities for each
  shopping list. They read and change the same list settings as the AnyList
  app.
- Support reordering items by dragging them in the Home Assistant to-do list,
  on manually sorted lists.
- Fix renaming an item from Home Assistant, which was previously ignored.
- Show items of alphabetically sorted lists in alphabetical order, matching
  the AnyList app.
- Give each shopping list its own device holding the list and its settings.
  Existing todo entities keep their entity IDs and names and move to the new
  list devices. Devices of deselected or deleted lists are removed.

## 0.7.1 - 2026-09-29

- Add automated HACS ZIP releases containing the AnyList integration files at
  the archive root.
- Run HACS and Hassfest checks on main pushes, pull requests targeting main,
  and release workflow calls while keeping the daily HACS check.

## 0.7.0 - 2026-09-22

- Add a configurable polling interval from 60 to 3600 seconds during setup and
  in integration options, keeping the 60-second default. Thanks to
  [@kevdliu](https://github.com/kevdliu) for [PR #4](https://github.com/moryoav/ha-anylist/pull/4).
- Preserve selected shopping lists when changing options while AnyList is
  unavailable, and safely handle invalid saved polling intervals.
- Include the polling interval in diagnostics and update the configuration and
  shopping list synchronization guides.

## 0.6.0 - 2026-09-20

- Add `anylist.search_recipes` with local word matching, Unicode normalization,
  minor typo tolerance, and optional ingredient-name matching.
- Return ranked, compact candidates with exact IDs, match explanations, a
  configurable limit, returned count, and an indicator of omitted candidates.
- Document the search-then-read workflow for conversation agents while keeping
  `get_recipes` and `get_recipe` behavior unchanged.

## 0.5.1 - 2026-09-20

- Add an optional `image_url` to `anylist.update_recipe` to add or replace a
  recipe image using AnyList's image import flow.
- Preserve existing images when `image_url` is omitted, along with recipe
  metadata such as notes, source, rating, and creation date during updates.

## 0.5.0 - 2026-09-20

- Add an optional `image_url` to `anylist.create_recipe`. AnyList downloads and
  stores the image before the recipe is created.
- Return AnyList-hosted image URLs for recipes with uploaded photos.
- Fix recipe deletion by sending the recipe and its recipe data ID in the
  format expected by AnyList.

## 0.4.9 - 2026-09-13

- Add a guide for synchronizing Alexa and AnyList shopping lists with a kitchen
  dashboard card, including complete YAML examples and screenshots.

## 0.4.8 - 2026-09-13

- Fix items assigned to newly created AnyList categories appearing under
  Uncategorized, including completed items, while preserving built-in category
  grouping.

## 0.4.7 - 2026-08-10

- Make manual refresh failures visible to Home Assistant instead of reporting
  stale coordinator data as a successful refresh.
- Mark a todo entity unavailable when its specific AnyList shopping list is
  absent from refreshed data, while keeping valid empty lists available.

## 0.4.6 - 2026-08-02

- Simplify HACS installation instructions now that AnyList is available in the
  default HACS catalog.

## 0.4.5 - 2026-07-06

- Expose AnyList todo items grouped by their native AnyList categories for
  dashboard aisle displays.

## 0.4.4 - 2026-06-21

- Fix the options flow for Home Assistant 2026.6.
- Translate todo mutation and manual refresh failures.
- Expand Home Assistant integration tests above the Gold quality-scale coverage
  threshold.
- Remove unused realtime sync scaffolding; polling remains the supported update
  path.

## 0.4.3 - 2026-06-21

- Document automatic AnyList category reuse for items added from Home Assistant.

## 0.4.2 - 2026-06-21

- Use AnyList's learned per-list item category assignments when adding todo
  items from Home Assistant.
- Send full category assignment metadata with added items so items such as
  `milk` and `cucumbers` land in the same categories as the AnyList app.

## 0.4.1 - 2026-06-21

- Reuse known AnyList categories when Home Assistant adds items through the
  exposed todo entities.
- Include the category match identifier in add-item payloads so AnyList can
  associate the new item with the resolved category.
