#!/usr/bin/env python3
"""A delayed harness start cannot cross a captured maintenance boundary."""
import json
import threading
from types import SimpleNamespace
from smacx_harness_manager import HarnessManager, HarnessManagerError


def main():
    lock = threading.RLock()
    match = {"metadata": {}}
    run = {"match_id": "match-gate", "desired_status": "running"}
    started = []
    reached = threading.Event()
    attempted = threading.Event()
    result = []

    def get_run(_run_id):
        reached.set()
        return run

    manager = HarnessManager.__new__(HarnessManager)
    manager.worker_manager = SimpleNamespace(_lifecycle_lock=lock)
    manager.control = SimpleNamespace(get_harness_run=get_run, get_match=lambda _ident: match)
    manager._start_run_locked = lambda *args, **kwargs: started.append(True) or {"started": True}

    def start():
        attempted.set()
        try:
            manager.start_run("run-gate")
        except HarnessManagerError as exc:
            result.append(str(exc))

    with lock:
        thread = threading.Thread(target=start, daemon=True)
        thread.start()
        assert attempted.wait(1)
        assert not reached.wait(0.05), "start read state outside lifecycle serialization"
        match["metadata"]["maintenance_operation_in_progress"] = "operation-gate"
    thread.join(2)
    assert not thread.is_alive() and result == ["match_maintenance_in_progress"]
    assert not started and run["desired_status"] == "running"
    match["metadata"]["maintenance_operation_in_progress"] = None
    assert manager.start_run("run-gate") == {"started": True}
    assert started == [True]
    print(json.dumps({"event": "pass", "delayed_start_fenced": True, "successful_recovery_unblocks": True}))


if __name__ == "__main__":
    main()
