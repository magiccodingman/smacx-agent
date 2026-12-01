#!/usr/bin/env python3
"""Offline acceptance-client guards: no bridge, Docker, game or provider calls."""
from __future__ import annotations

import ast
from copy import deepcopy
from pathlib import Path
import runpy

from native_command_guard import catalog_guard, same_catalog_state, same_selected_unit, same_snapshot_catalog


ROOT = Path(__file__).resolve().parents[1]


def refuses(fn, *args):
    try:
        fn(*args)
    except AssertionError:
        return
    raise AssertionError(f"Unexpected authorization: {fn.__name__}")


def guard_contract():
    catalog = {
        "ok": True, "match_id": "match-original", "session_id": "session-original",
        "revision": "revision-original", "choice_binding_id": "binding-original",
        "choice_binding_turn": 5,
        "choice_entity_bindings": {"units": {"2": 19, "7": 43}, "bases": {"1": 31}},
        "choices": [{"command": "execute_probe_subversion", "unit_id": 2,
                     "target_unit_id": 7, "energy_cost": 50, "confirm_probe_incident": 1}],
        "consent_context": {"owner": 1},
    }
    saved = deepcopy(catalog)
    assert catalog_guard(catalog) == {
        "match_id": "match-original", "session_id": "session-original",
        "expected_revision": "revision-original", "choice_binding_id": "binding-original",
    }
    for field in ("match_id", "session_id", "revision", "choice_binding_id"):
        invalid = deepcopy(catalog)
        invalid.pop(field)
        refuses(catalog_guard, invalid)
    refuses(catalog_guard, {**catalog, "ok": False})
    snapshot = {key: catalog[key] for key in ("match_id", "session_id", "revision")}
    snapshot["turn"] = 5
    assert same_snapshot_catalog(snapshot, catalog) is catalog
    refuses(catalog_guard, snapshot)
    for key in ("match_id", "session_id", "revision", "turn"):
        changed = {**snapshot, key: "different"}
        refuses(same_snapshot_catalog, changed, catalog)

    selected = {"id": 2, "own_unit_ref": "own-unit-19", "native_identity_handle": 19}
    assert same_selected_unit(selected, catalog) is catalog
    assert same_selected_unit({"id": 2, "own_unit_ref": "own-unit-19"}, catalog) is catalog
    assert same_selected_unit({"id": 7, "native_identity_handle": 43}, catalog) is catalog
    refuses(same_selected_unit, {"id": 2}, catalog)
    refuses(same_selected_unit, {"id": 2, "own_unit_ref": "own-unit-43"}, catalog)
    refuses(same_selected_unit, {"id": 2, "native_identity_handle": 43}, catalog)
    compacted = deepcopy(catalog)
    compacted["choice_binding_id"] = "same-public-revision-new-layout"
    compacted["choice_entity_bindings"]["units"] = {"1": 19, "2": 43}
    assert same_snapshot_catalog(snapshot, compacted) is compacted  # Actor-free only.
    refuses(same_selected_unit, selected, compacted)

    fresh = deepcopy(catalog)
    fresh["choice_binding_id"] = "independent-probe-binding"
    assert same_catalog_state(catalog, fresh) is fresh
    refuses(same_catalog_state, catalog, deepcopy(catalog))
    for key in ("match_id", "session_id", "revision", "choice_binding_turn"):
        changed = {**fresh, key: "different"}
        refuses(same_catalog_state, catalog, changed)
    for domain, row in (("units", "2"), ("units", "7"), ("bases", "1")):
        changed = deepcopy(fresh)
        changed["choice_entity_bindings"][domain][row] += 1
        refuses(same_catalog_state, catalog, changed)
    for field, value in (("energy_cost", 51), ("confirm_probe_incident", 0), ("target_unit_id", 8)):
        changed = deepcopy(fresh)
        changed["choices"][0][field] = value
        refuses(same_catalog_state, catalog, changed)
    changed = deepcopy(fresh)
    changed["consent_context"]["owner"] = 2
    refuses(same_catalog_state, catalog, changed)
    changed = deepcopy(fresh)
    changed["new_native_term"] = True
    refuses(same_catalog_state, catalog, changed)
    assert catalog == saved, "Guard helpers must not mutate or rebind the selected catalog"


