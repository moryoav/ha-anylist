"""Verify item actions use the field-specific AnyList web-client protocol."""

from __future__ import annotations

import pytest

from custom_components.anylist import client as api


def _client() -> api.AnyListClient:
    """Build a client without making authenticated network requests."""
    return api.AnyListClient(
        access_token="access",
        refresh_token="refresh",
        user_id="user-1",
        is_premium_user=True,
        client_identifier="client-1",
    )


@pytest.mark.parametrize("quantity", ["2", "2 kg", "1 1/2 cups", "a few", ""])
def test_quantity_message_round_trip(quantity: str) -> None:
    """Read v2 raw quantities verbatim, including an explicit cleared value."""
    item = api._pb_list_item(
        item_id="item-1",
        list_id="list-1",
        name="Bread",
        user_id="user-1",
        checked=True,
        quantity=quantity,
    )
    assert api._parse_list_item(item).quantity == quantity
    fields = api._parse_fields(item)
    quantity_fields = api._parse_fields(api._first_value(fields, 21))
    assert api._first_string(quantity_fields, 3) == quantity


def test_quantity_read_prefers_modern_field() -> None:
    """Prefer current quantity data, even when the legacy field is stale."""
    legacy = api._field_string(18, "stale")
    assert api._parse_item_quantity(api._parse_fields(legacy)) == "stale"
    modern = api._field_message(21, api._field_string(3, "3 cups"))
    assert api._parse_item_quantity(api._parse_fields(legacy + modern)) == "3 cups"
    cleared = api._field_message(21, b"")
    assert api._parse_item_quantity(api._parse_fields(legacy + cleared)) is None
    structured = api._field_message(
        21,
        api._field_string(1, "2") + api._field_string(2, "kg"),
    )
    assert api._parse_item_quantity(api._parse_fields(structured)) == "2 kg"


@pytest.mark.parametrize("quantity,notes", [("2 kg", None), (None, "Bakery"), ("", "")])
def test_updates_only_send_requested_fields(
    quantity: str | None, notes: str | None
) -> None:
    """Keep all unrelated item metadata out of quantity/notes update payloads."""
    client = _client()
    requests = []
    client.post = lambda endpoint, data: requests.append((endpoint, data))
    client.update_item_details("list-1", "item-1", quantity, notes, "Original")
    assert len(requests) == 1
    assert requests[0][0] == "data/shopping-lists/update"
    operations = api._all_values(api._parse_fields(requests[0][1]), 1)
    assert len(operations) == int(quantity is not None) + int(notes is not None)
    for raw in operations:
        operation = api._parse_fields(raw)
        metadata = api._parse_fields(api._first_value(operation, 1))
        handler = api._first_string(metadata, 2)
        assert api._first_string(operation, 2) == "list-1"
        assert api._first_string(operation, 3) == "item-1"
        if handler == "set-list-item-quantity-v2":
            item = api._parse_fields(api._first_value(operation, 6))
            assert set(item) == {1, 3, 18, 21}
            assert api._parse_item_quantity(item) == quantity
        else:
            assert handler == "set-list-item-details"
            assert api._first_string(operation, 4) == notes
            assert api._first_string(operation, 5) == "Original"
            assert 6 not in operation


def test_omitted_fields_do_not_send_updates() -> None:
    """Leave both fields untouched when a client caller omits them."""
    client = _client()
    requests = []
    client.post = lambda *args: requests.append(args)
    client.update_item_details("list-1", "item-1")
    assert requests == []


def test_add_item_sends_store_ids_on_the_new_item() -> None:
    """Send memberships in repeated field 16 alongside the category and notes."""
    client = _client()
    posts = []
    client.post = lambda endpoint, payload: posts.append((endpoint, payload))
    category = api.ListCategory("dairy", "list-1", "main", "Dairy", "dairy")
    new_item = client.add_item_to_category(
        "list-1", "Milk", category, details="Whole milk", store_ids=["costco", "market"],
        item_id="original-item", product_upc="001234567890",
    )
    [(endpoint, body)] = posts
    assert endpoint == "data/shopping-lists/update"
    operation = api._parse_fields(api._first_value(api._parse_fields(body), 1))
    assert api._first_string(api._parse_fields(api._first_value(operation, 1)), 2) == (
        "add-shopping-list-item"
    )
    item = api._first_value(operation, 6)
    assert api._all_values(api._parse_fields(item), 16) == [b"costco", b"market"]
    assert api._first_string(api._parse_fields(item), 30) == "001234567890"
    parsed = api._parse_list_item(item)
    assert (parsed.id, parsed.details, parsed.store_ids) == (
        "original-item", "Whole milk", ["costco", "market"]
    )
    assert parsed.category_assignment.category_id == "dairy"
    assert (new_item.id, new_item.store_ids) == (parsed.id, parsed.store_ids)
    assert new_item.product_upc == parsed.product_upc == "001234567890"


