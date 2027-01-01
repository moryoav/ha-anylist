# AnyList for Home Assistant

[![Release][release-badge]][release-url]
[![Marketplace][marketplace-badge]][marketplace-url]
[![License][license-badge]][license-url]

---

## ❤️ Help support this project

If this project is useful to you, you can support my work:

<p>
  <a href="https://ko-fi.com/Y5B124NZ2L"><img src="https://img.shields.io/badge/Support_on_Ko--fi-FF5E5B?style=for-the-badge&amp;logo=kofi&amp;logoColor=white" alt="Support on Ko-fi" height="36"></a>
  &nbsp;
  <a href="https://github.com/sponsors/moryoav"><img src="https://img.shields.io/badge/Sponsor_on_GitHub-EA4AAA?style=for-the-badge&amp;logo=githubsponsors&amp;logoColor=white" alt="Sponsor on GitHub" height="36"></a>
</p>

---

A Home Assistant custom integration for [AnyList](https://www.anylist.com/) shopping lists, recipes, and meal planning.

AnyList is a shared grocery list and meal planning service. This integration brings selected AnyList shopping lists into Home Assistant as todo entities, exposes a meal plan iCalendar URL for the built-in iCal integration, and provides recipe actions for automations and scripts.

## Features

- **Shopping lists** as todo entities: view, add, rename, check off, reorder, and remove items.
- **A device per shopping list** with the list and its settings on one page.
- **List settings** as select entities: item sort order and where new items are inserted.
- **Automatic AnyList categories** when adding known items from Home Assistant.
- **Shopping list change signatures** for automations that need to detect renamed, added, removed, checked, or unchecked items.
- **Meal plan iCalendar URL** as a diagnostic sensor when the option is enabled.
- **Recipe actions** to search recipes, fetch one recipe, create/update/delete recipes, and add recipe ingredients to shopping lists.
- **Polling sync fallback** with a configurable cloud polling interval.

## Installation

### Home Assistant Marketplace

[![Open AnyList in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=moryoav&repository=ha-anylist&category=integration)

AnyList is in the default catalog for the Marketplace, which is built into Home Assistant
2026.11 and later.

1. Select the button above, or go to **Settings** -> **Marketplace**, search for
   **AnyList**, and open the listing for `moryoav/ha-anylist`.
2. Review and accept the Marketplace notice if prompted. Select **Install**, then
   confirm by selecting **Install** again.
3. Sign in to your AnyList account in the setup dialog. If you close it, go to
   **Settings** -> **Devices & services** -> **Add integration** and search for **AnyList**.

### Manual

1. Copy `custom_components/anylist` to `config/custom_components/anylist`.
2. Restart Home Assistant.
3. Add the integration from **Settings** -> **Devices & services** -> **Add integration** -> **AnyList**.

## Configuration

[![Add the AnyList integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=anylist)

The integration is configured through the Home Assistant UI.

Installation parameters:

- **Email**: your AnyList account email address.
- **Password**: your AnyList account password.

Configuration options:

- **Shopping Lists**: choose which AnyList shopping lists should be exposed as Home Assistant todo entities. If no explicit list selection is stored, all lists are exposed.
- **Enable Meal Plan Calendar URL**: creates a diagnostic sensor containing the AnyList meal plan iCalendar URL.
- **Polling Interval**: how often AnyList is polled for changes, from 60 to 3600 seconds (1 minute to 1 hour). Defaults to 60 seconds. Higher values reduce cloud requests but delay changes made by other AnyList clients.

Use **Configure** on the integration entry to change selected lists, meal plan URL exposure, or the polling interval. Use **Reconfigure** to update account credentials.

## Supported Functionality

### Shopping List Devices

Each selected AnyList shopping list is a device named **AnyList** followed by the list name. It holds the list's todo entity and its two setting entities. The list devices are connected through an **AnyList** account device, which also holds the optional meal plan sensor.

When a list is renamed in AnyList, its device is renamed with it. When a list is deselected in the integration options or deleted in AnyList, its device and entities are removed the next time the integration reloads.

### Todo Entities

Each selected AnyList shopping list appears as a todo entity. You can:

- View items on the list, in the list's manual or alphabetical order.
- Add new items.
- Rename items.
- Check off and uncheck items.
- Reorder items by dragging them in the Home Assistant to-do list, on manually sorted lists.
- Remove one or more items.

New items follow the list's **Insert New Items** setting, the same as in the AnyList app: at the top or at the bottom of a manually sorted list. Adding an item that is already on the list as crossed off uncrosses it and leaves it where it is, which is also what the app does.

When Home Assistant adds an item that AnyList already knows how to categorize
for that list, the integration sends the same category assignment metadata used
by the AnyList app, so known grocery items land in their usual categories.

Todo entities expose these state attributes for content-change detection:

- `items_signature`: a SHA256 hash of current item names and completion states.
- `items_signature_raw`: the normalized source string used to build the hash.

The `available_categories` attribute contains every configured category,
including empty categories, with its ID, name, match ID, category set ID and
name, and item counts. It updates with the list's normal refresh. Use
`anylist.get_categories` when an automation needs a fresh catalog or set details.

### Dashboard Category Grouping

For a list with multiple category sets, open the AnyList integration's options
and choose the list under **Configure dashboard grouping for**. Select its
**Dashboard category set** on the next screen. For example, select **Default
Grocery** for your kitchen dashboard while using a store's aisle layout in the
AnyList app. Home Assistant groups
`items_by_category` using the assignments and category order of the chosen set.
**Current grouping** is the default and also applies if the selected set is deleted.

### List Setting Entities

Each shopping list device has two select entities that mirror settings from the AnyList app:

- **Item sort order**: **Manual** or **Alphabetical**.
- **Insert new items**: **At top** or **At bottom**. AnyList only uses this setting on manually sorted lists, so the entity is unavailable while the list is sorted alphabetically.

These settings are stored on the list in AnyList, not in Home Assistant. A change made here shows up in the AnyList apps, and a change made in an app shows up here after the next poll. On a shared list, they change for everyone the list is shared with.

### Meal Plan iCalendar URL Sensor

If the meal plan option is enabled, the integration creates a diagnostic sensor named **Meal plan iCalendar URL**. Use that URL with Home Assistant's built-in [iCal integration](https://www.home-assistant.io/integrations/ical/) to display AnyList meal planning events as a calendar.

Existing calendar subscription URLs are preserved across restarts and reloads.
The integration enables calendar sharing only when it is currently disabled.

### Service Actions

Shopping list and recipe actions are available for automations, scripts, and Node-RED flows:

- `anylist.add_item`
- `anylist.update_item`
- `anylist.create_store`
- `anylist.get_categories`
- `anylist.create_category`
- `anylist.get_favourites`
- `anylist.refresh`
- `anylist.get_recipes`
- `anylist.search_recipes`
- `anylist.get_recipe`
- `anylist.get_collections`
- `anylist.add_recipe_to_collection`
- `anylist.remove_recipe_from_collection`
- `anylist.add_recipe_to_list`
- `anylist.create_recipe`
- `anylist.update_recipe`
- `anylist.delete_recipe`

See [custom_components/anylist/services.yaml](custom_components/anylist/services.yaml) for field descriptions and examples.

### Add or Update Item Quantity and Notes

Use **AnyList: Add item** or **AnyList: Update item** in the visual automation
editor or **Developer tools** -> **Actions**. Select the AnyList to-do entity as
the target. Quantity and notes have separate inputs, so the item name stays
clean for category matching. Quantity accepts text such as `2`, `2 kg`, or
`1 1/2 cups`; notes can contain arbitrary text and multiple lines.

Add an item with quantity and notes:

```yaml
action: anylist.add_item
target:
  entity_id: todo.anylist_groceries
data:
  name: Bread
  quantity: "2"
  notes: Bakery
```

After the action refreshes the list, Home Assistant displays
`Qty: 2 | Bakery` under the item name. This description is generated from the
AnyList fields and remains read only in the normal to-do editor. There is no
special description syntax to enter or parse.

Update only the notes, preserving the quantity, name, category, checked state,
and other item data:

```yaml
action: anylist.update_item
target:
  entity_id: todo.anylist_groceries
data:
  item: Bread
  notes: For Wednesday's dinner
```

`item` accepts an exact, case-sensitive name or the item UID returned by
`todo.get_items`. If names are duplicated, use the UID to select the intended
item. Supply at least one of `quantity`, `notes`, `category`, `category_id`, or
`stores` or `product_upc`. Omit fields you want to keep.
To clear a field, pass an empty string, for example `quantity: ""`. Clearing
quantity does not clear notes, and clearing notes does not clear quantity.

Adding an item reuses a checked item with the same name, ignoring case, and
unchecks it. Supplied fields are applied to that item; omitted fields preserve
its existing quantity or notes. If several checked items have the same name,
the add action reports an ambiguity instead of choosing one. Use the update
action with a UID, and `todo.update_item` to uncheck the selected item if needed.
New items retain the normal category matching and **Insert New Items** behavior.

To capture the exact item affected by `anylist.add_item`, set a response
variable in your automation and target one AnyList to-do entity by its
`entity_id`.

```yaml
action: anylist.add_item
target:
  entity_id: todo.anylist_groceries
data:
  name: Bread
response_variable: added
```

Read `added['todo.anylist_groceries'].uid` for the item's UID. The same entry
has `created: true` for a new line or `created: false` when the action
reopened a checked item. The action confirms that the UID is active before
returning it. The response variable is optional.

#### Retry an Unfinished Add

For an add with a response, Home Assistant keeps the UID of an unfinished
attempt for up to 24 hours. If the action reports that it could not confirm
the add, retry within that window with the same data, entity ID, and response
setting. The retry reports the outcome of the original attempt.

If you lose the response from Home Assistant and cannot tell whether the add
completed, check the list before retrying. Home Assistant clears the pending
record once the add completes. Repeating a completed add can create another
item.

### Create and Assign Stores

In the AnyList mobile app, tap the pencil next to an item on the list, open
**Stores**, then choose **Create a new store**. AnyList creates a filter for that
store automatically. The app's stores and filters feature requires AnyList
Complete. [AnyList's store setup guide](https://help.anylist.com/articles/assign-items-to-stores/)

Use `anylist.create_store` to create a store and its matching filter from Home
Assistant. This example creates **Fish Market** and its **Fish Market Items**
filter. Choose a unique store name on the selected list.

```yaml
action: anylist.create_store
target:
  entity_id: todo.anylist_groceries
data:
  name: Fish Market
```

The action refreshes the list and confirms both records before returning. With
an optional response variable, it returns the store's `id` and `name` under
the target entity ID.

If the action times out or AnyList saves the store without its filter, run the
action again with the same name within 24 hours. The retry works across Home
Assistant reloads, ignores capitalization, and completes the missing records.
It confirms the generated filter, an effective replacement filter, or a filter
whose settings changed after Home Assistant observed it.

In Home Assistant, find the list's store names in the `available_stores`
attribute of its to-do entity under **Developer tools → States**. Items in
`items_by_category` include a `stores` list when they have store assignments.

The `available_filters` attribute lists each filter's `id`, `name`, and
`stores` by name, plus the `includes_unassigned_items` and `shows_all_items`
flags. `shows_all_items` means there is no store restriction. Otherwise,
`includes_unassigned_items` tells you whether unassigned items pass the
filter. These settings update with the list's normal refresh.

Pass a single name or a list of exact names from `available_stores` to
`anylist.add_item` or `anylist.update_item`. Include all the stores you want
assigned to the item. Use `stores: []` to clear its assignments, or omit
`stores` to keep them when updating or reusing a checked item.

If adding a new item reports an error after saving the item, repeat the action
within 24 hours with the same data. The integration uses the saved item to finish
the store assignment.

```yaml
action: anylist.update_item
target:
  entity_id: todo.anylist_groceries
data:
  item: Salmon
  stores: [Fish Market, Costco]
```

### Track Items by Barcode

Use `product_upc` with `anylist.add_item` or `anylist.update_item`. Pass the
barcode as text with digits only. Quote it in YAML to preserve leading zeros.

```yaml
action: anylist.add_item
target:
  entity_id: todo.anylist_groceries
data:
  name: Milk
  product_upc: "001234567890"
```

Capture a scanned barcode as text so its leading zeros are available to the
automation. Template the entire `data` mapping to keep the value as text.

```yaml
action: anylist.add_item
target:
  entity_id: todo.anylist_groceries
data: >-
  {{ {'name': 'Milk', 'product_upc': scanned_upc | string} }}
```

The `items_by_category` attribute exposes `product_upc` on each item that has
a barcode, including checked items. It remains on the same item if you rename
or check it off in AnyList. Omit `product_upc` to preserve the barcode when
updating or reusing a checked item, or pass `product_upc: ""` to clear it.

When adding with a UPC, target one AnyList to-do entity by its `entity_id`.
For recovery after an error or a lost response, follow
[Retry an Unfinished Add](#retry-an-unfinished-add). The same rules apply
when the UPC add runs without a response variable.

### Discover and Choose Categories

`anylist.get_categories` returns all configured categories, including those
without items. The response is keyed by the targeted to-do entity, so one action
can query several lists:

```yaml
action: anylist.get_categories
target:
  entity_id: todo.anylist_groceries
data:
  include_counts: true
response_variable: catalog
```

For `catalog['todo.anylist_groceries']`, the response includes:

- `list_id`: the AnyList list ID.
- `category_names`: category names in their configured order.
- `categories`: objects with `id`, `name`, `match_id`, `category_set_id`, and
  `category_set_name`.
- `category_sets`: objects with `id`, `name`, and `default_category_id`, including
  sets with no categories.

With `include_counts: true`, each category also includes `needs_action_count`,
`completed_count`, and `total_count`. Counts include all list items and are
calculated separately for each category set, using its default category for
items without a valid assignment. Adding the counts across different sets can
count an item more than once. The entity's `available_categories` attribute
always includes these counts.
The catalog attribute is available to live templates and automations and is
excluded from recorder history to avoid storing it on every state change.

An optional `category_set_id` filters the action to one exact set. Names and
match IDs can repeat across sets, so the unfiltered `category_names` array can
contain duplicates. IDs are returned for selecting the intended category
without relying on its display name.

Use `category` on `anylist.add_item` to explicitly choose an existing category:

```yaml
action: anylist.add_item
target:
  entity_id: todo.anylist_groceries
data:
  name: New scanner product
  quantity: "2"
  category: Dairy
```

Category names and match IDs ignore case and extra whitespace. A matching name
takes priority over a match ID. To disambiguate categories, supply
`category_set_id`, or use `category_id` instead of `category`. These IDs are
exact values from `get_categories`.

On add, an explicitly supplied category overrides previous categorization from
learned rules, existing items, or linked favourites. Reusing a checked item
applies the requested category before unchecking the same item. Assignments in
other category sets and omitted quantity or notes stay unchanged. If category
is omitted, the existing automatic categorization and reuse behavior is retained.
Unknown, blank, or ambiguous selections reject the action before creating,
changing, or unchecking an item. Adding an item never creates a category.

Use `anylist.update_item` for an explicit category change:

```yaml
action: anylist.update_item
target:
  entity_id: todo.anylist_groceries
data:
  item: item_uid_from_todo_get_items
  category_id: category_id_from_get_categories
  category_set_id: category_set_id_from_get_categories
```

An explicit update changes only that category set's assignment and any supplied
quantity or notes. It preserves assignments in other sets, the checked state,
name, photos, barcode, and other item data. Unknown, blank, or ambiguous category
selections reject the action before any supplied fields are changed. To move an
item to a set's default category, select that category explicitly. Omitting both
category selectors preserves all existing assignments.

### Create Categories

Use `anylist.create_category` to create a custom category. Choose the category
set explicitly if the list has multiple sets. A list with one set can omit
`category_set_id`.

```yaml
action: anylist.create_category
target:
  entity_id: todo.anylist_groceries
data:
  name: Household supplies
  category_set_id: category_set_id_from_get_categories
response_variable: created
```

The optional response is keyed by the targeted entity and contains `id`, `name`,
`match_id`, `category_set_id`, and `category_set_name`, read back from AnyList.
For example, `created['todo.anylist_groceries']['id']` is the new category ID
for a following add or update action. The category appears at the end of that
set's category order and in `available_categories` after the immediate refresh.

Blank names and duplicate names within the selected set are rejected, ignoring
case and extra whitespace. The same name is allowed in different sets. Creating
a category leaves existing items and the set's default category unchanged.

### Read Favourites

`anylist.get_favourites` returns the favourites saved for a shopping list, for
example to build quick add buttons on a dashboard:

```yaml
action: anylist.get_favourites
target:
  entity_id: todo.anylist_groceries
response_variable: saved
```

`saved['todo.anylist_groceries']` contains the `list_id` and a `favourites`
list. Each favourite has an `id`, `name`, `quantity`, `notes`, and `category`.
Values that are not set in AnyList are `null`. `category` is also `null` when
the list no longer has that category.

Dashboard cards cannot read an action response directly. A
[trigger-based template sensor](https://www.home-assistant.io/integrations/template/)
can keep the favourites in an attribute:

```yaml
template:
  - triggers:
      - trigger: homeassistant
        event: start
      - trigger: time_pattern
        minutes: /5
    actions:
      - action: anylist.get_favourites
        target:
          entity_id: todo.anylist_groceries
        response_variable: saved
    sensor:
      - name: Grocery favourites
        state: "{{ saved['todo.anylist_groceries'].favourites | count }}"
        attributes:
          favourites: "{{ saved['todo.anylist_groceries'].favourites }}"
```

To add a favourite to the list, pass its name, quantity, and notes to
`anylist.add_item`. The action treats `null` in optional fields as omitted,
so an unset quantity or note on the favourite preserves that field if a
checked item is reopened. An empty string clears the field.

A favourite's saved categories are a fallback for new items across the list's
category sets. Learned rules and existing list items take precedence. A
reopened item keeps its category by default. Pass `category_id` from
`anylist.get_categories` to choose a specific category.

Changes to favourites in AnyList can take up to five minutes to appear. Call
`anylist.refresh` first when you need them sooner.

## Data Updates

The integration uses Home Assistant's `DataUpdateCoordinator` and polls shopping lists every 60 seconds by default. Set **Polling Interval** in the integration options to change this interval. List requests send the last received item and metadata timestamps, so unchanged lists return HTTP 304 and changed lists do not require downloading recipes or other account data.

Favourites and legacy list settings use separate conditional caches with a five-minute refresh interval. Recipes and collections load when requested and share a five-minute cache, including between a recipe search and a detail read. Mutations invalidate the affected cache; shopping-list actions wait for immediate conditional readback before returning. `anylist.refresh` also makes the next read of each loaded secondary cache revalidate it with AnyList.

If AnyList responds with HTTP 429, the integration pauses account requests for the server's retry delay. Actions fail visibly during that pause. Changing the polling interval or reloading Home Assistant does not bypass it. Saved snapshots and their timestamps are stored together in Home Assistant's private storage, without authentication tokens. Removing the integration clears cached account contents while retaining any unexpired cooldown.

See the [conditional synchronization protocol](docs/conditional-sync.md) for request formats, cache behavior, and diagnostics.

If AnyList is unavailable, entities are marked unavailable through the coordinator until the next successful refresh.

## Alexa Shopping List and Dashboard Sync

See the [Alexa, AnyList, and dashboard synchronization guide](docs/shopping-list-sync.md)
for a complete shopping list sync automation, a category-based kitchen dashboard
card, screenshots, and setup instructions.

## AI Category Automation

I use an [AI Task category automation](docs/ai-category-automation.md) to classify
unchecked, uncategorized items and reuse or create categories. The guide includes
the dedicated AI Task setup, complete automation YAML, and testing instructions.

## Examples

Trigger an automation whenever the actual contents of a shopping list change:

```yaml
trigger:
  - platform: state
    entity_id: todo.groceries
    attribute: items_signature
```

Add a recipe's ingredients to a shopping list:

```yaml
action: anylist.add_recipe_to_list
data:
  recipe_name: Weeknight Pasta
  list_name: Groceries
  scale_factor: 2
```

Create a recipe with an image:

```yaml
action: anylist.create_recipe
data:
  name: Tomato Soup
  ingredients:
    - name: Tomatoes
      quantity: 500 g
    - name: Water
      quantity: 250 ml
  preparation_steps:
    - Simmer the tomatoes and water until soft.
    - Blend until smooth.
  image_url: "https://example.com/tomato-soup.jpg"
response_variable: created_recipe
```

Replace the example image URL with a publicly accessible HTTP or HTTPS URL
pointing directly to an image. AnyList downloads and stores the image, so local
Home Assistant URLs and images requiring a login will not work. The action waits
for the image to become available before creating the recipe; if importing the
image fails, the action reports an error and does not create the recipe.
`image_url` is optional. The response includes the
stored image URL in `created_recipe.recipe.photo_urls`.

To add or replace an image on an existing recipe, use `anylist.update_recipe`:

```yaml
action: anylist.update_recipe
data:
  recipe_name: Tomato Soup
  name: Tomato Soup
  ingredients:
    - name: Tomatoes
      quantity: 500 g
    - name: Water
      quantity: 250 ml
  preparation_steps:
    - Simmer the tomatoes and water until soft.
    - Blend until smooth.
  image_url: "https://example.com/tomato-soup.jpg"
response_variable: updated_recipe
```

Provide either `recipe_id` or the exact current `recipe_name`. The action still
requires the complete replacement `name`, `ingredients`, and `preparation_steps`.
To keep the recipe's ingredient headings and AnyList IDs, pass back the
`ingredients` returned by `get_recipe` unchanged; see
[Ingredient headings](#ingredient-headings).
Omitting `image_url` keeps the existing image. Providing it adds an image to a
recipe without one, or replaces its existing image. Other metadata, including
notes, source, rating, and creation date, is preserved. If importing the image
fails, the recipe is not updated.

### Ingredient headings

AnyList recipes can group ingredients under headings, such as **For the sauce**.
Recipe responses keep headings in place in `ingredients`, in the order the
AnyList apps show them. Every entry includes `is_heading` and AnyList's `id`
for the entry, which is `null` if AnyList stored none (IDs below are
illustrative):

```yaml
ingredients:
  - name: For the sauce
    quantity: null
    note: null
    raw_ingredient: null
    is_heading: true
    id: heading_123
  - name: Tomatoes
    quantity: 500 g
    note: null
    raw_ingredient: 500 g tomatoes
    is_heading: false
    id: ingredient_123
```

To use only the ingredients in a template, filter out the headings. For a
`get_recipe` response stored in `selected_recipe`:

```jinja
{{ selected_recipe.recipe.ingredients | rejectattr('is_heading') | map(attribute='name') | list }}
```

`create_recipe` and `update_recipe` accept the same entries. Set
`is_heading: true` to add a heading; it groups the ingredients that follow it.
A heading takes only a `name` and, optionally, an `id`. A heading with a
`quantity`, `note`, or `raw_ingredient` is rejected.

```yaml
action: anylist.create_recipe
data:
  name: Pasta al Pomodoro
  ingredients:
    - name: For the sauce
      is_heading: true
    - name: Tomatoes
      quantity: 500 g
    - name: Garlic
      quantity: 2 cloves
      note: minced
    - name: Topping
      is_heading: true
    - name: Basil
  preparation_steps:
    - Simmer the tomatoes and garlic.
    - Top with basil.
```

`update_recipe` replaces the whole list, so include every heading to keep.
Passing back the `ingredients` from `get_recipe` keeps each entry's heading
flag and AnyList ID. Entries without an `id` get a new one, as in the AnyList
apps. If the same `id` appears more than once, the later entries get new IDs.

`add_recipe_to_list` adds only ingredients, never headings, like the AnyList
apps. `search_recipes` with `include_ingredients` matches ingredient names, not
heading text.

### Search recipes, then read the selected recipe

Use `anylist.search_recipes` to find compact candidates for a conversation agent:

```yaml
action: anylist.search_recipes
data:
  query: pink horseradish salmon
  limit: 15
  include_ingredients: false
response_variable: recipe_candidates
```

`query` is required and must contain at least one letter or number. `limit` is
a whole number from 1 to 50, defaulting to 15. `include_ingredients` defaults to
`false`; enabling it searches ingredient names with less weight than titles.
With multiple loaded AnyList accounts, supply `config_entry_id` using the same
config entry ID field as the other recipe actions, and use that entry for the
subsequent read.

Matching runs locally after the integration retrieves recipes through its
existing AnyList client. It needs no LLM or external search service. It normalizes
Unicode, capitalization, accents, punctuation and whitespace, and matches distinct
words in any order. Extra title words do not reduce relevance: the query above
matches **Pink Horseradish & Dill Salmon**. Minor typos in words of at least four
characters allow one insertion, deletion, substitution or adjacent transposition.

Exact normalized titles rank first, followed by titles containing all query words,
then partial and typo matches. Title matches carry more weight than ingredient
matches. Candidates must match at least half the distinct query words, so unrelated
recipes are excluded rather than added to fill the limit. This is word matching;
synonyms and broader culinary meaning are left to the conversation agent.

The response has this shape (the ID below is illustrative; real results preserve
the exact AnyList recipe ID):

```yaml
recipes:
  - id: recipe_123
    name: Pink Horseradish & Dill Salmon
    score: 90.0
    match_explanation: All query words in title
    collections:
      - id: collection_123
        name: Weeknight dinners
count: 1
has_more: false
```

`count` is the number returned. `has_more` is true only when additional matching
candidates were omitted by the limit. Search never returns ingredient lists or
preparation instructions. Scores express ranking relevance, **not calibrated
confidence**: exact normalized titles score 100, all-word title matches score 90,
and partial/typo results score below 80. Ties sort by normalized title and then
exact recipe ID, so duplicate or ambiguous titles remain separate candidates.

The conversation agent should use context to select a candidate, or ask the user
to clarify ambiguous matches before editing. It should then call
`anylist.get_recipe` with that candidate's `id` as `recipe_id` to read full details:

```yaml
action: anylist.get_recipe
data:
  recipe_id: recipe_123 # Use the exact ID selected from the search response.
response_variable: selected_recipe
```

Ingredients and preparation steps are included by default by `get_recipe`.
Search does not select or edit a recipe automatically. Avoid automatically taking
the first candidate for an edit when the user's intent is ambiguous.

### List recipes with a substring filter

`anylist.get_recipes` retains its case-insensitive substring behavior and response
format. `anylist.get_recipe` still accepts an exact ID or exact name. For example,
fetch recipes whose names contain `pasta`:

```yaml
action: anylist.get_recipes
data:
  query: pasta
  include_ingredients: true
  include_steps: false
response_variable: anylist_recipes
```

### Find and manage recipe collections

`get_recipe`, `get_recipes`, and `search_recipes` include a `collections` array
on every returned recipe. Each entry contains the collection's exact `id` and
`name`. Recipes can belong to multiple collections, and recipes outside all
collections return an empty array. Search results remain compact and do not
include ingredients or preparation steps.

List all user collections, including empty ones, and their recipe IDs:

```yaml
action: anylist.get_collections
response_variable: recipe_collections
```

The response has this shape (IDs are illustrative):

```yaml
collections:
  - id: cocktails_123
    name: Cocktails
    recipe_ids:
      - recipe_123
      - recipe_456
  - id: holiday_123
    name: Thanksgiving
    recipe_ids: []
```

The system **All Recipes** view is excluded. Collections retain their order in
AnyList. No recipe names or ingredients are used to infer membership.

Both `get_recipes` and `search_recipes` accept an optional `collection_id` or
`collection_name`. IDs match exactly. Names ignore case, Unicode width differences,
and extra whitespace, but must identify one collection. A missing or ambiguous
collection reports an error; use an ID from `get_collections` to disambiguate.
Omit both fields to search or list recipes across all collections.

List everything in a collection without a text query:

```yaml
action: anylist.get_recipes
data:
  collection_name: Cocktails
  include_ingredients: false
response_variable: cocktails
```

Search within a collection:

```yaml
action: anylist.search_recipes
data:
  query: martini
  collection_name: Cocktails
  limit: 15
response_variable: cocktail_candidates
```

`search_recipes` still requires a text query. Collection filtering happens before
matching, ranking, and limiting, so other collections cannot crowd out candidates.
Use `get_recipes` to list an entire collection. A known empty collection returns
an empty recipe array.

Add an existing recipe to a collection:

```yaml
action: anylist.add_recipe_to_collection
data:
  recipe_id: recipe_123
  collection_id: cocktails_123
response_variable: updated_collection
```

Use `anylist.remove_recipe_from_collection` with the same fields to remove that
membership. Both actions require an exact recipe ID and accept either a collection
ID or a unique collection name. They preserve the recipe, other memberships, and
collection settings. An already satisfied membership makes no change. After a
change, the action reads AnyList again to confirm the membership before returning
the updated `collection` with `id`, `name`, and `recipe_ids`. If confirmation fails,
check `get_collections` before retrying.

All these actions accept `config_entry_id` when multiple accounts are configured.
Collection membership actions organize existing recipes. Use `create_recipe` to
create a recipe, or `add_recipe_to_list` to add its ingredients to a shopping list.
Recipe tags are not exposed by the AnyList web-client protocol inspected for this
feature, so tag fields and filters are unavailable.

## Known Limitations

- This is an unofficial integration and AnyList does not publish a public API.
- The local client implements only the AnyList API subset needed by this integration.
- Realtime websocket sync is intentionally disabled; polling is the reliable update path.
- The integration supports AnyList cloud accounts, not local devices.
- Recipe import from external websites is not implemented.
- Items can be reordered by dragging them in the Home Assistant to-do list, but not from automations: Home Assistant has no action for moving a to-do item.
- Item notes and quantities can be changed through `anylist.add_item` and
  `anylist.update_item`. Their combined description remains read only in the
  Home Assistant to-do editor.
- Meal plan calendar support exposes the iCalendar URL; calendar entities are provided by Home Assistant's iCal integration.

## Troubleshooting

### Authentication Fails

Confirm that the email and password work in the official AnyList app or website. If credentials changed, use **Reconfigure** on the integration entry.

### Lists Do Not Update Immediately

The integration polls AnyList every 60 seconds by default. Local mutations request a refresh immediately, but changes made in another AnyList client may take up to one polling interval to appear.

### Missing Shopping List

Open the integration options and confirm that the list is selected. If the list was created after setup, reload the integration or revisit options after the next refresh.

### Meal Plan Sensor Is Missing

Enable **Meal Plan Calendar URL** in the integration options and reload the integration. AnyList may require a paid feature tier for meal planning calendar export.

## Removal

For a Marketplace installation, open **Settings** -> **Marketplace** -> **Installed**
and select **AnyList**. Open the three-dot menu and select **Uninstall**. Confirm the
removal, or choose **Delete and uninstall** if AnyList is still configured. Restart Home
Assistant if prompted.

For a manual installation:

1. In Home Assistant, go to **Settings** -> **Devices & services**.
2. Open the **AnyList** integration entry and delete it.
3. Remove `custom_components/anylist`.
4. Restart Home Assistant.

## Requirements

This integration includes a local pure-Python AnyList client. No external AnyList client package or Rust extension is required.

## Security And Privacy

The integration stores AnyList credentials in the Home Assistant config entry store, as is typical for UI-configured integrations. Diagnostics redact credentials, tokens, and private URLs.

## Acknowledgments

The local client follows the protobuf-over-multipart AnyList API shape documented by the excellent [anylist_rs](https://github.com/phildenhoff/anylist_rs) project by [@phildenhoff](https://github.com/phildenhoff).

## Disclaimer

This project is unofficial and is not affiliated with or endorsed by AnyList or Purple Cover, Inc. Use it at your own risk and in accordance with AnyList's terms of service.

## License

MIT

[marketplace-badge]: https://img.shields.io/badge/Marketplace-41BDF5.svg?style=flat-square
[marketplace-url]: #home-assistant-marketplace
[release-badge]: https://img.shields.io/github/v/release/moryoav/ha-anylist?style=flat-square
[release-url]: https://github.com/moryoav/ha-anylist/releases/latest
[license-badge]: https://img.shields.io/github/license/moryoav/ha-anylist?style=flat-square
[license-url]: LICENSE
