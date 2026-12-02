"""Durable, session-scoped fences for uncertain native command delivery.

A marker is fsynced before sending. Process exit or a lost reply therefore
cannot make an unacknowledged mutation safe to replay. Only a definitive reply
or proof of non-dispatch resolves it. Recovery uses a new native session, or
operator reconciliation of this exact invocation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time
import uuid
from typing import Mapping, Any


class NativeOutcomeFence:
    def __init__(self, root: Path):
        self.root = root

    def path(self, identity: Mapping[str, Any]) -> Path:
        scope = [str(identity.get(key) or "") for key in ("match_id", "session_id")]
        digest = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
        return self.root / (digest + ".json")

    def _sync_directory(self) -> None:
        descriptor = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def pending(self, identity: Mapping[str, Any]) -> dict | None:
        try:
            raw = self.path(identity).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except UnicodeError:
            return {"state": "outcome_unknown", "invocation_id": "unreadable-fence"}
        try:
            record = json.loads(raw)
            if not isinstance(record, dict) or not record.get("invocation_id"):
                raise ValueError("invalid native outcome fence")
            return record
        except (ValueError, TypeError):
            return {"state": "outcome_unknown", "invocation_id": "unreadable-fence"}

    def begin(self, identity: Mapping[str, Any], command: str) -> dict:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        record = {"schema": "smacx.native-outcome-fence.v1",
                  "state": "dispatch_pending_or_unknown", "invocation_id": uuid.uuid4().hex,
                  "match_id": str(identity.get("match_id") or ""),
                  "session_id": str(identity.get("session_id") or ""),
                  "selected_action": command, "created_unix": time.time()}
        descriptor = os.open(self.path(identity), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(record, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        self._sync_directory()
        return record

    def resolve(self, identity: Mapping[str, Any], invocation_id: str) -> None:
        record = self.pending(identity)
        if record is None:
            return
        if record.get("invocation_id") != invocation_id:
            raise OSError("native outcome fence ownership changed")
        self.path(identity).unlink()
        self._sync_directory()