@pytest.mark.parametrize("with_category", [False, True])
@pytest.mark.parametrize(
    ("original", "requested", "changes"),
    [
        (None, "001234567890", True),
        ("0123", "", True),
        ("0123", "0123", False),
        (None, "", False),
    ],
)
def test_upc_updates_use_the_dedicated_operation(
    with_category: bool, original: str | None, requested: str, changes: bool,
) -> None:
    """Send the current and requested UPC separately from other item fields."""
    client = _client()
    raw_item = api._field_string(1, "item-1") + api._field_string(30, original)
    client._find_raw_list_item = lambda *_: raw_item
    posts = []
    client.post = lambda endpoint, payload: posts.append((endpoint, payload))
    if with_category:
        category = api.ListCategory("dairy", "list-1", "main", "Dairy", "dairy")
        client.update_item_category("list-1", "item-1", category, product_upc=requested)
    else:
        client.update_item_details("list-1", "item-1", product_upc=requested)
    if not changes and not with_category:
        assert posts == []
        return
    [(endpoint, body)] = posts
    assert endpoint == "data/shopping-lists/update"
    operations = [
        api._parse_fields(raw)
        for raw in api._all_values(api._parse_fields(body), 1)
    ]
    handlers = [
        api._first_string(api._parse_fields(api._first_value(operation, 1)), 2)
        for operation in operations
    ]
    expected = ["update-list-item-category-assignment"] if with_category else []
    if changes:
        expected.append("set-list-item-product-upc")
        barcode = operations[-1]
        assert api._first_string(barcode, 2) == "list-1"
        assert api._first_string(barcode, 3) == "item-1"
        assert api._first_string(barcode, 4) == requested
        assert api._first_string(barcode, 5) == original
        assert 6 not in barcode
    assert handlers == expected


@pytest.mark.parametrize(
    ("saved", "requested", "accepted"),
    [("00123", "00123", True), (None, "", True), (None, "00123", False)],
)
def test_guarded_uncheck_verifies_the_current_upc(
    saved: str | None, requested: str, accepted: bool,
) -> None:
    """A UPC removed after the coordinator refresh must stop the uncheck."""
    client = _client()
    raw_item = api._field_string(1, "item-1") + api._field_string(30, saved)
    reads, posts = _capture_uncheck(client, raw_item)
    if accepted:
        client.uncheck_item("list-1", "item-1", product_upc=requested)
        assert len(posts) == 1
    else:
        with pytest.raises(api.AnyListItemConfirmationError) as exc:
            client.uncheck_item("list-1", "item-1", product_upc=requested)
        assert exc.value.reason == "item_upc_unconfirmed"
        assert posts == []
    assert reads == [("lists", True)]


@pytest.mark.parametrize("categorized", [False, True])
@pytest.mark.parametrize(
    ("store_names", "store_ids", "catalog", "accepted"),
    [
        (None, [], [], True),
        ([], [], [], True),
        (["Market"], ["market"], [("market", "Market")], True),
        (["Market"], ["market"], [("market", "Old Name"), ("new", "Market")], False),
        (["Market"], ["market"], [("market", "Market"), ("duplicate", "Market")], False),
        (["Market"], ["market"], [], False),
    ],
)
def test_add_item_checks_store_names_against_its_fresh_snapshot(
    categorized, store_names, store_ids, catalog, accepted
) -> None:
    """Verify the current store mapping under the account lock before creating an item."""
    client = _client()
    metadata = api._field_string(1, "list-1") + b"".join(
        api._field_message(
            9, api._field_string(1, identifier) + api._field_string(4, name)
        )
        for identifier, name in catalog
    )
    reads = []
    posts = []

    def read_lists(name: str, *, force_refresh: bool = False) -> bytes:
        """Return the latest store catalog under the mutation's lock."""
        assert client._sync.gate.lock._is_owned()
        reads.append((name, force_refresh))
        return api._field_message(6, metadata)

    def capture_post(endpoint: str, payload: bytes) -> None:
        """Capture the write while the account lock remains held."""
        assert client._sync.gate.lock._is_owned()
        posts.append((endpoint, payload))

    client._read_resource = read_lists
    client.post = capture_post
    add = client.add_item_with_details
    args = ("list-1", "Milk")
    if categorized:
        add = client.add_item_to_category
        args += (api.ListCategory("dairy", "list-1", "main", "Dairy", "dairy"),)

    if accepted:
        item = add(*args, store_ids=store_ids, store_names=store_names)
        [(endpoint, payload)] = posts
        assert endpoint == "data/shopping-lists/update"
        operation = api._parse_fields(api._first_value(api._parse_fields(payload), 1))
        raw_item = api._parse_fields(api._first_value(operation, 6))
        assert api._all_values(raw_item, 16) == [identifier.encode() for identifier in store_ids]
        assert item.store_ids == store_ids
    else:
        with pytest.raises(api.AnyListStoreSelectionChangedError):
            add(*args, store_ids=store_ids, store_names=store_names)
        assert posts == []

    assert reads == ([("lists", True)] if store_names else [])


