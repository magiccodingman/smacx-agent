#!/usr/bin/env python3
"""Positive host/roster recovery contracts with real save helpers and no game."""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
from smacx_checkpoint_policy import identity_hash
from smacx_worker_manager import WorkerManager, WorkerManagerError, SAVE_DIGEST_SCRIPT

MATCH = "match-transition"
SLOT = "control_recovery"
PAYLOAD = b"synthetic paired checkpoint; not a native save"

def capsule(faction, handle):
    fields = [10, faction, 1, 1, 2, 3, 4, 0, 0, 1, 0]
    return {"ok": True, "schema": "smacx.private-vehicle-identity.v1", "turn": 10,
            "faction_id": faction, "native_validation_fields": fields,
            "native_validation_hash": identity_hash(fields),
            "semantic_vehicle_handles": [handle], "next_semantic_vehicle_handle": handle + 1}

class Control:
    def __init__(self, root, delegated):
        self.seats = [{"seat_index": i, "instance_id": f"instance-{i}",
                       "controller_kind": "agent" if i == 2 else "human", "faction_id": i + 1,
                       "metadata": {"delegation_status": "active" if delegated and i == 1 else "none"}}
                      for i in range(3)]
        self.specs = {s["instance_id"]: {"data_volume": str(root / s["instance_id"]),
                     "network": {"controller_kind": s["controller_kind"]}} for s in self.seats}
        checkpoint = {"checkpoint_id": "checkpoint-transition", "verified": True,
            "slot": SLOT, "native_save_slot": SLOT, "host_instance_id": "instance-0",
            "native_save_sha256": hashlib.sha256(PAYLOAD).hexdigest(), "native_save_bytes": len(PAYLOAD),
            "native_semantic_identity": {s["instance_id"]: capsule(s["faction_id"], 100 + s["seat_index"])
                for s in self.seats if s["metadata"]["delegation_status"] != "active"},
            "native_restore_roster": [{"instance_id": s["instance_id"], "seat_index": s["seat_index"],
                "faction_id": s["faction_id"], "controller_kind": s["controller_kind"],
                "delegated": s["metadata"]["delegation_status"] == "active"} for s in self.seats]}
        self.match = {"match_id": MATCH, "mode": "lan", "status": "parked", "host_instance_id": "instance-0",
                      "metadata": {"managed_host_seat_index": 0, "recovery_checkpoint": checkpoint}}
    def get_match(self, _): return deepcopy(self.match)
    def get_seat(self, _, index): return deepcopy(self.seats[index])
    def list_seats(self, _): return deepcopy(self.seats)
    def get_worker_spec(self, instance): return deepcopy(self.specs[instance])
    def list_supervision_incidents(self, **_): return []
    def recover_supervision_incidents(self, *_, **__): return []
    def update_match_lifecycle(self, _, status, **values):
        self.match["status"] = status
        self.match["metadata"].update(deepcopy(values.pop("metadata", {})))
        self.match.update(values)
        return deepcopy(self.match)
    def update_lan_seat(self, _, index, **values):
        self.seats[index]["metadata"].update(deepcopy(values.pop("metadata", {})))
        self.seats[index].update(values)
        return deepcopy(self.seats[index])

