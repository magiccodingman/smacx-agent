#!/usr/bin/env python3
"""Compression deferrals require a current host outcome and remain bounded."""
import json
import time
from harness_continuation_contract_test import ContractHarnessManager, FakeControl, FakeWorkerManager, marker
from smacx_docker import DockerNotFound
from smacx_harness_manager import RUNTIME_DEFERRAL_FILE


def fixture():
    control, worker = FakeControl(), FakeWorkerManager()
    worker.progress = marker("r1", 1)
    control.run["metadata"]["runtime_invocation_id"] = "a" * 32
    manager = ContractHarnessManager(control, worker)
    manager.outcome = {"schema": "smacx.runtime-deferral.v1", "run_id": control.run["run_id"],
                       "invocation_id": "a" * 32, "reason": "compression_lock_contended"}
    manager.reads = 0

    def read(_name, path, *, max_bytes):
        assert path == RUNTIME_DEFERRAL_FILE and max_bytes == 4096
        manager.reads += 1
        if manager.outcome is None:
            raise DockerNotFound("no runtime outcome")
        return manager.outcome if isinstance(manager.outcome, bytes) else json.dumps(manager.outcome).encode()

    manager.docker.read_container_file = read
    manager.docker.container_logs = lambda *_args, **_kw: "SMACX_RUNTIME_DEFER compression_lock_contended"
    return control, worker, manager


def main():
    control, worker, manager = fixture()
    control.run["metadata"]["consecutive_clean_yields_without_progress"] = 2
    first = manager.reconcile_once()
    assert first["continued"] == first["operator_required"] == manager.start_count == 0
    assert control.run["status"] == "restarting"
    metadata = control.run["metadata"]
    assert metadata["runtime_defer_count"] == 1
    assert metadata["consecutive_clean_yields_without_progress"] == 2
    deadline = metadata["runtime_defer_until_unix"]
    manager.reconcile_once()
    assert control.run["metadata"]["runtime_defer_until_unix"] == deadline
    assert control.run["metadata"]["runtime_defer_count"] == 1
    control.run["metadata"]["runtime_defer_until_unix"] = time.time() - 1
    resumed = manager.reconcile_once()
    assert resumed["continued"] == manager.start_count == 1
    assert not control.incidents and not worker.quarantines

    for invalid in (None, b"not json", [], {"invocation_id": "stale"}, {"run_id": "another-run"},
                    {"reason": "model_decided_to_wait"}, {"schema": "unknown"}):
        control, worker, manager = fixture()
        control.run["metadata"]["consecutive_clean_yields_without_progress"] = 2
        manager.outcome = ({**manager.outcome, **invalid} if isinstance(invalid, dict) else invalid)
        result = manager.reconcile_once()
        assert result["operator_required"] == 1, invalid
        assert control.run["last_error"] == "harness_clean_yield_no_progress"
        assert manager.start_count == 0

    control, worker, manager = fixture()
    control.run["metadata"].update(runtime_defer_count=5, runtime_defer_invocation="previous",
                                   consecutive_clean_yields_without_progress=2)
    exhausted = manager.reconcile_once()
    assert exhausted["operator_required"] == 1 and manager.start_count == 0
    assert control.run["metadata"]["runtime_defer_exhausted"] is True
    assert worker.quarantines == ["match-continuation"]

    control, worker, manager = fixture()
    worker.progress = {"available": False}
    seen = []
    manager._observe_bridge_unavailable = lambda *_args: seen.append(True) or False
    manager.reconcile_once()
    assert seen == [True] and manager.reads == 0 and manager.start_count == 0

    control, worker, manager = fixture()
    worker.progress["final_score_completed"] = True
    manager.reconcile_once()
    assert control.run["status"] == "completed" and manager.start_count == 0

    control, worker, manager = fixture()
    control.run["restart_policy"]["restart_on_clean_exit"] = False
    manager.reconcile_once()
    assert control.run["status"] == "error" and manager.start_count == 0
    print(json.dumps({"event": "pass", "host_outcome_only": True,
                      "stale_invocation_rejected": True, "bounded_deferral": True,
                      "outage_and_completion_policies_preserved": True}))


if __name__ == "__main__":
    main()