def test_create_store_appends_store_and_filter_in_one_request() -> None:
    """Encode the app's v2 operations and keep the two sort orders independent."""
    client = _client()
    list_data = (
        api._field_string(1, "list-1")
        + api._field_message(
            9, api._field_string(1, "old-store") + api._field_int32(5, 3)
        )
        + api._field_message(
            11, api._field_string(1, "old-filter") + api._field_int32(7, 5)
        )
    )
    def read_lists(name: str, *, force_refresh: bool = False) -> bytes:
        """Make the new positions available only on a revalidated snapshot."""
        assert name == "lists"
        return api._field_message(6, list_data) if force_refresh else b""

    client._read_resource = read_lists
    posts = []
    client.post = lambda endpoint, payload: posts.append((endpoint, payload))

    store_id, filter_id = api.new_store_ids()
    client.create_store("list-1", "Fish Market", (store_id, filter_id))

    [(endpoint, body)] = posts
    assert endpoint == "data/shopping-lists/update-v2"
    raw_store, raw_filter = api._all_values(api._parse_fields(body), 1)
    for raw, handler, op_class in (
        (raw_store, "new-store", 1), (raw_filter, "new-store-filter", 2)
    ):
        operation = api._parse_fields(raw)
        metadata = api._parse_fields(api._first_value(operation, 1))
        assert api._first_string(metadata, 2) == handler
        assert api._first_int(metadata, 4) == op_class
        assert api._first_string(operation, 2) == "list-1"

    store = api._parse_fields(api._first_value(api._parse_fields(raw_store), 10))
    assert api._first_string(store, 1) == store_id
    assert api._first_string(store, 3) == "list-1"
    assert api._first_string(store, 4) == "Fish Market"
    assert api._first_int(store, 5) == 4
    store_filter = api._parse_fields(api._first_value(api._parse_fields(raw_filter), 13))
    assert api._first_string(store_filter, 1) == filter_id
    assert api._first_string(store_filter, 3) == "list-1"
    assert api._first_string(store_filter, 4) == "Fish Market Items"
    assert api._all_values(store_filter, 5) == [store_id.encode()]
    assert api._first_int(store_filter, 6) == 0
    assert api._first_int(store_filter, 7) == 6


def test_create_store_rechecks_names_before_writing() -> None:
    """Reject a same-named store added by another device since the action's read."""
    client = _client()
    list_data = api._field_string(1, "list-1") + api._field_message(
        9, api._field_string(1, "app-store") + api._field_string(4, "  FISH  Market ")
    )

    def read_lists(name: str, *, force_refresh: bool = False) -> bytes:
        """Return the competing store on the write path's fresh read."""
        assert name == "lists" and force_refresh
        return api._field_message(6, list_data)

    client._read_resource = read_lists
    posts = []
    client.post = lambda endpoint, payload: posts.append((endpoint, payload))

    with pytest.raises(api.AnyListError, match="already exists"):
        client.create_store("list-1", "Fish Market", api.new_store_ids())
    assert posts == []


