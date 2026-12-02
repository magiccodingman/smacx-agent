#!/usr/bin/env python3
"""A mixed full backup retains live data and released-history metadata."""
from io import BytesIO
import json
from pathlib import Path
import tarfile
import tempfile
from smacx_control import ControlPlane
from smacx_docker import DockerNotFound
from smacx_operations import OperationsManager
from smacx_store import MemoryScope, SmacxStore
from smacx_worker_manager import WorkerManager

class Docker:
    def __init__(self): self.volumes = set(); self.inspections = []
    def inspect_volume(self, name):
        self.inspections.append(name)
        if name not in self.volumes: raise DockerNotFound("No such volume: " + name)
        return {"Name": name}
    def require_owned(self, *args, **kwargs): pass
    def remove_volume(self, name): self.volumes.remove(name)

def main():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        store = SmacxStore(root / "state.sqlite3")
        control = ControlPlane(store, root / "secrets")
        control.create_agent("Fixture", agent_id="agent-fixture")
        source = control.register_game_source("Synthetic", str(root), "0" * 64)
        runtime = control.register_runtime("Synthetic", "image", "synthetic-image")
        docker = Docker()
        for name, status in (("running", "running"), ("parked", "parked"), ("retired", "parked")):
            created = control.create_solo_match(name, "agent-fixture", match_id="match-" + name)
            instance = "instance-" + name
            scope = MemoryScope("match-" + name, "agent-fixture", created["perspective"]["perspective_id"])
            store.register_instance(instance_id=instance, scope=scope)
            secret = control.vault.put("worker." + instance + ".bridge_token", "synthetic-secret")
            control.put_worker_spec(instance, source["game_source_id"], runtime["runtime_id"],
                "synthetic-image", "worker-" + name, "volume-" + name, secret["secret_id"],
                network={"secret_volume": "secret-" + name})
            control.update_worker_observation(instance, desired_status=status, observed_status=status)
            control.update_match_lifecycle("match-" + name, status)
            docker.volumes.update({"volume-" + name, "secret-" + name})
        manager = object.__new__(WorkerManager)
        manager.store = store; manager.control = control; manager.docker = docker
        manager.control_data_volume = "control-fixture"
        manager.park_worker = lambda _: {"ok": True}
        final_archive = root / "campaigns/match-retired/native/instance-retired.sav.zst"
        def compact(_, **kwargs):
            assert kwargs["completed"]
            final_archive.parent.mkdir(parents=True)
            final_archive.write_bytes(b"synthetic final archive")
            return {"final_preserved": True}
        manager.compact_worker_state = compact
        manager.retire_completed_worker("instance-retired", preserve_final=True)
        operations = OperationsManager(control, data_root=root, worker_manager=manager)
        backed_up = []
        def backup_volume(relative, instance, volume):
            # Only external volume transport is replaced. Missing live volumes
            # still propagate through the actual backup orchestration.
            docker.inspect_volume(volume)
            backed_up.append(instance)
            target = operations.backup_root / relative / "workers" / (instance + ".tar.gz")
            target.parent.mkdir(parents=True, exist_ok=True)
            data = b"synthetic worker data"
            with tarfile.open(target, "w:gz") as archive:
                info = tarfile.TarInfo("state.txt"); info.size = len(data)
                archive.addfile(info, BytesIO(data))
        operations._backup_worker_volume = backup_volume
        backup = operations.create_backup(include_secrets=False, include_workers=True)
        assert backup["status"] == "complete"
        bundle = operations.backup_root / backup["relative_path"]
        manifest = json.loads((bundle / "manifest.json").read_text())
        assert set(backed_up) == {"instance-running", "instance-parked"}
        assert manifest["released_workers"] == [{
            "instance_id": "instance-retired", "volume_name": "volume-retired",
            "storage_released": True, "retained_history": "database_and_campaign_archive"}]
        assert len(manifest["workers"]) == 2
        with tarfile.open(bundle / "campaigns.tar.gz") as archive:
            assert any(name.endswith("instance-retired.sav.zst") for name in archive.getnames())
        docker.volumes.remove("volume-running")
        try: operations.create_backup(include_secrets=False, include_workers=True)
        except DockerNotFound as error: assert "volume-running" in str(error)
        else: raise AssertionError("Missing live worker volume was silently omitted")
        assert any(row["status"] == "invalid" for row in operations.list_backups())
        # A retired status alone does not excuse an unconfirmed storage release.
        spec = control.get_worker_spec("instance-retired")
        control.update_worker_network("instance-retired", {**spec["network"], "storage_released": False})
        docker.volumes.add("volume-running")
        try: operations.create_backup(include_secrets=False, include_workers=True)
        except DockerNotFound as error: assert "volume-retired" in str(error)
        else: raise AssertionError("Unconfirmed retirement was silently omitted")
    print(json.dumps({"passed": True, "mixed_backup_succeeds": True,
        "final_archive_retained": True, "missing_live_volume_fails_closed": True,
        "release_marker_required": True}))

if __name__ == "__main__": main()
