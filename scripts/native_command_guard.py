"""Explicit catalog guards for opt-in native acceptance clients.

These helpers never query the bridge, refresh a revision, retry a command, or
replace a selected actor. The caller must retain the exact catalog from which
it selected its command. A separate probe requires a separately issued catalog.
"""
from collections.abc import Mapping


def catalog_guard(catalog: Mapping) -> dict:
    if not isinstance(catalog, Mapping) or catalog.get("ok") is not True:
        raise AssertionError(f"A successful original native catalog is required: {catalog}")
    fields = ("match_id", "session_id", "revision", "choice_binding_id")
    if any(not isinstance(catalog.get(key), str) or not catalog[key] for key in fields):
        raise AssertionError("Retain the original semantic_choices frame, including its choice_binding_id.")
    return {"match_id": catalog["match_id"], "session_id": catalog["session_id"],
            "expected_revision": catalog["revision"], "choice_binding_id": catalog["choice_binding_id"]}


def same_snapshot_catalog(snapshot: Mapping, catalog: Mapping) -> Mapping:
    """Check actor-free snapshot context; public revisions do not bind entity rows.

    A caller carrying an entity selection must also check its original stable
    identity against this catalog, for example with same_selected_unit.
    """
    catalog_guard(catalog)
    if any(snapshot.get(key) != catalog.get(key) for key in ("match_id", "session_id", "revision")) \
            or snapshot.get("turn") != catalog.get("choice_binding_turn"):
        raise AssertionError("Native state changed between the selected snapshot and catalog; no command was sent.")
    return catalog


def same_selected_unit(unit: Mapping, catalog: Mapping) -> Mapping:
    """Keep the observed unit identity when acquiring its command catalog.

    The native bridge serializes an owned stable handle as own-unit-<handle>.
    Compare that entire reference (or the private perspective-page handle),
    never infer a handle from a row number or replace a failed selection.
    """
    catalog_guard(catalog)
    row = unit.get("id")
    units = catalog.get("choice_entity_bindings", {}).get("units", {})
    handle = units.get(str(row))
    if type(row) is not int or row < 0 or type(handle) is not int or handle <= 0:
        raise AssertionError("The selected unit is absent from the original native catalog.")
    private_handle = unit.get("native_identity_handle")
    owned_ref = unit.get("own_unit_ref")
    if private_handle is None and not owned_ref:
        raise AssertionError("The selected unit requires its original stable identity.")
    if private_handle is not None and (type(private_handle) is not int or private_handle != handle):
        raise AssertionError("The selected unit row changed its native identity before catalog selection.")
    if owned_ref and owned_ref != f"own-unit-{handle}":
        raise AssertionError("The selected unit row changed its owned identity before catalog selection.")
    return catalog


def same_catalog_state(previous: Mapping, catalog: Mapping) -> Mapping:
    """Give an independent negative/positive probe a fresh lease, with no drift."""
    catalog_guard(previous)
    catalog_guard(catalog)
    previous_state = {key: value for key, value in previous.items() if key != "choice_binding_id"}
    current_state = {key: value for key, value in catalog.items() if key != "choice_binding_id"}
    if previous["choice_binding_id"] == catalog["choice_binding_id"]:
        raise AssertionError("An independent probe requires a newly issued catalog binding.")
    if previous_state != current_state:
        raise AssertionError("The independently enumerated probe catalog changed its state, entities or terms.")
    return catalog