@pytest.mark.parametrize("filter_exists", [False, True])
def test_store_creation_retry_only_sends_the_missing_filter(filter_exists: bool) -> None:
    """Use the original IDs and avoid writes when both records already exist."""
    client = _client()
    list_data = api._field_string(1, "list-1") + api._field_message(
        9, api._field_string(1, "market") + api._field_string(4, "Fish Market")
    )
    if filter_exists:
        list_data += api._field_message(11, api._field_string(1, "market-filter"))
    client._read_resource = lambda name, **kwargs: api._field_message(6, list_data)
    posts = []
    client.post = lambda endpoint, payload: posts.append((endpoint, payload))
    pending = ("market", "market-filter")
    with pytest.raises(api.AnyListError, match="different name"):
        client.create_store("list-1", "Another Store", pending)
    assert posts == []
    client.create_store("list-1", "Fish Market", pending)
    if filter_exists:
        assert posts == []
        return
    [(endpoint, payload)] = posts
    assert endpoint == "data/shopping-lists/update-v2"
    [raw] = api._all_values(api._parse_fields(payload), 1)
    operation = api._parse_fields(raw)
    metadata = api._parse_fields(api._first_value(operation, 1))
    assert api._first_string(metadata, 2) == "new-store-filter"
    assert 10 not in operation
    store_filter = api._parse_fields(api._first_value(operation, 13))
    assert api._first_string(store_filter, 1) == "market-filter"
    assert api._first_string(store_filter, 5) == "market"


def test_store_creation_refuses_to_restore_an_observed_deleted_filter() -> None:
    """Use the fresh snapshot to prevent reissuing a deleted filter ID."""
    client = _client()
    list_data = api._field_string(1, "list-1") + api._field_message(
        9, api._field_string(1, "market") + api._field_string(4, "Fish Market")
    )
    client._read_resource = lambda name, **kwargs: api._field_message(6, list_data)
    posts = []
    client.post = lambda endpoint, payload: posts.append((endpoint, payload))
    observed = ("market", "market-filter")
    with pytest.raises(api.AnyListError, match="filter was removed"):
        client.create_store("list-1", "Fish Market", observed, observed)
    assert posts == []


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        (["market", "co_op"], [("remove", "costco"), ("add", "co_op")]),
        ([], [("remove", "costco"), ("remove", "market")]),
        (["market", "costco"], []),
    ],
)
def test_update_item_sends_only_changed_store_ids(requested, expected) -> None:
    """Use the web app's dedicated membership operations and skip no-ops."""
    client = _client()
    raw_item = api._field_string(16, "costco") + api._field_string(16, "market")
    client._find_raw_list_item = lambda *_: raw_item
    posts = []
    client.post = lambda endpoint, payload: posts.append((endpoint, payload))
    client.update_item_details("list-1", "item-1", store_ids=requested)
    if not expected:
        assert posts == []
        return
    [(endpoint, body)] = posts
    assert endpoint == "data/shopping-lists/update"
    operations = api._all_values(api._parse_fields(body), 1)
    assert len(operations) == len(expected)
    for raw, (handler, store_id) in zip(operations, expected, strict=True):
        operation = api._parse_fields(raw)
        metadata = api._parse_fields(api._first_value(operation, 1))
        assert api._first_string(metadata, 2) == f"{handler}-list-item-store-id"
        assert api._first_string(operation, 2) == "list-1"
        assert api._first_string(operation, 3) == "item-1"
        assert api._first_string(operation, 4) == store_id
        assert 6 not in operation