def run_helper(script, env):
    result = subprocess.run([sys.executable, "-c", script], env={**os.environ, **env},
                            capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise WorkerManagerError(result.stderr.strip().splitlines()[-1])
    return json.loads(result.stdout)

def save_path(root, index):
    return root / f"instance-{index}" / "game/saves/agent" / MATCH / (SLOT + ".sav")

def fixture(root, delegated=False):
    manager = object.__new__(WorkerManager)
    manager.control = Control(root, delegated)
    manager.store = SimpleNamespace(installation_id=lambda: "installation-fixture")
    manager.worker_image = "fixture"
    manager.control_data_volume = None
    manager._lifecycle_lock = threading.RLock()
    manager.docker = SimpleNamespace(inspect_volume=lambda name: {"Name": name},
                                     require_owned=lambda *a, **kw: None)
    manager._stop_match_harnesses_for_restore = lambda _: []
    manager.park_match = lambda _: manager.control.update_match_lifecycle(MATCH, "parked")
    manager.quarantine_match = lambda *a, **kw: {"frozen": True}
    calls = {"memory": 0, "start": 0, "imports": [], "exports": []}
    def memory(*_): calls["memory"] += 1; return {}
    def start(*_, **__): calls["start"] += 1; return {"ok": True}
    manager._prepare_memory_restore = memory
    manager._refresh_match_worker_images = lambda _: []
    manager.start_lan_match = start
    def native(instance, _, *, action, **values):
        if action == "import":
            calls["imports"].append((instance, values))
            return {"ok": True, "restored": True, "handle_count": len(values["semantic_vehicle_handles"])}
        calls["exports"].append(instance)
        return capsule(int(instance[-1]) + 1, 900 + int(instance[-1]))
    manager._native_request = native
    manager._checkpoint_save_digest = lambda instance, slot: run_helper(SAVE_DIGEST_SCRIPT, {
        "SMACX_STATE_ROOT": manager.control.specs[instance]["data_volume"], "SMACX_SAVE_SLOT": slot})
    def helper(*_, **values):
        env = dict(item.split("=", 1) for item in values["environment"])
        for mount in values["mounts"]:
            env["SMACX_SOURCE_ROOT" if mount["Target"] == "/source" else "SMACX_TARGET_ROOT"] = mount["Source"]
        return run_helper(values["script"], env)
    manager._run_checkpoint_helper = helper
    for spec in manager.control.specs.values():
        (Path(spec["data_volume"]) / "game/saves/agent" / MATCH).mkdir(parents=True)
    save_path(root, 0).write_bytes(PAYLOAD)
    return manager, calls

def expect_error(call, text):
    try: call()
    except WorkerManagerError as error: assert text in str(error), error
    else: raise AssertionError(f"expected {text}")

def main():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary); manager, calls = fixture(root)
        target = save_path(root, 1)
        target.write_bytes(b"wrong target")
        target.with_suffix(".sav.zst").write_bytes(b"stale compressed target must never hydrate")
        manager.set_match_host(MATCH, 1)
        assert target.read_bytes() == PAYLOAD and not target.with_suffix(".sav.zst").exists()
        assert manager.control.match["metadata"]["recovery_checkpoint"]["host_instance_id"] == "instance-0"
        manager.recover_match(MATCH)
        assert calls["memory"] == calls["start"] == 1
        assert save_path(root, 0).read_bytes() == PAYLOAD
        assert manager.control.match["metadata"]["pending_host_transition"] is None
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary); manager, _ = fixture(root)
        target = save_path(root, 1); target.write_bytes(b"preserve prior target")
        save_path(root, 0).write_bytes(b"corrupt source")
        expect_error(lambda: manager.set_match_host(MATCH, 1), "native_checkpoint_digest_mismatch")
        assert manager.control.match["host_instance_id"] == "instance-0"
        assert target.read_bytes() == b"preserve prior target"
        assert not list(target.parent.glob(".checkpoint-*"))
    if shutil.which("zstd"):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); manager, _ = fixture(root)
            subprocess.run(["zstd", "-q", "--rm", str(save_path(root, 0))], check=True, timeout=10)
            manager.set_match_host(MATCH, 1)
            assert save_path(root, 1).read_bytes() == PAYLOAD
            assert save_path(root, 0).with_suffix(".sav.zst").is_file()
    with tempfile.TemporaryDirectory() as temporary:
        manager, calls = fixture(Path(temporary), delegated=True)
        original_ai = deepcopy(manager.control.match["metadata"]["recovery_checkpoint"]["native_semantic_identity"]["instance-2"])
        manager.set_match_seat_delegation(MATCH, 1, delegated=False)
        manager.set_match_seat_delegation(MATCH, 1, delegated=False)
        result = manager.recover_match(MATCH)
        assert [row["instance_id"] for row in result["native_semantic_identity_restore"]
                if row.get("initialized_from_restored_native_state")] == ["instance-1"]
        imported_ai = dict(next(value for instance, value in calls["imports"] if instance == "instance-2"))
        imported_ai.pop("timeout")
        assert imported_ai == original_ai
        assert all(instance != "instance-1" for instance, _ in calls["imports"])
    with tempfile.TemporaryDirectory() as temporary:
        manager, calls = fixture(Path(temporary), delegated=True)
        manager.set_match_seat_delegation(MATCH, 1, delegated=False)
        original_native = manager._native_request
        def wrong_faction(instance, operation, **values):
            return capsule(7, 900) if values["action"] == "export" else original_native(instance, operation, **values)
        manager._native_request = wrong_faction
        expect_error(lambda: manager.recover_match(MATCH), "checkpoint_returning_human_identity_invalid")
        assert manager.control.seats[1]["metadata"]["delegation_status"] == "active"
        assert manager.control.match["status"] == "error"
        manager._native_request = original_native
        manager.recover_match(MATCH)
        assert manager.control.match["status"] == "running"
        assert manager.control.seats[1]["metadata"]["delegation_status"] == "active"
    with tempfile.TemporaryDirectory() as temporary:
        manager, calls = fixture(Path(temporary))
        manager.control.match["metadata"]["recovery_checkpoint"]["native_semantic_identity"].pop("instance-2")
        expect_error(lambda: manager.recover_match(MATCH), "checkpoint_semantic_identity_missing_for_instance:instance-2")
        assert calls["memory"] == calls["start"] == 0
    with tempfile.TemporaryDirectory() as temporary:
        manager, calls = fixture(Path(temporary), delegated=True)
        manager.control.match["metadata"]["recovery_checkpoint"].pop("native_restore_roster")
        expect_error(lambda: manager.set_match_seat_delegation(MATCH, 1, delegated=False),
                     "checkpoint_semantic_identity_missing_for_instance:instance-1")
        assert manager.control.seats[1]["metadata"]["delegation_status"] == "active"
    with tempfile.TemporaryDirectory() as temporary:
        manager, calls = fixture(Path(temporary))
        checkpoint = manager.control.match["metadata"]["recovery_checkpoint"]
        checkpoint["maintenance_operation_id"] = "maintenance-retry"
        assert manager.checkpoint_match(MATCH, operation_id="maintenance-retry")["already_captured"]
        manager.recover_match(MATCH, operation_id="maintenance-retry")
        assert manager.recover_match(MATCH, operation_id="maintenance-retry")["already_recovered"]
        assert calls["memory"] == calls["start"] == 1
    print(json.dumps({"passed": True, "verified_host_materialization": True,
        "source_corruption_preserves_previous_host": True, "returning_human_identity_validated": True,
        "continuous_ai_identity_exact": True, "failed_reclaim_restores_previous_roster": True,
        "operation_response_replay_idempotent": True}))

if __name__ == "__main__": main()