def raw_guard_inventory():
    """Prevent explicit raw callers from dropping or mixing their catalog token."""
    checked = 0
    for path in sorted((ROOT / "scripts").glob("*.py")):
        tree = ast.parse(path.read_text(), str(path))
        assignments = {}
        for item in ast.walk(tree):
            if isinstance(item, ast.Assign):
                for target in item.targets:
                    if isinstance(target, ast.Name):
                        assignments.setdefault(target.id, []).append(item.value)

        def has_catalog_guard(value, seen=()):
            if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
                if value.func.id == "catalog_guard":
                    return True
                if value.func.id == "response_guard" and path.name == "semantic_playthrough.py":
                    return True
                if value.func.id == "dict":
                    return any(keyword.arg is None and has_catalog_guard(keyword.value, seen)
                               for keyword in value.keywords)
            if isinstance(value, ast.Dict):
                fields = {key.value: item for key, item in zip(value.keys, value.values)
                          if isinstance(key, ast.Constant)}
                revision, binding = fields.get("expected_revision"), fields.get("choice_binding_id")
                return isinstance(revision, ast.Subscript) and isinstance(binding, ast.Subscript) \
                    and ast.dump(revision.value) == ast.dump(binding.value)
            if isinstance(value, ast.Name) and value.id not in seen:
                sources = assignments.get(value.id, [])
                return bool(sources) and all(has_catalog_guard(source, (*seen, value.id)) for source in sources)
            return False

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not any(
                isinstance(arg, ast.Constant) and arg.value == "semantic_command" for arg in node.args
            ):
                continue
            kwargs = {item.arg: item.value for item in node.keywords if item.arg}
            if "expected_revision" not in kwargs:
                if path.name == "native_transport_outcome_test.py":
                    assert "choice_binding_id" in kwargs  # Fake socket protocol test, no live bridge.
                    continue
                assert any(item.arg is None and has_catalog_guard(item.value) for item in node.keywords), \
                    (path.name, node.lineno, "unchecked raw guard dictionary")
                checked += 1
                continue
            assert "choice_binding_id" in kwargs, (path.name, node.lineno, "missing catalog binding")
            revision, binding = kwargs["expected_revision"], kwargs["choice_binding_id"]
            if isinstance(revision, ast.Subscript):
                assert isinstance(binding, ast.Subscript), (path.name, node.lineno, "mixed guard source")
                assert ast.dump(revision.value) == ast.dump(binding.value), (path.name, node.lineno, "mixed catalogs")
            checked += 1
    assert checked >= 130, checked
    return checked


def queued_disband_lifecycle():
    """The existing acceptance must confirm queued DISBAND before asserting deletion."""
    script = runpy.run_path(str(ROOT / "scripts" / "unit_lifecycle_test.py"), run_name="offline_lifecycle")
    rows = [
        {"id": 0, "own_unit_ref": "own-unit-10", "native_identity_handle": 10, "ready": True, "order_name": "none"},
        {"id": 1, "own_unit_ref": "own-unit-11", "native_identity_handle": 11, "ready": True, "order_name": "none"},
    ]
    tokens, used, commands = {}, set(), []
    phase, completed = "turn", False

    def request(op, **args):
        nonlocal phase, completed
        if op == "semantic_snapshot":
            return {"ok": True, "snapshot": {"interaction": {"kind": phase,
                    "popup_label": "DISBAND" if phase == "popup" else ""}}}
        if op == "list_units":
            return {"ok": True, "items": deepcopy(rows)}
        if op == "semantic_choices":
            token = f"catalog-{len(tokens)}"
            catalog = {"ok": True, "match_id": "m", "session_id": "s", "revision": "r",
                       "choice_binding_id": token, "choice_binding_turn": 1,
                       "choice_entity_bindings": {"units": {str(row["id"]): row["native_identity_handle"] for row in rows}, "bases": {}},
                       "choices": ([{"command": "respond_to_unit_disband", "response": "proceed"}]
                                   if args.get("kind") == "interaction" else [{"command": "activate_unit"}])}
            tokens[token] = deepcopy(catalog)
            return catalog
        if op == "action_status":
            return {"ok": True, "action": {"status": "completed" if completed else "pending"}}
        assert op == "semantic_command", op
        token = args["choice_binding_id"]
        assert token in tokens and token not in used, "Independent probes must not reuse a consumed binding"
        assert args["expected_revision"] == tokens[token]["revision"]
        used.add(token)
        name = args["command"]
        commands.append(name)
        if name == "hold_unit":
            rows[0].update(ready=False, order_name="hold")
        elif name == "activate_unit":
            rows[0].update(ready=True, order_name="none")
        elif name == "disband_unit":
            if args.get("confirm_disband") != 1:
                return {"ok": False, "error": {"code": "disband_confirmation_required"}}
            phase = "popup"
            return {"ok": True, "queued": True, "action_id": 9}
        elif name == "respond_to_unit_disband":
            assert phase == "popup" and len(rows) == 2
            assert args["response"] == "proceed" and args["confirm_disband"] == 1
            rows.pop()
            completed, phase = True, "turn"
        else:
            raise AssertionError(name)
        return {"ok": True, "ready": True}

    namespace = script["main"].__globals__
    namespace.update(bridge_request=request, new_game=lambda **kw: {"ok": True}, emit=lambda *args: None)
    assert script["main"]() == 0
    assert commands == ["hold_unit", "activate_unit", "disband_unit", "disband_unit", "respond_to_unit_disband"]
    assert completed and [row["own_unit_ref"] for row in rows] == ["own-unit-10"]


if __name__ == "__main__":
    guard_contract()
    count = raw_guard_inventory()
    queued_disband_lifecycle()
    print(f"PASS: catalog immutability, snapshot/identity/terms drift, {count} raw guard callers, queued native disband fixture")