@pytest.mark.parametrize("category_update", [False, True])
@pytest.mark.parametrize(
    ("store_names", "store_ids", "catalog", "accepted"),
    [
        (["Market", "Market"], ["market"], [("market", "Market")], True),
        ([], [], [("market", "Old Name")], True),
        (["Market"], ["market"], [("market", "Old Name"), ("new", "Market")], False),
        (["Market"], ["market"], [("market", "Market"), ("duplicate", "Market")], False),
        (["Market"], ["market"], [], False),
    ],
)
def test_update_item_checks_store_names_against_its_fresh_snapshot(
    category_update, store_names, store_ids, catalog, accepted
) -> None:
    """Use the current list's names and IDs before sending any item fields."""
    client = _client()
    raw_item = api._field_string(1, "item-1") + api._field_string(16, "old-store")
    lists = api._field_message(
        1, api._field_string(1, "list-1") + api._field_message(4, raw_item)
    )
    for list_id, named_stores in (("other-list", [("other", "Market")]), ("list-1", catalog)):
        metadata = api._field_string(1, list_id) + b"".join(
            api._field_message(
                9, api._field_string(1, identifier) + api._field_string(4, name)
            )
            for identifier, name in named_stores
        )
        lists += api._field_message(6, metadata)
    reads = []

    def read_lists(name: str, *, force_refresh: bool = False) -> bytes:
        """Return the same fresh snapshot for item and store checks."""
        reads.append((name, force_refresh))
        return lists

    client._read_resource = read_lists
    posts = []
    client.post = lambda endpoint, payload: posts.append((endpoint, payload))
    if category_update:
        update = client.update_item_category
        args = ("list-1", "item-1", api.ListCategory("dairy", "list-1", "group", "Dairy", "dairy"))
    else:
        update = client.update_item_details
        args = ("list-1", "item-1")

    if accepted:
        update(*args, quantity="4", store_ids=store_ids, store_names=store_names)
        [(endpoint, payload)] = posts
        assert endpoint == "data/shopping-lists/update"
        memberships = []
        for raw in api._all_values(api._parse_fields(payload), 1):
            operation = api._parse_fields(raw)
            metadata = api._parse_fields(api._first_value(operation, 1))
            if api._first_string(metadata, 2) == "add-list-item-store-id":
                memberships.append(api._first_string(operation, 4))
        assert memberships == store_ids
    else:
        with pytest.raises(api.AnyListStoreSelectionChangedError):
            update(*args, quantity="4", store_ids=store_ids, store_names=store_names)
        assert posts == []
    assert reads == [("lists", True)]


def _capture_uncheck(
    client: api.AnyListClient, item: bytes, metadata: bytes = b""
) -> tuple[list[tuple[str, bool]], list[tuple[str, bytes]]]:
    """Capture the fresh item and uncheck request under the account lock."""
    reads = []
    posts = []
    lists = api._field_message(
        1, api._field_string(1, "list-1") + api._field_message(4, item)
    ) + metadata

    def read_lists(name: str, *, force_refresh: bool = False) -> bytes:
        """Return the item snapshot while the account lock is held."""
        assert client._sync.gate.lock._is_owned()
        reads.append((name, force_refresh))
        return lists

    def post(endpoint: str, payload: bytes) -> None:
        """Record the request before releasing the mutation's lock."""
        assert client._sync.gate.lock._is_owned()
        posts.append((endpoint, payload))

    client._read_resource = read_lists
    client.post = post
    return reads, posts


@pytest.mark.parametrize(
    ("actual", "expected", "current_name", "error"),
    [
        ([], ["market"], "Fish Market", api.AnyListItemConfirmationError),
        (["market"], [], "Fish Market", api.AnyListItemConfirmationError),
        (["market", "other"], ["market"], "Fish Market", api.AnyListItemConfirmationError),
        (["market"], ["market"], "Old Name", api.AnyListStoreSelectionChangedError),
        (["market"], ["market"], "Fish Market", None),
        ([], [], "Fish Market", None),
    ],
)
def test_guarded_uncheck_checks_memberships_in_its_fresh_snapshot(
    actual, expected, current_name, error
) -> None:
    """Keep an item checked unless the requested store names and memberships match."""
    client = _client()
    item = api._pb_list_item(
        item_id="item-1", list_id="list-1", name="Bread", user_id="user-1",
        checked=True, store_ids=actual,
    )
    store = api._field_string(1, "market") + api._field_string(4, current_name)
    metadata = api._field_message(
        6, api._field_string(1, "list-1") + api._field_message(9, store)
    )
    reads, posts = _capture_uncheck(client, item, metadata)
    kwargs = {
        "expected_item_name": "Bread",
        "store_ids": expected,
        "store_names": ["Fish Market"] if expected else [],
    }
    if error is not None:
        with pytest.raises(error) as exc:
            client.uncheck_item("list-1", "item-1", **kwargs)
        if isinstance(exc.value, api.AnyListItemConfirmationError):
            assert exc.value.reason == "item_stores_unconfirmed"
        assert posts == []
    else:
        client.uncheck_item("list-1", "item-1", **kwargs)
        [(endpoint, _)] = posts
        assert endpoint == "data/shopping-lists/update"
    assert reads == [("lists", True)]


