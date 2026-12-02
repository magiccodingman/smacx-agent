"""Canonical, append-only campaign journals and compact AI notebook state.

The platform database coordinates processes and provides rebuildable query
indexes.  The files managed here are the portable authority for one agent's
fair-play perspective and timeline.  Native saves and provider transcripts are
referenced by digest; they are deliberately not committed to the journal Git
repository.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import ExitStack, contextmanager
import copy
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Iterator, Mapping
import uuid

from smacx_store import MemoryScope


IDENTITY = re.compile(r"^[A-Za-z0-9_-]{8,96}$")
KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
COLLECTION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_EVENT_BYTES = 256_000
MAX_NOTE_BYTES = 24_000
MAX_REPLAY_CACHE_ENTRIES = 8
MAX_PREFIX_CACHE_ENTRIES = 16
MAX_TIMELINE_DEPTH = 64


class JournalError(RuntimeError):
    pass


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def _safe_identity(value: str, name: str) -> str:
    if not IDENTITY.fullmatch(str(value or "")):
        raise JournalError(f"invalid_{name}")
    return str(value)


def _safe_key(value: str, name: str = "key") -> str:
    if not KEY.fullmatch(str(value or "")):
        raise JournalError(f"invalid_{name}")
    return str(value)


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


class CampaignJournal:
    """One installation's durable, timeline-aware campaign journal tree."""

    schema = "smacx.campaign-journal.v1"

    def __init__(self, root: Path | None = None, *,
                 timeline_resolver: Callable[[MemoryScope], str] | None = None) -> None:
        configured = os.environ.get("SMACX_CAMPAIGN_ROOT", "")
        if root is None:
            if configured:
                root = Path(configured)
            else:
                database = Path(os.environ.get("SMACX_DB_PATH", "/var/lib/smacx/smacx.sqlite3"))
                root = database.parent / "campaigns"
        self.root = root.expanduser().resolve()
        self._timeline_resolver = timeline_resolver
        self._replay_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._prefix_indexes: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._idempotency_event_index: dict[str, dict[str, Any]] = {}
        self._recovered_heads: dict[str, tuple[Any, ...]] = {}
        self._cache_lock = threading.RLock()

    def timeline_id(self, scope: MemoryScope, requested: str = "") -> str:
        _safe_identity(scope.match_id, "match_id")
        _safe_identity(scope.agent_id, "agent_id")
        _safe_identity(scope.perspective_id, "perspective_id")
        value = requested
        if not value and self._timeline_resolver is not None:
            value = self._timeline_resolver(scope)
        if not value:
            value = os.environ.get("SMACX_TIMELINE_ID", "timeline-main")
        return _safe_identity(value, "timeline_id")

    def perspective_root(self, scope: MemoryScope, timeline_id: str = "") -> Path:
        timeline = self.timeline_id(scope, timeline_id)
        return (self.root / scope.match_id / "perspectives" / scope.agent_id
                / scope.perspective_id / "timelines" / timeline)

    @contextmanager
    def _locked(self, path: Path, *, shared: bool = False) -> Iterator[None]:
        path.mkdir(parents=True, exist_ok=True)
        lock_path = path / ".journal.lock"
        with lock_path.open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _load(path: Path, default: Any) -> Any:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return default

    def _manifest(self, scope: MemoryScope, timeline_id: str) -> dict[str, Any]:
        path = self.perspective_root(scope, timeline_id)
        manifest = self._load(path / "manifest.json", {})
        if isinstance(manifest, dict) and manifest.get("schema") == self.schema:
            return manifest
        now = time.time()
        return {
            "schema": self.schema,
            "match_id": scope.match_id,
            "agent_id": scope.agent_id,
            "perspective_id": scope.perspective_id,
            "timeline_id": self.timeline_id(scope, timeline_id),
            "parent_timeline_id": None,
            "forked_from_event_hash": None,
            "sequence": 0,
            "head_hash": "0" * 64,
            "last_turn": None,
            "last_year": None,
            "created_unix": now,
            "updated_unix": now,
        }

    def _validate_event(self, event, scope, timeline, sequence, previous, filename):
        if not isinstance(event, dict):
            raise JournalError("journal_invalid_event")
        if (event.get("schema") != "smacx.campaign-event.v1"
                or any(event.get(key) != value for key, value in (
                    ("match_id", scope.match_id), ("agent_id", scope.agent_id),
                    ("perspective_id", scope.perspective_id), ("timeline_id", timeline)))
                or type(event.get("sequence")) is not int or event["sequence"] != sequence
                or not re.fullmatch(r"journal-[0-9a-f]{32}", str(event.get("event_id", "")))
                or filename != f"{sequence:012d}-{event['event_id']}.json"
                or not isinstance(event.get("payload"), dict)
                or (event.get("session_id") is not None and not IDENTITY.fullmatch(str(event["session_id"])))
                or (event.get("idempotency_key") is not None and not KEY.fullmatch(str(event["idempotency_key"])))
                or any(event.get(field) is not None and type(event[field]) is not int for field in ("turn", "year"))
                or type(event.get("recorded_unix")) not in (int, float)
                or not math.isfinite(event["recorded_unix"])
                or not KEY.fullmatch(str(event.get("event_type", "")))
                or event.get("previous_hash") != previous):
            raise JournalError("journal_invalid_event_identity_or_chain")
        body = {key: value for key, value in event.items() if key != "event_hash"}
        actual = hashlib.sha256(previous.encode("ascii") + _canonical(body)).hexdigest()
        if event.get("event_hash") != actual:
            raise JournalError("journal_invalid_event_hash")

    def _validated_manifest(self, scope: MemoryScope, timeline: str) -> dict[str, Any]:
        path = self.perspective_root(scope, timeline) / "manifest.json"
        raw = self._load(path, None)
        if path.exists() and (not isinstance(raw, dict) or raw.get("schema") != self.schema):
            raise JournalError("journal_invalid_manifest")
        manifest = self._manifest(scope, timeline) if raw is None else raw
        if (type(manifest.get("sequence")) is not int or manifest["sequence"] < 0
                or not re.fullmatch(r"[0-9a-f]{64}", str(manifest.get("head_hash", "")))
                or any(manifest.get(key) != value for key, value in (
                    ("match_id", scope.match_id), ("agent_id", scope.agent_id),
                    ("perspective_id", scope.perspective_id), ("timeline_id", timeline)))):
            raise JournalError("journal_invalid_manifest_identity_or_head")
        return manifest

    def _prefix_index_locked(self, scope: MemoryScope, timeline: str,
                             target_hash: str) -> tuple[list[dict[str, Any]], int]:
        """Verify a required immutable prefix, retaining addresses, not payloads.

        An ancestor's discarded suffix is intentionally not validated. Cached
        prefixes are append-only protocol data; each event returned to a caller
        is still checked against its verified predecessor and recorded hash.
        """
        if not re.fullmatch(r"[0-9a-f]{64}", target_hash):
            raise JournalError("invalid_journal_fork_hash")
        if target_hash == "0" * 64:
            return [], 0
        directory = self.perspective_root(scope, timeline) / "events"
        signature = directory.stat().st_mtime_ns if directory.is_dir() else None
        key = str(directory)
        with self._cache_lock:
            index = self._prefix_indexes.get(key)
            if index is not None and index["signature"] == signature \
                    and target_hash in index["hashes"]:
                self._prefix_indexes.move_to_end(key)
                return index["entries"], index["hashes"][target_hash]
        files = sorted(directory.glob("*.json")) if directory.is_dir() else []
        # Another writer may have appended a suffix. Preserve the verified
        # prefix only if its complete filename/sequence chain is unchanged.
        if index is None or len(files) < len(index["entries"]) or any(
                file.name != entry["filename"]
                for file, entry in zip(files, index["entries"])):
            index = {"entries": [], "hashes": {}, "signature": None}
        else:
            index = {"entries": list(index["entries"]),
                     "hashes": dict(index["hashes"]), "signature": signature}
        entries = index["entries"]
        if target_hash not in index["hashes"]:
            previous = entries[-1]["event_hash"] if entries else "0" * 64
            for file in files[len(entries):]:
                event = self._load(file, None)
                sequence = len(entries) + 1
                self._validate_event(event, scope, timeline, sequence, previous, file.name)
                entry = {"filename": file.name, "sequence": sequence,
                         "event_id": event["event_id"], "event_hash": event["event_hash"],
                         "previous_hash": previous}
                entries.append(entry)
                previous = event["event_hash"]
                index["hashes"][previous] = sequence
                if previous == target_hash:
                    break
        if target_hash not in index["hashes"]:
            raise JournalError("journal_timeline_target_not_found")
        index["signature"] = signature
        with self._cache_lock:
            self._prefix_indexes[key] = index
            self._prefix_indexes.move_to_end(key)
            while len(self._prefix_indexes) > MAX_PREFIX_CACHE_ENTRIES:
                self._prefix_indexes.popitem(last=False)
        return entries, index["hashes"][target_hash]

    @contextmanager
    def _verified_history(self, scope: MemoryScope, timeline: str, *,
                          target_hash: str | None = None,
                          locked_timeline: str = "", recover_active: bool = False,
                          forbidden_timeline: str = "", root_locked: bool = False):
        """Hold the active child and its ancestors while reading exact prefixes.

        Locks are acquired child-to-parent, matching replay/fork traversal. No
        writer holds a parent lock while trying to acquire a child lock.
        """
        segments: list[dict[str, Any]] = []
        visited: set[str] = set()
        with ExitStack() as locks:
            if not root_locked:
                locks.enter_context(self._locked(self.root, shared=True))
            def visit(current: str, cutoff: str | None, *, active: bool = False):
                if current == forbidden_timeline or current in visited or len(visited) >= MAX_TIMELINE_DEPTH:
                    raise JournalError("journal_timeline_cycle_or_depth")
                visited.add(current)
                path = self.perspective_root(scope, current)
                if current != locked_timeline:
                    locks.enter_context(self._locked(path))
                manifest = (self._recover_suffix_locked(scope, current, path)
                            if active and recover_active else self._validated_manifest(scope, current))
                parent = manifest.get("parent_timeline_id")
                if parent:
                    parent_id = _safe_identity(str(parent), "parent_timeline_id")
                    fork_hash = str(manifest.get("forked_from_event_hash") or "")
                    if not re.fullmatch(r"[0-9a-f]{64}", fork_hash):
                        raise JournalError("invalid_journal_fork_hash")
                    visit(parent_id, fork_hash)
                required = str(manifest["head_hash"]) if cutoff is None else cutoff
                entries, count = self._prefix_index_locked(scope, current, required)
                segments.append({"timeline_id": current, "manifest": manifest,
                                 "entries": entries, "count": count, "head_hash": required})
            visit(timeline, target_hash, active=True)
            yield segments

    def _read_indexed_event(self, scope, segment, entry):
        timeline = segment["timeline_id"]
        file = self.perspective_root(scope, timeline) / "events" / entry["filename"]
        event = self._load(file, None)
        self._validate_event(event, scope, timeline, entry["sequence"],
                             entry["previous_hash"], entry["filename"])
        if event["event_hash"] != entry["event_hash"]:
            raise JournalError("journal_verified_prefix_changed")
        return event

    def _recover_suffix_locked(self, scope, timeline, path):
        """Reconcile installed canonical events before returning/allocating a head.

        Only a completely verified unique chain may advance the manifest. The
        directory/head memo is disposable and is updated only after our writes.
        """
        raw_manifest = self._load(path / "manifest.json", None)
        if (path / "manifest.json").exists() and (not isinstance(raw_manifest, dict)
                or raw_manifest.get("schema") != self.schema
                or type(raw_manifest.get("sequence")) is not int):
            raise JournalError("journal_invalid_manifest")
        manifest = self._manifest(scope, timeline)
        directory = path / "events"
        signature = (directory.stat().st_mtime_ns if directory.is_dir() else None,
                     manifest.get("sequence"), manifest.get("head_hash"), manifest.get("last_event_id"))
        if any(manifest.get(key) != value for key, value in (
                ("match_id", scope.match_id), ("agent_id", scope.agent_id),
                ("perspective_id", scope.perspective_id), ("timeline_id", timeline))):
            raise JournalError("journal_invalid_manifest_identity")
        if self._recovered_heads.get(str(path)) == signature:
            return manifest
        head_sequence = int(manifest.get("sequence") or 0)
        recovered = dict(manifest)
        files = sorted(directory.glob("*.json")) if directory.is_dir() else []
        if head_sequence < 0 or head_sequence > len(files):
            raise JournalError("journal_manifest_sequence_mismatch")
        entries, verified_count = self._prefix_index_locked(
            scope, timeline, str(manifest.get("head_hash") or ""))
        if verified_count != head_sequence:
            raise JournalError("journal_manifest_head_mismatch")
        previous = entries[head_sequence - 1]["event_hash"] if head_sequence else "0" * 64
        if head_sequence:
            tail_id = entries[head_sequence - 1]["event_id"]
            if manifest.get("last_event_id") not in (None, tail_id):
                raise JournalError("journal_manifest_tail_mismatch")
            recovered["last_event_id"] = tail_id
        for sequence, event_file in enumerate(files[head_sequence:], head_sequence + 1):
            event = self._load(event_file, None)
            self._validate_event(event, scope, timeline, sequence, previous, event_file.name)
            previous = event["event_hash"]
            recovered.update(sequence=sequence, head_hash=previous,
                last_event_id=event["event_id"], updated_unix=event["recorded_unix"])
            for field in ("turn", "year"):
                if event.get(field) is not None:
                    recovered["last_" + field] = event[field]
        if len(files) > head_sequence:
            _atomic_json(path / "manifest.json", recovered)
            self._replay_cache.pop(str(path), None)
            self._update_catalog(scope, timeline, recovered)
        self._recovered_heads[str(path)] = (signature[0], recovered["sequence"], recovered["head_hash"], recovered.get("last_event_id"))
        while len(self._recovered_heads) > MAX_PREFIX_CACHE_ENTRIES:
            self._recovered_heads.pop(next(iter(self._recovered_heads)))
        return recovered

    def append(
        self,
        scope: MemoryScope,
        event_type: str,
        payload: Mapping[str, Any],
        *,
        session_id: str | None = None,
        turn: int | None = None,
        year: int | None = None,
        timeline_id: str = "",
        commit_reason: str = "",
        idempotency_key: str = "",
    ) -> dict[str, Any]:
        event_type = _safe_key(event_type, "journal_event_type")
        if session_id:
            _safe_identity(session_id, "session_id")
        if idempotency_key:
            _safe_key(idempotency_key, "journal_idempotency_key")
        timeline = self.timeline_id(scope, timeline_id)
        path = self.perspective_root(scope, timeline)
        candidate = dict(payload)
        if len(_canonical(candidate)) > MAX_EVENT_BYTES:
            raise JournalError("journal_event_too_large")
        # Backups take the exclusive form of the root lock. An archive can
        # therefore never split an event write from its manifest/head update.
        with self._locked(self.root, shared=True), self._locked(path):
            manifest = self._recover_suffix_locked(scope, timeline, path)
            events_directory = path / "events"
            prior_events_signature = events_directory.stat().st_mtime_ns if events_directory.is_dir() else None
            if idempotency_key:
                marker_name = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
                marker = self._load(path / "idempotency" / f"{marker_name}.json", {})
                event_name = str(marker.get("event_file") or "") \
                    if isinstance(marker, Mapping) else ""
                existing = self._load(path / "events" / event_name, None) \
                    if event_name else None
                if isinstance(existing, dict) \
                        and existing.get("idempotency_key") == idempotency_key:
                    self._validate_event(existing, scope, timeline, existing["sequence"],
                                         existing["previous_hash"], event_name)
                    if existing["sequence"] > manifest["sequence"]:
                        raise JournalError("journal_uncommitted_idempotency_event")
                    return existing
                # Recover marker loss from canonical events. Cache only the
                # key-to-filename index, never event authority. A changed event
                # directory (including a crash-created orphan) rebuilds it.
                # New keys must not reparse every prior Huge-map batch.
                directory = path / "events"
                signature = directory.stat().st_mtime_ns if directory.is_dir() else None
                with self._cache_lock:
                    index = self._idempotency_event_index.get(str(path))
                    if index is None or index["signature"] != signature:
                        names = {}
                        for event_file in sorted(directory.glob("*.json")) if directory.is_dir() else ():
                            item = self._load(event_file, None)
                            if isinstance(item, dict) and item.get("idempotency_key"):
                                names[item["idempotency_key"]] = event_file.name
                        index = {"signature": signature, "names": names}
                        self._idempotency_event_index[str(path)] = index
                        while len(self._idempotency_event_index) > 2:
                            self._idempotency_event_index.pop(next(iter(self._idempotency_event_index)))
                    event_name = index["names"].get(idempotency_key)
                existing = self._load(directory / event_name, None) if event_name else None
                if isinstance(existing, dict) and existing.get("idempotency_key") == idempotency_key:
                    _atomic_json(path / "idempotency" / f"{marker_name}.json", {
                        "idempotency_key": idempotency_key, "event_file": event_name,
                        "event_id": existing.get("event_id"), "sequence": existing.get("sequence")})
                    self._validate_event(existing, scope, timeline, existing["sequence"],
                                         existing["previous_hash"], event_name)
                    if existing["sequence"] > manifest["sequence"]:
                        raise JournalError("journal_uncommitted_idempotency_event")
                    return existing
            sequence = int(manifest.get("sequence") or 0) + 1
            previous = str(manifest.get("head_hash") or "0" * 64)
            body = {
                "schema": "smacx.campaign-event.v1",
                "event_id": "journal-" + uuid.uuid4().hex,
                "sequence": sequence,
                "event_type": event_type,
                "match_id": scope.match_id,
                "agent_id": scope.agent_id,
                "perspective_id": scope.perspective_id,
                "timeline_id": timeline,
                "session_id": session_id,
                "turn": turn,
                "year": year,
                "recorded_unix": time.time(),
                "previous_hash": previous,
                "idempotency_key": idempotency_key or None,
                "payload": candidate,
            }
            body["event_hash"] = hashlib.sha256(previous.encode("ascii") + _canonical(body)).hexdigest()
            event_path = path / "events" / f"{sequence:012d}-{body['event_id']}.json"
            _atomic_json(event_path, body)
            manifest.update({
                "sequence": sequence,
                "head_hash": body["event_hash"],
                "last_event_id": body["event_id"],
                "last_turn": turn if turn is not None else manifest.get("last_turn"),
                "last_year": year if year is not None else manifest.get("last_year"),
                "updated_unix": body["recorded_unix"],
            })
            _atomic_json(path / "manifest.json", manifest)
            if idempotency_key:
                _atomic_json(path / "idempotency" / f"{marker_name}.json", {
                    "idempotency_key": idempotency_key,
                    "event_file": event_path.name,
                    "event_id": body["event_id"],
                    "sequence": sequence,
                })
            self._recovered_heads[str(path)] = ((path / "events").stat().st_mtime_ns,
                                                sequence, body["event_hash"], body["event_id"])
            self._update_catalog(scope, timeline, manifest)
            cache_key = str(path)
            with self._cache_lock:
                index = self._idempotency_event_index.get(cache_key)
                if index is not None and index["signature"] != prior_events_signature:
                    self._idempotency_event_index.pop(cache_key, None)
                    index = None
                if index is not None:
                    if idempotency_key: index["names"][idempotency_key] = event_path.name
                    index["signature"] = (path / "events").stat().st_mtime_ns
                cached = self._replay_cache.get(cache_key)
                if isinstance(cached, dict) \
                        and cached.get("manifest", {}).get("head_hash") == previous:
                    self._apply_event(cached, body)
                    cached["manifest"] = dict(manifest)
            if commit_reason:
                self._git_commit(scope.match_id, f"{commit_reason} [{timeline} #{sequence}]")
            return body

    def project_state(
        self,
        scope: MemoryScope,
        state: Mapping[str, Any],
        *,
        timeline_id: str = "",
    ) -> Path:
        path = self.perspective_root(scope, timeline_id) / "state" / "working-state.json"
        payload = {
            "schema": "smacx.campaign-working-state.v1",
            "scope": {
                "match_id": scope.match_id,
                "agent_id": scope.agent_id,
                "perspective_id": scope.perspective_id,
                "timeline_id": self.timeline_id(scope, timeline_id),
            },
            "projected_unix": time.time(),
            "state": dict(state),
        }
        with self._locked(self.root, shared=True):
            _atomic_json(path, payload)
        return path

    def notebook(
        self,
        scope: MemoryScope,
        action: str,
        *,
        collection: str = "notes",
        key: str = "",
        title: str = "",
        content: str = "",
        tags: list[str] | None = None,
        status: str = "active",
        turn: int | None = None,
        year: int | None = None,
        session_id: str | None = None,
        timeline_id: str = "",
        cursor: str = "",
        limit: int = 24,
        query: str = "",
    ) -> dict[str, Any]:
        if not COLLECTION.fullmatch(collection):
            raise JournalError("invalid_notebook_collection")
        base = self.perspective_root(scope, timeline_id) / "notebook" / collection
        replayed = self.replay(scope, timeline_id)
        entries = replayed.get("notebook", {}).get(collection, {})
        if not isinstance(entries, dict):
            entries = {}
        if action == "list":
            try:
                offset = int(cursor.removeprefix("offset-")) if cursor else 0
            except ValueError as exc:
                raise JournalError("invalid_notebook_cursor") from exc
            if offset < 0 or offset > 1_000_000:
                raise JournalError("invalid_notebook_cursor")
            page_size = min(max(int(limit), 1), 50)
            terms = [term.casefold() for term in re.findall(
                r"[\w'-]+", str(query), re.UNICODE,
            )[:12]]
            source = [dict(value) for value in entries.values()
                      if isinstance(value, dict) and value.get("status") != "deleted"]
            source.sort(key=lambda item: float(item.get("updated_unix") or 0), reverse=True)
            if terms:
                source = [item for item in source if all(
                    term in " ".join((
                        str(item.get("title") or ""),
                        " ".join(str(tag) for tag in item.get("tags", ())),
                        str(item.get("content") or ""),
                    )).casefold() for term in terms
                )]

            def metadata(item: Mapping[str, Any]) -> dict[str, Any]:
                content_value = " ".join(str(item.get("content") or "").split())
                return {key: item.get(key) for key in (
                    "schema", "collection", "key", "revision", "title", "tags",
                    "status", "turn", "year", "updated_unix",
                ) if item.get(key) is not None} | {
                    "abstract": content_value[:237] + "..."
                    if len(content_value) > 240 else content_value,
                    "content_bytes": len(str(item.get("content") or "").encode("utf-8")),
                }

            items = [metadata(item) for item in source[offset:offset + page_size]]
            result = {
                "ok": True, "collection": collection, "items": items,
                "total_count": len(source), "cursor": cursor or None,
                "next_cursor": f"offset-{offset + len(items)}"
                if offset + len(items) < len(source) else None,
                "result_token_ceiling": 2048,
            }
            while items and max(1, (len(_canonical(result)) + 3) // 4) > 2048:
                items.pop()
                result["next_cursor"] = f"offset-{offset + len(items)}"
                result["truncated_by_token_ceiling"] = True
            return result
        key = _safe_key(key, "notebook_key")
        path = base / f"{key}.json"
        previous = entries.get(key, {})
        if action == "get":
            result = {"ok": bool(previous), "collection": collection,
                      "item": previous or None, "result_token_ceiling": 8192}
            if max(1, (len(_canonical(result)) + 3) // 4) > 8192:
                raise JournalError("notebook_result_budget_exhausted")
            return result
        if action not in {"put", "delete"}:
            raise JournalError("invalid_notebook_action")
        if action == "put":
            if not title.strip() or not content.strip():
                raise JournalError("notebook_title_and_content_required")
            if len(content.encode("utf-8")) > MAX_NOTE_BYTES:
                raise JournalError("notebook_content_too_large")
        revision = int(previous.get("revision") or 0) + 1
        item = {
            "schema": "smacx.notebook-entry.v1",
            "collection": collection,
            "key": key,
            "revision": revision,
            "title": title.strip()[:240] if action == "put" else str(previous.get("title") or key),
            "content": content.strip() if action == "put" else "",
            "tags": sorted({str(tag).strip()[:80] for tag in (tags or []) if str(tag).strip()})[:32],
            "status": status if action == "put" else "deleted",
            "turn": turn,
            "year": year,
            "updated_unix": time.time(),
        }
        event = self.append(
            scope, f"notebook.{action}", {"entry": item}, session_id=session_id,
            turn=turn, year=year, timeline_id=timeline_id,
        )
        # Human-readable entry files are a convenience projection. The event
        # above is the authority and can recreate this file after interruption.
        _atomic_json(path, item)
        return {"ok": True, "collection": collection, "item": item,
                "journal_event_id": event["event_id"]}

    def fork_timeline(
        self,
        scope: MemoryScope,
        new_timeline_id: str,
        *,
        native_save_sha256: str,
        from_event_hash: str = "",
        parent_timeline_id: str = "",
    ) -> dict[str, Any]:
        new_timeline_id = _safe_identity(new_timeline_id, "timeline_id")
        if not re.fullmatch(r"[0-9a-f]{64}", native_save_sha256):
            raise JournalError("invalid_native_save_digest")
        parent_timeline = self.timeline_id(scope, parent_timeline_id)
        if parent_timeline == new_timeline_id:
            raise JournalError("journal_timeline_cycle")
        path = self.perspective_root(scope, new_timeline_id)
        # Fork creation changes the ancestry lock graph. Serialize it with
        # the existing root/backup lock so conflicting fork requests cannot
        # acquire parent/child locks in opposite orders. Ordinary appends and
        # replay remain shared at the root and independent across timelines.
        with self._locked(self.root), self._locked(path):
            existing = (self._validated_manifest(scope, new_timeline_id)
                        if (path / "manifest.json").exists() else None)
            if existing is not None and (
                    existing.get("parent_timeline_id") != parent_timeline
                    or existing.get("native_save_sha256") != native_save_sha256
                    or (from_event_hash and existing.get("forked_from_event_hash") != from_event_hash)):
                raise JournalError("timeline_already_exists")
            with self._verified_history(scope, parent_timeline,
                                        target_hash=from_event_hash or None,
                                        forbidden_timeline=new_timeline_id,
                                        root_locked=True) as history:
                fork_hash = history[-1]["head_hash"]
                # Validate the actual bytes, not only a cached prefix index.
                for segment in history:
                    for entry in segment["entries"][:segment["count"]]:
                        self._read_indexed_event(scope, segment, entry)
                if existing is not None:
                    if (existing.get("parent_timeline_id") == parent_timeline
                            and existing.get("forked_from_event_hash") == fork_hash
                            and existing.get("native_save_sha256") == native_save_sha256):
                        return existing
                    raise JournalError("timeline_already_exists")
                manifest = self._manifest(scope, new_timeline_id)
                manifest.update({
                    "parent_timeline_id": parent_timeline,
                    "forked_from_event_hash": fork_hash,
                    "native_save_sha256": native_save_sha256,
                })
                _atomic_json(path / "manifest.json", manifest)
            self._update_catalog(scope, new_timeline_id, manifest)
            self._git_commit(scope.match_id, f"Fork timeline {new_timeline_id}")
            return manifest

    def verify(self, scope: MemoryScope, timeline_id: str = "") -> dict[str, Any]:
        """Verify the active chain and every inherited prefix under journal locks."""
        timeline = self.timeline_id(scope, timeline_id)
        count = inherited = 0
        previous = "0" * 64
        try:
            with self._verified_history(scope, timeline) as history:
                for segment in history:
                    for entry in segment["entries"][:segment["count"]]:
                        self._read_indexed_event(scope, segment, entry)
                    if segment["timeline_id"] != timeline:
                        inherited += segment["count"]
                own = history[-1]
                count, previous = own["count"], own["head_hash"]
                directory = self.perspective_root(scope, timeline) / "events"
                files = list(directory.glob("*.json")) if directory.is_dir() else []
                if count != own["manifest"]["sequence"] or count != len(files):
                    raise JournalError("manifest_head_mismatch")
            return {"ok": True, "events": count, "inherited_events": inherited,
                    "head_hash": previous, "errors": []}
        except JournalError as exc:
            return {"ok": False, "events": count, "inherited_events": inherited,
                    "head_hash": previous, "errors": [str(exc)]}

    def evidence_event(self, scope: MemoryScope, event_id: str) -> dict[str, Any]:
        """Resolve evidence only from the verified active perspective timeline."""
        if not re.fullmatch(r"journal-[0-9a-f]{32}", event_id):
            raise JournalError("evidence_event_scope_mismatch")
        timeline = self.timeline_id(scope)
        with self._verified_history(scope, timeline, recover_active=True) as history:
            for segment in history:
                for entry in segment["entries"][:segment["count"]]:
                    if entry["event_id"] == event_id:
                        return self._read_indexed_event(scope, segment, entry)
        raise JournalError("evidence_event_scope_mismatch")

    def effective_head(self, scope: MemoryScope, *, timeline_id: str = "") -> dict[str, Any]:
        """Capture a stable endpoint for pagination through inherited history."""
        timeline = self.timeline_id(scope, timeline_id)
        with self._verified_history(scope, timeline, recover_active=True) as history:
            last = next((segment["entries"][segment["count"] - 1]
                         for segment in reversed(history) if segment["count"]), None)
            return {"timeline_id": timeline,
                    "event_id": last["event_id"] if last else None,
                    "event_hash": last["event_hash"] if last else "0" * 64,
                    "events": sum(segment["count"] for segment in history)}

    def events_after(
        self, scope: MemoryScope, event_id: str | None = None, *,
        timeline_id: str = "", limit: int = 100,
        through_event_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Read verified effective history, preserving original ancestor IDs.

        The persisted event-ID cursor may lie in any inherited prefix. Only
        returned payloads are parsed once a prefix's address index is verified.
        """
        timeline = self.timeline_id(scope, timeline_id)
        for value in (event_id, through_event_id):
            if value is not None and not re.fullmatch(r"journal-[0-9a-f]{32}", value):
                raise JournalError("journal_projection_cursor_not_found")
        path = self.perspective_root(scope, timeline)
        rows: list[dict[str, Any]] = []
        with self._locked(self.root, shared=True), self._locked(path):
            manifest = self._recover_suffix_locked(scope, timeline, path)
            # This head has been validated or was written by this instance.
            # An idle poll must not parse the entire campaign to find its tail.
            if event_id is not None and event_id == manifest.get("last_event_id") \
                    and (through_event_id is None or through_event_id == event_id):
                return []
            with self._verified_history(scope, timeline, locked_timeline=timeline) as history:
                addresses = [(segment, entry) for segment in history
                             for entry in segment["entries"][:segment["count"]]]
                positions = {entry["event_id"]: index for index, (_, entry) in enumerate(addresses)}
                if event_id is not None and event_id not in positions:
                    raise JournalError("journal_projection_cursor_not_found")
                if through_event_id is not None and through_event_id not in positions:
                    raise JournalError("journal_projection_boundary_not_found")
                start = positions[event_id] + 1 if event_id is not None else 0
                end = positions[through_event_id] + 1 if through_event_id is not None else len(addresses)
                if start > end:
                    raise JournalError("journal_projection_cursor_after_boundary")
                for segment, entry in addresses[start:min(end, start + min(max(int(limit), 1), 500))]:
                    event = self._read_indexed_event(scope, segment, entry)
                    event["created_unix"] = event.get("recorded_unix")
                    event["source"] = "campaign_journal"
                    rows.append(event)
        return rows

    def latest_events(
        self, scope: MemoryScope, *, timeline_id: str = "", limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Read the newest canonical events without replaying the full history."""
        path = self.perspective_root(scope, timeline_id) / "events"
        result: list[dict[str, Any]] = []
        files = sorted(path.glob("*.json"), reverse=True) if path.is_dir() else []
        for event_path in files[:min(max(int(limit), 1), 500)]:
            event = self._load(event_path, None)
            if isinstance(event, dict):
                event["created_unix"] = event.get("recorded_unix")
                event["source"] = "campaign_journal"
                result.append(event)
        return result

    def replay(self, scope: MemoryScope, timeline_id: str = "", *, sections: Iterable[str] | None = None) -> dict[str, Any]:
        """Materialize a portable cache seed using only canonical journal files."""
        timeline = self.timeline_id(scope, timeline_id)
        path = self.perspective_root(scope, timeline)
        with self._locked(self.root, shared=True), self._locked(path):
            return self._replay_locked(scope, timeline, sections=sections)

    def _replay_locked(self, scope, timeline_id, *, sections=None):
        selected = frozenset(sections) if sections is not None else None
        def detached(state):
            return copy.deepcopy(state if selected is None else {key: value for key, value in state.items() if key in selected})
        path = self.perspective_root(scope, timeline_id)
        manifest = self._recover_suffix_locked(scope, self.timeline_id(scope, timeline_id), path)
        cache_key = str(path)
        with self._cache_lock:
            cached = self._replay_cache.get(cache_key)
            if isinstance(cached, dict) \
                    and cached.get("manifest", {}).get("head_hash") == manifest.get("head_hash"):
                self._replay_cache.move_to_end(cache_key)
                return detached(cached)
        state = self._materialize_timeline(
            scope, self.timeline_id(scope, timeline_id),
            target_hash=str(manifest.get("head_hash") or "0" * 64), visited=set(),
        )
        state["manifest"] = manifest
        with self._cache_lock:
            self._replay_cache[cache_key] = state
            self._replay_cache.move_to_end(cache_key)
            while len(self._replay_cache) > MAX_REPLAY_CACHE_ENTRIES:
                self._replay_cache.popitem(last=False)
        return detached(state)

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "facts": {}, "claims": {}, "beliefs": {}, "relationships": {},
            "commitments": {}, "goals": {}, "plans": {}, "summaries": {}, "notebook": {},
            "chat": {}, "chat_groups": {}, "chat_groups_snapshot_seen": False,
            "recent_actions": [], "lifecycle": [], "world_objects": {},
            "project_reports": {}, "plan_dependency_health": {},
            "world_observations": [], "world_continuity": "complete",
            "world_observation_cursor": 0, "observed_faction_identities": {},
        }

    def _materialize_timeline(
        self, scope: MemoryScope, timeline_id: str, *, target_hash: str,
        visited: set[str],
    ) -> dict[str, Any]:
        """Replay only verified ancestor prefixes and the requested child head.

        The caller holds the active timeline lock. Ancestors are locked in the
        same child-to-parent order and discarded future suffixes are irrelevant.
        """
        state = self._empty_state()
        with self._verified_history(scope, timeline_id, target_hash=target_hash,
                                    locked_timeline=timeline_id) as history:
            for segment in history:
                for entry in segment["entries"][:segment["count"]]:
                    self._apply_event(state, self._read_indexed_event(scope, segment, entry))
        return state

    @staticmethod
    def _apply_event(state: dict[str, Any], event: Mapping[str, Any]) -> None:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return
        kind = str(event.get("event_type") or "")
        if kind == "attention.plan_dependency_state":
            state["plan_dependency_health"] = dict(payload.get("states") or {})
        elif kind == "memory.fact":
            state["facts"][str(payload.get("key") or event["event_id"])] = payload
        elif kind.startswith("memory."):
            memory_kind = kind.split(".", 1)[1]
            memory_kind = {
                "claim": "claims", "belief": "beliefs",
                "relationship": "relationships", "commitment": "commitments",
                "goal": "goals", "plan": "plans", "summary": "summaries",
            }.get(memory_kind, memory_kind)
            record = payload.get("record")
            supplied = payload.get("record_input")
            if memory_kind in state and isinstance(record, dict):
                stable = next((str(record.get(name)) for name in (
                    "goal_key", "plan_key", "commitment_key", "actor_id", "section", "topic",
                ) if record.get(name) is not None), str(event["event_id"]))
                state[memory_kind][stable] = {
                    "input": supplied, "record": record,
                    "journal_event_id": event.get("event_id"),
                }
        elif kind.startswith("notebook."):
            entry = payload.get("entry")
            if isinstance(entry, dict):
                collection = str(entry.get("collection") or "notes")
                key = str(entry.get("key") or event["event_id"])
                state["notebook"].setdefault(collection, {})[key] = entry
        elif kind == "chat.message":
            message = dict(payload)
            message.setdefault("received_unix", event.get("recorded_unix"))
            message.setdefault("turn", event.get("turn"))
            message.setdefault("year", event.get("year"))
            message.setdefault(
                "acknowledged_unix",
                event.get("recorded_unix")
                if str(message.get("direction") or "") in {"outbound", "outgoing"}
                else None,
            )
            state["chat"][str(payload.get("message_uid") or event["event_id"])] = message
        elif kind == "chat.acknowledged":
            acknowledged = payload.get("message_uids")
            if isinstance(acknowledged, list):
                for message_uid in acknowledged:
                    message = state["chat"].get(str(message_uid))
                    if isinstance(message, dict):
                        message["acknowledged_unix"] = event.get("recorded_unix")
        elif kind == "chat.groups_snapshot":
            groups = payload.get("groups")
            if isinstance(groups, list):
                state["chat_groups"] = {
                    str(group.get("group_id")): dict(group)
                    for group in groups if isinstance(group, Mapping) and group.get("group_id")
                }
                state["chat_groups_snapshot_seen"] = True
        elif kind == "game.action":
            state["recent_actions"].append(payload)
            state["recent_actions"] = state["recent_actions"][-100:]
        elif kind in {"observation.world_object", "observation.world_batch"}:
            changes = payload.get("deltas") if kind.endswith("world_batch") else [payload]
            for change_payload in changes if isinstance(changes, list) else ():
                if not isinstance(change_payload, Mapping):
                    continue
                object_ref = str(change_payload.get("object_ref") or "")
                change = str(change_payload.get("change") or "")
                # Identity knowledge survives object removal. This is bounded
                # to the eight native faction references and carries no claim
                # that a contact, ownership, or diplomatic state is current.
                current = change_payload.get("current")
                if isinstance(current, Mapping):
                    owner = (current.get("fields") or {}).get("owner_ref", {})
                    refs = []
                    if current.get("kind") == "faction":
                        refs.append(object_ref)
                    if isinstance(owner, Mapping) and owner.get("epistemic_status") in {"current", "stale"}:
                        refs.append(owner.get("value"))
                    for ref in refs:
                        if isinstance(ref, str) and re.fullmatch(r"faction-[0-7]", ref):
                            state.setdefault("observed_faction_identities", {})[ref] = event["event_id"]
                if object_ref and change == "removed":
                    state["world_objects"].pop(object_ref, None)
                elif object_ref and isinstance(change_payload.get("current"), Mapping):
                    state["world_objects"][object_ref] = dict(change_payload["current"])
            state["world_observation_cursor"] = max(
                int(state.get("world_observation_cursor") or 0),
                int(payload.get("observation_sequence") or 0),
            )
        elif kind.startswith("observation."):
            if kind == "observation.semantic_batch":
                semantic_events = payload.get("events")
                for semantic in semantic_events if isinstance(semantic_events, list) else ():
                    if not isinstance(semantic, Mapping):
                        continue
                    event_kind = str(semantic.get("event_kind") or "")
                    project_ref = str(semantic.get("project_ref") or "")
                    prior_project_ref = str(semantic.get("prior_project_ref") or "")
                    if prior_project_ref:
                        state["project_reports"].pop(prior_project_ref, None)
                    if not project_ref:
                        continue
                    if event_kind == "project_race_halted":
                        state["project_reports"].pop(project_ref, None)
                    elif event_kind.startswith("project_race_") \
                            and semantic.get("builder_ref"):
                        state["project_reports"][project_ref] = {
                            "project_ref": project_ref,
                            "builder_ref": semantic.get("builder_ref"),
                            "builder_epistemic_status": "reported",
                            "builder_last_verified_turn": semantic.get(
                                "turn", event.get("turn")),
                            "builder_provenance": semantic.get(
                                "provenance", "native_public_report"),
                            "journal_event_id": event.get("event_id"),
                        }
            state["world_observations"].append({
                "event_type": kind, "journal_event_id": event.get("event_id"),
                "turn": event.get("turn"), "year": event.get("year"),
                "payload": payload,
            })
            state["world_observations"] = state["world_observations"][-500:]
            state["world_observation_cursor"] = max(
                int(state.get("world_observation_cursor") or 0),
                int(payload.get("observation_sequence") or 0),
            )
            if kind == "observation.continuity_gap":
                state["world_continuity"] = "incomplete"
            elif kind == "observation.reconciled":
                state["world_continuity"] = str(payload.get("continuity") or "complete")
        elif kind.startswith(("agent.", "checkpoint.", "incident.",
                              "lifecycle.", "recovery.")):
            state["lifecycle"].append({
                "event_type": kind,
                "journal_event_id": event.get("event_id"),
                "turn": event.get("turn"),
                "year": event.get("year"),
                "payload": payload,
            })
            state["lifecycle"] = state["lifecycle"][-100:]

    def working_state(
        self, scope: MemoryScope, *, timeline_id: str = "",
        token_budgets: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        """Build the bounded strategic projection from canonical journal data."""
        replayed = self.replay(scope, timeline_id)

        def records(kind: str) -> list[dict[str, Any]]:
            values = replayed.get(kind, {})
            if not isinstance(values, Mapping):
                return []
            result = []
            for item in values.values():
                if not isinstance(item, Mapping):
                    continue
                record = item.get("record")
                result.append(dict(record) if isinstance(record, Mapping) else dict(item))
            return sorted(result, key=lambda item: float(
                item.get("updated_unix") or item.get("created_unix") or 0
            ), reverse=True)

        facts = []
        for item in replayed.get("facts", {}).values():
            if not isinstance(item, Mapping):
                continue
            record = item.get("record")
            facts.append(dict(record) if isinstance(record, Mapping) else dict(item))
        facts.sort(key=lambda item: float(
            item.get("updated_unix") or item.get("created_unix") or 0
        ), reverse=True)
        # Provider-facing working cognition is a live projection, not a newest-
        # rows view.  Filter semantic dead history before applying section
        # budgets; otherwise a burst of recently completed work can evict an
        # older promise or plan that is still binding.  The journal and search
        # projection retain every historical revision.
        goals = [item for item in records("goals")
                 if str(item.get("status") or "active") in {"active", "paused"}]
        goals = sorted(goals, key=lambda item: (
            -int(item.get("priority") or 0), -float(item.get("created_unix") or 0),
        ))[:100]
        commitment_status_rank = {
            "accepted": 0, "binding": 0, "active": 0, "proposed": 1, "offered": 1,
        }
        commitments = [item for item in records("commitments")
                       if str(item.get("status") or "proposed") in commitment_status_rank]
        commitments.sort(key=lambda item: (
            commitment_status_rank.get(str(item.get("status") or "proposed"), 2),
            int(item.get("due_turn") or 2**31 - 1),
            -float(item.get("created_unix") or 0),
        ))
        commitments = commitments[:100]
        plans = [item for item in records("plans")
                 if str(item.get("status") or "proposed") in {"proposed", "active", "paused"}]
        plans.sort(key=lambda item: (
            {"active": 0, "paused": 1, "proposed": 2}.get(
                str(item.get("status") or "proposed"), 3,
            ),
            -float(item.get("created_unix") or 0),
        ))
        plans = plans[:100]
        beliefs = records("beliefs")[:100]
        relationships = records("relationships")[:100]
        summaries = records("summaries")
        chat = list(reversed(list(replayed.get("chat", {}).values())[-50:]))
        sections: dict[str, Any] = {
            "situation": {"summaries": summaries, "facts": facts[:200]},
            "beliefs": beliefs,
            "relationships": relationships,
            "goals": goals,
            "plans": plans,
            "commitments": commitments,
            "recent_events": list(reversed(replayed.get("recent_actions", [])[-50:])),
            "chat": chat,
        }
        budgets = {str(key): int(value) for key, value in (token_budgets or {}).items()}
        source_estimates = {
            name: max(1, (len(json.dumps(value, ensure_ascii=False,
                                         separators=(",", ":"))) + 3) // 4)
            for name, value in sections.items()
        }
        over_budget = [
            name for name, estimate in source_estimates.items()
            if estimate > budgets.get(name, estimate)
        ]

        def estimate(value: Any) -> int:
            return max(1, (len(json.dumps(
                value, ensure_ascii=False, separators=(",", ":"),
            )) + 3) // 4)

        # The raw journal is never pruned here. Only this provider-facing
        # materialization is shortened, newest/highest-priority first, so a
        # neglected memory section cannot silently consume the model window.
        for name, value in sections.items():
            budget = budgets.get(name)
            if not budget or estimate(value) <= budget:
                continue
            if isinstance(value, list):
                while len(value) > 1 and estimate(value) > budget:
                    value.pop()
            elif name == "situation" and isinstance(value, dict):
                facts_value = value.get("facts") if isinstance(value.get("facts"), list) else []
                summaries_value = value.get("summaries") \
                    if isinstance(value.get("summaries"), list) else []
                while estimate(value) > budget and (len(facts_value) > 1 or len(summaries_value) > 1):
                    target = facts_value if len(facts_value) >= len(summaries_value) \
                        and len(facts_value) > 1 else summaries_value
                    target.pop()
        estimates = {name: estimate(value) for name, value in sections.items()}
        from smacx_diagnostics import record as diagnostic_record
        selection = {}
        allowed = {"goals": {"active", "paused"}, "plans": {"proposed", "active", "paused"},
                   "commitments": set(commitment_status_rank)}
        for section in ("goals", "plans", "commitments", "beliefs", "relationships"):
            singular = section[:-1] if section != "beliefs" else "belief"
            def record_id(row):
                return str(row.get(singular + "_id") or row.get(singular + "_key") or
                           hashlib.sha256(_canonical(row)).hexdigest())
            included = {record_id(row) for row in sections[section]}
            candidates = records(section)
            selection[section] = {"source_count": len(candidates), "included_ids": sorted(included),
                "omitted": [{"record_id": record_id(row), "reason":
                    "status_filter" if section in allowed and str(row.get("status") or "active") not in allowed[section]
                    else "section_count_or_token_budget"}
                    for row in candidates if record_id(row) not in included]}
        diagnostic_record("journal_cognition_selection", {"selection": selection,
            "token_budgets": budgets, "source_token_estimates": source_estimates,
            "selected_token_estimates": estimates}, actor="runtime-context-builder",
            correlation={"journal_head_hash": replayed["manifest"]["head_hash"],
                         "timeline_id": self.timeline_id(scope, timeline_id)})
        return {
            "scope": {
                "match_id": scope.match_id, "agent_id": scope.agent_id,
                "perspective_id": scope.perspective_id,
                "timeline_id": self.timeline_id(scope, timeline_id),
            },
            "sections": sections,
            "token_estimates": estimates,
            "source_token_estimates": source_estimates,
            "token_budgets": budgets,
            "compaction_required": bool(over_budget),
            "compaction_required_sections": over_budget,
            "projection_truncated": bool(over_budget),
            "journal_head_hash": replayed["manifest"]["head_hash"],
        }

    @staticmethod
    def _current_records(replayed: Mapping[str, Any], kind: str) -> list[dict[str, Any]]:
        values = replayed.get(kind, {})
        if not isinstance(values, Mapping):
            return []
        records: list[dict[str, Any]] = []
        for stable_key, item in values.items():
            if not isinstance(item, Mapping):
                continue
            record = item.get("record")
            projected = dict(record) if isinstance(record, Mapping) else dict(item)
            projected.setdefault("journal_stable_key", str(stable_key))
            if item.get("journal_event_id"):
                projected.setdefault("journal_event_id", item.get("journal_event_id"))
            records.append(projected)
        return sorted(records, key=lambda item: float(
            item.get("updated_unix") or item.get("created_unix") or 0
        ), reverse=True)

    def projection_records(
        self, scope: MemoryScope, kind: str, *, limit: int = 200,
        statuses: Iterable[str] | None = None, record_ids: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read a structured projection exclusively from the active journal timeline."""
        allowed = {"claims", "beliefs", "relationships", "commitments", "goals", "plans", "summaries"}
        if kind not in allowed:
            raise JournalError("invalid_projection_kind")
        records = self._current_records(self.replay(scope, sections=(kind,)), kind)
        # Filter binding intent before truncation. Recent resolved records must
        # never hide an older active plan or revoke an explicitly linked watch.
        if statuses is not None:
            selected_statuses = set(map(str, statuses))
            records = [item for item in records if str(item.get("status") or "active") in selected_statuses]
        if record_ids is not None:
            selected_ids = set(map(str, record_ids))
            id_field = kind.removesuffix("s") + "_id"
            records = [item for item in records if str(item.get(id_field) or "") in selected_ids]
        return records[:min(max(int(limit), 1), 1000)]

    def chat_messages(
        self, scope: MemoryScope, *, unread_only: bool = False,
        acknowledge: bool = False, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Read and acknowledge chat without crossing the active timeline boundary."""
        replayed = self.replay(scope)
        values = replayed.get("chat", {})
        messages = [dict(item) for item in values.values() if isinstance(item, Mapping)] \
            if isinstance(values, Mapping) else []
        messages.sort(key=lambda item: float(item.get("received_unix") or 0))
        if unread_only:
            messages = [item for item in messages if item.get("acknowledged_unix") is None]
        messages = messages[:min(max(int(limit), 1), 500)]
        if acknowledge:
            pending = [str(item.get("message_uid") or "") for item in messages
                       if item.get("acknowledged_unix") is None and item.get("message_uid")]
            if pending:
                event = self.append(scope, "chat.acknowledged", {"message_uids": pending})
                timestamp = event.get("recorded_unix")
                for item in messages:
                    if item.get("message_uid") in pending:
                        item["acknowledged_unix"] = timestamp
        return messages

    def chat_groups(self, scope: MemoryScope, *, timeline_id: str = "") -> dict[str, Any]:
        """Return the checkpoint-consistent modern-chat group projection."""
        replayed = self.replay(scope, timeline_id)
        values = replayed.get("chat_groups", {})
        groups = [dict(item) for item in values.values() if isinstance(item, Mapping)] \
            if isinstance(values, Mapping) else []
        groups.sort(key=lambda item: float(item.get("updated_unix") or 0), reverse=True)
        return {
            "groups": groups,
            "snapshot_seen": replayed.get("chat_groups_snapshot_seen") is True,
            "authority": "campaign_journal",
        }

    def search(
        self, scope: MemoryScope, query: str, *,
        document_kinds: tuple[str, ...] | list[str] = (), limit: int = 20,
        record_transform: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Run a bounded lexical search over the active canonical timeline."""
        terms = [term.casefold() for term in re.findall(r"[\w'-]+", str(query), re.UNICODE)[:16]]
        if not terms:
            raise JournalError("empty_search_query")
        allowed = {str(kind).casefold() for kind in document_kinds if str(kind).strip()}
        singular = {
            "facts": "fact", "claims": "claim", "beliefs": "belief",
            "relationships": "relationship", "commitments": "commitment",
            "goals": "goal", "plans": "plan", "summaries": "summary", "chat": "chat",
            "notebook": "notebook", "recent_actions": "event", "lifecycle": "event",
        }
        replayed = self.replay(scope)
        candidates: list[dict[str, Any]] = []

        def add(kind: str, stable_key: str, value: Mapping[str, Any], importance: int = 50) -> None:
            document_kind = singular[kind]
            if allowed and document_kind not in allowed and kind not in allowed:
                return
            record = value.get("record") if isinstance(value.get("record"), Mapping) else value
            # Managed readers filter private diagnostics before matching, so
            # hidden fields cannot influence returned membership or ranking.
            # Internal journal reconstruction/search keeps the original record.
            if record_transform is not None:
                record = record_transform(record)
            title = next((str(record.get(name)) for name in (
                "title", "topic", "section", "subject", "actor_id", "key", "message_uid",
            ) if record.get(name)), f"{document_kind} {stable_key}")
            body = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            folded_title = title.casefold()
            folded_body = body.casefold()
            score = sum((folded_title.count(term) * 4) + folded_body.count(term) for term in terms)
            if score <= 0:
                return
            candidates.append({
                "document_id": f"journal:{kind}:{stable_key}",
                "document_kind": document_kind,
                "source_id": stable_key,
                "title": title,
                "body": body,
                "tags": f"campaign_journal {document_kind}",
                "importance": importance,
                "created_unix": record.get("created_unix") or value.get("recorded_unix") or 0,
                "rank": -score,
                "authority": "campaign_journal",
            })

        for kind in ("facts", "claims", "beliefs", "relationships", "commitments",
                     "goals", "plans", "summaries", "chat"):
            values = replayed.get(kind, {})
            if isinstance(values, Mapping):
                for key, value in values.items():
                    if isinstance(value, Mapping):
                        add(kind, str(key), value, 70 if kind in {"chat", "commitments"} else 60)
        notebooks = replayed.get("notebook", {})
        if isinstance(notebooks, Mapping):
            for collection, values in notebooks.items():
                if not isinstance(values, Mapping):
                    continue
                for key, value in values.items():
                    if isinstance(value, Mapping) and value.get("status") != "deleted":
                        add("notebook", f"{collection}:{key}", value, 65)
        for kind in ("recent_actions", "lifecycle"):
            values = replayed.get(kind, [])
            if isinstance(values, list):
                for index, value in enumerate(values):
                    if isinstance(value, Mapping):
                        add(kind, f"{index:06d}", value, 50)
        candidates.sort(key=lambda item: (
            int(item["rank"]), -int(item["importance"]), -float(item["created_unix"] or 0)
        ))
        return candidates[:min(max(int(limit), 1), 100)]

    def recall_many(
        self, scope: MemoryScope, queries: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
        *, total_token_budget: int = 2000,
    ) -> dict[str, Any]:
        """Run multiple active-timeline searches under one provider-facing token budget."""
        if not queries or len(queries) > 12:
            raise JournalError("invalid_recall_query_count")
        budget = min(max(int(total_token_budget), 128), 12000)
        used = 0
        seen: set[str] = set()
        groups: list[dict[str, Any]] = []
        truncated = False
        for request in queries:
            kinds = request.get("document_kinds", ())
            normalized_kinds = tuple(str(item) for item in kinds) \
                if isinstance(kinds, (list, tuple)) else ()
            matches: list[dict[str, Any]] = []
            for result in self.search(
                    scope, str(request.get("query") or ""),
                    document_kinds=normalized_kinds,
                    limit=int(request.get("limit", 10))):
                if result["document_id"] in seen:
                    continue
                estimate = max(1, (len(result["title"]) + len(result["body"]) + 3) // 4)
                if used + estimate > budget:
                    truncated = True
                    break
                seen.add(str(result["document_id"]))
                used += estimate
                matches.append(result)
            groups.append({"query": str(request.get("query") or ""), "matches": matches})
            if truncated:
                break
        return {
            "scope": {
                "match_id": scope.match_id, "agent_id": scope.agent_id,
                "perspective_id": scope.perspective_id,
                "timeline_id": self.timeline_id(scope),
            },
            "groups": groups, "estimated_tokens": used,
            "token_budget": budget, "truncated": truncated,
            "authority": "campaign_journal",
        }

    def rebuild_sqlite_projection(
        self, scope: MemoryScope, target: Path, timeline_id: str = "",
    ) -> dict[str, Any]:
        """Recreate a disposable query cache solely from the journal."""
        state = self.replay(scope, timeline_id)
        target = target.expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
        connection = sqlite3.connect(temporary)
        try:
            connection.executescript("""
                PRAGMA journal_mode=DELETE;
                CREATE TABLE records(kind TEXT NOT NULL, stable_key TEXT NOT NULL,
                                     payload_json TEXT NOT NULL,
                                     PRIMARY KEY(kind, stable_key));
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value_json TEXT NOT NULL);
                CREATE VIRTUAL TABLE records_fts USING fts5(kind, stable_key, body);
            """)
            count = 0
            for kind in ("facts", "claims", "beliefs", "relationships", "commitments",
                         "goals", "plans", "summaries", "chat"):
                values = state.get(kind, {})
                if not isinstance(values, dict):
                    continue
                for stable_key, payload in values.items():
                    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":"))
                    connection.execute(
                        "INSERT INTO records(kind,stable_key,payload_json) VALUES(?,?,?)",
                        (kind, stable_key, encoded),
                    )
                    connection.execute(
                        "INSERT INTO records_fts(kind,stable_key,body) VALUES(?,?,?)",
                        (kind, stable_key, encoded),
                    )
                    count += 1
            for index, payload in enumerate(state.get("lifecycle", [])):
                key = f"{index:06d}:{payload.get('journal_event_id', '')}"
                encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"))
                connection.execute(
                    "INSERT INTO records(kind,stable_key,payload_json) VALUES('lifecycle',?,?)",
                    (key, encoded),
                )
                connection.execute(
                    "INSERT INTO records_fts(kind,stable_key,body) VALUES('lifecycle',?,?)",
                    (key, encoded),
                )
                count += 1
            for collection, entries in state.get("notebook", {}).items():
                for stable_key, payload in entries.items():
                    if not isinstance(payload, dict) or payload.get("status") == "deleted":
                        continue
                    key = f"{collection}:{stable_key}"
                    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":"))
                    connection.execute(
                        "INSERT INTO records(kind,stable_key,payload_json) VALUES('notebook',?,?)",
                        (key, encoded),
                    )
                    connection.execute(
                        "INSERT INTO records_fts(kind,stable_key,body) VALUES('notebook',?,?)",
                        (key, encoded),
                    )
                    count += 1
            connection.execute(
                "INSERT INTO metadata(key,value_json) VALUES('manifest',?)",
                (json.dumps(state["manifest"], separators=(",", ":")),),
            )
            connection.commit()
        finally:
            connection.close()
        os.replace(temporary, target)
        return {"ok": True, "target": str(target), "records": count,
                "head_hash": state["manifest"]["head_hash"]}

    def archive_to(self, target: Path) -> dict[str, Any]:
        """Write one consistent compressed snapshot of every campaign timeline."""
        target = target.expanduser().resolve()
        if target == self.root or self.root in target.parents:
            raise JournalError("campaign_archive_must_be_outside_campaign_root")
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{target.name}.", dir=target.parent,
        )
        os.close(descriptor)
        temporary = Path(temporary_name)

        def safe_member(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
            if info.name.endswith("/.journal.lock") \
                    or info.name == "campaigns/.journal.lock":
                return None
            if not (info.isfile() or info.isdir()):
                return None
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            return info

        try:
            with self._locked(self.root):
                with tarfile.open(temporary, "w:gz", compresslevel=6) as archive:
                    archive.add(
                        self.root, arcname="campaigns", recursive=True,
                        filter=safe_member,
                    )
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        return {
            "path": str(target), "sha256": digest,
            "size_bytes": target.stat().st_size,
        }

    def _update_catalog(self, scope: MemoryScope, timeline_id: str,
                        manifest: Mapping[str, Any]) -> None:
        match_root = self.root / scope.match_id
        path = match_root / "campaign.json"
        # Different agents have different perspective locks but share this
        # catalog. Serialize the read/modify/write so neither can erase the
        # other's timeline head.
        with self._locked(match_root):
            catalog = self._load(path, {})
            if not isinstance(catalog, dict):
                catalog = {}
            catalog.update({
                "schema": "smacx.campaign.v1", "match_id": scope.match_id,
                "updated_unix": time.time(),
            })
            perspectives = catalog.setdefault("perspectives", {})
            identity = f"{scope.agent_id}/{scope.perspective_id}"
            row = perspectives.setdefault(identity, {"timelines": {}})
            row["timelines"][timeline_id] = {
                "head_hash": manifest.get("head_hash"),
                "sequence": manifest.get("sequence"),
                "last_turn": manifest.get("last_turn"),
                "last_year": manifest.get("last_year"),
            }
            _atomic_json(path, catalog)

    def _git_commit(self, match_id: str, message: str) -> None:
        match_id = _safe_identity(match_id, "match_id")
        repository = self.root / match_id
        repository.mkdir(parents=True, exist_ok=True)
        environment = {
            **os.environ,
            "GIT_AUTHOR_NAME": "SMACX Agent",
            "GIT_AUTHOR_EMAIL": "smacx-agent@localhost",
            "GIT_COMMITTER_NAME": "SMACX Agent",
            "GIT_COMMITTER_EMAIL": "smacx-agent@localhost",
        }
        try:
            with self._locked(repository):
                if not (repository / ".git").is_dir():
                    subprocess.run(["git", "init", "--quiet"], cwd=repository,
                                   env=environment, check=True, timeout=10)
                ignore = repository / ".gitignore"
                if not ignore.exists():
                    ignore.write_text(".journal.lock\n**/.journal.lock\n*.sav\n*.sav.zst\n*.sqlite*\n",
                                      encoding="utf-8")
                subprocess.run(["git", "add", ".gitignore", "campaign.json", "perspectives"],
                               cwd=repository, env=environment, check=True, timeout=10)
                changed = subprocess.run(
                    ["git", "diff", "--cached", "--quiet"], cwd=repository,
                    env=environment, timeout=10,
                ).returncode != 0
                if changed:
                    subprocess.run(
                        ["git", "commit", "--quiet", "-m", message[:240]],
                        cwd=repository, env=environment, check=True, timeout=15,
                    )
        except (OSError, subprocess.SubprocessError) as exc:
            raise JournalError(f"journal_git_failed:{type(exc).__name__}") from exc


_instance: CampaignJournal | None = None


def campaign_journal() -> CampaignJournal:
    global _instance
    if _instance is None:
        _instance = CampaignJournal()
    return _instance