@pytest.mark.parametrize(
    ("selector", "catalog", "assignments", "accepted"),
    [
        ((" dairy ", None, "main"), [("dairy", "Dairy")], [("main", "dairy")], True),
        ((None, "dairy", "main"), [("dairy", "Renamed")], [("main", "dairy")], True),
        (
            ("Dairy", None, "main"),
            [("dairy", "Former Dairy"), ("replacement", "Dairy")],
            [("main", "dairy")],
            False,
        ),
        (
            ("Dairy", None, "main"),
            [("dairy", "Dairy"), ("duplicate", "Dairy")],
            [("main", "dairy")],
            False,
        ),
        ((None, "dairy", "main"), [("produce", "Produce")], [("main", "dairy")], False),
        ((None, "dairy", "removed"), [("dairy", "Dairy")], [("main", "dairy")], False),
        ((None, "dairy", "main"), [("dairy", "Dairy")], [("other", "dairy")], False),
        ((None, "dairy", "main"), [("dairy", "Dairy")], [("main", "produce")], False),
        ((None, "dairy", "main"), [("dairy", "Dairy")], [], False),
    ],
)
def test_guarded_uncheck_checks_exact_category_in_its_fresh_snapshot(
    selector, catalog, assignments, accepted
) -> None:
    """Resolve the original category selector using the same snapshot as the item."""
    client = _client()
    item = api._pb_list_item(
        item_id="item-1", list_id="list-1", name="Bread", user_id="user-1", checked=True,
        category_assignments=[
            api.ItemCategoryAssignment(f"assignment-{index}", group, identifier)
            for index, (group, identifier) in enumerate(assignments)
        ],
    )
    group = api._field_string(1, "main") + b"".join(
        api._field_message(5, api._field_string(1, identifier) + api._field_string(5, name))
        for identifier, name in catalog
    )
    metadata = api._field_message(
        6, api._field_string(1, "list-1") + api._field_message(7, api._field_message(1, group))
    )
    reads, posts = _capture_uncheck(client, item, metadata)
    if accepted:
        client.uncheck_item("list-1", "item-1", category_selector=selector)
        [(endpoint, _)] = posts
        assert endpoint == "data/shopping-lists/update"
    else:
        with pytest.raises(api.AnyListItemConfirmationError) as exc:
            client.uncheck_item("list-1", "item-1", category_selector=selector)
        assert exc.value.reason == "item_category_unconfirmed"
        assert posts == []
    assert reads == [("lists", True)]


@pytest.mark.parametrize("mutation", ["details", "category", "uncheck"])
@pytest.mark.parametrize("expected_item_name", [None, "bREAD", "Milk"])
def test_guarded_item_write_uses_its_fresh_item_name(mutation, expected_item_name) -> None:
    """Reject an item renamed on the wire and preserve unguarded reads."""
    client = _client()
    raw_item = api._field_string(1, "item-1") + api._field_string(4, "Bread")
    lists = api._field_message(
        1, api._field_string(1, "list-1") + api._field_message(4, raw_item)
    )
    reads = []
    posts = []

    def read_lists(name: str, *, force_refresh: bool = False) -> bytes:
        """Return an item under the account lock used for the guarded write."""
        assert client._sync.gate.lock._is_owned()
        reads.append((name, force_refresh))
        return lists

    def capture_post(endpoint: str, payload: bytes) -> None:
        """Capture the write while the account lock is held."""
        assert client._sync.gate.lock._is_owned()
        posts.append((endpoint, payload))

    client._read_resource = read_lists
    client.post = capture_post
    args = ("list-1", "item-1")
    kwargs = {"expected_item_name": expected_item_name}
    if mutation == "details":
        method = client.update_item_details
        kwargs["quantity"] = "2"
        handler_id = "set-list-item-quantity-v2"
    elif mutation == "category":
        method = client.update_item_category
        args += (api.ListCategory("dairy", "list-1", "group", "Dairy", "dairy"),)
        handler_id = "update-list-item-category-assignment"
    else:
        method = client.uncheck_item
        handler_id = "set-list-item-checked"

    if expected_item_name == "Milk":
        with pytest.raises(api.AnyListItemNameChangedError):
            method(*args, **kwargs)
        assert posts == []
    else:
        method(*args, **kwargs)
        [(endpoint, payload)] = posts
        assert endpoint == "data/shopping-lists/update"
        [raw_operation] = api._all_values(api._parse_fields(payload), 1)
        operation = api._parse_fields(raw_operation)
        metadata = api._parse_fields(api._first_value(operation, 1))
        assert api._first_string(metadata, 2) == handler_id
        assert api._first_string(operation, 3) == "item-1"

    if mutation == "category" or expected_item_name is not None:
        assert reads == [("lists", True)]
    else:
        assert reads == []
