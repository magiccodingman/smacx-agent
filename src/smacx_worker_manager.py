"""Docker-backed lifecycle manager for isolated Linux SMACX game workers."""

from __future__ import annotations

from io import BytesIO
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import tarfile
import threading
import time
from typing import Any, Mapping
import uuid

from smacx_control import ControlPlane
from smacx_checkpoint_policy import retained_checkpoints, staging_slot, validate_peer_capsules, identity_differences
from smacx_attention import AttentionService
from smacx_controller import BridgeUnavailable, bridge_request_to
from smacx_docker import DockerClient, DockerError, DockerNotFound
from smacx_game_settings import (
    LAN_RULE_FIELDS, game_settings_environment, normalize_game_settings,
    normalize_lan_game_settings,
)
from smacx_journal import CampaignJournal, JournalError
from smacx_specialists import SpecialistService
from smacx_store import InvalidRecord, MemoryScope, ScopeViolation, StoreError
from smacx_world_model import CALCULATOR_VERSION
from smacx_world_store import WorldStore, WorldStoreError
from smacx_world_types import WorldIdentity


RESOURCE_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$")
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
UNSAFE_LOG_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
SAFE_HOST_PATH_LIMIT = 4096
LAN_PROFILES = {
    "tiny_citizen", "small_easy", "standard_librarian",
    "large_thinker", "huge_transcend",
}
NATIVE_RESOLUTION_PROFILES: dict[str, tuple[int, int]] = {
    "800x600": (800, 600),
    "1024x768": (1024, 768),
    "1280x720": (1280, 720),
    "1280x800": (1280, 800),
    "1440x900": (1440, 900),
    "1600x900": (1600, 900),
    "1600x1200": (1600, 1200),
    "1920x1080": (1920, 1080),
    "1920x1200": (1920, 1200),
    "2560x1080": (2560, 1080),
    "2560x1440": (2560, 1440),
    "2560x1600": (2560, 1600),
    "3440x1440": (3440, 1440),
    "3840x1600": (3840, 1600),
    "3840x2160": (3840, 2160),
    "5120x1440": (5120, 1440),
}

HERMES_CHECKPOINT_SCRIPT = r'''import io,json,os,pathlib,shutil,sqlite3,tarfile,tempfile
profile=os.environ["SMACX_HERMES_PROFILE_ID"]
match_id=os.environ["SMACX_MATCH_ID"]
target=pathlib.Path(os.environ.get("SMACX_CONTROL_ROOT","/control"))/os.environ["SMACX_CHECKPOINT_RELATIVE"]
source=pathlib.Path(os.environ.get("SMACX_SOURCE_ROOT","/source"))/"profiles"/profile/"state.db"
present=source.is_file()
session_ids=[]
# Database copies, rollback journals and VACUUM scratch can exceed the
# helper's small /tmp tmpfs in a long campaign. Keep private staging beside
# the already-scoped archive on the control volume and remove it on exit.
with tempfile.TemporaryDirectory(dir=target.parent,prefix=".hermes-checkpoint-") as temporary:
    os.environ["SQLITE_TMPDIR"]=temporary
    stable=pathlib.Path(temporary)/"state.db"
    if present:
        # The checkpoint manager has frozen/stopped the match-bound writer.
        # A cleanly closed WAL database has no -wal/-shm files, so SQLite
        # cannot open it directly on our read-only mount. Copy the quiescent
        # durable files together; rebuild transient SQLite metadata privately.
        # Never omit a retained WAL or hot rollback journal, or mutate source.
        files=[source,pathlib.Path(str(source)+"-wal"),pathlib.Path(str(source)+"-journal")]
        def signatures():
            return [(p.name,p.stat().st_size,p.stat().st_mtime_ns) if p.exists() else (p.name,None,None) for p in files]
        before=signatures()
        staging=pathlib.Path(temporary)/"source"
        staging.mkdir()
        for p in files:
            if p.exists(): shutil.copyfile(p,staging/p.name)
        if signatures()!=before: raise RuntimeError("hermes_checkpoint_source_changed")
        origin=sqlite3.connect(staging/"state.db")
        destination=sqlite3.connect(stable)
        try: origin.backup(destination)
        finally: destination.close();origin.close()
        shutil.rmtree(staging)
        copied=sqlite3.connect(stable)
        try:
            session_ids=[str(row[0]) for row in copied.execute("SELECT id FROM sessions WHERE title=?",(match_id,))]
            tables={str(row[0]) for row in copied.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            marks=",".join("?" for _ in session_ids)
            keep=(f" IN ({marks})" if session_ids else " IN (SELECT NULL WHERE 0)")
            for table,column in (("messages","session_id"),("session_model_usage","session_id"),("compression_locks","session_id")):
                if table in tables: copied.execute(f"DELETE FROM {table} WHERE {column} NOT {keep}",session_ids)
            if "session_turn_leases" in tables: copied.execute(f"DELETE FROM session_turn_leases WHERE conversation_id NOT {keep}",session_ids)
            if "async_delegations" in tables:
                cols={str(row[1]) for row in copied.execute("PRAGMA table_info('async_delegations')")}
                candidate=[field for field in ("origin_session_id","origin_session","parent_session_id") if field in cols]
                if candidate and session_ids:
                    clause=" OR ".join(f"{field} IN ({marks})" for field in candidate)
                    copied.execute("DELETE FROM async_delegations WHERE NOT ("+clause+")",session_ids*len(candidate))
                else: copied.execute("DELETE FROM async_delegations")
            copied.execute(f"DELETE FROM sessions WHERE id NOT {keep}",session_ids)
            if "gateway_heartbeats" in tables: copied.execute("DELETE FROM gateway_heartbeats")
            for table in ("gateway_hygiene_state","gateway_routing"):
                if table in tables: copied.execute(f"DELETE FROM {table} WHERE session_key!=?",(match_id,))
            if "system_prompts" in tables:
                copied.execute("DELETE FROM system_prompts WHERE hash NOT IN (SELECT system_prompt_hash FROM sessions WHERE system_prompt_hash IS NOT NULL)")
            copied.commit();copied.execute("VACUUM")
        except sqlite3.Error as exc:
            raise RuntimeError("hermes_checkpoint_session_filter_failed") from exc
        finally: copied.close()
    manifest={"schema":"smacx.hermes-checkpoint.v2","profile_id":profile,"match_id":match_id,"database_present":present,"session_ids":session_ids}
    with tarfile.open(target,"w:gz",compresslevel=6) as archive:
        payload=json.dumps(manifest,sort_keys=True,separators=(",",":")).encode()
        info=tarfile.TarInfo("checkpoint.json");info.size=len(payload);info.mode=0o600
        archive.addfile(info,io.BytesIO(payload))
        if present: archive.add(stable,arcname="state.db",recursive=False)
print(json.dumps({"ok":True,**manifest},separators=(",",":")))'''

HERMES_RESTORE_SCRIPT = r'''import json,os,pathlib,shutil,sqlite3,tarfile,tempfile
profile=os.environ["SMACX_HERMES_PROFILE_ID"]
match_id=os.environ["SMACX_MATCH_ID"]
archive_path=pathlib.Path(os.environ.get("SMACX_CONTROL_ROOT","/control"))/os.environ["SMACX_CHECKPOINT_RELATIVE"]
profile_root=pathlib.Path(os.environ.get("SMACX_TARGET_ROOT","/target"))/"profiles"/profile
profile_root.mkdir(parents=True,exist_ok=True)
with tempfile.TemporaryDirectory(dir=profile_root,prefix=".hermes-restore-") as work:
    os.environ["SQLITE_TMPDIR"]=work
    checkpoint=pathlib.Path(work)/"state.db"
    with tarfile.open(archive_path,"r:gz") as archive:
        members=archive.getmembers()
        if any(m.name not in {"checkpoint.json","state.db"} or not m.isfile() for m in members):
            raise RuntimeError("unsafe_hermes_checkpoint_archive")
        manifest=json.loads(archive.extractfile("checkpoint.json").read())
        if manifest.get("schema")!="smacx.hermes-checkpoint.v2" or manifest.get("profile_id")!=profile or manifest.get("match_id")!=match_id:
            raise RuntimeError("hermes_checkpoint_identity_mismatch")
        if manifest.get("database_present"):
            with archive.extractfile("state.db") as source,checkpoint.open("wb") as target:
                shutil.copyfileobj(source,target,1024*1024)
    target_db=profile_root/"state.db"
    for suffix in ("-wal","-shm"): (profile_root/("state.db"+suffix)).unlink(missing_ok=True)
    if not target_db.exists() and checkpoint.exists():
        shutil.copyfile(checkpoint,target_db);target_db.chmod(0o600)
    elif target_db.exists():
        db=sqlite3.connect(target_db)
        try:
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("ATTACH DATABASE ? AS checkpoint",(str(checkpoint) if checkpoint.exists() else ":memory:",))
            def exists(schema,table):
                return db.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?",(table,)).fetchone() is not None
            def columns(schema,table):
                return [str(row[1]) for row in db.execute(f"PRAGMA {schema}.table_info('{table}')")]
            def marks(count): return ",".join("?" for _ in range(count))
            current=[str(row[0]) for row in db.execute("SELECT id FROM sessions WHERE title=?",(match_id,))] if exists("main","sessions") else []
            snapshot=[str(value) for value in manifest.get("session_ids",[]) if isinstance(value,str)]
            if checkpoint.exists() and exists("checkpoint","sessions"):
                verified=[str(row[0]) for row in db.execute("SELECT id FROM checkpoint.sessions WHERE title=?",(match_id,))]
                if set(snapshot)!=set(verified): raise RuntimeError("hermes_checkpoint_session_identity_mismatch")
            if current:
                for table,column in (("messages","session_id"),("session_model_usage","session_id"),("compression_locks","session_id")):
                    if exists("main",table): db.execute(f"DELETE FROM {table} WHERE {column} IN ({marks(len(current))})",current)
                if exists("main","async_delegations"):
                    fields=set(columns("main","async_delegations"))
                    clauses=[];values=[]
                    for field in ("origin_session_id","origin_session","parent_session_id"):
                        if field in fields: clauses.append(f"{field} IN ({marks(len(current))})");values.extend(current)
                    if clauses: db.execute("DELETE FROM async_delegations WHERE "+" OR ".join(clauses),values)
                if exists("main","session_turn_leases"): db.execute(f"DELETE FROM session_turn_leases WHERE conversation_id IN ({marks(len(current))})",current)
                db.execute(f"DELETE FROM sessions WHERE id IN ({marks(len(current))})",current)
            for table in ("gateway_hygiene_state","gateway_routing"):
                if exists("main",table) and "session_key" in columns("main",table): db.execute(f"DELETE FROM {table} WHERE session_key=?",(match_id,))
            if checkpoint.exists() and snapshot:
                if exists("main","system_prompts") and exists("checkpoint","system_prompts"):
                    cols=[c for c in columns("main","system_prompts") if c in columns("checkpoint","system_prompts")]
                    names=",".join('"'+c+'"' for c in cols)
                    db.execute(f"INSERT OR IGNORE INTO system_prompts ({names}) SELECT {names} FROM checkpoint.system_prompts")
                def copy_sessions(table,column="session_id"):
                    if not exists("main",table) or not exists("checkpoint",table): return
                    cols=[c for c in columns("main",table) if c in columns("checkpoint",table)]
                    names=",".join('"'+c+'"' for c in cols)
                    db.execute(f"INSERT INTO {table} ({names}) SELECT {names} FROM checkpoint.{table} WHERE {column} IN ({marks(len(snapshot))})",snapshot)
                copy_sessions("sessions","id")
                for table in ("messages","session_model_usage","compression_locks"): copy_sessions(table)
                if exists("main","session_turn_leases") and exists("checkpoint","session_turn_leases"): copy_sessions("session_turn_leases","conversation_id")
                if exists("main","async_delegations") and exists("checkpoint","async_delegations"):
                    cols=[c for c in columns("main","async_delegations") if c in columns("checkpoint","async_delegations")]
                    fields=[c for c in ("origin_session_id","origin_session","parent_session_id") if c in cols]
                    if fields:
                        names=",".join('"'+c+'"' for c in cols)
                        clause=" OR ".join(f"{field} IN ({marks(len(snapshot))})" for field in fields)
                        db.execute(f"INSERT INTO async_delegations ({names}) SELECT {names} FROM checkpoint.async_delegations WHERE "+clause,snapshot*len(fields))
                for table in ("gateway_hygiene_state","gateway_routing"):
                    if exists("main",table) and exists("checkpoint",table):
                        cols=[c for c in columns("main",table) if c in columns("checkpoint",table)]
                        names=",".join('"'+c+'"' for c in cols)
                        db.execute(f"INSERT INTO {table} ({names}) SELECT {names} FROM checkpoint.{table} WHERE session_key=?",(match_id,))
            db.commit()
            if str(db.execute("PRAGMA integrity_check").fetchone()[0])!="ok": raise RuntimeError("restored_hermes_database_invalid")
        finally: db.close()
print(json.dumps({"ok":True,**manifest,"restored_session_count":len(manifest.get("session_ids",[]))},separators=(",",":")))'''

HERMES_CLEAR_SCRIPT = r'''import json,os,pathlib,sqlite3
profile=os.environ["SMACX_HERMES_PROFILE_ID"]
match_id=os.environ["SMACX_MATCH_ID"]
profile_root=pathlib.Path(os.environ.get("SMACX_TARGET_ROOT","/target"))/"profiles"/profile
profile_root.mkdir(parents=True,exist_ok=True)
database=profile_root/"state.db"
removed=0
if database.exists():
    for suffix in ("-wal","-shm"): (profile_root/("state.db"+suffix)).unlink(missing_ok=True)
    db=sqlite3.connect(database)
    try:
        ids=[str(row[0]) for row in db.execute("SELECT id FROM sessions WHERE title=?",(match_id,))]
        if ids:
            marks=",".join("?" for _ in ids)
            for table,column in (("messages","session_id"),("session_model_usage","session_id"),("compression_locks","session_id")):
                try: db.execute(f"DELETE FROM {table} WHERE {column} IN ({marks})",ids)
                except sqlite3.Error: pass
            try:
                cols={str(row[1]) for row in db.execute("PRAGMA table_info('async_delegations')")}
                fields=[field for field in ("origin_session_id","origin_session","parent_session_id") if field in cols]
                if fields:
                    clause=" OR ".join(f"{field} IN ({marks})" for field in fields)
                    db.execute("DELETE FROM async_delegations WHERE "+clause,ids*len(fields))
            except sqlite3.Error: pass
            db.execute(f"DELETE FROM sessions WHERE id IN ({marks})",ids);removed=len(ids)
        for table in ("gateway_hygiene_state","gateway_routing"):
            try: db.execute(f"DELETE FROM {table} WHERE session_key=?",(match_id,))
            except sqlite3.Error: pass
        db.commit()
    finally: db.close()
print(json.dumps({"ok":True,"profile_id":profile,"match_id":match_id,"removed_sessions":removed},separators=(",",":")))'''

SAVE_DIGEST_SCRIPT = r'''import hashlib,json,os,pathlib,subprocess
slot=os.environ["SMACX_SAVE_SLOT"].casefold()
root=pathlib.Path(os.environ.get("SMACX_STATE_ROOT","/state"))/"game"/"saves"
candidates=[p for p in root.rglob("*") if p.is_file() and p.name.casefold() in (slot+".sav",slot+".sav.zst")]
if not candidates: raise RuntimeError("checkpoint_save_file_missing")
path=max(candidates,key=lambda p:p.stat().st_mtime_ns)
digest=hashlib.sha256()
size=0
process=None
try:
    if path.suffix.casefold()==".zst":
        process=subprocess.Popen(["zstd","-q","-d","-c","--memory=64MB",str(path)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        stream=process.stdout
    else: stream=path.open("rb")
    with stream:
        for block in iter(lambda:stream.read(1024*1024),b""):
            size+=len(block)
            if size>512*1024*1024: raise RuntimeError("checkpoint_save_size_limit")
            digest.update(block)
    if process is not None and process.wait()!=0: raise RuntimeError("checkpoint_save_decompression_failed")
finally:
    if process is not None and process.poll() is None:
        process.kill()
        process.wait()
print(json.dumps({"ok":True,"sha256":digest.hexdigest(),"bytes":size},separators=(",",":")))'''


SAVE_MATERIALIZE_SCRIPT = r'''import hashlib,json,os,pathlib,re,subprocess,tempfile
slot=os.environ["SMACX_SAVE_SLOT"]
match=os.environ["SMACX_MATCH_ID"]
if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}",slot) or not re.fullmatch(r"[A-Za-z0-9_-]{8,96}",match):
    raise RuntimeError("invalid_checkpoint_materialization_identity")
source_root=pathlib.Path(os.environ.get("SMACX_SOURCE_ROOT","/source"))/"game"/"saves"
target_root=pathlib.Path(os.environ.get("SMACX_TARGET_ROOT","/target"))/"game"/"saves"
candidates=[p for p in source_root.rglob("*") if p.is_file() and p.name.casefold() in (slot.casefold()+".sav",slot.casefold()+".sav.zst")]
if not candidates: raise RuntimeError("checkpoint_save_file_missing")
source=max(candidates,key=lambda p:p.stat().st_mtime_ns)
if source_root.resolve() not in source.resolve().parents: raise RuntimeError("checkpoint_save_path_outside_volume")
target=target_root/"agent"/match/(slot+".sav")
target.parent.mkdir(parents=True,exist_ok=True)
if target_root.resolve() not in target.resolve().parents: raise RuntimeError("checkpoint_save_path_outside_volume")
expected_hash=os.environ["SMACX_SAVE_SHA256"]
expected_bytes=int(os.environ["SMACX_SAVE_BYTES"])
temporary=None
process=None
try:
    if source.suffix.casefold()==".zst":
        process=subprocess.Popen(["zstd","-q","-d","-c","--memory=64MB",str(source)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
        stream=process.stdout
    else: stream=source.open("rb")
    digest=hashlib.sha256();size=0
    with stream, tempfile.NamedTemporaryFile(dir=target.parent,prefix=".checkpoint-",delete=False) as output:
        temporary=pathlib.Path(output.name)
        for block in iter(lambda:stream.read(1024*1024),b""):
            size+=len(block)
            if size>512*1024*1024: raise RuntimeError("checkpoint_save_size_limit")
            output.write(block);digest.update(block)
        output.flush();os.fsync(output.fileno())
    if process is not None and process.wait()!=0: raise RuntimeError("checkpoint_save_decompression_failed")
    if size!=expected_bytes or digest.hexdigest()!=expected_hash: raise RuntimeError("native_checkpoint_digest_mismatch")
    # Startup hydrates .zst files over .sav files. Remove the old compressed
    # sibling before publishing the verified replacement, never afterwards.
    target.with_suffix(".sav.zst").unlink(missing_ok=True)
    os.replace(temporary,target);temporary=None
    directory=os.open(target.parent,os.O_RDONLY)
    try: os.fsync(directory)
    finally: os.close(directory)
    verified=hashlib.sha256()
    with target.open("rb") as stream:
        for block in iter(lambda:stream.read(1024*1024),b""): verified.update(block)
    if target.stat().st_size!=expected_bytes or verified.hexdigest()!=expected_hash: raise RuntimeError("native_checkpoint_target_digest_mismatch")
    print(json.dumps({"ok":True,"sha256":verified.hexdigest(),"bytes":size},separators=(",",":")))
finally:
    if temporary is not None: temporary.unlink(missing_ok=True)
    if process is not None and process.poll() is None:
        process.kill();process.wait()
'''


def stream_bitrate_kbps(width: int, height: int) -> int:
    """A bounded H.264 target for an old, mostly-static strategy UI."""
    pixels = width * height
    if pixels <= 800 * 600:
        return 2200
    if pixels <= 1280 * 800:
        return 3500
    if pixels <= 1920 * 1200:
        return 5500
    if pixels <= 2560 * 1600:
        return 8000
    if pixels <= 3840 * 2160:
        return 12000
    return 14000


class WorkerManagerError(StoreError):
    pass


def _semantic_progress_fingerprint(snapshot: Mapping[str, Any]) -> str:
    """Hash observed game state, never command receipts or packet-pump churn."""
    volatile = {
        "revision", "timestamp", "observed_unix", "created_unix", "updated_unix",
        "elapsed", "tick", "tick_count", "packet_count", "heartbeat",
        # Attempt IDs, targets and even a reported completion are not evidence
        # of a gameplay effect. Effects must appear in the observed state.
        "last_deferred_action",
        # End-turn instrumentation records dispatch/latch state, not effects.
        "base_window_visible", "native_turn_complete_flag", "native_human_turn_input_active", "end_turn_timer_queued",
        "end_turn_native_returned", "end_turn_receipt_pending",
    }

    def stable(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                str(key): stable(child)
                for key, child in sorted(value.items(), key=lambda item: str(item[0]))
                if str(key).lower() not in volatile
                and not str(key).lower().endswith("_unix")
                and "revision" not in str(key).lower()
            }
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value

    encoded = json.dumps(stable(snapshot), ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _new_id(kind: str) -> str:
    return f"{kind}-{uuid.uuid4().hex}"


def _host_path(value: str, field: str) -> str:
    if not isinstance(value, str) or len(value) > SAFE_HOST_PATH_LIMIT or "\x00" in value:
        raise InvalidRecord(f"invalid_{field}")
    path = Path(value)
    if not path.is_absolute():
        raise InvalidRecord(f"invalid_{field}")
    if str(path) in ("/", "/home", "/usr", "/etc", "/var", "/tmp"):
        raise InvalidRecord(f"unsafe_{field}")
    return str(path)


def _clean_log(value: str) -> str:
    return UNSAFE_LOG_CONTROL.sub("", ANSI_ESCAPE.sub("", value))


class WorkerManager:
    def __init__(self, control: ControlPlane, docker: DockerClient, *,
                 worker_image: str = "smacx-agent-worker:dev",
                 mcp_image: str = "smacx-agent-control:dev",
                 network_name: str | None = None,
                 control_data_volume: str | None = None,
                 directx_redist_host_path: str | None = None,
                 view_publish_ip: str = "127.0.0.1") -> None:
        self.control = control
        self.store = control.store
        self.journal = CampaignJournal(
            self.store.path.parent / "campaigns",
            timeline_resolver=self.store.active_timeline_id,
        )
        self.docker = docker
        if not RESOURCE_NAME.fullmatch(worker_image.replace(":", "-", 1)):
            # Image references may contain one registry slash and colon. Keep
            # the check intentionally conservative for the initial local build.
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,400}(?::[A-Za-z0-9_.-]{1,100})?", worker_image):
                raise InvalidRecord("invalid_worker_image")
        self.worker_image = worker_image
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,400}(?::[A-Za-z0-9_.-]{1,100})?", mcp_image):
            raise InvalidRecord("invalid_mcp_image")
        self.mcp_image = mcp_image
        self.network_name = network_name
        if control_data_volume is not None and not RESOURCE_NAME.fullmatch(control_data_volume):
            raise InvalidRecord("invalid_control_data_volume")
        self.control_data_volume = control_data_volume
        self.directx_redist_host_path = (
            _host_path(directx_redist_host_path, "directx_redist_path")
            if directx_redist_host_path else None
        )
        if view_publish_ip not in {"127.0.0.1", "0.0.0.0"}:
            raise InvalidRecord("invalid_view_publish_ip")
        self.view_publish_ip = view_publish_ip
        # Docker lifecycle mutations may arrive concurrently from the portal,
        # the control supervisor, and explicit operator recovery. A single
        # re-entrant lock makes each multi-container transition atomic while
        # still allowing recover_match -> park_match -> park_worker nesting.
        self._lifecycle_lock = threading.RLock()
        self._incident_recovery_lock = self._lifecycle_lock
        installation_hash = hashlib.sha256(
            self.store.installation_id().encode("utf-8")
        ).hexdigest()[:12]
        self.resource_prefix = f"smacx-{installation_hash}"

    @property
    def installation_id(self) -> str:
        return self.store.installation_id()

    def health(self) -> dict[str, Any]:
        try:
            ok = self.docker.ping()
            version = self.docker.version() if ok else {}
        except DockerError:
            return {"ok": False, "error": "docker_engine_unavailable"}
        return {
            "ok": ok,
            "server_version": version.get("Version"),
            "api_version": version.get("ApiVersion"),
            "worker_image": self.worker_image,
            "mcp_image": self.mcp_image,
            "network_name": self.network_name,
            "managed_mcp_configured": bool(self.control_data_volume),
            "directplay_source_configured": True,
        }

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _run_checkpoint_helper(
        self, purpose: str, identity: str, *, image: str, script: str,
        environment: list[str], mounts: list[dict[str, Any]], user: str,
        timeout: float = 300.0,
    ) -> dict[str, Any]:
        name = self._name(purpose, f"{identity}-{uuid.uuid4().hex}")
        identifier = self.docker.create_container(name, {
            "Image": image, "Entrypoint": ["python3"], "Cmd": ["-c", script],
            "User": user, "Env": environment,
            "Labels": self._labels(purpose, **{"io.smacx.checkpoint": identity}),
            "HostConfig": {
                "NetworkMode": "none", "ReadonlyRootfs": True,
                "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"],
                "Tmpfs": {"/tmp": "rw,nosuid,nodev,size=128m,mode=1777"},
                "Mounts": mounts,
            },
        })
        try:
            self.docker.start_container(identifier)
            stopped = self.docker.wait_container(identifier, timeout=timeout)
            logs = _clean_log(self.docker.container_logs(identifier, tail=40))
            if int(stopped.get("State", {}).get("ExitCode", -1)):
                raise WorkerManagerError(
                    f"{purpose}_failed:{logs[-1200:] or 'helper_failed'}"
                )
            result = self._last_json(logs)
            if result.get("ok") is not True:
                raise WorkerManagerError(f"{purpose}_invalid_result")
            return result
        finally:
            self._cleanup_container(identifier, purpose)

    def _pause_match_harnesses(self, match_id: str) -> list[str]:
        paused: list[str] = []
        try:
            for run in self.control.list_harness_runs():
                if str(run.get("match_id")) != match_id or run.get("status") not in {
                        "queued", "starting", "running", "restarting"}:
                    continue
                name = run.get("container_name")
                if not isinstance(name, str) or not name:
                    continue
                try:
                    container = self.docker.inspect_container(name)
                    self.docker.require_owned(
                        container, self.installation_id, purpose="harness-run",
                    )
                    state = container.get("State", {})
                    if state.get("Running") and not state.get("Paused"):
                        self.docker.pause_container(name)
                        paused.append(name)
                except DockerNotFound:
                    continue
            return paused
        except Exception:
            self._unpause_harnesses(paused)
            raise

    def _unpause_harnesses(self, names: list[str]) -> None:
        errors: list[str] = []
        for name in reversed(names):
            try:
                self.docker.unpause_container(name)
            except DockerNotFound:
                continue
            except DockerError as exc:
                errors.append(str(exc)[:300])
        if errors:
            raise WorkerManagerError("checkpoint_harness_unpause_failed:" + ";".join(errors))

    def _checkpoint_save_digest(self, instance_id: str, slot: str) -> dict[str, Any]:
        spec = self.control.get_worker_spec(instance_id)
        volume = self.docker.inspect_volume(str(spec["data_volume"]))
        self.docker.require_owned(volume, self.installation_id, purpose="worker-data")
        return self._run_checkpoint_helper(
            "checkpoint-save-digest", f"{instance_id}-{slot}",
            image=self.worker_image, script=SAVE_DIGEST_SCRIPT,
            environment=[f"SMACX_SAVE_SLOT={slot}"], user="10001:10001",
            mounts=[{"Type": "volume", "Source": spec["data_volume"],
                     "Target": "/state", "ReadOnly": True}], timeout=60.0,
        )

    def _materialize_checkpoint_save(
        self, match_id: str, checkpoint: Mapping[str, Any], target_instance_id: str,
    ) -> dict[str, Any]:
        """Verify immutable checkpoint storage before selecting a runtime host."""
        source_instance = checkpoint.get("host_instance_id")
        if not isinstance(source_instance, str) or not source_instance:
            raise WorkerManagerError("checkpoint_source_host_missing")
        slot = str(checkpoint.get("native_save_slot") or checkpoint.get("slot") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", slot):
            raise WorkerManagerError("invalid_recovery_checkpoint")
        expected = (checkpoint.get("native_save_sha256"), checkpoint.get("native_save_bytes"))
        source_digest = self._checkpoint_save_digest(source_instance, slot)
        if (source_digest.get("sha256"), source_digest.get("bytes")) != expected:
            raise WorkerManagerError("native_checkpoint_digest_mismatch")
        if source_instance == target_instance_id:
            return source_digest
        source = self.control.get_worker_spec(source_instance)
        target = self.control.get_worker_spec(target_instance_id)
        for spec in (source, target):
            volume = self.docker.inspect_volume(str(spec["data_volume"]))
            self.docker.require_owned(volume, self.installation_id, purpose="worker-data")
        copied = self._run_checkpoint_helper(
            "checkpoint-save-materialize", f"{target_instance_id}-{slot}",
            image=self.worker_image, script=SAVE_MATERIALIZE_SCRIPT,
            environment=[f"SMACX_MATCH_ID={match_id}", f"SMACX_SAVE_SLOT={slot}",
                         f"SMACX_SAVE_SHA256={expected[0]}", f"SMACX_SAVE_BYTES={expected[1]}"],
            user="10001:10001", mounts=[
                {"Type": "volume", "Source": source["data_volume"], "Target": "/source", "ReadOnly": True},
                {"Type": "volume", "Source": target["data_volume"], "Target": "/target", "ReadOnly": False},
            ], timeout=120.0,
        )
        if (copied.get("sha256"), copied.get("bytes")) != expected:
            raise WorkerManagerError("native_checkpoint_target_digest_mismatch")
        return copied

    def _snapshot_hermes_state(self, match_id: str, checkpoint_id: str) -> list[dict[str, Any]]:
        if not self.control_data_volume:
            if any(seat.get("controller_kind") == "agent"
                   for seat in self.control.list_seats(match_id)):
                raise WorkerManagerError("managed_control_volume_required_for_ai_checkpoint")
            return []
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for run in self.control.list_harness_runs():
            if str(run.get("match_id")) != match_id:
                continue
            harness_profile_id = str(run.get("harness_profile_id") or "")
            if not harness_profile_id or harness_profile_id in seen:
                continue
            seen.add(harness_profile_id)
            runtime = self.control.get_harness_runtime_spec(harness_profile_id)
            profile = self.control.get_harness_profile(harness_profile_id)
            external_profile_id = str(profile["external_profile_id"])
            volume = str(runtime["data_volume"])
            owned = self.docker.inspect_volume(volume)
            self.docker.require_owned(owned, self.installation_id, purpose="harness-data")
            relative = (
                f"recovery-snapshots/{match_id}/{checkpoint_id}/hermes/"
                f"{harness_profile_id}.tar.gz"
            )
            target = (self.store.path.parent / relative).resolve()
            if self.store.path.parent not in target.parents:
                raise WorkerManagerError("checkpoint_archive_path_outside_control_root")
            target.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(target.parent, 0o770)
            target.unlink(missing_ok=True)
            target.touch(mode=0o660)
            # touch's mode is filtered by the control process umask (0027 in
            # production). The helper has a different uid and shares only our
            # group, so explicitly grant its write permission after creation.
            os.chmod(target, 0o660)
            try:
                snapshot = self._run_checkpoint_helper(
                    "hermes-checkpoint", f"{harness_profile_id}-{checkpoint_id}",
                    image=self.mcp_image, script=HERMES_CHECKPOINT_SCRIPT,
                    environment=[
                        f"SMACX_HERMES_PROFILE_ID={external_profile_id}",
                        f"SMACX_MATCH_ID={match_id}",
                        f"SMACX_CHECKPOINT_RELATIVE={relative}",
                    ], user="10000:10001",
                    mounts=[
                        {"Type": "volume", "Source": volume, "Target": "/source",
                         "ReadOnly": True},
                        {"Type": "volume", "Source": self.control_data_volume,
                         "Target": "/control"},
                    ],
                )
            finally:
                os.chmod(target, 0o600)
            result.append({
                "harness_profile_id": harness_profile_id,
                "external_profile_id": external_profile_id,
                "archive": relative,
                "archive_sha256": self._file_sha256(target),
                "archive_bytes": target.stat().st_size,
                "database_present": snapshot.get("database_present") is True,
            })
        return result

    def _restore_hermes_state(self, match_id: str,
                              snapshots: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        current_profiles: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        for run in self.control.list_harness_runs():
            if str(run.get("match_id")) != match_id:
                continue
            harness_profile_id = str(run.get("harness_profile_id") or "")
            if harness_profile_id and harness_profile_id not in current_profiles:
                current_profiles[harness_profile_id] = (
                    self.control.get_harness_runtime_spec(harness_profile_id),
                    self.control.get_harness_profile(harness_profile_id),
                )
        if not self.control_data_volume and (snapshots or current_profiles):
            raise WorkerManagerError("managed_control_volume_required_for_ai_restore")
        restored: list[dict[str, Any]] = []
        by_profile = {
            str(item.get("harness_profile_id") or ""): item for item in snapshots
        }
        unknown = set(by_profile) - set(current_profiles)
        if unknown:
            raise WorkerManagerError("hermes_checkpoint_profile_unavailable")
        for harness_profile_id, (runtime, profile) in current_profiles.items():
            snapshot = by_profile.get(harness_profile_id)
            external_profile_id = str(profile.get("external_profile_id") or "")
            volume = str(runtime["data_volume"])
            owned = self.docker.inspect_volume(volume)
            self.docker.require_owned(owned, self.installation_id, purpose="harness-data")
            if snapshot is None:
                outcome = self._run_checkpoint_helper(
                    "hermes-clear", f"{harness_profile_id}-{uuid.uuid4().hex}",
                    image=self.mcp_image, script=HERMES_CLEAR_SCRIPT,
                    environment=[f"SMACX_HERMES_PROFILE_ID={external_profile_id}",
                                 f"SMACX_MATCH_ID={match_id}"],
                    user="10000:10001",
                    mounts=[{"Type": "volume", "Source": volume, "Target": "/target"}],
                )
                restored.append({
                    "harness_profile_id": harness_profile_id,
                    "database_present": False, "cold_reset": True,
                })
                continue
            checkpoint_profile_id = str(snapshot.get("external_profile_id") or "")
            if checkpoint_profile_id != external_profile_id:
                raise WorkerManagerError("hermes_profile_changed_since_checkpoint")
            relative = str(snapshot.get("archive") or "")
            if not re.fullmatch(
                    rf"recovery-snapshots/{re.escape(match_id)}/checkpoint-[A-Za-z0-9_-]+/"
                    r"hermes/[A-Za-z0-9_-]+\.tar\.gz", relative):
                raise WorkerManagerError("invalid_hermes_checkpoint_path")
            target = (self.store.path.parent / relative).resolve()
            if not target.is_file() or self._file_sha256(target) != snapshot.get(
                    "archive_sha256"):
                raise WorkerManagerError("hermes_checkpoint_integrity_failure")
            # Checkpoints are sealed 0600 under the control uid. The restore
            # helper runs as the Hermes uid with only the shared control group;
            # grant read (never write) for its lifetime, then reseal even on failure.
            os.chmod(target, 0o640)
            try:
                outcome = self._run_checkpoint_helper(
                    "hermes-restore", f"{harness_profile_id}-{uuid.uuid4().hex}",
                    image=self.mcp_image, script=HERMES_RESTORE_SCRIPT,
                    environment=[
                        f"SMACX_HERMES_PROFILE_ID={external_profile_id}",
                        f"SMACX_MATCH_ID={match_id}",
                        f"SMACX_CHECKPOINT_RELATIVE={relative}",
                    ], user="10000:10001",
                    mounts=[
                        {"Type": "volume", "Source": self.control_data_volume,
                         "Target": "/control", "ReadOnly": True},
                        {"Type": "volume", "Source": volume, "Target": "/target"},
                    ],
                )
            finally:
                os.chmod(target, 0o600)
            restored.append({
                "harness_profile_id": harness_profile_id,
                "database_present": outcome.get("database_present") is True,
            })
        return restored

    def _cleanup_recovery_snapshots(self, match_id: str, keep_checkpoint_id: str) -> int:
        retained = retained_checkpoints(self.control.get_match(match_id).get("metadata", {}))
        keep = {str(x.get("checkpoint_id")) for x in retained} | {keep_checkpoint_id}
        WorldStore(self.store).release_obsolete_checkpoint_pins(match_id, keep)
        root = self.store.path.parent / "recovery-snapshots" / match_id
        if not root.is_dir():
            return 0
        removed = 0
        for path in root.iterdir():
            if path.is_dir() and path.name not in keep:
                shutil.rmtree(path)
                removed += 1
        return removed

    def ensure_bundled_runtime(self) -> dict[str, Any]:
        """Register the compatibility stack already sealed in the worker image.

        Runtime selection is an implementation detail of this installation,
        not a lobby setting.  The stable record preserves fingerprints in
        match history while allowing an image rebuild to refresh the digest.
        """
        image = self.docker.inspect_image(self.worker_image)
        image_id = str(image.get("Id") or "")
        fingerprint = image_id.removeprefix("sha256:")
        if not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
            raise WorkerManagerError("worker_image_fingerprint_unavailable")
        return self.control.register_runtime(
            "Docker-managed GE-Proton + DirectPlay", "image", self.worker_image,
            runtime_id="runtime-bundled-proton", runtime_kind="proton",
            content_fingerprint=fingerprint, status="ready",
            metadata={
                "managed": True,
                "bundled_in_worker_image": True,
                "directplay_bundled": True,
                "proton_source": "digest-pinned-upstream-release",
                "proton_distribution": "GE-Proton10-34",
                "operator_selectable": False,
            },
        )

    def ensure_prepared_worker_image(self, game_source_id: str) -> str:
        """Return the installation-local image shared by every seat.

        Preparation imports the operator's game once and initializes one
        DirectPlay-ready Proton prefix once. The resulting image stays local
        to this Docker Engine and is content-addressed by source and worker
        image fingerprints; no game files are placed in project artifacts.
        """
        source = self.control.get_game_source(game_source_id)
        base = self.docker.inspect_image(self.worker_image)
        base_id = str(base.get("Id") or "").removeprefix("sha256:")
        source_hash = str(
            source.get("metadata", {}).get("source_tree_sha256")
            or source.get("executable_sha256") or ""
        )
        if not re.fullmatch(r"[a-f0-9]{64}", base_id) or \
                not re.fullmatch(r"[a-f0-9]{64}", source_hash):
            raise WorkerManagerError("prepared_image_fingerprint_unavailable")
        repository = "smacx-agent-prepared"
        tag = f"{self.resource_prefix.removeprefix('smacx-')}-{source_hash[:12]}-{base_id[:12]}"
        image_ref = f"{repository}:{tag}"
        # Minimal contract-test doubles intentionally model only the original
        # Docker surface. Production always uses DockerClient.
        if not hasattr(self.docker, "commit_container"):
            return self.worker_image
        try:
            existing = self.docker.inspect_image(image_ref)
            self.docker.require_owned(
                existing, self.installation_id, purpose="prepared-worker-image",
            )
            return image_ref
        except DockerNotFound:
            pass
        name = self._name("prepare", f"{source_hash}-{base_id}")
        identifier: str | None = None
        try:
            identifier = self.docker.create_container(name, {
                "Image": self.worker_image,
                "Env": [
                    "SMACX_PREPARE_BASE=1",
                    "SMACX_GAME_SOURCE=/game-source",
                    "SMACX_PROTON_BIN=/opt/proton/proton",
                    "SMACX_REQUIRE_DIRECTPLAY=1",
                ],
                "Tty": True,
                "Labels": self._labels("prepared-image-builder", **{
                    "io.smacx.game-source": game_source_id,
                    "io.smacx.source-sha256": source_hash,
                    "io.smacx.base-image": base_id,
                }),
                "HostConfig": {
                    "NetworkMode": "none", "ReadonlyRootfs": False,
                    "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges"],
                    "Tmpfs": {
                        "/tmp": "rw,nosuid,nodev,size=512m,mode=1777",
                        "/run": "rw,nosuid,nodev,size=32m,mode=0755",
                    },
                    "Mounts": [{
                        "Type": "bind", "Source": str(source["host_path"]),
                        "Target": "/game-source", "ReadOnly": True,
                        "BindOptions": {"Propagation": "rprivate"},
                    }],
                },
            })
            self.docker.start_container(identifier)
            stopped = self.docker.wait_container(identifier, timeout=600.0)
            exit_code = int(stopped.get("State", {}).get("ExitCode", -1))
            if exit_code:
                logs = _clean_log(self.docker.container_logs(identifier, tail=200))[-4000:]
                raise WorkerManagerError(f"prepared_image_build_failed:{exit_code}:{logs}")
            self.docker.commit_container(
                identifier, repository, tag,
                labels=self._labels("prepared-worker-image", **{
                    "io.smacx.game-source": game_source_id,
                    "io.smacx.source-sha256": source_hash,
                    "io.smacx.base-image": base_id,
                }),
            )
            committed = self.docker.inspect_image(image_ref)
            self.docker.require_owned(
                committed, self.installation_id, purpose="prepared-worker-image",
            )
            return image_ref
        finally:
            if identifier:
                self._cleanup_container(identifier, "prepared-image-builder")

    def _native_request(self, instance_id: str, operation: str, *,
                        timeout: float = 8.0, **arguments: Any) -> dict[str, Any]:
        spec = self.control.get_worker_spec(instance_id)
        container = self.docker.inspect_container(spec["container_name"])
        self.docker.require_owned(container, self.installation_id, purpose="game-worker")
        if not container.get("State", {}).get("Running"):
            raise WorkerManagerError("game_worker_not_running")
        if container.get("State", {}).get("Paused"):
            raise WorkerManagerError("game_worker_paused")
        networks = container.get("NetworkSettings", {}).get("Networks", {})
        network = networks.get(self.network_name) if self.network_name and isinstance(networks, Mapping) else None
        if not isinstance(network, Mapping):
            candidates = [item for item in networks.values() if isinstance(item, Mapping)] \
                if isinstance(networks, Mapping) else []
            network = candidates[0] if len(candidates) == 1 else None
        host = network.get("IPAddress") if isinstance(network, Mapping) else None
        if not isinstance(host, str) or not host:
            raise WorkerManagerError("game_worker_network_address_unavailable")
        token = self.control.vault.read(
            str(spec["bridge_secret_id"]), purpose=f"worker.{instance_id}.bridge_token",
        )
        try:
            return bridge_request_to(
                host, 47814, token, operation, timeout=timeout, **arguments,
            )
        except BridgeUnavailable as exc:
            raise WorkerManagerError("game_worker_bridge_unavailable") from exc

    def confirm_gameplay_context(self, instance_id: str) -> dict[str, Any]:
        """Resolve actual public rules before preparing the managed provider profile."""
        from smacx_doctrine_native import confirmed_context
        spec = self.control.get_worker_spec(instance_id)
        game = self.docker.inspect_container(spec["container_name"])
        self.docker.require_owned(game, self.installation_id, purpose="game-worker")
        session_id = str(game.get("Config", {}).get("Labels", {}).get("io.smacx.session") or "")
        with self.store.transaction() as connection:
            seat = connection.execute("SELECT seat_index,faction_id,metadata_json FROM seat_assignments WHERE instance_id=? AND status='assigned'",(instance_id,)).fetchone()
        if not seat or not session_id:
            raise WorkerManagerError("doctrine_native_scope_unavailable")
        metadata = json.loads(seat["metadata_json"])
        receipt = self._native_request(instance_id,"doctrine_context",timeout=20)
        context = confirmed_context(receipt,match_id=spec["match_id"],session_id=session_id,
            faction_id=seat["faction_id"],previous=metadata.get("gameplay_context"))
        self.control.update_lan_seat(spec["match_id"],seat["seat_index"],metadata={"gameplay_context":context})
        return context

    def _wait_native(self, instance_id: str, operation: str, predicate, *,
                     timeout: float, poll_seconds: float = 0.25,
                     context: str | None = None,
                     **arguments: Any) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        latest: dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                latest = self._native_request(instance_id, operation, **arguments)
            except WorkerManagerError as exc:
                # A stock multiplayer checkpoint is deserialized on the game
                # thread when its setup packet arrives. During that bounded
                # interval the authenticated bridge can time out even though
                # the worker and DirectPlay session remain healthy. Retry only
                # this transport condition; ownership/lifecycle errors remain
                # immediate failures.
                if str(exc) != "game_worker_bridge_unavailable":
                    raise
                latest = {"ok": False, "error": str(exc)}
                time.sleep(poll_seconds)
                continue
            if predicate(latest):
                return latest
            time.sleep(poll_seconds)
        detail = json.dumps(latest, separators=(",", ":"), default=str)[:1800]
        stage = f"_{context}" if context else ""
        raise WorkerManagerError(f"native_{operation}{stage}_timeout:{detail}")

    def portal_chat(self, instance_id: str, *, action: str = "list",
                    text: str | None = None, recipient_faction_id: int = 0,
                    client_message_id: str | None = None,
                    after_sequence: int = 0) -> dict[str, Any]:
        """Read or send native chat for one exact managed human seat."""
        spec = self.control.get_worker_spec(instance_id)
        if spec.get("network", {}).get("controller_kind") != "human":
            raise WorkerManagerError("portal_chat_requires_managed_human_seat")
        listed = self._native_request(
            instance_id, "semantic_chat", action="list",
            after_sequence=max(int(after_sequence), 0), timeout=20.0,
        )
        if action == "list":
            return listed
        if action != "send" or not isinstance(text, str):
            raise InvalidRecord("invalid_portal_chat_action")
        identity = listed.get("identity")
        if not isinstance(identity, Mapping):
            raise WorkerManagerError("native_chat_identity_unavailable")
        message_id = client_message_id or _new_id("portal-chat")
        return self._native_request(
            instance_id, "semantic_chat", action="send", text=text,
            recipient_faction_id=int(recipient_faction_id),
            client_message_id=message_id,
            match_id=identity.get("match_id"), session_id=identity.get("session_id"),
            timeout=20.0,
        )

    def human_ui_state(self, instance_id: str) -> dict[str, Any]:
        """Read the exact native root-MENU state for a managed human seat.

        This operation deliberately remains outside every MCP capability.  It
        exists only so the portal can decorate an interactive human stream.
        """
        spec = self.control.get_worker_spec(instance_id)
        network = spec.get("network", {})
        if network.get("controller_kind") != "human" \
                or network.get("view_mode") != "interactive":
            raise WorkerManagerError("human_ui_state_requires_interactive_human")
        state = self._native_request(instance_id, "human_ui_state", timeout=5.0)
        quit_intercepted = False
        if state.get("popup_label") == "REALLYQUIT":
            prevented = self._native_request(
                instance_id, "human_ui_control", action="cancel_native_quit", timeout=5.0,
            )
            quit_intercepted = prevented.get("prevented") is True
            state = self._native_request(instance_id, "human_ui_state", timeout=5.0)
        profile_id = str(network.get("resolution_profile") or "1280x800")
        width, height = NATIVE_RESOLUTION_PROFILES.get(profile_id, (1280, 800))
        return {**state, "instance_id": instance_id,
                "resolution_profile_id": profile_id,
                "native_width": width, "native_height": height,
                "stream_bitrate_kbps": int(network.get("stream_bitrate_kbps")
                                           or stream_bitrate_kbps(width, height)),
                "stream_encoder": "h264enc",
                "native_quit_intercepted": quit_intercepted}

    def portal_group_chat(
        self, instance_id: str, *, action: str, group_id: str = "",
        display_name: str = "", member_faction_ids: list[int] | None = None,
        response: str = "", text: str = "",
    ) -> dict[str, Any]:
        """Human control-center access to the shared logical group-chat store."""
        spec = self.control.get_worker_spec(instance_id)
        if spec.get("network", {}).get("controller_kind") != "human":
            raise WorkerManagerError("portal_group_chat_requires_managed_human_seat")
        scope = MemoryScope(str(spec["match_id"]), str(spec["agent_id"]),
                            str(spec["perspective_id"]))
        native = self._native_request(instance_id, "semantic_chat", action="list",
                                      after_sequence=0, timeout=20.0)
        identity = native.get("identity")
        participants = [item for item in native.get("participants", [])
                        if isinstance(item, Mapping)]
        local = next((item for item in participants if item.get("local") is True), None)
        if not isinstance(identity, Mapping) or local is None:
            raise WorkerManagerError("native_chat_identity_unavailable")
        local_faction_id = int(local["faction_id"])
        match_id = str(identity.get("match_id") or spec["match_id"])
        session_id = str(identity.get("session_id") or "")
        if action == "list":
            return {"ok": True, "groups": self.store.list_chat_groups(
                scope, local_faction_id), "participants": participants,
                "logical_delivery": True}
        if action == "create":
            requested = {int(item) for item in (member_faction_ids or [])}
            requested.add(local_faction_id)
            selected = [item for item in participants
                        if int(item.get("faction_id", -1)) in requested]
            if {int(item["faction_id"]) for item in selected} != requested:
                raise InvalidRecord("unknown_chat_group_member")
            if any(item.get("local") is not True and
                   item.get("private_eligible") is not True for item in selected):
                raise InvalidRecord("chat_group_requires_mutual_commlink")
            group = self.store.create_chat_group(
                scope, display_name, local_faction_id,
                [{"faction_id": int(item["faction_id"]),
                  "display_name": item.get("player_name") or item.get("faction_name")
                    or f"Faction {item['faction_id']}",
                  "faction_name": item.get("faction_name")}
                 for item in selected],
            )
            deliveries = []
            for faction_id in sorted(requested - {local_faction_id}):
                sent = self.portal_chat(
                    instance_id, action="send", recipient_faction_id=faction_id,
                    client_message_id=f"{group['group_id']}-invite-{faction_id}",
                    text=(f"[SMACX group invitation: {group['display_name']}; "
                          f"id {group['group_id']}. Accept or reject in group chat.]"),
                )
                deliveries.append({"recipient_faction_id": faction_id,
                                   "delivered": bool(sent.get("ok"))})
            return {"ok": True, "group": group, "deliveries": deliveries}
        if action in {"respond", "leave"}:
            desired = "left" if action == "leave" else response
            group = self.store.respond_chat_group(
                scope, group_id, local_faction_id, desired,
            )
            creator = int(group["created_by_faction_id"])
            if creator != local_faction_id:
                self.portal_chat(
                    instance_id, action="send", recipient_faction_id=creator,
                    client_message_id=(
                        f"{group_id}-response-{local_faction_id}-{group['version']}"
                    ),
                    text=f"[SMACX group {group_id}: faction {local_faction_id} {desired}.]",
                )
            return {"ok": True, "group": group}
        if action != "send":
            raise InvalidRecord("invalid_group_chat_action")
        message = self.store.begin_group_message(
            scope, group_id, local_faction_id, text,
        )
        prefix = f"[Group: {message['group']['display_name']}] "
        deliveries = []
        for faction_id in message["recipients"]:
            sent = self.portal_chat(
                instance_id, action="send", recipient_faction_id=faction_id,
                client_message_id=f"{message['logical_message_id']}-f{faction_id}",
                text=prefix + message["content"],
            )
            delivered = bool(sent.get("ok") and sent.get("sent"))
            event = sent.get("event") if isinstance(sent.get("event"), Mapping) else {}
            self.store.complete_group_delivery(
                message["logical_message_id"], faction_id, delivered=delivered,
                native_message_uid=(str(event.get("client_message_id"))
                                    if event.get("client_message_id") else None),
            )
            deliveries.append({"recipient_faction_id": faction_id,
                               "status": "delivered" if delivered else "failed"})
        return {"ok": all(item["status"] == "delivered" for item in deliveries),
                "logical_message_id": message["logical_message_id"],
                "group_id": group_id, "content": message["content"],
                "deliveries": deliveries, "logical_delivery": True,
                "native_echoes_collapsed": True, "match_id": match_id,
                "session_id": session_id}

    def _name(self, kind: str, identity: str | None = None) -> str:
        suffix = hashlib.sha256((identity or uuid.uuid4().hex).encode()).hexdigest()[:16]
        name = f"{self.resource_prefix}-{kind}-{suffix}"
        if not RESOURCE_NAME.fullmatch(name):
            raise WorkerManagerError("invalid_managed_resource_name")
        return name

    def _labels(self, purpose: str, **extra: str) -> dict[str, str]:
        return self.docker.labels(self.installation_id, purpose, **extra)

    def _cleanup_container(self, identifier: str, purpose: str) -> None:
        try:
            inspected = self.docker.inspect_container(identifier)
            self.docker.require_owned(inspected, self.installation_id, purpose=purpose)
            if inspected.get("State", {}).get("Running"):
                self.docker.stop_container(identifier, timeout=10)
            self.docker.remove_container(identifier)
        except DockerNotFound:
            return

    def _capture_startup_failure(self, identifier, error):
        """Capture before removal; never infer a crash from a failed probe alone."""
        report = {'schema': 'smacx.startup-failure.v1', 'captured_unix': time.time(),
                  'reason': type(error).__name__, 'capture_errors': []}
        secrets = []
        try:
            inspected = self.docker.inspect_container(identifier)
            # Never export Config, mounts, commands or environment wholesale.
            for entry in inspected.get('Config', {}).get('Env', []):
                key, _, value = entry.partition('=')
                if re.search(r'password|secret|token|api.?key|authorization', key, re.I) and value:
                    secrets.append(value)
            state = inspected.get('State', {})
            report.update({'image_id': inspected.get('Image'),
                'image_ref': inspected.get('Config', {}).get('Image'),
                'state': {k: state.get(k) for k in
                    ('Status', 'Running', 'ExitCode', 'OOMKilled', 'StartedAt', 'FinishedAt')},
                'health_status': state.get('Health', {}).get('Status')})
            health_log = state.get('Health', {}).get('Log', [])[-5:]
        except Exception as capture_error:
            report['capture_errors'].append({'part': 'inspect', 'error': type(capture_error).__name__})
            health_log = []
        def clean(value):
            value = _clean_log(str(value))
            for secret in sorted(secrets, key=len, reverse=True):
                value = value.replace(secret, '[redacted]')
            # Raw traceback lines can contain credentials, even outside JSON.
            value = re.sub(r'(?im)^.*(?:authorization|bearer\s|password|api[_-]?key|access[_-]?token|refresh[_-]?token|cookie|secret).*$','[credential-bearing line omitted]', value)
            value = re.sub(r'(https?://)[^\s/@]+:[^\s/@]+@', r'\1[redacted]@', value)
            return value[-8192:]
        report['health_checks'] = [{k: clean(item.get(k, '')) if k == 'Output' else item.get(k)
            for k in ('Start', 'End', 'ExitCode', 'Output')} for item in health_log]
        try:
            report['log_tail'] = clean(self.docker.container_logs(identifier, tail=80))
        except Exception as capture_error:
            report['capture_errors'].append({'part': 'logs', 'error': type(capture_error).__name__})
        report['capture_complete'] = not report['capture_errors']
        return report

    def validate_game_source(self, host_path: str, *, display_name: str = "Alien Crossfire",
                             game_source_id: str | None = None) -> dict[str, Any]:
        host_path = _host_path(host_path, "game_source_host_path")
        self.docker.inspect_image(self.worker_image)
        name = self._name("inspect")
        labels = self._labels("game-source-inspector")
        identifier = self.docker.create_container(name, {
            "Image": self.worker_image,
            "Entrypoint": ["python3", "/opt/smacx/inspect_source.py"],
            "Cmd": [],
            "Tty": True,
            "Labels": labels,
            "HostConfig": {
                "NetworkMode": "none",
                "ReadonlyRootfs": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "Tmpfs": {"/tmp": "rw,nosuid,nodev,noexec,size=64m"},
                "Mounts": [{
                    "Type": "bind", "Source": host_path, "Target": "/game-source",
                    "ReadOnly": True, "BindOptions": {"Propagation": "rprivate"},
                }],
            },
        })
        registered: dict[str, Any] | None = None
        try:
            self.docker.start_container(identifier)
            finished = self.docker.wait_container(identifier, timeout=120)
            logs = self.docker.container_logs(identifier, tail=20)
            payload = self._last_json(logs)
            if finished.get("State", {}).get("ExitCode") != 0 or not payload.get("ok"):
                raise WorkerManagerError("game_source_validation_failed")
            source = payload.get("source")
            if not isinstance(source, Mapping) or not re.fullmatch(
                r"[a-f0-9]{64}", str(source.get("terranx_sha256", "")),
            ):
                raise WorkerManagerError("invalid_game_source_probe_response")
            registered = self.control.register_game_source(
                display_name, host_path, str(source["terranx_sha256"]),
                game_source_id=game_source_id,
                metadata={
                    "validated_by": "container", "worker_image": self.worker_image,
                    "source_tree_sha256": str(source["source_tree_sha256"]),
                },
            )
        finally:
            self._cleanup_container(identifier, "game-source-inspector")
        if registered is None:
            raise WorkerManagerError("game_source_registration_failed")
        scenario_catalog = self.list_scenarios(registered["game_source_id"])
        updated = self.control.register_game_source(
            display_name, host_path, str(registered["executable_sha256"]),
            game_source_id=str(registered["game_source_id"]),
            metadata={
                "validated_by": "container", "worker_image": self.worker_image,
                "source_tree_sha256": registered["metadata"]["source_tree_sha256"],
                "reference_knowledge": {
                    "status": "managed-by-knowledge-service",
                    "distributed": False,
                },
                "scenario_count": len(scenario_catalog["scenarios"]),
            },
        )
        updated["reference_knowledge"] = {
            "status": "managed-by-knowledge-service", "distributed": False,
        }
        updated["scenario_catalog"] = scenario_catalog
        return updated

    def list_scenarios(self, game_source_id: str) -> dict[str, Any]:
        """Return only catalogued relative .SC identifiers from a legal source."""
        source = self.control.get_game_source(game_source_id)
        host_path = _host_path(str(source["host_path"]), "game_source_host_path")
        self.docker.inspect_image(self.worker_image)
        # Dashboard clients may request the same catalog for solo and LAN
        # selectors concurrently. Inspector names must therefore be unique;
        # ownership labels, not names, define the cleanup boundary.
        name = self._name("scenarios", f"{game_source_id}-{uuid.uuid4().hex}")
        identifier = self.docker.create_container(name, {
            "Image": self.worker_image,
            "Entrypoint": ["python3", "/opt/smacx/list_scenarios.py"],
            "Cmd": [], "Tty": True,
            "Labels": self._labels("scenario-catalog", **{"io.smacx.game-source": game_source_id}),
            "HostConfig": {
                "NetworkMode": "none", "ReadonlyRootfs": True, "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "Tmpfs": {"/tmp": "rw,nosuid,nodev,noexec,size=32m"},
                "Mounts": [{
                    "Type": "bind", "Source": host_path, "Target": "/game-source",
                    "ReadOnly": True, "BindOptions": {"Propagation": "rprivate"},
                }],
            },
        })
        try:
            self.docker.start_container(identifier)
            finished = self.docker.wait_container(identifier, timeout=120)
            payload = self._last_json(self.docker.container_logs(identifier, tail=20))
            if finished.get("State", {}).get("ExitCode") != 0 \
                    or payload.get("schema") != "smacx.scenario-catalog.v1" \
                    or payload.get("terranx_sha256") != source["executable_sha256"] \
                    or not isinstance(payload.get("scenarios"), list):
                raise WorkerManagerError("scenario_catalog_failed")
            return payload
        finally:
            self._cleanup_container(identifier, "scenario-catalog")

    def import_proton(self, source_host_path: str, *, display_name: str = "Managed Proton") -> dict[str, Any]:
        source_host_path = _host_path(source_host_path, "proton_source_path")
        self.docker.inspect_image(self.worker_image)
        runtime_id = _new_id("runtime")
        volume = self._name("proton", runtime_id)
        labels = self._labels("proton-runtime", **{"io.smacx.runtime": runtime_id})
        self.docker.create_volume(volume, labels)
        helper = self._name("import", runtime_id)
        identifier: str | None = None
        script = """
set -eu
test -f /source/proton
test -f /source/files/bin/wine
test -f /source/files/bin/wineserver
cp -a /source/. /target/
cd /target
# Proton takes an exclusive lock beside its immutable distribution on every
# launch. Redirect only that lock into the worker's private tmpfs so the
# imported, checksummed runtime can remain read-only for every seat.
sed -i 's|self.dist_lock = FileLock(self.path("dist.lock"), timeout=-1)|self.dist_lock = FileLock(os.environ.get("SMACX_PROTON_DIST_LOCK", self.path("dist.lock")), timeout=-1)|' /target/proton
grep -Fq 'SMACX_PROTON_DIST_LOCK' /target/proton
find . -type f ! -name .smacx-manifest.sha256 -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > /tmp/manifest
fingerprint=$(sha256sum /tmp/manifest | cut -d' ' -f1)
install -m 0444 /tmp/manifest /target/.smacx-manifest.sha256
chown -R 10001:10001 /target
printf '{"ok":true,"fingerprint":"%s"}\n' "$fingerprint"
""".strip()
        try:
            identifier = self.docker.create_container(helper, {
                "Image": self.worker_image,
                "Entrypoint": ["/bin/sh", "-c"],
                "Cmd": [script],
                "User": "0:0",
                "Tty": True,
                "Labels": self._labels("proton-importer", **{"io.smacx.runtime": runtime_id}),
                "HostConfig": {
                    "NetworkMode": "none",
                    "ReadonlyRootfs": True,
                    "CapDrop": ["ALL"],
                    "CapAdd": ["CHOWN", "FOWNER", "DAC_OVERRIDE"],
                    "SecurityOpt": ["no-new-privileges"],
                    "Tmpfs": {"/tmp": "rw,nosuid,nodev,size=256m"},
                    "Mounts": [
                        {"Type": "bind", "Source": source_host_path, "Target": "/source",
                         "ReadOnly": True, "BindOptions": {"Propagation": "rprivate"}},
                        {"Type": "volume", "Source": volume, "Target": "/target"},
                    ],
                },
            })
            self.docker.start_container(identifier)
            finished = self.docker.wait_container(identifier, timeout=1800, interval=1)
            payload = self._last_json(self.docker.container_logs(identifier, tail=20))
            fingerprint = str(payload.get("fingerprint", ""))
            if finished.get("State", {}).get("ExitCode") != 0 or not payload.get("ok") \
                    or not re.fullmatch(r"[a-f0-9]{64}", fingerprint):
                raise WorkerManagerError("proton_import_failed")
            return self.control.register_runtime(
                display_name, "docker-volume", volume, runtime_id=runtime_id,
                runtime_kind="proton", source_path=source_host_path,
                content_fingerprint=fingerprint, status="ready",
                metadata={
                    "manifest_path": "/proton/.smacx-manifest.sha256",
                    "managed": True,
                    "proton_dist_lock_redirected": True,
                },
            )
        except Exception:
            if identifier:
                try:
                    self._cleanup_container(identifier, "proton-importer")
                finally:
                    identifier = None
            try:
                owned = self.docker.inspect_volume(volume)
                self.docker.require_owned(owned, self.installation_id, purpose="proton-runtime")
                self.docker.remove_volume(volume)
            except Exception:
                pass
            raise
        finally:
            if identifier:
                self._cleanup_container(identifier, "proton-importer")

    @staticmethod
    def _last_json(logs: str) -> dict[str, Any]:
        for line in reversed(logs.splitlines()):
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict):
                return value
        raise WorkerManagerError("managed_helper_returned_no_json")

    @staticmethod
    def _secret_archive(name: str, value: str) -> bytes:
        output = BytesIO()
        with tarfile.open(fileobj=output, mode="w") as stream:
            data = value.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o400
            info.uid = 10001
            info.gid = 10001
            info.mtime = int(time.time())
            stream.addfile(info, BytesIO(data))
        return output.getvalue()

    def _seed_secret_volume(self, volume: str, instance_id: str,
                            file_name: str, value: str) -> None:
        helper = self._name("secret", instance_id)
        identifier = self.docker.create_container(helper, {
            "Image": self.worker_image,
            "Entrypoint": ["/bin/true"],
            "Cmd": [],
            "User": "0:0",
            "Tty": True,
            "Labels": self._labels("worker-secret-writer", **{"io.smacx.instance": instance_id}),
            "HostConfig": {
                "NetworkMode": "none", "ReadonlyRootfs": True,
                "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"],
                "Mounts": [{"Type": "volume", "Source": volume, "Target": "/secrets"}],
            },
        })
        try:
            self.docker.put_archive(
                identifier, "/secrets", self._secret_archive(file_name, value),
            )
        finally:
            self._cleanup_container(identifier, "worker-secret-writer")

    def provision_worker(self, scope: MemoryScope, game_source_id: str, runtime_id: str, *,
                         autostart: Mapping[str, Any] | None = None,
                         view_enabled: bool = False,
                         view_mode: str = "view-only",
                         controller_kind: str = "agent",
                         resolution_profile: str = "1280x800") -> dict[str, Any]:
        self.store.require_scope(scope)
        if view_mode not in {"view-only", "interactive"}:
            raise InvalidRecord("invalid_worker_view_mode")
        if controller_kind not in {"agent", "human"}:
            raise InvalidRecord("invalid_worker_controller_kind")
        if controller_kind == "human" and not view_enabled:
            raise InvalidRecord("managed_human_requires_stream")
        if resolution_profile not in NATIVE_RESOLUTION_PROFILES:
            raise InvalidRecord("invalid_native_resolution_profile")
        source = self.control.get_game_source(game_source_id)
        runtime = self.control.get_runtime(runtime_id)
        if source["status"] != "validated" or runtime["status"] != "ready" \
                or runtime["storage_kind"] not in {"docker-volume", "image"}:
            raise WorkerManagerError("worker_assets_not_ready")
        normalized_autostart = self._autostart(autostart)
        scenario_id = normalized_autostart.get("scenario_id")
        if isinstance(scenario_id, str):
            catalog = self.list_scenarios(game_source_id)
            if scenario_id not in {
                    item.get("scenario_id") for item in catalog.get("scenarios", [])
                    if isinstance(item, Mapping)}:
                raise InvalidRecord("unknown_worker_scenario_id")
        if runtime["storage_kind"] == "docker-volume":
            runtime_volume = self.docker.inspect_volume(runtime["storage_ref"])
            self.docker.require_owned(runtime_volume, self.installation_id, purpose="proton-runtime")
        elif runtime["storage_ref"] != self.worker_image:
            raise WorkerManagerError("worker_runtime_image_mismatch")
        self.docker.inspect_image(self.worker_image)
        prepared_image = self.ensure_prepared_worker_image(game_source_id)
        instance_id = _new_id("instance")
        container_name = self._name("worker", instance_id)
        data_volume = self._name("data", instance_id)
        secret_volume = self._name("secret", instance_id)
        data_created = False
        secret_created = False
        bridge_secret_id: str | None = None
        view_secret_id: str | None = None
        try:
            self.docker.create_volume(
                data_volume, self._labels("worker-data", **{"io.smacx.instance": instance_id}),
            )
            data_created = True
            self.docker.create_volume(
                secret_volume, self._labels("worker-secret", **{"io.smacx.instance": instance_id}),
            )
            secret_created = True
            token = secrets.token_urlsafe(48)
            secret = self.control.vault.put(f"worker.{instance_id}.bridge_token", token)
            bridge_secret_id = str(secret["secret_id"])
            self._seed_secret_volume(secret_volume, instance_id, "bridge-token", token)
            if view_enabled:
                view_password = secrets.token_urlsafe(24)
                view_only_password = secrets.token_urlsafe(24)
                view_secret = self.control.vault.put(
                    f"worker.{instance_id}.view_passwords", json.dumps({
                        "control": view_password,
                        "viewer": view_only_password,
                    }, separators=(",", ":")),
                )
                view_secret_id = str(view_secret["secret_id"])
                self._seed_secret_volume(
                    secret_volume, instance_id, "view-password", view_password,
                )
                self._seed_secret_volume(
                    secret_volume, instance_id, "view-only-password", view_only_password,
                )
            self.store.register_instance(
                instance_id=instance_id, worker_kind="container-linux", scope=scope,
                runtime_root=data_volume,
                metadata={"container_name": container_name, "managed": True},
            )
            worker = self.control.put_worker_spec(
                instance_id, game_source_id, runtime_id, prepared_image,
                container_name, data_volume, bridge_secret_id,
                autostart=normalized_autostart,
                network={
                    "name": self.network_name,
                    "secret_volume": secret_volume,
                    "view_enabled": bool(view_enabled),
                    "view_mode": view_mode,
                    "controller_kind": controller_kind,
                    "resolution_profile": resolution_profile,
                    "stream_bitrate_kbps": stream_bitrate_kbps(
                        *NATIVE_RESOLUTION_PROFILES[resolution_profile]
                    ),
                },
                view_secret_id=view_secret_id,
            )
            self.control.assign_instance_to_seat(
                scope.match_id, scope.agent_id, scope.perspective_id, instance_id,
            )
            return worker
        except Exception:
            with self.store.transaction() as connection:
                connection.execute(
                    "UPDATE seat_assignments SET instance_id=NULL, updated_unix=? WHERE instance_id=?",
                    (time.time(), instance_id),
                )
                connection.execute("DELETE FROM worker_specs WHERE instance_id=?", (instance_id,))
                connection.execute(
                    "DELETE FROM instances WHERE instance_id=? AND status='available' "
                    "AND NOT EXISTS (SELECT 1 FROM sessions WHERE instance_id=?)",
                    (instance_id, instance_id),
                )
            if bridge_secret_id:
                self.control.vault.revoke(bridge_secret_id)
            if view_secret_id:
                self.control.vault.revoke(view_secret_id)
            for volume_name, purpose, created in (
                (secret_volume, "worker-secret", secret_created),
                (data_volume, "worker-data", data_created),
            ):
                if not created:
                    continue
                try:
                    resource = self.docker.inspect_volume(volume_name)
                    self.docker.require_owned(resource, self.installation_id, purpose=purpose)
                    self.docker.remove_volume(volume_name)
                except Exception:
                    pass
            raise

    @staticmethod
    def _autostart(value: Mapping[str, Any] | None) -> dict[str, Any]:
        supplied = dict(value or {})
        nested_settings = supplied.get("game_settings")
        if nested_settings is not None and not isinstance(nested_settings, Mapping):
            raise InvalidRecord("invalid_worker_game_settings")
        settings_input = dict(nested_settings or {})
        settings_input.setdefault("world_size", int(supplied.get("world_size", 0)))
        settings_input.setdefault("blind_research", bool(supplied.get("blind_research", True)))
        game_settings = normalize_game_settings(
            settings_input,
            default_blind_research=bool(supplied.get("blind_research", True)),
        )
        result = {
            "enabled": bool(supplied.get("enabled", True)),
            "difficulty": int(supplied.get("difficulty", 0)),
            "world_size": int(game_settings["world_size"]),
            "faction_id": int(supplied.get("faction_id", 1)),
            "blind_research": bool(game_settings.get("blind_research", True)),
            "initial_research_priority": int(supplied.get("initial_research_priority", 1)),
            "narrative_ui": bool(supplied.get("narrative_ui", False)),
            "tutorial_ui": bool(supplied.get("tutorial_ui", False)),
            "game_settings": game_settings,
        }
        faction_roster = supplied.get("faction_roster")
        if faction_roster is not None:
            if not isinstance(faction_roster, list) or len(faction_roster) != 7 \
                    or len(set(faction_roster)) != 7 \
                    or any(not isinstance(choice, int) or not 0 <= choice <= 13
                           for choice in faction_roster):
                raise InvalidRecord("invalid_worker_faction_roster")
            result["faction_roster"] = list(faction_roster)
        active_faction_mask = supplied.get("active_faction_mask")
        if active_faction_mask is not None:
            if isinstance(active_faction_mask, bool) or not isinstance(active_faction_mask, int) \
                    or active_faction_mask < 0x02 or active_faction_mask > 0xFE:
                raise InvalidRecord("invalid_worker_active_faction_mask")
            result["active_faction_mask"] = active_faction_mask
            if result["enabled"] and not active_faction_mask & (1 << result["faction_id"]):
                raise InvalidRecord("worker_faction_inactive")
        startup_save = supplied.get("startup_save")
        scenario_id = supplied.get("scenario_id")
        lan_scenario_id = supplied.get("lan_scenario_id")
        if startup_save is not None and scenario_id is not None:
            raise InvalidRecord("conflicting_worker_startup_modes")
        if startup_save is not None:
            if not isinstance(startup_save, str) or not re.fullmatch(
                    r"[A-Za-z0-9_-]{1,32}", startup_save):
                raise InvalidRecord("invalid_worker_startup_save")
            result["startup_save"] = startup_save
            result["enabled"] = False
        if scenario_id is not None:
            if not isinstance(scenario_id, str) or len(scenario_id) > 512 \
                    or not scenario_id.upper().endswith(".SC"):
                raise InvalidRecord("invalid_worker_scenario_id")
            parts = scenario_id.split("/")
            if not parts or any(
                    part in ("", ".", "..")
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.'()-]{0,95}", part)
                    for part in parts):
                raise InvalidRecord("invalid_worker_scenario_id")
            result["scenario_id"] = scenario_id
            result["enabled"] = False
        if lan_scenario_id is not None:
            if not isinstance(lan_scenario_id, str) or len(lan_scenario_id) > 512 \
                    or not lan_scenario_id.upper().endswith(".SC"):
                raise InvalidRecord("invalid_worker_lan_scenario_id")
            parts = lan_scenario_id.split("/")
            if not parts or any(
                    part in ("", ".", "..")
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _.'()-]{0,95}", part)
                    for part in parts):
                raise InvalidRecord("invalid_worker_lan_scenario_id")
            result["lan_scenario_id"] = lan_scenario_id
        if not 0 <= result["difficulty"] <= 5 or result["world_size"] not in (*range(5), 99) \
                or not 1 <= result["faction_id"] <= 7 \
                or not 0 <= result["initial_research_priority"] <= 3:
            raise InvalidRecord("invalid_worker_autostart")
        return result

    @staticmethod
    def _lan_settings_match(observed: object, expected: Mapping[str, Any] | None,
                            profile: str) -> bool:
        if not isinstance(observed, Mapping):
            return False
        if expected is None:
            return observed.get("profile") == profile
        checks = (
            (observed.get("difficulty", {}).get("id"), expected["difficulty"]),
            (observed.get("time_control", {}).get("id"), expected["time_control"]),
            (observed.get("map_size", {}).get("id"), expected["world_size"]),
            (observed.get("world", {}).get("ocean_coverage", {}).get("id"),
             expected["ocean_coverage"]),
            (observed.get("world", {}).get("erosive_forces", {}).get("id"),
             expected["erosive_forces"]),
            (observed.get("world", {}).get("native_life", {}).get("id"),
             expected["native_life"]),
            (observed.get("world", {}).get("cloud_cover", {}).get("id"),
             expected["cloud_cover"]),
        )
        if any(actual != wanted for actual, wanted in checks):
            return False
        rules = observed.get("rules")
        return isinstance(rules, Mapping) and all(
            rules.get(key) is value for key, value in expected.items()
            if key in LAN_RULE_FIELDS
        )

    def _worker_environment(self, spec: Mapping[str, Any], session_id: str) -> list[str]:
        autostart = spec["autostart"]
        resolution_profile = str(
            spec["network"].get("resolution_profile") or "1280x800"
        )
        if resolution_profile not in NATIVE_RESOLUTION_PROFILES:
            raise WorkerManagerError("invalid_native_resolution_profile")
        view_width, view_height = NATIVE_RESOLUTION_PROFILES[resolution_profile]
        view_bitrate = stream_bitrate_kbps(view_width, view_height)
        runtime = self.control.get_runtime(spec["runtime_id"])
        values = {
            # Prepared images inherit their builder environment from Docker's
            # commit operation. Every gameplay container must explicitly leave
            # preparation mode even when its image was produced that way.
            "SMACX_PREPARE_BASE": "0",
            "SMACX_AGENT_TOKEN_FILE": "/run/secrets/bridge-token",
            "SMACX_AGENT_MATCH_ID": spec["match_id"],
            "SMACX_AGENT_SESSION_ID": session_id,
            "SMACX_AGENT_ID": spec["agent_id"],
            "SMACX_PERSPECTIVE_ID": spec["perspective_id"],
            "SMACX_INSTANCE_ID": spec["instance_id"],
            "SMACX_WINEARCH": "win64",
            "SMACX_REQUIRE_DIRECTPLAY": "1",
            "SMACX_VIEW_ENABLE": "1" if spec["network"].get("view_enabled") else "0",
            "SMACX_VIEW_PASSWORD_FILE": "/run/secrets/view-password",
            "SMACX_VIEW_ONLY_PASSWORD_FILE": "/run/secrets/view-only-password",
            "SMACX_VIEW_MODE": str(spec["network"].get("view_mode") or "view-only"),
            "SMACX_CONTROLLER_KIND": str(
                spec["network"].get("controller_kind") or "agent"
            ),
            "SMACX_STREAM_SUBFOLDER": f"/stream/{spec['instance_id']}",
            "SMACX_VIEW_WIDTH": str(view_width),
            "SMACX_VIEW_HEIGHT": str(view_height),
            "SMACX_STREAM_VIDEO_BITRATE": str(view_bitrate),
            "SMACX_AGENT_AUTOSTART": "1" if autostart["enabled"] else "0",
            "SMACX_AGENT_DIFFICULTY": str(autostart["difficulty"]),
            "SMACX_AGENT_WORLD_SIZE": str(autostart["world_size"]),
            "SMACX_AGENT_FACTION_ID": str(autostart["faction_id"]),
            "SMACX_AGENT_BLIND_RESEARCH": "1" if autostart["blind_research"] else "0",
            "SMACX_AGENT_INITIAL_RESEARCH_PRIORITY": str(autostart["initial_research_priority"]),
            "SMACX_AGENT_NARRATIVE_UI": "1" if autostart["narrative_ui"] else "0",
            "SMACX_AGENT_TUTORIAL_UI": "1" if autostart["tutorial_ui"] else "0",
            "SMACX_BRIDGE_START_TIMEOUT": "180",
        }
        if runtime["runtime_kind"] == "proton":
            values["SMACX_PROTON_BIN"] = (
                "/proton/proton"
                if runtime["storage_kind"] == "docker-volume"
                else "/opt/proton/proton"
            )
            values["SMACX_PROTON_DIST_LOCK"] = "/tmp/smacx-proton-dist.lock"
        if isinstance(autostart.get("startup_save"), str):
            values["SMACX_AGENT_STARTUP_SAVE"] = autostart["startup_save"]
        if isinstance(autostart.get("scenario_id"), str):
            values["SMACX_AGENT_STARTUP_SCENARIO"] = autostart["scenario_id"]
        if isinstance(autostart.get("lan_scenario_id"), str):
            values["SMACX_AGENT_LAN_SCENARIO"] = autostart["lan_scenario_id"]
        # Native acceptance fixtures must never leak into a production
        # worker. A deliberately test-mode Control Center may propagate only
        # the narrow fixtures explicitly enabled by a live regression.
        if os.environ.get("SMACX_AGENT_TEST_MODE") == "1" \
                and os.environ.get("SMACX_ACCEPTANCE_OWN_UNIT_COMPACTION") == "1":
            values["SMACX_ACCEPTANCE_OWN_UNIT_COMPACTION"] = "1"
        if os.environ.get("SMACX_AGENT_TEST_MODE") == "1" \
                and os.environ.get("SMACX_ACCEPTANCE_AIRDROP_LEGALITY") == "1":
            values["SMACX_AGENT_TEST_MODE"] = "1"
            values["SMACX_ACCEPTANCE_AIRDROP_LEGALITY"] = "1"
        if os.environ.get("SMACX_AGENT_TEST_MODE") == "1" \
                and os.environ.get("SMACX_ACCEPTANCE_PACT_PORT") == "1":
            values["SMACX_AGENT_TEST_MODE"] = "1"
            values["SMACX_ACCEPTANCE_PACT_PORT"] = "1"
        if os.environ.get("SMACX_AGENT_TEST_MODE") == "1" \
                and os.environ.get("SMACX_ACCEPTANCE_ACTIVE_ROSTER") == "1":
            values["SMACX_AGENT_TEST_MODE"] = "1"
            values["SMACX_ACCEPTANCE_ACTIVE_ROSTER"] = "1"
        if os.environ.get("SMACX_AGENT_TEST_MODE") == "1" and os.environ.get("SMACX_ACCEPTANCE_BASE_SITE") == "1":
            values["SMACX_AGENT_TEST_MODE"] = "1"
            values["SMACX_ACCEPTANCE_BASE_SITE"] = "1"
        if os.environ.get("SMACX_AGENT_TEST_MODE") == "1" and os.environ.get("SMACX_ACCEPTANCE_MANAGED_ACTIONS") == "1":
            values["SMACX_AGENT_TEST_MODE"] = "1"
            values["SMACX_ACCEPTANCE_MANAGED_ACTIONS"] = "1"
        if os.environ.get("SMACX_AGENT_TEST_MODE") == "1" and os.environ.get("SMACX_AGENT_TEST_LAN_HOST") == "1":
            values["SMACX_AGENT_TEST_MODE"] = "1"
            values["SMACX_AGENT_TEST_LAN_HOST"] = "1"
        faction_roster = autostart.get("faction_roster")
        if isinstance(faction_roster, list) and len(faction_roster) == 7:
            values["SMACX_AGENT_FACTION_ROSTER"] = ",".join(
                str(int(choice)) for choice in faction_roster
            )
            values["SMACX_AGENT_ALLOWED_FACTION_MASK"] = str(sum(
                1 << int(choice) for choice in faction_roster
            ))
        active_faction_mask = autostart.get("active_faction_mask")
        if isinstance(active_faction_mask, int):
            values["SMACX_AGENT_ACTIVE_FACTION_MASK"] = str(active_faction_mask)
        values.update(game_settings_environment(autostart["game_settings"]))
        return [f"{key}={value}" for key, value in values.items()]

    def set_match_resolution(self, match_id: str, profile_id: str) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._set_match_resolution_locked(match_id, profile_id)

    def _set_match_resolution_locked(self, match_id: str, profile_id: str) -> dict[str, Any]:
        """Set the next worker lifetime's native framebuffer profile.

        Callers must checkpoint and stop the match before invoking this.  The
        live stream is never resized out from under a native process.
        """
        dimensions = NATIVE_RESOLUTION_PROFILES.get(profile_id)
        if dimensions is None:
            raise InvalidRecord("invalid_native_resolution_profile")
        match = self.control.get_match(match_id)
        if match["status"] not in {"parked", "recovering", "starting"}:
            raise WorkerManagerError("resolution_change_requires_parked_match")
        workers: list[dict[str, Any]] = []
        for seat in self.control.list_seats(match_id):
            instance_id = seat.get("instance_id")
            if not instance_id:
                continue
            spec = self.control.get_worker_spec(str(instance_id))
            network = dict(spec["network"])
            network["resolution_profile"] = profile_id
            network["stream_bitrate_kbps"] = stream_bitrate_kbps(*dimensions)
            workers.append(self.control.update_worker_network(str(instance_id), network))
        updated = self.control.update_match_lifecycle(
            match_id, match["status"], metadata={
                "native_resolution_profile": profile_id,
                "native_resolution": {"width": dimensions[0], "height": dimensions[1]},
            },
        )
        return {"ok": True, "match": updated, "profile_id": profile_id,
                "width": dimensions[0], "height": dimensions[1],
                "workers": len(workers)}

    def set_match_seat_delegation(
        self, match_id: str, seat_index: int, *, delegated: bool,
    ) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._set_match_seat_delegation_locked(match_id, seat_index, delegated=delegated)

    def _set_match_seat_delegation_locked(
        self, match_id: str, seat_index: int, *, delegated: bool,
    ) -> dict[str, Any]:
        """Change who occupies a saved faction on the next safe rehost.

        The running process is never mutated. An active delegation omits the
        seat's player worker when the verified save is loaded, allowing the
        stock game to retain that saved faction under native computer control.
        Reclaim includes the original worker again and binds it to the same
        saved faction through the ordinary lobby selector.
        """
        match = self.control.get_match(match_id)
        if match["status"] != "parked":
            raise WorkerManagerError("seat_delegation_requires_parked_match")
        seat = self.control.get_seat(match_id, int(seat_index))
        if seat["controller_kind"] != "human" or not seat.get("instance_id"):
            raise WorkerManagerError("delegation_requires_managed_human_seat")
        host_index = int(match.get("metadata", {}).get("managed_host_seat_index", 0))
        if delegated and int(seat_index) == host_index:
            raise WorkerManagerError("transfer_host_before_delegating_host")
        previous = seat.get("metadata", {}).get("delegation_status") == "active"
        if previous != delegated:
            pending = match.get("metadata", {}).get("pending_roster_transition")
            if isinstance(pending, Mapping) and (pending.get("seat_index") != int(seat_index)
                                                  or pending.get("delegated") != delegated):
                raise WorkerManagerError("another_roster_transition_requires_recovery")
            if not delegated:
                checkpoint = match.get("metadata", {}).get("recovery_checkpoint")
                candidate = dict(seat)
                candidate["metadata"] = {**seat.get("metadata", {}), "delegation_status": "none"}
                self._checkpoint_restore_identity_plan(checkpoint, [candidate])
            self.control.update_match_lifecycle(match_id, "parked", metadata={
                "pending_roster_transition": {"seat_index": int(seat_index),
                    "instance_id": seat["instance_id"], "previous_delegated": previous,
                    "delegated": delegated},
            })
        updated = self.control.update_lan_seat(
            match_id, int(seat_index), metadata={
                "delegation_status": "active" if delegated else "none",
                "temporary_controller_kind": "native_ai" if delegated else "none",
                "delegation_changed_unix": time.time(),
            },
        )
        return {"ok": True, "match_id": match_id, "seat": updated,
                "delegated": delegated}

    def set_match_host(self, match_id: str, seat_index: int) -> dict[str, Any]:
        """Select the managed worker that hosts the next checkpoint rehost."""
        with self._lifecycle_lock:
            return self._set_match_host_locked(match_id, seat_index)

    def _set_match_host_locked(self, match_id: str, seat_index: int) -> dict[str, Any]:
        match = self.control.get_match(match_id)
        if match["status"] != "parked":
            raise WorkerManagerError("host_transfer_requires_parked_match")
        seat = self.control.get_seat(match_id, int(seat_index))
        if not seat.get("instance_id") or \
                seat.get("metadata", {}).get("delegation_status") == "active":
            raise WorkerManagerError("new_host_requires_active_managed_seat")
        checkpoint = match.get("metadata", {}).get("recovery_checkpoint")
        if not isinstance(checkpoint, Mapping) or checkpoint.get("verified") is not True:
            raise WorkerManagerError("verified_recovery_checkpoint_required")
        # The storage source belongs to the checkpoint, not the proposed host.
        # Publish no roster change until verified bytes are available on target.
        self._materialize_checkpoint_save(match_id, checkpoint, str(seat["instance_id"]))
        previous_index = int(match.get("metadata", {}).get("managed_host_seat_index", 0))
        pending = match.get("metadata", {}).get("pending_host_transition")
        if previous_index != int(seat_index) and isinstance(pending, Mapping):
            raise WorkerManagerError("another_host_transition_requires_recovery")
        pending_metadata = {} if previous_index == int(seat_index) else {
            "pending_host_transition": {"previous_seat_index": previous_index,
                "previous_instance_id": match.get("host_instance_id"), "seat_index": int(seat_index)},
        }
        updated = self.control.update_match_lifecycle(
            match_id, "parked", host_instance_id=str(seat["instance_id"]),
            metadata={"managed_host_seat_index": int(seat_index),
                      "host_transferred_unix": time.time(), **pending_metadata},
        )
        for candidate in self.control.list_seats(match_id):
            self.control.update_lan_seat(
                match_id, int(candidate["seat_index"]), metadata={
                    "role": "host" if int(candidate["seat_index"]) == int(seat_index)
                    else "client",
                },
            )
        return {"ok": True, "match": updated, "seat_index": int(seat_index),
                "instance_id": seat["instance_id"]}

    def _rollback_pending_restore_transition(self, match_id: str) -> None:
        """A failed rehost keeps the last successful roster available to recover."""
        match = self.control.get_match(match_id)
        metadata = match.get("metadata", {})
        roster = metadata.get("pending_roster_transition")
        host = metadata.get("pending_host_transition")
        if isinstance(roster, Mapping):
            delegated = roster.get("previous_delegated") is True
            self.control.update_lan_seat(match_id, int(roster["seat_index"]), metadata={
                "delegation_status": "active" if delegated else "none",
                "temporary_controller_kind": "native_ai" if delegated else "none",
            })
        update = {"pending_roster_transition": None, "pending_host_transition": None}
        values: dict[str, Any] = {}
        if isinstance(host, Mapping):
            previous = int(host["previous_seat_index"])
            update["managed_host_seat_index"] = previous
            values["host_instance_id"] = host.get("previous_instance_id")
            for seat in self.control.list_seats(match_id):
                self.control.update_lan_seat(match_id, int(seat["seat_index"]), metadata={
                    "role": "host" if int(seat["seat_index"]) == previous else "client",
                })
        if isinstance(roster, Mapping) or isinstance(host, Mapping):
            self.control.update_match_lifecycle(match_id, match["status"], metadata=update, **values)

    @staticmethod
    def _checkpoint_restore_identity_plan(
        checkpoint: Mapping[str, Any] | None, seats: list[dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        if not isinstance(checkpoint, Mapping) or checkpoint.get("verified") is not True:
            raise WorkerManagerError("verified_recovery_checkpoint_required")
        capsules = checkpoint.get("native_semantic_identity")
        if not isinstance(capsules, Mapping):
            raise WorkerManagerError("checkpoint_semantic_identity_missing")
        captured = {row.get("instance_id"): row for row in checkpoint.get("native_restore_roster", [])
                    if isinstance(row, Mapping)}
        returning: dict[str, dict[str, Any]] = {}
        for seat in seats:
            instance = seat.get("instance_id")
            if not instance or seat.get("metadata", {}).get("delegation_status") == "active":
                continue
            if isinstance(capsules.get(instance), Mapping):
                continue
            old = captured.get(instance)
            if (seat.get("controller_kind") != "human" or not isinstance(old, Mapping)
                    or old.get("controller_kind") != "human" or old.get("delegated") is not True
                    or old.get("seat_index") != seat.get("seat_index")
                    or type(old.get("faction_id")) is not int or not 1 <= old["faction_id"] <= 7
                    or old["faction_id"] != seat.get("faction_id")):
                raise WorkerManagerError(f"checkpoint_semantic_identity_missing_for_instance:{instance}")
            returning[str(instance)] = dict(old)
        return returning

    def start_worker(self, instance_id: str, *, timeout: float = 240.0,
                     _defer_ready: bool = False) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._start_worker_locked(
                instance_id, timeout=timeout, _defer_ready=_defer_ready)

    def _start_worker_locked(self, instance_id: str, *, timeout: float = 240.0,
                             _defer_ready: bool = False) -> dict[str, Any]:
        spec = self.control.get_worker_spec(instance_id)
        source = self.control.get_game_source(spec["game_source_id"])
        runtime = self.control.get_runtime(spec["runtime_id"])
        if spec["observed_status"] == "running":
            return self.worker_status(instance_id)
        for volume_name, purpose in (
            (spec["data_volume"], "worker-data"),
            (spec["network"]["secret_volume"], "worker-secret"),
        ):
            resource = self.docker.inspect_volume(volume_name)
            self.docker.require_owned(resource, self.installation_id, purpose=purpose)
        session_id = _new_id("session")
        scope = MemoryScope(spec["match_id"], spec["agent_id"], spec["perspective_id"])
        self.store.start_session(scope, instance_id, session_id=session_id,
                                 metadata={"container_name": spec["container_name"]})
        self.journal.append(
            scope, "lifecycle.session_started", {
                "instance_id": instance_id, "worker_kind": "managed",
                "container_name": spec["container_name"],
            }, session_id=session_id, commit_reason="Start native session",
        )
        prepared_image = spec["image_ref"] != self.worker_image
        mounts = [
            {"Type": "volume", "Source": spec["data_volume"], "Target": "/var/lib/smacx"},
            {"Type": "volume", "Source": spec["network"]["secret_volume"],
             "Target": "/run/secrets", "ReadOnly": True},
        ]
        if not prepared_image:
            mounts.insert(0, {
                "Type": "bind", "Source": source["host_path"], "Target": "/game-source",
                "ReadOnly": True, "BindOptions": {"Propagation": "rprivate"},
            })
        if runtime["storage_kind"] == "docker-volume":
            resource = self.docker.inspect_volume(runtime["storage_ref"])
            self.docker.require_owned(resource, self.installation_id, purpose="proton-runtime")
            mounts.insert(1, {
                "Type": "volume", "Source": runtime["storage_ref"], "Target": "/proton",
                "ReadOnly": True,
            })
        elif runtime["storage_kind"] != "image" or runtime["storage_ref"] != self.worker_image:
            raise WorkerManagerError("worker_runtime_image_mismatch")
        if self.directx_redist_host_path:
            mounts.append({
                "Type": "bind", "Source": self.directx_redist_host_path,
                "Target": "/redist/directx_feb2010_redist.exe", "ReadOnly": True,
                "BindOptions": {"Propagation": "rprivate"},
            })
        labels = self._labels(
            "game-worker", **{
                "io.smacx.instance": instance_id,
                "io.smacx.match": spec["match_id"],
                "io.smacx.session": session_id,
            },
        )
        exposed_ports = {"47814/tcp": {}}
        port_bindings: dict[str, list[dict[str, str]]] = {
            "47814/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}],
        }
        if spec["network"].get("view_enabled"):
            exposed_ports["6080/tcp"] = {}
            exposed_ports["6081/tcp"] = {}
            port_bindings["6080/tcp"] = [{
                "HostIp": self.view_publish_ip, "HostPort": "",
            }]
        config = {
            "Image": spec["image_ref"],
            "Env": self._worker_environment(spec, session_id),
            "Tty": True,
            "Labels": labels,
            "ExposedPorts": exposed_ports,
            "HostConfig": {
                "NetworkMode": self.network_name or "bridge",
                # Prepared workers use Docker's private copy-on-write layer
                # for disposable Wine/registry changes. Campaign saves remain
                # in the separately mounted managed volume.
                "ReadonlyRootfs": not prepared_image,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "Tmpfs": {
                    "/tmp": "rw,nosuid,nodev,size=512m,mode=1777",
                    "/run": "rw,nosuid,nodev,size=32m,mode=0755",
                },
                "PortBindings": port_bindings,
                "Mounts": mounts,
            },
        }
        container_id: str | None = None
        try:
            try:
                old = self.docker.inspect_container(spec["container_name"])
                self.docker.require_owned(old, self.installation_id, purpose="game-worker")
                if old.get("State", {}).get("Running"):
                    raise WorkerManagerError("worker_container_already_running")
                self.docker.remove_container(spec["container_name"])
            except DockerNotFound:
                pass
            container_id = self.docker.create_container(spec["container_name"], config)
            self.docker.start_container(container_id)
            deadline = time.monotonic() + min(max(float(timeout), 30.0), 600.0)
            inspected: dict[str, Any] = {}
            while time.monotonic() < deadline:
                inspected = self.docker.inspect_container(container_id)
                state = inspected.get("State", {})
                health = state.get("Health", {}).get("Status")
                if health == "healthy":
                    break
                # Docker can report unhealthy after its image-level startup
                # grace expires while a first-run Proton prefix is still
                # registering DirectPlay. Health checks continue afterward
                # and can recover, so the manager's explicit bounded deadline
                # is authoritative as long as the worker process is alive.
                if not state.get("Running"):
                    raise WorkerManagerError("worker_failed_healthcheck")
                time.sleep(1)
            else:
                raise WorkerManagerError("worker_health_timeout")
            binding = inspected.get("NetworkSettings", {}).get("Ports", {}).get("47814/tcp")
            host_port = int(binding[0]["HostPort"]) if isinstance(binding, list) and binding else None
            view_binding = inspected.get("NetworkSettings", {}).get("Ports", {}).get("6080/tcp")
            view_port = (
                int(view_binding[0]["HostPort"])
                if isinstance(view_binding, list) and view_binding else None
            )
            if spec["network"].get("view_enabled") and not view_port:
                raise WorkerManagerError("spectator_port_unavailable")
            network = dict(spec["network"])
            network.update({
                "view_status": "running" if view_port else "disabled",
                "view_host_port": view_port,
                "view_path": f"/stream/{instance_id}/",
                "view_publish_ip": self.view_publish_ip if view_port else None,
                "stream_backend": "selkies",
            })
            self.control.update_worker_network(instance_id, network)
            self.control.update_worker_observation(
                instance_id, desired_status="running", observed_status="running", last_error="",
                bridge_host="127.0.0.1" if host_port else spec["container_name"],
                bridge_port=host_port or 47814, instance_status="running",
            )
            mcp_endpoint = (
                self.start_mcp_sidecar(instance_id)
                if not _defer_ready and self.control_data_volume
                and spec["network"].get("controller_kind", "agent") == "agent"
                else None
            )
            return {
                "ok": True, "instance_id": instance_id, "session_id": session_id,
                "container_name": spec["container_name"], "container_id": container_id,
                "health": "healthy", "bridge_host_port": host_port,
                "spectator": ({
                    "enabled": True, "host_port": view_port,
                    "path": network["view_path"],
                    "mode": str(network.get("view_mode") or "view-only"),
                } if view_port else {"enabled": False}),
                "mcp": mcp_endpoint,
            }
        except Exception as exc:
            failure_detail = str(exc)
            if container_id:
                try:
                    logs = self.docker.container_logs(container_id, tail=80)
                    if logs.strip():
                        failure_detail = f"{failure_detail}\n{_clean_log(logs)[-1800:]}"
                except Exception:
                    pass
                try:
                    self._cleanup_container(container_id, "game-worker")
                except Exception:
                    pass
            try:
                self.store.close_session(session_id, status="failed")
            except Exception:
                pass
            self.control.update_worker_observation(
                instance_id, desired_status="stopped", observed_status="error",
                last_error=failure_detail[:2000], bridge_host=None, bridge_port=None,
                instance_status="error",
            )
            raise

    @staticmethod
    def _lan_operation_id(match_id: str, stage: str, seat_index: int = 0) -> str:
        digest = hashlib.sha256(f"{match_id}:{stage}:{seat_index}".encode("utf-8")).hexdigest()[:32]
        return f"managed-{stage}-{digest}"

    def _container_address(self, instance_id: str) -> str:
        spec = self.control.get_worker_spec(instance_id)
        container = self.docker.inspect_container(spec["container_name"])
        self.docker.require_owned(container, self.installation_id, purpose="game-worker")
        networks = container.get("NetworkSettings", {}).get("Networks", {})
        network = networks.get(self.network_name) if self.network_name and isinstance(networks, Mapping) else None
        if not isinstance(network, Mapping):
            candidates = [item for item in networks.values() if isinstance(item, Mapping)] \
                if isinstance(networks, Mapping) else []
            network = candidates[0] if len(candidates) == 1 else None
        address = network.get("IPAddress") if isinstance(network, Mapping) else None
        if not isinstance(address, str) or not address:
            raise WorkerManagerError("game_worker_network_address_unavailable")
        return address

    def _external_lan_network(self) -> dict[str, Any]:
        if not self.network_name:
            raise WorkerManagerError("external_lan_network_not_configured")
        network = self.docker.inspect_network(self.network_name)
        driver = str(network.get("Driver") or "")
        labels = network.get("Labels") if isinstance(network.get("Labels"), Mapping) else {}
        routed_bridge = driver == "bridge" \
            and labels.get("io.smacx.player-lan") == "true" \
            and labels.get("io.smacx.transport") == "tailscale-routed"
        if (driver not in {"macvlan", "ipvlan"} and not routed_bridge) \
                or network.get("Internal") is True:
            raise WorkerManagerError(
                "external_lan_requires_player_lan_transport"
            )
        return {
            "name": self.network_name,
            "driver": driver,
            "transport": "tailscale-routed" if routed_bridge else "physical-lan",
            "scope": str(network.get("Scope") or "local"),
        }

    @staticmethod
    def _managed_lan_player_name(seat_index: int,
                                 seat: Mapping[str, Any] | None = None) -> str:
        metadata = seat.get("metadata", {}) if isinstance(seat, Mapping) else {}
        configured = metadata.get("player_name") if isinstance(metadata, Mapping) else None
        if isinstance(configured, str) and configured:
            return configured
        return "Semantic Host" if seat_index == 0 else f"Semantic Agent {seat_index + 1}"

    @staticmethod
    def _external_host_address(value: str) -> str:
        try:
            address = ipaddress.ip_address(value)
        except ValueError as exc:
            raise InvalidRecord("invalid_external_lan_host_address") from exc
        if address.version != 4 or address.is_unspecified or address.is_multicast:
            raise InvalidRecord("invalid_external_lan_host_address")
        return str(address)

    @staticmethod
    def _lan_name_key(value: str) -> str:
        return value.strip().casefold()

    def _remove_unassigned_native_participants(
            self, match_id: str, host_instance: str,
            host_lobby: Mapping[str, Any], expected_names: set[str]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Remove late native joins that cannot map to one exact portal seat.

        Managed participants join before the lobby is advertised.  For a
        case-insensitive duplicate, the earliest DirectPlay index therefore
        keeps the seat and every later conflicting participant is removed.
        Unknown names are also removed because external seats are explicitly
        reserved by public display name.
        """
        expected_keys = {self._lan_name_key(name) for name in expected_names}
        rejected: list[dict[str, Any]] = []
        current = dict(host_lobby)
        while True:
            participants = [
                dict(item) for item in current.get("lobby", {}).get("participants", [])
                if isinstance(item, Mapping) and isinstance(item.get("name"), str)
                and isinstance(item.get("player_index"), int)
            ]
            seen: set[str] = set()
            target: dict[str, Any] | None = None
            reason = ""
            for participant in sorted(participants, key=lambda item: int(item["player_index"])):
                key = self._lan_name_key(str(participant["name"]))
                if key not in expected_keys:
                    target, reason = participant, "unreserved_display_name"
                    break
                if key in seen:
                    target, reason = participant, "display_name_already_present"
                    break
                seen.add(key)
            if target is None:
                return current, rejected
            identity = current["identity"]
            removed = self._native_request(
                host_instance, "semantic_lan", action="drop_player",
                player_index=int(target["player_index"]),
                expected_player_name=str(target["name"]),
                match_id=identity["match_id"], session_id=identity["session_id"],
                expected_lobby_revision=current["lobby"]["revision"],
                client_operation_id=self._lan_operation_id(
                    match_id,
                    f"reject-native-name-{target.get('player_id', target['player_index'])}",
                    int(target["player_index"]),
                ),
            )
            if not removed.get("ok"):
                detail = json.dumps(removed, separators=(",", ":"))[:1200]
                raise WorkerManagerError(f"native_lan_participant_removal_failed:{detail}")
            rejected.append({
                "player_name": str(target["name"]),
                "reason": reason,
                "message": (
                    "That public display name is already in use in this lobby."
                    if reason == "display_name_already_present" else
                    "That public display name does not have a reserved native seat in this lobby."
                ),
            })
            current = self._wait_native(
                host_instance, "semantic_lan",
                lambda value, prior=len(participants): (
                    value.get("lifecycle") == "lobby" and
                    value.get("lobby", {}).get("participant_count") == prior - 1
                ), timeout=20, context="native_name_conflict_removed", action="status",
            )

    def _human_hosted_lan_context(self, match_id: str) -> tuple[dict[str, Any],
                                                                  list[dict[str, Any]],
                                                                  list[dict[str, Any]],
                                                                  list[dict[str, Any]]]:
        match = self.control.get_match(match_id)
        seats = self.control.list_seats(match_id)
        agent_seats = [seat for seat in seats if seat["controller_kind"] == "agent"]
        human_seats = [seat for seat in seats if seat["controller_kind"] == "human"]
        if not seats or seats[0]["controller_kind"] != "human" \
                or seats[0].get("metadata", {}).get("role") != "host" \
                or not agent_seats or int(agent_seats[0]["seat_index"]) != 1:
            raise WorkerManagerError("human_hosted_lan_required")
        if any(not seat.get("instance_id") for seat in agent_seats):
            raise WorkerManagerError("managed_lan_seat_not_provisioned")
        if any(seat.get("instance_id") for seat in human_seats):
            raise WorkerManagerError("external_human_seat_must_not_have_worker")
        return match, seats, agent_seats, human_seats

    def prepare_human_hosted_lan_match(self, match_id: str, *,
                                       profile: str = "external_host",
                                       resume_ref: str | None = None,
                                       timeout: float = 420.0) -> dict[str, Any]:
        """Start managed clients but leave native lobby ownership to the human."""
        match, seats, agent_seats, human_seats = self._human_hosted_lan_context(match_id)
        network = self._external_lan_network()
        deadline = time.monotonic() + min(max(float(timeout), 120.0), 900.0)
        self.control.update_match_lifecycle(
            match_id, "starting", metadata={
                "lan_profile": profile,
                "resume_ref": resume_ref,
                "external_lan": {
                    "mode": "human_hosted",
                    "phase": "preparing_clients",
                    "network": network,
                    "host_player_name": seats[0]["metadata"]["external_player_name"],
                },
            },
        )
        try:
            for seat in agent_seats:
                remaining = max(30.0, deadline - time.monotonic())
                self.start_worker(str(seat["instance_id"]), timeout=min(remaining, 300.0))
        except Exception as exc:
            self.control.update_match_lifecycle(
                match_id, "error", metadata={"last_lan_error": str(exc)[:1000]},
            )
            raise
        staged = self.control.update_match_lifecycle(
            match_id, "lobby", metadata={
                "external_lan": {
                    "mode": "human_hosted",
                    "phase": "awaiting_discovery",
                    "network": network,
                    "host_player_name": seats[0]["metadata"]["external_player_name"],
                    "human_players": [
                        {
                            "seat_index": int(seat["seat_index"]),
                            "player_name": seat["metadata"]["external_player_name"],
                            "role": seat["metadata"].get("role"),
                            "expected_faction_id": seat.get("faction_id"),
                        }
                        for seat in human_seats
                    ],
                    "resume_ref": resume_ref,
                },
            },
        )
        return {
            "ok": True,
            "match": staged,
            "awaiting_external_host": True,
            "external_host": {
                "player_name": seats[0]["metadata"]["external_player_name"],
                "network": network,
                "instructions": (
                    "Create or load the native TCP/IP multiplayer lobby on the human game. "
                    "Then provide its reachable IPv4 address to discover and select the exact session."
                ),
            },
            "managed_agent_count": len(agent_seats),
            "pixels_or_ui_input_used": False,
        }

    def discover_human_hosted_lan_match(self, match_id: str, *,
                                        host_address: str,
                                        timeout: float = 140.0) -> dict[str, Any]:
        """Discover joinable native sessions at an explicitly supplied human host."""
        match, _, agent_seats, _ = self._human_hosted_lan_context(match_id)
        if match["status"] != "lobby":
            raise WorkerManagerError("human_hosted_lan_not_prepared")
        self._external_lan_network()
        address = self._external_host_address(host_address)
        discovered = self._native_request(
            str(agent_seats[0]["instance_id"]), "semantic_lan",
            action="discover", host_address=address, timeout=min(max(timeout, 30.0), 180.0),
        )
        sessions = [
            dict(item) for item in discovered.get("sessions", [])
            if isinstance(item, Mapping) and item.get("joinable") is True
            and isinstance(item.get("network_session_id"), str)
        ]
        external = dict(match.get("metadata", {}).get("external_lan") or {})
        external.update({
            "phase": "session_discovered" if sessions else "awaiting_discovery",
            "host_address": address,
        })
        updated = self.control.update_match_lifecycle(
            match_id, "lobby", metadata={"external_lan": external},
        )
        return {
            "ok": True, "match": updated, "host_address": address,
            "sessions": sessions, "session_count": len(sessions),
            "pixels_or_ui_input_used": False,
        }

    def join_human_hosted_lan_match(self, match_id: str, *,
                                    host_address: str,
                                    network_session_id: str,
                                    timeout: float = 420.0) -> dict[str, Any]:
        """Join and ready every managed agent in one exact human-owned lobby."""
        match, seats, agent_seats, human_seats = self._human_hosted_lan_context(match_id)
        if match["status"] != "lobby":
            raise WorkerManagerError("human_hosted_lan_not_prepared")
        self._external_lan_network()
        address = self._external_host_address(host_address)
        if not isinstance(network_session_id, str) or not re.fullmatch(
            r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-"
            r"[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}", network_session_id,
        ):
            raise InvalidRecord("invalid_lan_network_session_id")
        deadline = time.monotonic() + min(max(float(timeout), 120.0), 900.0)
        try:
            for seat in agent_seats:
                instance_id = str(seat["instance_id"])
                discovered = self._native_request(
                    instance_id, "semantic_lan", action="discover",
                    host_address=address,
                    timeout=min(140.0, max(30.0, deadline - time.monotonic())),
                )
                exact = [
                    item for item in discovered.get("sessions", [])
                    if isinstance(item, Mapping)
                    and item.get("network_session_id") == network_session_id
                    and item.get("joinable") is True
                ]
                if len(exact) != 1:
                    raise WorkerManagerError("native_lan_exact_session_not_discovered")
                seat_index = int(seat["seat_index"])
                joined = self._native_request(
                    instance_id, "semantic_lan", action="join",
                    network_session_id=network_session_id,
                    player_name=self._managed_lan_player_name(seat_index, seat),
                    host_address=address,
                    client_operation_id=self._lan_operation_id(
                        match_id, "external_host_join", seat_index,
                    ),
                    timeout=min(140.0, max(30.0, deadline - time.monotonic())),
                )
                if not joined.get("ok") or not joined.get("joined"):
                    raise WorkerManagerError("native_lan_join_failed")
                self._wait_native(
                    instance_id, "semantic_lan",
                    lambda value, expected=network_session_id: (
                        value.get("lifecycle") == "lobby"
                        and value.get("identity", {}).get("network_session_id") == expected
                    ), timeout=60, context=f"human_host_client_{seat_index}_joined",
                    action="status",
                )

            expected_names = {
                str(seat["metadata"]["external_player_name"])
                for seat in human_seats
            } | {
                self._managed_lan_player_name(int(seat["seat_index"]), seat)
                for seat in agent_seats
            }
            first_instance = str(agent_seats[0]["instance_id"])
            lobby = self._wait_native(
                first_instance, "semantic_lan",
                lambda value: value.get("lifecycle") == "lobby"
                and value.get("lobby", {}).get("participant_count", 0) >= len(agent_seats) + 1,
                timeout=75, context="human_host_all_agents_joined", action="status",
            )
            participants = [
                dict(item) for item in lobby.get("lobby", {}).get("participants", [])
                if isinstance(item, Mapping) and isinstance(item.get("name"), str)
            ]
            observed_names = [str(item["name"]) for item in participants]
            observed_keys = [self._lan_name_key(name) for name in observed_names]
            expected_keys = {self._lan_name_key(name) for name in expected_names}
            unexpected = sorted(
                name for name in observed_names
                if self._lan_name_key(name) not in expected_keys
            )
            if len(observed_keys) != len(set(observed_keys)) or unexpected:
                detail = json.dumps({
                    "duplicate_names": sorted(
                        name for name in set(observed_names)
                        if observed_keys.count(self._lan_name_key(name)) > 1
                    ),
                    "unexpected_players": unexpected,
                }, separators=(",", ":"))[:1200]
                raise WorkerManagerError(
                    f"external_lan_participant_identity_mismatch:{detail}"
                )
            host_name = str(seats[0]["metadata"]["external_player_name"])
            host_participant = next(
                (item for item in participants
                 if self._lan_name_key(str(item["name"])) == self._lan_name_key(host_name)),
                None,
            )
            if not host_participant or host_participant.get("host") is not True:
                raise WorkerManagerError("human_lan_host_identity_mismatch")

            game_type = str(lobby.get("lobby", {}).get("game_type") or "new")
            for seat in agent_seats:
                instance_id = str(seat["instance_id"])
                seat_index = int(seat["seat_index"])
                local_lobby = self._native_request(
                    instance_id, "semantic_lan", action="status",
                )
                local = next(
                    (dict(item) for item in local_lobby.get("lobby", {}).get(
                        "participants", []
                    ) if isinstance(item, Mapping) and item.get("local") is True),
                    {},
                )
                expected_faction = seat.get("faction_id")
                if game_type == "load" and isinstance(expected_faction, int):
                    required_choice = local.get("required_faction_choice_id")
                    if local.get("faction_id") != expected_faction \
                            or not isinstance(required_choice, int):
                        raise WorkerManagerError("native_lan_restored_faction_binding_mismatch")
                    if local.get("faction_choice_id") != required_choice:
                        selected = self._native_request(
                            instance_id, "semantic_lan", action="select_faction",
                            faction_choice_id=required_choice,
                            match_id=local_lobby["identity"]["match_id"],
                            session_id=local_lobby["identity"]["session_id"],
                            expected_lobby_revision=local_lobby["lobby"]["revision"],
                            client_operation_id=self._lan_operation_id(
                                match_id, "external_host_faction", seat_index,
                            ),
                        )
                        if not selected.get("ok"):
                            raise WorkerManagerError("native_lan_faction_selection_failed")
                        local_lobby = self._native_request(
                            instance_id, "semantic_lan", action="status",
                        )
                identity = local_lobby["identity"]
                ready = self._native_request(
                    instance_id, "semantic_lan", action="set_ready", ready=True,
                    match_id=identity["match_id"], session_id=identity["session_id"],
                    expected_lobby_revision=local_lobby["lobby"]["revision"],
                    client_operation_id=self._lan_operation_id(
                        match_id, "external_host_ready", seat_index,
                    ),
                )
                if not ready.get("ok"):
                    raise WorkerManagerError("native_lan_ready_failed")
                self.control.update_lan_seat(
                    match_id, seat_index,
                    faction_id=(int(local["faction_id"])
                                if isinstance(local.get("faction_id"), int) else None),
                    metadata={
                        "network_session_id": network_session_id,
                        "native_role": "client",
                    },
                )
            by_name = {self._lan_name_key(str(item["name"])): item for item in participants}
            for seat in human_seats:
                player_name = str(seat["metadata"]["external_player_name"])
                participant = by_name.get(self._lan_name_key(player_name))
                if participant and isinstance(participant.get("faction_id"), int):
                    self.control.update_lan_seat(
                        match_id, int(seat["seat_index"]),
                        faction_id=int(participant["faction_id"]),
                        metadata={
                            "network_session_id": network_session_id,
                            "network_player_index": participant.get("player_index"),
                            "native_role": "external_host" if int(seat["seat_index"]) == 0
                            else "external_client",
                        },
                    )
            external = dict(match.get("metadata", {}).get("external_lan") or {})
            external.update({
                "phase": "awaiting_human_start",
                "host_address": address,
                "network_session_id": network_session_id,
                "session_name": lobby.get("lobby", {}).get("session_name"),
                "game_type": game_type,
            })
            updated = self.control.update_match_lifecycle(
                match_id, "lobby", metadata={
                    "network_session_id": network_session_id,
                    "external_lan": external,
                },
            )
            return {
                "ok": True, "match": updated,
                "network_session_id": network_session_id,
                "awaiting_human_start": True,
                "external_host": {
                    "host_address": address,
                    "player_name": host_name,
                    "session_name": external.get("session_name"),
                    "instructions": (
                        "All managed agents are joined and Ready. The human host may now "
                        "verify seats/settings and press the native Start button."
                    ),
                },
                "pixels_or_ui_input_used": False,
            }
        except Exception as exc:
            self.control.update_match_lifecycle(
                match_id, "error", metadata={"last_lan_error": str(exc)[:1000]},
            )
            raise

    def finalize_human_hosted_lan_match(self, match_id: str, *,
                                        timeout: float = 90.0) -> dict[str, Any]:
        """Observe a human-owned Start and bind every visible faction durably."""
        match, seats, agent_seats, human_seats = self._human_hosted_lan_context(match_id)
        external = match.get("metadata", {}).get("external_lan")
        if match["status"] != "lobby" or not isinstance(external, Mapping) \
                or external.get("phase") != "awaiting_human_start":
            raise WorkerManagerError("human_hosted_lan_agents_not_joined")
        expected_session = external.get("network_session_id")
        first_instance = str(agent_seats[0]["instance_id"])
        first = self._native_request(first_instance, "semantic_lan", action="status")
        if first.get("lifecycle") == "lobby":
            participants = [
                dict(item) for item in first.get("lobby", {}).get("participants", [])
                if isinstance(item, Mapping) and isinstance(item.get("name"), str)
            ]
            by_name = {
                self._lan_name_key(str(item["name"])): item for item in participants
            }
            blockers: list[dict[str, Any]] = []
            for seat in human_seats[1:]:
                name = str(seat["metadata"]["external_player_name"])
                participant = by_name.get(self._lan_name_key(name))
                if participant is None:
                    blockers.append({"player_name": name, "reason": "not_joined"})
                elif participant.get("ready") is not True:
                    blockers.append({"player_name": name, "reason": "not_ready"})
            waiting = {
                "ok": True, "match": match,
                "awaiting_human_start": True,
                "blockers": blockers,
                "external_host": {
                    "host_address": external.get("host_address"),
                    "player_name": external.get("host_player_name"),
                    "session_name": external.get("session_name"),
                    "instructions": "Press Start in the native human-hosted lobby when all seats are ready.",
                },
                "pixels_or_ui_input_used": False,
            }
            if blockers:
                return waiting
            try:
                first = self._wait_native(
                    first_instance, "semantic_lan",
                    lambda value, expected=expected_session: (
                        value.get("lifecycle") == "game"
                        and value.get("identity", {}).get("network_session_id") == expected
                    ),
                    timeout=min(max(float(timeout), 5.0), 30.0),
                    poll_seconds=0.5, context="human_host_start_transition",
                    action="status",
                )
            except WorkerManagerError as exc:
                if not str(exc).startswith(
                    "native_semantic_lan_human_host_start_transition_timeout:"
                ):
                    raise
                return waiting
        if first.get("lifecycle") != "game" \
                or first.get("identity", {}).get("network_session_id") != expected_session:
            raise WorkerManagerError("human_hosted_lan_session_changed")

        deadline = time.monotonic() + min(max(float(timeout), 30.0), 300.0)
        native: list[dict[str, Any]] = []
        for seat in agent_seats:
            instance_id = str(seat["instance_id"])
            game = self._wait_native(
                instance_id, "semantic_lan",
                lambda value, expected=expected_session: value.get("lifecycle") == "game"
                and value.get("identity", {}).get("network_session_id") == expected,
                timeout=max(15.0, deadline - time.monotonic()),
                context=f"human_host_seat_{seat['seat_index']}_game", action="status",
            )
            snapshot = self._wait_native(
                instance_id, "semantic_snapshot",
                lambda value: isinstance(value.get("snapshot", {}).get("faction"), Mapping),
                timeout=45, context=f"human_host_seat_{seat['seat_index']}_snapshot",
            )
            faction = snapshot["snapshot"]["faction"]
            updated = self.control.update_lan_seat(
                match_id, int(seat["seat_index"]),
                faction_id=int(faction["id"]),
                faction_name=str(faction.get("name") or "") or None,
                metadata={
                    "network_session_id": expected_session,
                    "native_role": "client",
                },
            )
            native.append({
                "seat_index": int(seat["seat_index"]),
                "controller_kind": "agent",
                "instance_id": instance_id,
                "faction_id": updated.get("faction_id"),
                "faction_name": updated.get("faction_name"),
                "lifecycle": game["lifecycle"],
            })

        chat = self._native_request(first_instance, "semantic_chat", action="list")
        participants = [
            dict(item) for item in chat.get("participants", [])
            if isinstance(item, Mapping) and isinstance(item.get("player_name"), str)
        ]
        by_name = {
            self._lan_name_key(str(item["player_name"])): item for item in participants
        }
        expected_names = {
            str(seat["metadata"]["external_player_name"]) for seat in human_seats
        } | {
            self._managed_lan_player_name(int(seat["seat_index"]), seat) for seat in agent_seats
        }
        expected_keys = {self._lan_name_key(name) for name in expected_names}
        if set(by_name) != expected_keys:
            detail = json.dumps({
                "expected": sorted(expected_names), "observed": sorted(by_name),
            }, separators=(",", ":"))[:1200]
            raise WorkerManagerError(f"external_lan_participant_identity_mismatch:{detail}")
        for seat in human_seats:
            name = str(seat["metadata"]["external_player_name"])
            participant = by_name[self._lan_name_key(name)]
            faction_id = participant.get("faction_id")
            if not isinstance(faction_id, int):
                raise WorkerManagerError("human_lan_faction_identity_missing")
            updated = self.control.update_lan_seat(
                match_id, int(seat["seat_index"]), faction_id=faction_id,
                faction_name=str(participant.get("faction_name") or "") or None,
                metadata={
                    "network_session_id": expected_session,
                    "network_player_id": participant.get("player_id"),
                    "native_role": "external_host" if int(seat["seat_index"]) == 0
                    else "external_client",
                },
            )
            native.append({
                "seat_index": int(seat["seat_index"]),
                "controller_kind": "human", "player_name": name,
                "faction_id": updated.get("faction_id"),
                "faction_name": updated.get("faction_name"),
                "lifecycle": "external_game",
            })
        running_external = dict(external)
        running_external["phase"] = "running"
        running = self.control.update_match_lifecycle(
            match_id, "running", metadata={
                "network_session_id": expected_session,
                "participant_count": len(seats),
                "external_lan": running_external,
            },
        )
        return {
            "ok": True, "match": running,
            "network_session_id": expected_session,
            "seats": sorted(native, key=lambda item: int(item["seat_index"])),
            "human_hosted": True,
            "pixels_or_ui_input_used": False,
        }

    def start_lan_match(self, match_id: str, *, session_name: str | None = None,
                        profile: str = "small_easy", resume_slot: str | None = None,
                        scenario_id: str | None = None,
                        game_settings: Mapping[str, Any] | None = None,
                        timeout: float = 420.0, _defer_ready: bool = False) -> dict[str, Any]:
        # The whole paired transition is atomic with recovery and parking,
        # including the interval between starting the host and joining peers.
        with self._lifecycle_lock:
            return self._start_lan_match_locked(
                match_id, session_name=session_name, profile=profile,
                resume_slot=resume_slot, scenario_id=scenario_id,
                game_settings=game_settings, timeout=timeout, _defer_ready=_defer_ready)

    def _start_lan_match_locked(self, match_id: str, *, session_name: str | None = None,
                        profile: str = "small_easy", resume_slot: str | None = None,
                        scenario_id: str | None = None,
                        game_settings: Mapping[str, Any] | None = None,
                        timeout: float = 420.0, _defer_ready: bool = False) -> dict[str, Any]:
        match = self.control.get_match(match_id)
        if session_name is None:
            session_name = str(
                match.get("metadata", {}).get("lan_session_name") or "SMACX Managed LAN"
            )
        if not isinstance(session_name, str) or not 1 <= len(session_name) <= 31 \
                or any(ord(character) < 32 or ord(character) > 126 for character in session_name):
            raise InvalidRecord("invalid_lan_session_name")
        if resume_slot is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", resume_slot):
            raise InvalidRecord("invalid_save_slot")
        if resume_slot is not None and scenario_id is not None:
            raise InvalidRecord("conflicting_lan_startup_modes")
        if game_settings is not None and (resume_slot is not None or scenario_id is not None):
            raise InvalidRecord("lan_settings_require_fresh_game")
        normalized_lan_settings = (
            normalize_lan_game_settings(game_settings) if game_settings is not None else None
        )
        seats = self.control.list_seats(match_id)
        agent_seats = [seat for seat in seats if seat["controller_kind"] == "agent"]
        human_seats = [seat for seat in seats if seat["controller_kind"] == "human"]
        delegated_seats = [
            seat for seat in seats
            if seat.get("metadata", {}).get("delegation_status") == "active"
        ]
        managed_seats = [
            seat for seat in seats
            if seat.get("instance_id") and seat not in delegated_seats
        ]
        external_human_seats = [seat for seat in human_seats if not seat.get("instance_id")]
        if not 2 <= len(seats) <= 7 or not managed_seats \
                or len(agent_seats) + len(human_seats) != len(seats):
            raise WorkerManagerError("managed_lan_requires_valid_seats")
        if any(not seat.get("instance_id") for seat in agent_seats):
            raise WorkerManagerError("managed_lan_seat_not_provisioned")
        if any(
                seat.get("metadata", {}).get("managed") is True
                and not seat.get("instance_id") for seat in human_seats):
            raise WorkerManagerError("managed_human_seat_not_provisioned")
        if normalized_lan_settings is None and profile not in LAN_PROFILES:
            raise InvalidRecord("unsupported_lan_profile")
        if normalized_lan_settings is not None:
            profile = "custom"
        external_human_hosted = (
            seats[0]["controller_kind"] == "human" and not seats[0].get("instance_id")
        )
        if external_human_hosted:
            if seats[0].get("metadata", {}).get("role") != "host" \
                    or int(managed_seats[0]["seat_index"]) != 1:
                raise WorkerManagerError("human_hosted_lan_seat_order_invalid")
            if match["status"] == "lobby":
                return self.finalize_human_hosted_lan_match(match_id, timeout=timeout)
            return self.prepare_human_hosted_lan_match(
                match_id, profile=profile, resume_ref=resume_slot, timeout=timeout,
            )
        configured_host_index = int(match.get("metadata", {}).get(
            "managed_host_seat_index", 0
        ))
        host = next(
            (seat for seat in managed_seats
             if int(seat["seat_index"]) == configured_host_index), None,
        )
        if host is None:
            raise WorkerManagerError("managed_host_seat_unavailable")
        # DirectPlay assigns participant indexes by join order. Keep the
        # selected host first while preserving the durable portal seat and
        # faction identities separately.
        managed_seats = [host] + [seat for seat in managed_seats if seat is not host]
        external_network = self._external_lan_network() if external_human_seats else None
        if external_human_seats and match["status"] == "lobby":
            return self.finalize_external_lan_match(match_id, timeout=timeout)
        host_instance = str(host["instance_id"])
        if scenario_id is not None:
            host_spec = self.control.get_worker_spec(host_instance)
            catalog = self.list_scenarios(str(host_spec["game_source_id"]))
            if scenario_id not in {
                    item.get("scenario_id") for item in catalog.get("scenarios", [])
            }:
                raise InvalidRecord("unknown_lan_scenario_id")
        scenario_context_id = scenario_id
        if scenario_context_id is None and resume_slot is not None:
            stored_scenario = match.get("metadata", {}).get("scenario_id")
            if isinstance(stored_scenario, str):
                scenario_context_id = stored_scenario
        deadline = time.monotonic() + min(max(float(timeout), 120.0), 900.0)
        self.control.update_match_lifecycle(
            match_id, "starting", host_instance_id=host_instance,
            metadata={
                "lan_profile": profile, "lan_session_name": session_name,
                "resume_slot": resume_slot, "scenario_id": scenario_context_id,
                "game_settings": normalized_lan_settings,
            },
        )
        try:
            for seat in managed_seats:
                instance_id = str(seat["instance_id"])
                spec = self.control.get_worker_spec(instance_id)
                if spec["observed_status"] != "running":
                    autostart = dict(spec["autostart"])
                    if scenario_context_id is None:
                        autostart.pop("lan_scenario_id", None)
                    else:
                        autostart["lan_scenario_id"] = scenario_context_id
                    self.control.update_worker_autostart(instance_id, autostart)
                remaining = max(30.0, deadline - time.monotonic())
                self.start_worker(instance_id, timeout=min(remaining, 300.0),
                                  **({"_defer_ready": True} if _defer_ready else {}))
            host_player_name = str(
                host.get("metadata", {}).get("external_player_name")
                or self._managed_lan_player_name(int(host["seat_index"]), host)
            )
            hosted = self._native_request(
                host_instance, "semantic_lan", timeout=min(140.0, max(30.0, deadline - time.monotonic())),
                action="host", session_name=session_name, player_name=host_player_name,
                client_operation_id=self._lan_operation_id(match_id, "host"),
            )
            if not hosted.get("ok") or not hosted.get("lobby_launch_queued"):
                raise WorkerManagerError("native_lan_host_failed")
            host_lobby = self._wait_native(
                host_instance, "semantic_lan",
                lambda value: value.get("lifecycle") == "lobby", timeout=45,
                context="host_lobby", action="status",
            )
            network_session_id = host_lobby.get("identity", {}).get("network_session_id")
            if not isinstance(network_session_id, str) or not network_session_id:
                raise WorkerManagerError("native_lan_network_identity_missing")
            loaded_checkpoint = None
            if resume_slot is not None:
                identity = host_lobby["identity"]
                loaded_checkpoint = self._native_request(
                    host_instance, "semantic_lan", action="load_save", slot=resume_slot,
                    match_id=identity["match_id"], session_id=identity["session_id"],
                    expected_lobby_revision=host_lobby["lobby"]["revision"],
                    client_operation_id=self._lan_operation_id(match_id, "load"),
                )
                if not loaded_checkpoint.get("ok"):
                    detail = json.dumps(loaded_checkpoint, separators=(",", ":"))[:1200]
                    raise WorkerManagerError(f"native_lan_load_failed:{detail}")
                host_lobby = self._wait_native(
                    host_instance, "semantic_lan",
                    lambda value: (
                        value.get("lifecycle") == "lobby"
                        and value.get("lobby", {}).get("game_type") == "load"
                    ), timeout=45, context="host_loaded_lobby", action="status",
                )
            elif scenario_id is not None:
                identity = host_lobby["identity"]
                loaded_checkpoint = self._native_request(
                    host_instance, "semantic_lan", action="load_scenario",
                    scenario_id=scenario_id,
                    match_id=identity["match_id"], session_id=identity["session_id"],
                    expected_lobby_revision=host_lobby["lobby"]["revision"],
                    client_operation_id=self._lan_operation_id(match_id, "scenario"),
                )
                if not loaded_checkpoint.get("ok"):
                    detail = json.dumps(loaded_checkpoint, separators=(",", ":"))[:1200]
                    raise WorkerManagerError(f"native_lan_scenario_load_failed:{detail}")
                host_lobby = self._wait_native(
                    host_instance, "semantic_lan",
                    lambda value: (
                        value.get("lifecycle") == "lobby"
                        and value.get("lobby", {}).get("game_type")
                        == "multiplayer_scenario"
                    ), timeout=45, context="host_scenario_lobby", action="status",
                )
            host_address = self._container_address(host_instance)
            for seat in managed_seats[1:]:
                seat_index = int(seat["seat_index"])
                instance_id = str(seat["instance_id"])
                discovered = self._native_request(
                    instance_id, "semantic_lan", timeout=140, action="discover",
                    host_address=host_address,
                )
                matches = [
                    item for item in discovered.get("sessions", [])
                    if isinstance(item, Mapping)
                    and item.get("network_session_id") == network_session_id
                ]
                if not discovered.get("ok") or len(matches) != 1 or not matches[0].get("joinable"):
                    raise WorkerManagerError("native_lan_exact_session_not_discovered")
                player_name = str(
                    seat.get("metadata", {}).get("external_player_name")
                    or self._managed_lan_player_name(seat_index, seat)
                )
                joined = self._native_request(
                    instance_id, "semantic_lan", timeout=140, action="join",
                    network_session_id=network_session_id,
                    player_name=player_name,
                    host_address=host_address,
                    client_operation_id=self._lan_operation_id(match_id, "join", seat_index),
                )
                if not joined.get("ok") or not joined.get("joined"):
                    raise WorkerManagerError("native_lan_join_failed")
                self._wait_native(
                    instance_id, "semantic_lan",
                    lambda value, expected=network_session_id: (
                        value.get("lifecycle") == "lobby"
                        and value.get("identity", {}).get("network_session_id") == expected
                    ), timeout=45, context=f"client_{seat_index}_joined_lobby", action="status",
                )
            participant_count = len(managed_seats)
            host_lobby = self._wait_native(
                host_instance, "semantic_lan",
                lambda value: (
                    value.get("lifecycle") == "lobby"
                    and value.get("lobby", {}).get("participant_count") == participant_count
                ), timeout=45, context="host_participant_count", action="status",
            )
            resume_choices_by_seat: dict[int, int] = {}
            scenario_choices_by_seat: dict[int, int] = {}
            new_game_choices_by_seat: dict[int, int] = {}
            if resume_slot is None and scenario_id is None:
                identity = host_lobby["identity"]
                configured = self._native_request(
                    host_instance, "semantic_lan", action="configure", profile=profile,
                    **(normalized_lan_settings or {}),
                    match_id=identity["match_id"], session_id=identity["session_id"],
                    expected_lobby_revision=host_lobby["lobby"]["revision"],
                    client_operation_id=self._lan_operation_id(match_id, "configure"),
                )
                if not configured.get("ok"):
                    raise WorkerManagerError("native_lan_configure_failed")
                host_lobby = self._wait_native(
                    host_instance, "semantic_lan",
                    lambda value: (
                        value.get("lifecycle") == "lobby"
                        and self._lan_settings_match(
                            value.get("lobby", {}).get("settings"),
                            normalized_lan_settings, profile,
                        )
                    ), timeout=45, context="host_configured_lobby",
                    action="status",
                )
                for seat in managed_seats:
                    seat_index = int(seat["seat_index"])
                    choice = seat.get("metadata", {}).get("requested_faction_choice_id")
                    if not isinstance(choice, int):
                        raise WorkerManagerError("managed_seat_faction_choice_missing")
                    instance_id = str(seat["instance_id"])
                    lobby = self._wait_native(
                        instance_id, "semantic_lan",
                        lambda value, expected=network_session_id: (
                            value.get("lifecycle") == "lobby"
                            and value.get("identity", {}).get("network_session_id") == expected
                            and value.get("lobby", {}).get("game_type") == "new_game"
                        ), timeout=45, context=f"seat_{seat_index}_new_game_faction_lobby",
                        action="status",
                    )
                    local = next(
                        (item for item in lobby.get("lobby", {}).get("participants", [])
                         if isinstance(item, Mapping) and item.get("local") is True), {},
                    )
                    if local.get("faction_choice_id") != choice:
                        selected = self._native_request(
                            instance_id, "semantic_lan", action="select_faction",
                            faction_choice_id=choice,
                            match_id=lobby["identity"]["match_id"],
                            session_id=lobby["identity"]["session_id"],
                            expected_lobby_revision=lobby["lobby"]["revision"],
                            client_operation_id=self._lan_operation_id(
                                match_id, "new-game-faction", seat_index,
                            ),
                        )
                        if not selected.get("ok"):
                            detail = json.dumps(selected, separators=(",", ":"))[:1200]
                            raise WorkerManagerError(
                                f"native_lan_new_game_faction_selection_failed:{detail}"
                            )
                    new_game_choices_by_seat[seat_index] = choice
                    host_lobby = self._wait_native(
                        host_instance, "semantic_lan",
                        lambda value, choice=choice: (
                            value.get("lifecycle") == "lobby"
                            and any(
                                isinstance(item, Mapping)
                                and item.get("faction_choice_id") == choice
                                for item in value.get("lobby", {}).get("participants", [])
                            )
                        ), timeout=45,
                        context=f"host_observed_new_game_faction_{seat_index}",
                        action="status",
                    )
            elif resume_slot is not None:
                restored_by_player: dict[int, int] = {}
                for seat in managed_seats:
                    seat_index = int(seat["seat_index"])
                    instance_id = str(seat["instance_id"])
                    expected_faction = seat.get("faction_id")
                    if not isinstance(expected_faction, int):
                        raise WorkerManagerError("native_lan_saved_faction_missing")
                    lobby = self._wait_native(
                        instance_id, "semantic_lan",
                        lambda value, expected=network_session_id: (
                            value.get("lifecycle") == "lobby"
                            and value.get("identity", {}).get("network_session_id") == expected
                            and value.get("lobby", {}).get("game_type") == "load"
                            and value.get("lobby", {}).get("participant_count") == participant_count
                        ), timeout=75, context=f"seat_{seat_index}_loaded_faction_lobby",
                        action="status",
                    )
                    if restored_by_player:
                        lobby = self._wait_native(
                            instance_id, "semantic_lan",
                            lambda value, prior=dict(restored_by_player): (
                                value.get("lifecycle") == "lobby"
                                and all(
                                    next(
                                        (item for item in value.get("lobby", {}).get(
                                            "participants", []
                                        ) if isinstance(item, Mapping)
                                         and item.get("player_index") == player_index),
                                        {},
                                    ).get("faction_choice_id") == faction_choice_id
                                    for player_index, faction_choice_id in prior.items()
                                )
                            ), timeout=75,
                            context=f"seat_{seat_index}_prior_faction_choices",
                            action="status",
                        )
                    local = next(
                        (item for item in lobby["lobby"].get("participants", [])
                         if isinstance(item, Mapping) and item.get("local") is True),
                        {},
                    )
                    if local.get("faction_id") != expected_faction:
                        detail = json.dumps(local, separators=(",", ":"))[:1000]
                        raise WorkerManagerError(
                            f"native_lan_restored_faction_binding_mismatch:{detail}"
                        )
                    expected_choice = local.get("required_faction_choice_id")
                    if not isinstance(expected_choice, int):
                        detail = json.dumps(local, separators=(",", ":"))[:1000]
                        raise WorkerManagerError(
                            f"native_lan_loaded_faction_choice_unavailable:{detail}"
                        )
                    if local.get("faction_choice_id") != expected_choice:
                        selected = self._native_request(
                            instance_id, "semantic_lan", action="select_faction",
                            faction_choice_id=expected_choice,
                            match_id=lobby["identity"]["match_id"],
                            session_id=lobby["identity"]["session_id"],
                            expected_lobby_revision=lobby["lobby"]["revision"],
                            client_operation_id=self._lan_operation_id(
                                match_id, "faction", seat_index,
                            ),
                        )
                        if not selected.get("ok"):
                            detail = json.dumps({
                                "seat_index": seat_index,
                                "expected_faction_choice_id": expected_choice,
                                "native_selector_record_ids": lobby.get(
                                    "lobby", {}
                                ).get("native_selector_record_ids", []),
                                "participants": lobby.get("lobby", {}).get(
                                    "participants", []
                                ),
                                "result": selected,
                            }, separators=(",", ":"))[:1800]
                            raise WorkerManagerError(
                                f"native_lan_faction_selection_failed:{detail}"
                            )
                    local_player_index = local.get("player_index")
                    if not isinstance(local_player_index, int):
                        raise WorkerManagerError(
                            "native_lan_loaded_player_index_unavailable"
                        )
                    resume_choices_by_seat[seat_index] = expected_choice
                    restored_by_player[local_player_index] = expected_choice
                    host_lobby = self._wait_native(
                        host_instance, "semantic_lan",
                        lambda value, player_index=local_player_index,
                        faction_choice_id=expected_choice: (
                            value.get("lifecycle") == "lobby"
                            and next(
                                (item for item in value.get("lobby", {}).get(
                                    "participants", []
                                ) if isinstance(item, Mapping)
                                 and item.get("player_index") == player_index),
                                {},
                            ).get("faction_choice_id") == faction_choice_id
                        ), timeout=75,
                        context=f"host_observed_seat_{seat_index}_faction_choice",
                        action="status",
                    )
                expected_by_player = dict(restored_by_player)
                host_lobby = self._wait_native(
                    host_instance, "semantic_lan",
                    lambda value: (
                        value.get("lifecycle") == "lobby"
                        and all(
                            next(
                                (item for item in value.get("lobby", {}).get("participants", [])
                                 if isinstance(item, Mapping)
                                 and item.get("player_index") == player_index),
                                {},
                            ).get("faction_choice_id") == faction_id
                            for player_index, faction_id in expected_by_player.items()
                        )
                    ), timeout=75, context="host_faction_choices_converged",
                    action="status",
                )
                participants = {
                    int(item["player_index"]): item
                    for item in host_lobby.get("lobby", {}).get("participants", [])
                    if isinstance(item, Mapping) and isinstance(item.get("player_index"), int)
                }
                mismatches: list[dict[str, Any]] = []
                player_index_by_seat = {
                    int(seat["seat_index"]): player_index
                    for player_index, seat in enumerate(managed_seats, start=1)
                }
                for seat in managed_seats:
                    expected_faction = seat.get("faction_id")
                    expected_choice = resume_choices_by_seat.get(
                        int(seat["seat_index"])
                    )
                    participant = participants.get(
                        player_index_by_seat[int(seat["seat_index"])], {}
                    )
                    if not isinstance(expected_faction, int) \
                            or not isinstance(expected_choice, int) \
                            or participant.get("faction_choice_id") != expected_choice \
                            or participant.get("faction_id") != expected_faction:
                        mismatches.append({
                            "seat_index": seat["seat_index"],
                            "expected_faction_id": expected_faction,
                            "expected_faction_choice_id": expected_choice,
                            "participant": participant,
                        })
                if mismatches:
                    detail = json.dumps(mismatches, separators=(",", ":"))[:1600]
                    raise WorkerManagerError(
                        f"native_lan_loaded_faction_binding_mismatch:{detail}"
                    )
            else:
                for seat in managed_seats:
                    seat_index = int(seat["seat_index"])
                    instance_id = str(seat["instance_id"])
                    lobby = self._wait_native(
                        instance_id, "semantic_lan",
                        lambda value, expected=network_session_id: (
                            value.get("lifecycle") == "lobby"
                            and value.get("identity", {}).get("network_session_id") == expected
                            and value.get("lobby", {}).get("game_type")
                            == "multiplayer_scenario"
                            and value.get("lobby", {}).get("participant_count")
                            == participant_count
                        ), timeout=75,
                        context=f"seat_{seat_index}_scenario_faction_lobby",
                        action="status",
                    )
                    available = lobby.get("lobby", {}).get(
                        "native_selector_record_ids", []
                    )
                    preferred = seat.get("metadata", {}).get(
                        "scenario_faction_choice_id"
                    )
                    choice = preferred if isinstance(preferred, int) else (
                        available[0] if available else None
                    )
                    if not isinstance(choice, int) or choice not in available:
                        detail = json.dumps({
                            "seat_index": seat_index, "preferred": preferred,
                            "available": available,
                        }, separators=(",", ":"))[:1000]
                        raise WorkerManagerError(
                            f"native_lan_scenario_faction_unavailable:{detail}"
                        )
                    selected = self._native_request(
                        instance_id, "semantic_lan", action="select_faction",
                        faction_choice_id=choice,
                        match_id=lobby["identity"]["match_id"],
                        session_id=lobby["identity"]["session_id"],
                        expected_lobby_revision=lobby["lobby"]["revision"],
                        client_operation_id=self._lan_operation_id(
                            match_id, "scenario-faction", seat_index,
                        ),
                    )
                    if not selected.get("ok"):
                        detail = json.dumps(selected, separators=(",", ":"))[:1200]
                        raise WorkerManagerError(
                            f"native_lan_scenario_faction_selection_failed:{detail}"
                        )
                    scenario_choices_by_seat[seat_index] = choice
                    player_index = managed_seats.index(seat) + 1
                    host_lobby = self._wait_native(
                        host_instance, "semantic_lan",
                        lambda value, player_index=player_index,
                        faction_choice_id=choice: (
                            value.get("lifecycle") == "lobby"
                            and next(
                                (item for item in value.get("lobby", {}).get(
                                    "participants", []
                                ) if isinstance(item, Mapping)
                                 and item.get("player_index") == player_index),
                                {},
                            ).get("faction_choice_id") == faction_choice_id
                        ), timeout=75,
                        context=f"host_observed_scenario_faction_{seat_index}",
                        action="status",
                    )
            for seat in managed_seats[1:]:
                seat_index = int(seat["seat_index"])
                instance_id = str(seat["instance_id"])
                lobby = self._wait_native(
                    instance_id, "semantic_lan",
                    lambda value: (
                        value.get("lifecycle") == "lobby"
                        and (
                            value.get("lobby", {}).get("game_type") == "load"
                            if resume_slot is not None else
                            value.get("lobby", {}).get("game_type")
                            == "multiplayer_scenario"
                            if scenario_id is not None else
                            self._lan_settings_match(
                                value.get("lobby", {}).get("settings"),
                                normalized_lan_settings, profile,
                            )
                        )
                    ), timeout=45, context=f"client_{seat_index}_configured_lobby", action="status",
                )
                identity = lobby["identity"]
                ready = self._native_request(
                    instance_id, "semantic_lan", action="set_ready", ready=True,
                    match_id=identity["match_id"], session_id=identity["session_id"],
                    expected_lobby_revision=lobby["lobby"]["revision"],
                    client_operation_id=self._lan_operation_id(match_id, "ready", seat_index),
                )
                if not ready.get("ok"):
                    raise WorkerManagerError("native_lan_ready_failed")
            if external_human_seats:
                human_players = [
                    {
                        "seat_index": int(seat["seat_index"]),
                        "player_name": str(seat["metadata"]["external_player_name"]),
                        "expected_faction_id": seat.get("faction_id"),
                        "expected_faction_key": seat.get("metadata", {}).get(
                            "requested_faction_key"
                        ),
                        "expected_faction_name": seat.get("metadata", {}).get(
                            "requested_faction_name"
                        ),
                        "expected_faction_choice_id": seat.get("metadata", {}).get(
                            "requested_faction_choice_id"
                        ),
                    }
                    for seat in external_human_seats
                ]
                match = self.control.update_match_lifecycle(
                    match_id, "lobby", host_instance_id=host_instance,
                    metadata={
                        "network_session_id": network_session_id,
                        "external_lan": {
                            "network": external_network,
                            "host_address": host_address,
                            "session_name": session_name,
                            "human_players": human_players,
                            "resume_slot": resume_slot,
                            "scenario_id": scenario_id,
                            "game_settings": normalized_lan_settings,
                        },
                    },
                )
                return {
                    "ok": True,
                    "match": match,
                    "network_session_id": network_session_id,
                    "profile": profile,
                    "resume_slot": resume_slot,
                    "scenario_id": scenario_id,
                    "game_settings": normalized_lan_settings,
                    "loaded_checkpoint": loaded_checkpoint,
                    "lobby_open": True,
                    "awaiting_external_humans": True,
                    "external_join": {
                        "host_address": host_address,
                        "session_name": session_name,
                        "network": external_network,
                        "human_players": human_players,
                        "instructions": (
                            "Join Multiplayer > TCP/IP using host_address, enter the exact "
                            "assigned player_name, select the faction reserved for that seat, "
                            "and mark Ready. Then ask the Control Center to start again."
                        ),
                    },
                    "pixels_or_ui_input_used": False,
                }
            host_lobby = self._wait_native(
                host_instance, "semantic_lan",
                lambda value: (
                    value.get("lifecycle") == "lobby"
                    and value.get("lobby", {}).get("all_clients_ready") is True
                ), timeout=45, context="host_all_clients_ready", action="status",
            )
            self.control.update_match_lifecycle(
                match_id, "lobby", host_instance_id=host_instance,
                metadata={"network_session_id": network_session_id},
            )
            identity = host_lobby["identity"]
            started = self._native_request(
                host_instance, "semantic_lan", action="start",
                match_id=identity["match_id"], session_id=identity["session_id"],
                expected_lobby_revision=host_lobby["lobby"]["revision"],
                client_operation_id=self._lan_operation_id(match_id, "start"),
            )
            if not started.get("ok"):
                raise WorkerManagerError("native_lan_start_failed")
            native: list[dict[str, Any]] = []
            for seat in managed_seats:
                instance_id = str(seat["instance_id"])
                game = self._wait_native(
                    instance_id, "semantic_lan",
                    lambda value: value.get("lifecycle") == "game",
                    timeout=max(60.0, deadline - time.monotonic()), poll_seconds=0.5,
                    context=f"seat_{seat['seat_index']}_game", action="status",
                )
                snapshot = self._wait_native(
                    instance_id, "semantic_snapshot",
                    lambda value: isinstance(value.get("snapshot", {}).get("faction"), Mapping),
                    timeout=45, context=f"seat_{seat['seat_index']}_snapshot",
                )
                faction = snapshot["snapshot"]["faction"]
                seat_index = int(seat["seat_index"])
                faction_choice_id = resume_choices_by_seat.get(
                    seat_index, scenario_choices_by_seat.get(
                        seat_index, new_game_choices_by_seat.get(seat_index))
                )
                seat_metadata = {
                    "network_session_id": network_session_id,
                    "native_role": "host" if seat is host else "client",
                }
                if isinstance(faction_choice_id, int):
                    seat_metadata[
                        "native_loaded_faction_choice_id" if resume_slot is not None
                        else "native_scenario_faction_choice_id" if scenario_id is not None
                        else "native_new_game_faction_choice_id"
                    ] = faction_choice_id
                self.control.update_lan_seat(
                    match_id, int(seat["seat_index"]),
                    faction_id=int(faction["id"]), faction_name=str(faction.get("name") or "") or None,
                    metadata=seat_metadata,
                )
                native.append({
                    "seat_index": int(seat["seat_index"]), "instance_id": instance_id,
                    "faction_id": int(faction["id"]), "faction_name": faction.get("name"),
                    "faction_choice_id": faction_choice_id,
                    "lifecycle": game["lifecycle"],
                })
            match = self.control.update_match_lifecycle(
                match_id, "starting" if _defer_ready else "running",
                host_instance_id=host_instance,
                metadata={"network_session_id": network_session_id,
                          "participant_count": len(managed_seats) + len(external_human_seats),
                          "delegated_native_ai_seats": [
                              int(item["seat_index"]) for item in delegated_seats
                          ]},
            )
            return {
                "ok": True, "match": match, "network_session_id": network_session_id,
                "profile": profile, "resume_slot": resume_slot,
                "scenario_id": scenario_id,
                "game_settings": normalized_lan_settings,
                "loaded_checkpoint": loaded_checkpoint, "seats": native,
                "pixels_or_ui_input_used": False,
            }
        except Exception as exc:
            self.control.update_match_lifecycle(
                match_id, "error", host_instance_id=host_instance,
                metadata={"last_lan_error": str(exc)[:1000]},
            )
            raise

    def finalize_external_lan_match(self, match_id: str, *,
                                    timeout: float = 420.0) -> dict[str, Any]:
        """Start an already-open mixed human/agent lobby after exact validation."""
        match = self.control.get_match(match_id)
        seats = self.control.list_seats(match_id)
        managed_seats = [seat for seat in seats if seat.get("instance_id")]
        human_seats = [
            seat for seat in seats
            if seat["controller_kind"] == "human" and not seat.get("instance_id")
        ]
        external = match.get("metadata", {}).get("external_lan")
        if match["status"] != "lobby" or not managed_seats or not human_seats \
                or not isinstance(external, Mapping):
            raise WorkerManagerError("external_lan_lobby_not_open")
        self._external_lan_network()
        host_instance = str(managed_seats[0]["instance_id"])
        host_lobby = self._native_request(
            host_instance, "semantic_lan", action="status",
        )
        if host_lobby.get("lifecycle") != "lobby":
            raise WorkerManagerError("external_lan_native_lobby_not_active")
        expected_session = match["metadata"].get("network_session_id")
        if host_lobby.get("identity", {}).get("network_session_id") != expected_session:
            raise WorkerManagerError("external_lan_network_session_changed")
        expected_managed_names = {
            str(seat.get("metadata", {}).get("external_player_name") or (
                self._managed_lan_player_name(int(seat["seat_index"]), seat)
            ))
            for seat in managed_seats
        }
        expected_human_names = {
            str(seat["metadata"].get("external_player_name") or "")
            for seat in human_seats
        }
        expected_names = expected_managed_names | expected_human_names
        host_lobby, rejected_players = self._remove_unassigned_native_participants(
            match_id, host_instance, host_lobby, expected_names,
        )
        raw_participants = host_lobby.get("lobby", {}).get("participants", [])
        participants = [
            dict(item) for item in raw_participants
            if isinstance(item, Mapping) and isinstance(item.get("name"), str)
        ]
        by_name: dict[str, dict[str, Any]] = {}
        duplicate_names: set[str] = set()
        for participant in participants:
            name = str(participant["name"])
            key = self._lan_name_key(name)
            if key in by_name:
                duplicate_names.add(name)
            by_name[key] = participant
        expected_keys = {self._lan_name_key(name) for name in expected_names}
        unexpected = sorted(
            str(item["name"]) for item in participants
            if self._lan_name_key(str(item["name"])) not in expected_keys
        )
        if duplicate_names or unexpected:
            detail = json.dumps({
                "duplicate_names": sorted(duplicate_names),
                "unexpected_players": unexpected,
            }, separators=(",", ":"))[:1200]
            raise WorkerManagerError(f"external_lan_participant_identity_mismatch:{detail}")

        resume_slot = external.get("resume_slot")
        human_state: list[dict[str, Any]] = []
        blockers: list[dict[str, Any]] = []
        for seat in human_seats:
            player_name = str(seat["metadata"].get("external_player_name") or "")
            participant = by_name.get(self._lan_name_key(player_name))
            state = {
                "seat_index": int(seat["seat_index"]),
                "player_name": player_name,
                "joined": participant is not None,
                "ready": bool(participant and participant.get("ready") is True),
                "faction_id": participant.get("faction_id") if participant else None,
                "faction_choice_id": (
                    participant.get("faction_choice_id") if participant else None
                ),
            }
            human_state.append(state)
            if participant is None:
                blockers.append({"player_name": player_name, "reason": "not_joined"})
                continue
            faction_id = participant.get("faction_id")
            if not isinstance(faction_id, int):
                blockers.append({"player_name": player_name, "reason": "faction_not_selected"})
                continue
            if resume_slot is None:
                expected_choice = seat.get("metadata", {}).get(
                    "requested_faction_choice_id"
                )
                if isinstance(expected_choice, int) and \
                        participant.get("faction_choice_id") != expected_choice:
                    blockers.append({
                        "player_name": player_name,
                        "reason": "reserved_faction_not_selected",
                        "expected_faction_choice_id": expected_choice,
                        "observed_faction_choice_id": participant.get("faction_choice_id"),
                    })
                    continue
            if resume_slot is not None:
                expected_faction = seat.get("faction_id")
                required_choice = participant.get("required_faction_choice_id")
                if faction_id != expected_faction \
                        or not isinstance(required_choice, int) \
                        or participant.get("faction_choice_id") != required_choice:
                    blockers.append({
                        "player_name": player_name,
                        "reason": "saved_faction_not_restored",
                        "expected_faction_id": expected_faction,
                        "observed_faction_id": faction_id,
                        "required_faction_choice_id": required_choice,
                    })
                    continue
            if participant.get("ready") is not True:
                blockers.append({"player_name": player_name, "reason": "not_ready"})

        if len(participants) != len(seats):
            blockers.append({
                "reason": "participant_count",
                "expected": len(seats),
                "observed": len(participants),
            })
        if blockers or host_lobby.get("lobby", {}).get("all_clients_ready") is not True:
            return {
                "ok": True,
                "match": match,
                "lobby_open": True,
                "awaiting_external_humans": True,
                "external_join": {
                    "host_address": external.get("host_address"),
                    "session_name": external.get("session_name"),
                    "human_players": human_state,
                    "blockers": blockers,
                    "rejected_players": rejected_players,
                },
                "pixels_or_ui_input_used": False,
            }

        participants_by_name = by_name
        for seat in human_seats:
            player_name = str(seat["metadata"]["external_player_name"])
            participant = participants_by_name[self._lan_name_key(player_name)]
            self.control.update_lan_seat(
                match_id, int(seat["seat_index"]),
                faction_id=int(participant["faction_id"]),
                metadata={
                    "network_join_pending": False,
                    "network_player_index": participant.get("player_index"),
                    "network_session_id": expected_session,
                    "native_role": "external_client",
                },
            )
        identity = host_lobby["identity"]
        started = self._native_request(
            host_instance, "semantic_lan", action="start",
            match_id=identity["match_id"], session_id=identity["session_id"],
            expected_lobby_revision=host_lobby["lobby"]["revision"],
            client_operation_id=self._lan_operation_id(match_id, "start"),
        )
        if not started.get("ok"):
            raise WorkerManagerError("native_lan_start_failed")

        deadline = time.monotonic() + min(max(float(timeout), 60.0), 900.0)
        native: list[dict[str, Any]] = []
        for seat in managed_seats:
            instance_id = str(seat["instance_id"])
            game = self._wait_native(
                instance_id, "semantic_lan",
                lambda value: value.get("lifecycle") == "game",
                timeout=max(30.0, deadline - time.monotonic()), poll_seconds=0.5,
                context=f"seat_{seat['seat_index']}_external_game", action="status",
            )
            snapshot = self._wait_native(
                instance_id, "semantic_snapshot",
                lambda value: isinstance(value.get("snapshot", {}).get("faction"), Mapping),
                timeout=45, context=f"seat_{seat['seat_index']}_external_snapshot",
            )
            faction = snapshot["snapshot"]["faction"]
            self.control.update_lan_seat(
                match_id, int(seat["seat_index"]),
                faction_id=int(faction["id"]),
                faction_name=str(faction.get("name") or "") or None,
                metadata={
                    "network_session_id": expected_session,
                    "native_role": "host" if int(seat["seat_index"]) == 0 else "client",
                },
            )
            native.append({
                "seat_index": int(seat["seat_index"]),
                "controller_kind": "agent",
                "instance_id": instance_id,
                "faction_id": int(faction["id"]),
                "faction_name": faction.get("name"),
                "lifecycle": game["lifecycle"],
            })
        for seat in self.control.list_seats(match_id):
            if seat["controller_kind"] != "human":
                continue
            native.append({
                "seat_index": int(seat["seat_index"]),
                "controller_kind": "human",
                "player_name": seat["metadata"].get("external_player_name"),
                "faction_id": seat.get("faction_id"),
                "faction_name": seat.get("faction_name"),
                "lifecycle": "external_game",
            })
        running = self.control.update_match_lifecycle(
            match_id, "running", host_instance_id=host_instance,
            metadata={
                "network_session_id": expected_session,
                "participant_count": len(seats),
            },
        )
        return {
            "ok": True,
            "match": running,
            "network_session_id": expected_session,
            "resume_slot": resume_slot,
            "seats": sorted(native, key=lambda item: int(item["seat_index"])),
            "external_humans_connected": True,
            "pixels_or_ui_input_used": False,
        }

    def lan_match_status(self, match_id: str) -> dict[str, Any]:
        seats = self.control.list_seats(match_id)
        observed_agents: dict[int, dict[str, Any]] = {}
        host_native: dict[str, Any] | None = None
        host_snapshot: dict[str, Any] | None = None
        for seat in seats:
            instance_id = seat.get("instance_id")
            if not instance_id:
                continue
            worker = self.worker_status(str(instance_id))
            native = None
            snapshot = None
            if worker.get("running") and worker.get("health") == "healthy":
                if seat.get("controller_kind") == "human" and \
                        seat.get("metadata", {}).get("managed") is True:
                    try:
                        self.human_ui_state(str(instance_id))
                    except WorkerManagerError:
                        pass
                try:
                    native = self._native_request(str(instance_id), "semantic_lan", action="status")
                except WorkerManagerError:
                    native = {"ok": False, "error": "bridge_unavailable"}
                try:
                    snapshot_response = self._native_request(
                        str(instance_id), "semantic_snapshot",
                    )
                    candidate = snapshot_response.get("snapshot")
                    if isinstance(candidate, Mapping):
                        snapshot = dict(candidate)
                except WorkerManagerError:
                    snapshot = None
            if isinstance(native, dict) and (
                int(seat["seat_index"]) == 0 or host_native is None
            ):
                host_native = native
            if snapshot is not None:
                faction = snapshot.get("faction")
                outcome = snapshot.get("outcome")
                seat_metadata: dict[str, Any] = {}
                if isinstance(outcome, Mapping):
                    seat_metadata["outcome"] = dict(outcome)
                if isinstance(faction, Mapping) and isinstance(faction.get("id"), int):
                    self.control.update_lan_seat(
                        match_id, int(seat["seat_index"]),
                        faction_id=int(faction["id"]),
                        faction_name=(str(faction["name"]) if faction.get("name") else None),
                        metadata=seat_metadata,
                    )
                elif seat_metadata:
                    self.control.update_lan_seat(
                        match_id, int(seat["seat_index"]), metadata=seat_metadata,
                    )
                if int(seat["seat_index"]) == 0 or host_snapshot is None:
                    host_snapshot = snapshot
            observed_agents[int(seat["seat_index"])] = {
                "seat_index": seat["seat_index"], "controller_kind": seat["controller_kind"],
                "agent_id": seat["agent_id"],
                "instance_id": instance_id, "faction_id": seat.get("faction_id"),
                "worker": worker, "native": native,
                "progress": ({
                    "turn": snapshot.get("turn"), "year": snapshot.get("year"),
                    "faction": snapshot.get("faction"),
                } if snapshot is not None else None),
                "outcome": (snapshot.get("outcome") if snapshot is not None else None),
            }
        results: list[dict[str, Any]] = []
        for seat in seats:
            seat_index = int(seat["seat_index"])
            if seat_index in observed_agents:
                results.append(observed_agents[seat_index])
                continue
            participant = None
            player_name = seat.get("metadata", {}).get("external_player_name")
            if host_native and host_native.get("lifecycle") == "lobby":
                participant = next(
                    (dict(item) for item in host_native.get("lobby", {}).get(
                        "participants", []
                    ) if isinstance(item, Mapping) and item.get("name") == player_name),
                    None,
                )
            results.append({
                "seat_index": seat_index,
                "controller_kind": seat["controller_kind"],
                "provisioned": False,
                "player_name": player_name,
                "faction_id": seat.get("faction_id"),
                "external_participant": participant,
            })
        if host_snapshot is not None and isinstance(host_snapshot.get("turn"), int) \
                and isinstance(host_snapshot.get("year"), int):
            self.control.record_match_progress(
                match_id, int(host_snapshot["turn"]), int(host_snapshot["year"]),
            )
        host_outcome = host_snapshot.get("outcome") if host_snapshot is not None else None
        if isinstance(host_outcome, Mapping) and host_outcome.get("final_score_completed") is True:
            current_match = self.control.get_match(match_id)
            if current_match.get("status") != "completed":
                self.control.update_match_lifecycle(
                    match_id, "completed", metadata={"outcome": dict(host_outcome)},
                )
        return {
            "ok": True, "match_id": match_id, "seats": results,
            "progress": ({
            "turn": host_snapshot.get("turn"), "year": host_snapshot.get("year"),
            } if host_snapshot is not None else None),
            "outcome": (dict(host_outcome) if isinstance(host_outcome, Mapping) else None),
        }

    def park_match(self, match_id: str) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._park_match_locked(match_id)

    def _park_match_locked(self, match_id: str) -> dict[str, Any]:
        seats = self.control.list_seats(match_id)
        parked = []
        for seat in reversed(seats):
            if seat.get("instance_id"):
                parked.append(self.park_worker(str(seat["instance_id"])))
        match = self.control.update_match_lifecycle(match_id, "parked")
        return {"ok": True, "match": match, "workers": parked}

    def complete_match(self, match_id: str) -> dict[str, Any]:
        """Seal an already parked match as intentionally completed."""
        match = self.control.get_match(match_id)
        already_completed = match["status"] == "completed"
        if match["status"] not in {"parked", "completed"}:
            raise WorkerManagerError("match_completion_requires_parked_match")
        completed = match if already_completed else self.control.update_match_lifecycle(
            match_id, "completed", metadata={"ended_by_managed_vote": True,
                                              "maintenance_operation_in_progress": None},
        )
        released = []
        release_errors = []
        seats = self.control.list_seats(match_id)
        managed = [seat for seat in seats if isinstance(seat.get("instance_id"), str)]
        configured_host = int(match.get("metadata", {}).get("managed_host_seat_index", 0))
        archive_seat = next(
            (int(seat["seat_index"]) for seat in managed
             if int(seat["seat_index"]) == configured_host),
            int(managed[0]["seat_index"]) if managed else -1,
        )
        for seat in seats:
            instance_id = seat.get("instance_id")
            if not isinstance(instance_id, str):
                continue
            try:
                released.append(self.retire_completed_worker(
                    instance_id,
                    preserve_final=int(seat["seat_index"]) == archive_seat,
                ))
            except Exception as exc:
                release_errors.append({"instance_id": instance_id, "error": str(exc)[:300]})
        return {
            "ok": True, "match": completed, "already_completed": already_completed,
            "released_workers": released, "release_errors": release_errors,
        }

    def retire_completed_worker(self, instance_id: str, *, preserve_final: bool = False) -> dict[str, Any]:
        """Release a completed seat's bulky Wine prefix and ephemeral secrets.

        Match metadata, semantic memory, events, metrics, and Hermes telemetry
        stay in their durable stores. This operation is intentionally only
        reachable after the campaign is non-resumable.
        """
        spec = self.control.get_worker_spec(instance_id)
        if spec.get("observed_status") == "retired":
            return {
                "instance_id": instance_id, "status": "retired",
                "removed_volumes": [], "final_archive": None,
                "already_retired": True,
            }
        self.park_worker(instance_id)
        spec = self.control.get_worker_spec(instance_id)
        final_archive = self.compact_worker_state(instance_id, completed=preserve_final)
        removed: list[str] = []
        for volume, purpose in (
            (spec["data_volume"], "worker-data"),
            (spec["network"].get("secret_volume"), "worker-secret"),
        ):
            if not isinstance(volume, str) or not volume:
                continue
            try:
                resource = self.docker.inspect_volume(volume)
                self.docker.require_owned(resource, self.installation_id, purpose=purpose)
                self.docker.remove_volume(volume)
                removed.append(volume)
            except DockerNotFound:
                pass
        self.control.vault.revoke(str(spec["bridge_secret_id"]))
        if spec.get("view_secret_id"):
            self.control.vault.revoke(str(spec["view_secret_id"]))
        network = dict(spec["network"])
        network.update({
            "storage_released": True, "secret_volume": None,
            "mcp_status": "retired", "view_status": "retired",
        })
        self.control.update_worker_network(instance_id, network)
        updated = self.control.update_worker_observation(
            instance_id, desired_status="retired", observed_status="retired",
            last_error="", bridge_host=None, bridge_port=None, instance_status="retired",
        )
        return {
            "instance_id": instance_id, "status": updated["observed_status"],
            "removed_volumes": removed, "final_archive": final_archive,
        }

    def checkpoint_match(self, match_id: str, *,
                         slot: str = "control_recovery",
                         operation_id: str | None = None) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._checkpoint_match_locked(match_id, slot=slot, operation_id=operation_id)

    def _checkpoint_match_locked(self, match_id: str, *,
                                 slot: str = "control_recovery",
                                 operation_id: str | None = None) -> dict[str, Any]:
        """Capture one native and AI-memory-consistent recovery boundary."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", slot):
            raise InvalidRecord("invalid_save_slot")
        match = self.control.get_match(match_id)
        if operation_id is not None:
            if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,96}", operation_id):
                raise InvalidRecord("invalid_maintenance_operation_id")
            previous = next((item for item in retained_checkpoints(match.get("metadata", {}))
                             if item.get("maintenance_operation_id") == operation_id), None)
            if previous is not None:
                if previous.get("slot") != slot:
                    raise WorkerManagerError("maintenance_checkpoint_slot_conflict")
                match = self.control.update_match_lifecycle(
                    match_id, match["status"], metadata={"maintenance_operation_in_progress": operation_id})
                return {"ok": True, "match": match, "checkpoint": previous, "already_captured": True}
        if match["status"] != "running":
            raise WorkerManagerError("checkpoint_requires_running_match")
        retained = retained_checkpoints(match.get("metadata", {}))
        native_slot = staging_slot(slot, retained)
        seats = self.control.list_seats(match_id)
        # A browser-managed human host is just as recoverable as an agent:
        # both have an isolated worker and authenticated native bridge. Only a
        # truly external host lacks a worker we can checkpoint safely.
        host_instance = match.get("host_instance_id")
        if not isinstance(host_instance, str) or not host_instance:
            host_index = int(match.get("metadata", {}).get("managed_host_seat_index", 0))
            host_seat = next(
                (item for item in seats if int(item["seat_index"]) == host_index), None,
            )
            host_instance = host_seat.get("instance_id") if host_seat else None
        if not seats or not isinstance(host_instance, str) or not host_instance:
            raise WorkerManagerError("external_human_host_owns_checkpoint")
        host_instance_id = host_instance
        managed_instances = [
            str(seat["instance_id"]) for seat in seats
            if seat.get("instance_id") and
            seat.get("metadata", {}).get("delegation_status") != "active"
        ]
        if host_instance_id not in managed_instances:
            raise WorkerManagerError("checkpoint_waiting_for_quiescence:host_identity_unavailable")
        controller_by_instance = {
            str(seat["instance_id"]): str(seat.get("controller_kind", "agent"))
            for seat in seats if seat.get("instance_id")
        }
        def observe_signature() -> tuple[tuple[str, int, int, str, str], ...]:
            observed: list[tuple[str, int, int, str, str]] = []
            for instance_id in managed_instances:
                envelope = self._native_request(
                    instance_id, "semantic_snapshot", timeout=20.0,
                )
                snapshot = envelope.get("snapshot")
                if not isinstance(snapshot, Mapping):
                    raise WorkerManagerError("checkpoint_snapshot_unavailable")
                protocol = snapshot.get("protocol")
                phase = protocol.get("phase") if isinstance(protocol, Mapping) else None
                if controller_by_instance.get(instance_id) == "human":
                    # Human workers deliberately do not expose an AI decision
                    # protocol, so their semantic phase can be capability_gap
                    # during perfectly ordinary play.  Gate them on the
                    # private human UI state instead: a stable map with no
                    # native menu, submenu, modal, or page open is safe to
                    # serialize without interrupting an in-progress dialog.
                    human_ui = self._native_request(
                        instance_id, "human_ui_state", timeout=8.0,
                    )
                    if human_ui.get("lifecycle") != "game" or any(
                        human_ui.get(field) is True for field in (
                            "native_menu_visible", "modal_open", "native_page_open",
                        )
                    ):
                        raise WorkerManagerError(
                            "checkpoint_waiting_for_human_interaction"
                        )
                    phase = "human_idle"
                elif phase not in {"turn", "wait"}:
                    raise WorkerManagerError(
                        f"checkpoint_waiting_for_quiescence:{phase or 'unknown'}"
                    )
                observed.append((
                    instance_id, int(snapshot.get("turn", -1)),
                    int(snapshot.get("year", -1)), str(phase),
                    str(snapshot.get("revision", "")),
                ))
            if len({(row[1], row[2]) for row in observed}) != 1:
                raise WorkerManagerError("checkpoint_peers_not_synchronized")
            return tuple(observed)

        stable_samples: list[dict[str, Any]] = []
        previous_signature: tuple[tuple[str, int, int, str, str], ...] | None = None
        for sample_index in range(3):
            signature = observe_signature()
            # Every managed peer must agree on the serialized turn/year. A
            # revision may differ by perspective, so compare each exact peer
            # with itself across three packet-pump intervals.
            stable_samples.append({
                "index": sample_index + 1,
                "turn": signature[0][1], "year": signature[0][2],
                "peers": len(signature),
            })
            if previous_signature is not None and signature != previous_signature:
                raise WorkerManagerError("checkpoint_state_changed_during_quiescence")
            previous_signature = signature
            if sample_index < 2:
                time.sleep(0.35)
        paused_harnesses = self._pause_match_harnesses(match_id)
        published = False
        try:
            # Close the final race between the stability samples and Docker's
            # pause. If the agent committed an action in that interval, no
            # checkpoint is advertised and the caller retries at a later safe
            # boundary.
            frozen_signature = observe_signature()
            if frozen_signature != previous_signature:
                raise WorkerManagerError("checkpoint_state_changed_before_ai_freeze")
            native_identity_by_instance: dict[str, dict[str, Any]] = {}
            for instance_id in managed_instances:
                capsule = self._native_request(
                    instance_id, "semantic_identity_state", timeout=20.0,
                    action="export",
                )
                if capsule.get("ok") is not True \
                        or capsule.get("schema") != "smacx.private-vehicle-identity.v1":
                    raise WorkerManagerError(
                        "checkpoint_semantic_identity_export_failed"
                    )
                native_identity_by_instance[instance_id] = {
                    "schema": capsule["schema"],
                    "turn": capsule.get("turn"),
                    "faction_id": capsule.get("faction_id"),
                    "native_validation_hash": capsule.get("native_validation_hash"),
                    "native_validation_fields": capsule.get("native_validation_fields"),
                    "next_semantic_vehicle_handle": capsule.get(
                        "next_semantic_vehicle_handle"
                    ),
                    "semantic_vehicle_handles": list(
                        capsule.get("semantic_vehicle_handles") or []
                    ),
                }
            try:
                validate_peer_capsules(native_identity_by_instance)
            except ValueError as exc:
                self.control.update_match_lifecycle(match_id, "running", metadata={
                    "checkpoint_capture_deferred": {"reason": str(exc), "observed_unix": time.time(),
                        "previous_checkpoint_preserved": True,
                        "peer_differences": {instance: identity_differences(
                            native_identity_by_instance[host_instance_id].get("native_validation_fields"),
                            capsule.get("native_validation_fields"), ignore_perspective=True)
                            for instance, capsule in native_identity_by_instance.items() if instance != host_instance_id}}})
                raise WorkerManagerError(f"checkpoint_peers_not_synchronized:{exc}") from exc
            choices = self._native_request(
                host_instance_id, "semantic_choices", kind="game_management",
                timeout=30.0,
            )
            choice = next(
                (item for item in choices.get("choices", [])
                 if isinstance(item, Mapping) and item.get("command") == "save_game"),
                None,
            )
            if not choice:
                raise WorkerManagerError("native_checkpoint_not_currently_legal")
            choice_binding_id = choices.get("choice_binding_id")
            if not isinstance(choice_binding_id, str) or not choice_binding_id:
                raise WorkerManagerError("native_checkpoint_choice_binding_missing")
            saved = self._native_request(
                host_instance_id, "semantic_command", command="save_game", slot=native_slot,
                match_id=choices.get("match_id"), session_id=choices.get("session_id"),
                expected_revision=choices.get("revision"), choice_binding_id=choice_binding_id,
                timeout=30.0,
            )
            if not saved.get("ok"):
                if saved.get("error", {}).get("code") in {"stale_state", "stale_revision"}:
                    raise WorkerManagerError("checkpoint_state_changed_during_quiescence:save")
                raise WorkerManagerError("native_checkpoint_failed")
            def verify_capture_unchanged():
                for instance_id, capsule in native_identity_by_instance.items():
                    current = self._native_request(instance_id, "semantic_identity_state", timeout=20.0, action="export")
                    if current.get("ok") is not True or current.get("native_validation_hash") != capsule["native_validation_hash"] or current.get("semantic_vehicle_handles") != capsule["semantic_vehicle_handles"]:
                        raise WorkerManagerError("checkpoint_state_changed_during_quiescence:save_or_memory_capture")
            verify_capture_unchanged()
            save_digest = self._checkpoint_save_digest(host_instance_id, native_slot)
            checkpoint_id = _new_id("checkpoint")
            checkpoint = {
                "checkpoint_id": checkpoint_id,
                "slot": slot, "native_save_slot": native_slot,
                "verified": True, "verification": {"status": "save_verified",
                    "meaning": "Native save digest and paired AI capture verified; restore not yet tested."},
                "created_unix": time.time(),
                "host_instance_id": host_instance_id,
                "turn": saved.get("turn"), "year": saved.get("year"),
                "path": saved.get("relative_path") or saved.get("path"),
                "native_save_sha256": save_digest["sha256"],
                "native_save_bytes": save_digest["bytes"],
                "quiescence_samples": stable_samples,
                "frozen_ai_controllers": len(paused_harnesses),
                "managed_peer_count": len(managed_instances),
                # Strictly platform-private derived metadata. This capsule is
                # never journaled, projected, or supplied to a provider.
                "native_semantic_identity": native_identity_by_instance,
                "native_restore_roster": [{
                    "instance_id": seat["instance_id"], "seat_index": seat.get("seat_index"),
                    "faction_id": seat.get("faction_id"), "controller_kind": seat.get("controller_kind"),
                    "delegated": seat.get("metadata", {}).get("delegation_status") == "active",
                } for seat in seats if seat.get("instance_id")],
                "maintenance_operation_id": operation_id,
            }
            journal_checkpoints: list[dict[str, Any]] = []
            world_snapshots: list[dict[str, Any]] = []
            checkpoint_chat_groups = self.store.export_chat_groups(match_id)
            for scope in self.store.scopes_for_match(match_id):
                timeline_id = self.store.active_timeline_id(scope)
                self.journal.append(
                    scope, "chat.groups_snapshot", {
                        "checkpoint_id": checkpoint_id,
                        "groups": checkpoint_chat_groups,
                    }, turn=checkpoint.get("turn"), year=checkpoint.get("year"),
                    timeline_id=timeline_id,
                )
                event = self.journal.append(
                    scope, "checkpoint.native", {
                        "checkpoint_id": checkpoint_id, "slot": slot,
                        "turn": checkpoint.get("turn"), "year": checkpoint.get("year"),
                        "quiescence": "three_sample_verified_plus_ai_freeze",
                        "managed_peer_count": len(managed_instances),
                        "logical_path": checkpoint.get("path"),
                        "native_save_sha256": save_digest["sha256"],
                    },
                    turn=checkpoint.get("turn"), year=checkpoint.get("year"),
                    timeline_id=timeline_id,
                    commit_reason=f"Checkpoint turn {checkpoint.get('turn', '?')}",
                )
                journal_checkpoints.append({
                    "agent_id": scope.agent_id,
                    "perspective_id": scope.perspective_id,
                    "timeline_id": timeline_id,
                    "event_id": event["event_id"],
                    "head_hash": event["event_hash"],
                })
                world_store = WorldStore(self.store)
                projection = world_store.load(scope, timeline_id)
                if projection:
                    world_snapshots.append(world_store.snapshot(
                        scope,
                        WorldIdentity(
                            scope.match_id, scope.perspective_id, timeline_id,
                            str(projection["identity"]["world_epoch"]),
                        ),
                        journal_head_hash=str(event["event_hash"]),
                        journal_sequence=int(event["sequence"]),
                        calculator_versions={"world": CALCULATOR_VERSION},
                        pin_owner=("checkpoint", checkpoint_id),
                    ))
            checkpoint["campaign_journal"] = journal_checkpoints
            checkpoint["world_snapshots"] = world_snapshots
            checkpoint["chat_group_count"] = len(checkpoint_chat_groups)
            checkpoint["ai_memory"] = {
                "schema": "smacx.ai-memory-checkpoint.v1",
                "hermes": self._snapshot_hermes_state(match_id, checkpoint_id),
                "graphiti": "rebuild_from_campaign_journal_head",
                "journal": "fork_from_recorded_head",
            }
            verify_capture_unchanged()
            checkpoint["garbage_collection"] = {
                "status": "pending",
                "obsolete_checkpoint_directories_removed": 0,
            }
            updated = self.control.update_match_lifecycle(
                match_id, "running", metadata={
                    "recovery_checkpoint": checkpoint, "recovery_required": False,
                    "recovery_checkpoint_history": retained,
                    "checkpoint_capture_deferred": None,
                },
            )
            published = True
            checkpoint["generation"] = self.store.complete_checkpoint_generation(
                match_id, checkpoint_id,
            )
            # Publish the new complete checkpoint before reclaiming the old
            # one. A process failure can therefore leave harmless extra bytes,
            # never metadata that points at an archive already deleted.
            removed = self._cleanup_recovery_snapshots(match_id, checkpoint_id)
            checkpoint["garbage_collection"] = {
                "status": "complete",
                "obsolete_checkpoint_directories_removed": removed,
            }
            updated = self.control.update_match_lifecycle(
                match_id, "running", metadata={"recovery_checkpoint": checkpoint,
                    "recovery_checkpoint_history": [x for x in retained_checkpoints(
                        {"recovery_checkpoint": checkpoint, "recovery_checkpoint_history": retained})
                        if x.get("checkpoint_id") != checkpoint_id],
                    **({"maintenance_operation_in_progress": operation_id} if operation_id else {})},
            )
            return {"ok": True, "match": updated, "checkpoint": checkpoint}
        finally:
            try:
                if not published:
                    # A post-save/post-memory consistency rejection must not
                    # accumulate an unreferenced Hermes archive each retry.
                    previous = match.get("metadata", {}).get("recovery_checkpoint") or {}
                    self._cleanup_recovery_snapshots(match_id, str(previous.get("checkpoint_id") or ""))
            finally:
                self._unpause_harnesses(paused_harnesses)

    def quarantine_match(self, match_id: str, *, stop_collectors: bool = False) -> dict[str, Any]:
        """Freeze native execution and collectors while retaining incident RAM.

        This is deliberately not a recovery checkpoint or a resume operation.
        Only an explicit recovery/end operation may release these resources.
        """
        with self._lifecycle_lock:
            paused: list[str] = []
            for spec in self.control.list_worker_specs():
                if str(spec["match_id"]) != match_id:
                    continue
                for name, purpose in (
                    (spec["container_name"], "game-worker"),
                    (spec.get("network", {}).get("mcp_container_name"), "mcp-sidecar"),
                ):
                    if not name:
                        continue
                    try:
                        container = self.docker.inspect_container(str(name))
                        self.docker.require_owned(container, self.installation_id, purpose=purpose)
                    except DockerNotFound:
                        continue
                    state = container.get("State", {})
                    if state.get("Running"):
                        if purpose == "mcp-sidecar" and stop_collectors:
                            # A frozen SQLite writer can retain its lock while
                            # the operator tries to persist containment receipts.
                            # Stop collectors, retaining their durable volumes.
                            if state.get("Paused"):
                                self.docker.unpause_container(str(name))
                            self.docker.stop_container(str(name), timeout=5)
                        else:
                            if not state.get("Paused"):
                                self.docker.pause_container(str(name))
                            paused.append(str(name))
            stopped = self._stop_match_harnesses_for_restore(match_id, reason="incident")
            for scope in self.store.scopes_for_match(match_id):
                AttentionService(self.store, self.journal, scope).cancel_active_sovereign(
                    "native_worker_incident",
                )
            return {"native_and_collectors_frozen": True,
                    "paused_container_count": len(paused), "stopped_harness_count": len(stopped)}

    def _stop_match_harnesses_for_restore(
        self, match_id: str, *, reason: str = "checkpoint_restore",
    ) -> list[str]:
        stopped: list[str] = []
        for run in self.control.list_harness_runs():
            if str(run.get("match_id")) != match_id or run.get("status") not in {
                    "queued", "starting", "running", "restarting"}:
                continue
            container_name = run.get("container_name")
            if isinstance(container_name, str) and container_name:
                try:
                    container = self.docker.inspect_container(container_name)
                    self.docker.require_owned(
                        container, self.installation_id, purpose="harness-run",
                    )
                    if container.get("State", {}).get("Running"):
                        self.docker.stop_container(container_name, timeout=20)
                    self.docker.remove_container(container_name)
                except DockerNotFound:
                    pass
            self.control.update_harness_run(
                str(run["run_id"]), desired_status="stopped", status="stopped",
                exit_code=0, metadata_update={
                    f"stopped_for_{reason}": True,
                    f"stopped_for_{reason}_unix": time.time(),
                },
            )
            stopped.append(str(run["run_id"]))
        return stopped

    def _prepare_memory_restore(self, match_id: str,
                                checkpoint: Mapping[str, Any]) -> dict[str, Any]:
        checkpoint_id = str(checkpoint.get("checkpoint_id") or "")
        native_digest = str(checkpoint.get("native_save_sha256") or "")
        if not re.fullmatch(r"checkpoint-[A-Za-z0-9_-]{8,96}", checkpoint_id) \
                or not re.fullmatch(r"[0-9a-f]{64}", native_digest):
            raise WorkerManagerError("complete_ai_memory_checkpoint_required")
        memory = checkpoint.get("ai_memory")
        if not isinstance(memory, Mapping) or memory.get(
                "schema") != "smacx.ai-memory-checkpoint.v1":
            raise WorkerManagerError("complete_ai_memory_checkpoint_required")
        hermes = memory.get("hermes")
        if not isinstance(hermes, list) or any(not isinstance(item, Mapping) for item in hermes):
            raise WorkerManagerError("invalid_hermes_checkpoint_manifest")
        journal_rows = checkpoint.get("campaign_journal")
        if not isinstance(journal_rows, list):
            raise WorkerManagerError("journal_checkpoint_required")
        by_scope = {
            (str(row.get("agent_id") or ""), str(row.get("perspective_id") or "")): row
            for row in journal_rows if isinstance(row, Mapping)
        }
        scopes = self.store.scopes_for_match(match_id)
        if set(by_scope) != {(scope.agent_id, scope.perspective_id) for scope in scopes}:
            raise WorkerManagerError("journal_checkpoint_scope_mismatch")
        snapshot_rows = checkpoint.get("world_snapshots")
        if not isinstance(snapshot_rows, list):
            raise WorkerManagerError("world_snapshot_checkpoint_required")
        snapshots_by_scope = {
            (str(item.get("agent_id") or ""), str(item.get("perspective_id") or "")): item
            for item in snapshot_rows if isinstance(item, Mapping)
        }

        match_before_restore = self.control.get_match(match_id)
        prior_restore = match_before_restore.get("metadata", {}).get("memory_restore", {})
        prior_retired: dict[tuple[str, str], list[str]] = {}
        if isinstance(prior_restore, Mapping):
            for item in prior_restore.get("retired_graphiti_namespaces", []):
                if not isinstance(item, Mapping):
                    continue
                key = (str(item.get("agent_id") or ""),
                       str(item.get("perspective_id") or ""))
                namespaces = item.get("namespaces")
                if isinstance(namespaces, list):
                    prior_retired[key] = [str(value) for value in namespaces]
        stopped_runs = self._stop_match_harnesses_for_restore(match_id)
        old_namespaces = {
            (scope.agent_id, scope.perspective_id): self.store.graph_namespace(scope)
            for scope in scopes
        }
        generation = int(match_before_restore.get("metadata", {}).get(
            "memory_restore_generation", 0
        )) + 1
        timeline_id = f"timeline-restore-{uuid.uuid4().hex[:24]}"
        forks: list[dict[str, Any]] = []
        verified_world_payloads: dict[tuple[str, str], dict[str, Any]] = {}
        for scope in scopes:
            row = by_scope[(scope.agent_id, scope.perspective_id)]
            parent_timeline = str(row.get("timeline_id") or "")
            head_hash = str(row.get("head_hash") or "")
            if not re.fullmatch(r"[0-9a-f]{64}", head_hash):
                raise WorkerManagerError("invalid_journal_checkpoint_head")
            snapshot_row = snapshots_by_scope.get((scope.agent_id, scope.perspective_id))
            if snapshot_row is not None:
                snapshot_id = str(snapshot_row.get("snapshot_id") or "")
                try:
                    verified_world_payloads[(scope.agent_id, scope.perspective_id)] = \
                        WorldStore(self.store).verify_snapshot(
                            snapshot_id, journal_head_hash=head_hash,
                            journal_sequence=int(snapshot_row.get("journal_sequence") or 0),
                        )
                except (ValueError, WorldStoreError) as exc:
                    raise WorkerManagerError("world_snapshot_checkpoint_mismatch") from exc
                # Adopt still-present pre-pin checkpoints before timeline GC.
                # Missing or mismatched content remains a hard failure above.
                WorldStore(self.store).pin_snapshot(snapshot_id, "checkpoint", checkpoint_id)
            fork = self.journal.fork_timeline(
                scope, timeline_id, native_save_sha256=native_digest,
                from_event_hash=head_hash, parent_timeline_id=parent_timeline,
            )
            forks.append({
                "agent_id": scope.agent_id, "perspective_id": scope.perspective_id,
                "parent_timeline_id": parent_timeline,
                "forked_from_event_hash": head_hash,
                "timeline_id": timeline_id,
                "manifest_head_hash": fork.get("head_hash"),
            })

        restored_group_sets = [
            self.journal.chat_groups(scope, timeline_id=timeline_id)["groups"]
            for scope in scopes
        ]
        canonical_groups = json.dumps(
            restored_group_sets[0] if restored_group_sets else [],
            ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        if any(json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")) != canonical_groups
               for value in restored_group_sets[1:]):
            raise WorkerManagerError("checkpoint_chat_group_projection_mismatch")
        restored_group_count = self.store.replace_chat_groups(
            match_id, restored_group_sets[0] if restored_group_sets else [],
        )

        retired_by_scope: dict[tuple[str, str], list[str]] = {}
        for scope in scopes:
            key = (scope.agent_id, scope.perspective_id)
            retired_by_scope[key] = list(dict.fromkeys([
                *prior_retired.get(key, []), old_namespaces[key],
            ]))
        restored_hermes = self._restore_hermes_state(match_id, hermes)
        activated = self.control.update_match_lifecycle(
            match_id, "parked", metadata={
                "active_memory_timeline": timeline_id,
                "memory_restore_generation": generation,
                "memory_restore": {
                    "checkpoint_id": checkpoint_id, "timeline_id": timeline_id,
                    "generation": generation, "status": "graph_rebuild_queued",
                    "restored_unix": time.time(), "hermes": restored_hermes,
                    "restored_chat_groups": restored_group_count,
                    "journal_forks": forks, "stopped_harness_runs": stopped_runs,
                    "retired_graphiti_namespaces": [
                        {"agent_id": agent_id, "perspective_id": perspective_id,
                         "namespaces": namespaces}
                        for (agent_id, perspective_id), namespaces
                        in sorted(retired_by_scope.items())
                    ],
                },
            },
        )
        rebuilds: list[dict[str, Any]] = []
        for scope in scopes:
            # All world/attention/specialist state is derived from the active
            # journal head. No future-timeline cache, lease, watch, or result
            # may survive the fork.
            world_store = WorldStore(self.store)
            source_row = by_scope[(scope.agent_id, scope.perspective_id)]
            source_head = str(source_row.get("head_hash") or "")
            payload = verified_world_payloads.get((scope.agent_id, scope.perspective_id))
            if payload is not None:
                world_store.restore_projection_from_snapshot(
                    scope, payload, target_timeline_id=timeline_id,
                    journal_head_hash=source_head,
                )
            # Specialist attempts are disposable, but their durable missions
            # and traces remain diagnostic.  Revoke every future-timeline
            # attempt before derived state is discarded so a late child can
            # never publish into restored cognition.
            SpecialistService(
                self.store, world_store, scope, journal=self.journal,
            ).cancel_for_rollback(timeline_id)
            world_store.discard_future(scope, timeline_id)
            old_namespace = old_namespaces[(scope.agent_id, scope.perspective_id)]
            event = self.journal.append(
                scope, "recovery.timeline_activated", {
                    "checkpoint_id": checkpoint_id, "timeline_id": timeline_id,
                    "generation": generation,
                    "retired_graphiti_namespace": old_namespace,
                }, timeline_id=timeline_id,
                turn=(int(checkpoint["turn"]) if checkpoint.get("turn") is not None else None),
                year=(int(checkpoint["year"]) if checkpoint.get("year") is not None else None),
                commit_reason=f"Restore checkpoint generation {generation}",
            )
            restored_projection = world_store.load(scope, timeline_id)
            if restored_projection:
                world_store.snapshot(
                    scope,
                    WorldIdentity(
                        scope.match_id, scope.perspective_id, timeline_id,
                        str(restored_projection["identity"]["world_epoch"]),
                    ),
                    journal_head_hash=str(event["event_hash"]),
                    journal_sequence=int(event["sequence"]),
                    calculator_versions={"world": CALCULATOR_VERSION},
                )
            rebuild = self.control.request_graphiti_rebuild(
                match_id, scope.agent_id, scope.perspective_id,
                retired_namespaces=retired_by_scope[
                    (scope.agent_id, scope.perspective_id)
                ], reason="checkpoint_restore",
            )
            rebuilds.append({**rebuild, "activation_event_id": event["event_id"]})
        return {
            "checkpoint_id": checkpoint_id, "timeline_id": timeline_id,
            "generation": generation, "journal_forks": forks,
            "hermes": restored_hermes, "graphiti_rebuilds": rebuilds,
            "match": activated,
        }

    def _refresh_match_worker_images(self, match_id: str) -> list[dict[str, Any]]:
        """Rebase parked managed seats onto the current immutable worker image."""
        refreshed: list[dict[str, Any]] = []
        prepared_by_source: dict[str, str] = {}
        for seat in self.control.list_seats(match_id):
            instance_id = seat.get("instance_id")
            if not isinstance(instance_id, str) or not instance_id:
                continue
            spec = self.control.get_worker_spec(instance_id)
            source_id = str(spec["game_source_id"])
            image_ref = prepared_by_source.get(source_id)
            if image_ref is None:
                image_ref = self.ensure_prepared_worker_image(source_id)
                prepared_by_source[source_id] = image_ref
            previous = str(spec["image_ref"])
            if previous != image_ref:
                self.control.update_worker_image_ref(instance_id, image_ref)
            refreshed.append({
                "instance_id": instance_id,
                "previous_image_ref": previous,
                "image_ref": image_ref,
                "changed": previous != image_ref,
            })
        return refreshed

    def recover_match(self, match_id: str, *, refresh_runtime: bool = False,
                      operator_pause_incident_id: str | None = None,
                      operation_id: str | None = None) -> dict[str, Any]:
        with self._lifecycle_lock:
            # Check after acquiring the lock: a queued automatic recovery may
            # have observed a failed worker before an operator froze it.
            pauses = [row for row in self.control.list_supervision_incidents(
                match_id=match_id, active_only=True)
                if row.get("incident_kind") == "operator_pause"]
            if pauses and (not operator_pause_incident_id or not any(
                    row.get("incident_id") == operator_pause_incident_id for row in pauses)):
                raise WorkerManagerError("operator_pause_blocks_automatic_recovery")
            if operator_pause_incident_id and not pauses:
                raise WorkerManagerError("active_operator_pause_incident_required")
            match = self.control.get_match(match_id)
            if operation_id is not None:
                if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,96}", operation_id):
                    raise InvalidRecord("invalid_maintenance_operation_id")
                if (match.get("status") == "running"
                        and match.get("metadata", {}).get("last_recovery_operation_id") == operation_id):
                    return {"ok": True, "match": match, "already_recovered": True}
            candidates = retained_checkpoints(match.get("metadata", {}))
            if operation_id is not None:
                candidates = [item for item in candidates if item.get("maintenance_operation_id") == operation_id]
            if not candidates:
                raise WorkerManagerError("verified_recovery_checkpoint_required")
            failures = []
            for checkpoint in candidates:
                try:
                    extra = {"operation_id": operation_id} if operation_id is not None else {}
                    result = self._recover_match_locked(match_id, refresh_runtime=refresh_runtime,
                                                        _checkpoint=checkpoint, **extra)
                except Exception as exc:
                    self.control.update_match_lifecycle(match_id, "error", metadata={"recovery_required": True})
                    # Freeze partial native restores before any fallback. Never
                    # launch collectors with partially imported identity state.
                    quarantine = self.quarantine_match(match_id, stop_collectors=True)
                    failures.append({"checkpoint_id": checkpoint.get("checkpoint_id"), "reason": str(exc)[:1200]})
                    self.control.update_match_lifecycle(match_id, "error", metadata={
                        "recovery_attempts": failures, "incident_quarantine": quarantine,
                        "recovery_required": True})
                    retryable = isinstance(exc, WorkerManagerError) and str(exc).startswith(("checkpoint_semantic_identity_restore_failed:",
                        "native_checkpoint_digest_mismatch", "checkpoint_save_file_missing",
                        "checkpoint-save-digest_failed:", "hermes_checkpoint_integrity_failure"))
                    if not retryable:
                        self._rollback_pending_restore_transition(match_id)
                        raise
                    continue
                checkpoint = dict(checkpoint)
                checkpoint["verification"] = {"status": "restore_tested", "restored_unix": time.time(),
                    "managed_seats": len(result.get("native_semantic_identity_restore", [])),
                    "runtime_image": self.worker_image}
                result["match"] = self.control.update_match_lifecycle(match_id, "running", metadata={
                    "recovery_checkpoint": checkpoint,
                    "recovery_checkpoint_history": [x for x in candidates if x.get("checkpoint_id") != checkpoint.get("checkpoint_id")],
                    "recovery_attempts": failures})
                return result
            self._rollback_pending_restore_transition(match_id)
            raise WorkerManagerError("all_retained_checkpoints_failed:" + json.dumps(failures, separators=(",", ":")))

    def _recover_match_locked(self, match_id: str, *, refresh_runtime: bool = False,
                              _checkpoint: Mapping[str, Any] | None = None,
                              operation_id: str | None = None) -> dict[str, Any]:
        """Resume a managed match only from its last bridge-verified checkpoint."""
        match = self.control.get_match(match_id)
        checkpoint = _checkpoint if _checkpoint is not None else match.get("metadata", {}).get("recovery_checkpoint")
        if not isinstance(checkpoint, Mapping) or checkpoint.get("verified") is not True:
            raise WorkerManagerError("verified_recovery_checkpoint_required")
        logical_slot = str(checkpoint.get("slot") or "")
        slot = str(checkpoint.get("native_save_slot") or logical_slot)
        if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value)
                   for value in (logical_slot, slot)):
            raise WorkerManagerError("invalid_recovery_checkpoint")
        seats = self.control.list_seats(match_id)
        host_index = int(match.get("metadata", {}).get("managed_host_seat_index", 0))
        host_seat = next(
            (item for item in seats if int(item["seat_index"]) == host_index), None,
        )
        if not seats or host_seat is None or not host_seat.get("instance_id"):
            raise WorkerManagerError("external_human_host_recovery_required")
        returning_humans = self._checkpoint_restore_identity_plan(checkpoint, seats)
        self._stop_match_harnesses_for_restore(match_id)
        self.park_match(match_id)
        # Verify the actual file before forking journals or restoring Hermes.
        # A well-formed recorded digest alone cannot bind AI memory to bytes
        # that may have been replaced since the checkpoint was published.
        save_digest = self._materialize_checkpoint_save(match_id, checkpoint, str(host_seat["instance_id"]))
        if save_digest.get("sha256") != checkpoint.get("native_save_sha256") \
                or save_digest.get("bytes") != checkpoint.get("native_save_bytes"):
            raise WorkerManagerError("native_checkpoint_digest_mismatch")
        memory_restore = self._prepare_memory_restore(match_id, checkpoint)
        # Parked seats retain an immutable prepared-image reference. Reconcile
        # it on every verified restore so an ordinary Resume after deployment
        # cannot launch an old engine against the new doctrine contract. With
        # an unchanged base this is only a cached content-addressed lookup.
        runtime_refresh = self._refresh_match_worker_images(match_id)
        if match["mode"] == "lan":
            # A fresh typed/custom lobby records the descriptive profile as
            # `custom`, but a recovery loads an already-serialized native save
            # and therefore must not reapply map settings. start_lan_match
            # still requires one supported bootstrap profile for its menu-free
            # recovery path; use the neutral small profile when the recorded
            # fresh-game label is not one of those bootstrap profiles.
            recorded_profile = str(match.get("metadata", {}).get(
                "lan_profile", "small_easy"
            ))
            recovery_profile = (
                recorded_profile if recorded_profile in LAN_PROFILES else "small_easy"
            )
            result = self.start_lan_match(
                match_id,
                session_name=str(match.get("metadata", {}).get(
                    "lan_session_name", "SMACX Managed LAN"
                )),
                profile=recovery_profile,
                resume_slot=slot, _defer_ready=True,
            )
        elif match["mode"] == "singleplayer":
            instance_id = str(host_seat.get("instance_id") or "")
            if not instance_id:
                raise WorkerManagerError("managed_solo_worker_missing")
            spec = self.control.get_worker_spec(instance_id)
            autostart = dict(spec["autostart"])
            autostart["enabled"] = False
            autostart["startup_save"] = slot
            self.control.update_worker_autostart(instance_id, autostart)
            started = self.start_worker(instance_id, _defer_ready=True)
            loaded = self._wait_native(
                instance_id, "semantic_snapshot",
                lambda value: value.get("ok") is True
                and isinstance(value.get("snapshot"), Mapping)
                and value["snapshot"].get("turn") is not None,
                timeout=120.0, context="solo_recovery",
            )
            running = self.control.update_match_lifecycle(
                match_id, "starting", host_instance_id=instance_id,
                metadata={"recovery_required": True, "last_recovered_unix": time.time(),
                          "last_recovered_slot": logical_slot},
            )
            result = {"ok": True, "match": running, "worker": started,
                      "loaded_checkpoint": loaded}
        else:
            raise WorkerManagerError("unsupported_match_recovery_mode")
        identity_capsules = checkpoint.get("native_semantic_identity")
        if not isinstance(identity_capsules, Mapping):
            raise WorkerManagerError("checkpoint_semantic_identity_missing")
        restored_identity: list[dict[str, Any]] = []
        for seat in seats:
            instance_id = seat.get("instance_id")
            if not isinstance(instance_id, str) or not instance_id:
                continue
            if seat.get("metadata", {}).get("delegation_status") == "active":
                continue
            capsule = identity_capsules.get(instance_id)
            if instance_id in returning_humans:
                # A delegated human had no native peer at capture. Its new
                # lifetime has no AI handle history to preserve. Admit only the
                # saved faction and exact shared native state, then retain the
                # fresh native handles. Never apply this path to an AI seat.
                actual = self._native_request(instance_id, "semantic_identity_state", timeout=20.0, action="export")
                expected_faction = returning_humans[instance_id]["faction_id"]
                source_capsule = identity_capsules.get(checkpoint.get("host_instance_id"))
                try:
                    if (actual.get("ok") is not True
                            or actual.get("schema") != "smacx.private-vehicle-identity.v1"
                            or actual.get("faction_id") != expected_faction
                            or not isinstance(source_capsule, Mapping)):
                        raise ValueError("returning_human_faction_or_identity_missing")
                    validate_peer_capsules({"checkpoint": source_capsule, "returning_human": actual})
                except ValueError as exc:
                    raise WorkerManagerError(f"checkpoint_returning_human_identity_invalid:{instance_id}:{exc}") from exc
                restored_identity.append({"instance_id": instance_id,
                    "handle_count": len(actual.get("semantic_vehicle_handles", [])),
                    "initialized_from_restored_native_state": True})
                continue
            if not isinstance(capsule, Mapping):
                raise WorkerManagerError(
                    f"checkpoint_semantic_identity_missing_for_instance:{instance_id}"
                )
            response = self._native_request(
                instance_id, "semantic_identity_state", timeout=20.0,
                action="import", **dict(capsule),
            )
            if response.get("ok") is not True or response.get("restored") is not True:
                actual = self._native_request(instance_id, "semantic_identity_state", timeout=20.0, action="export")
                expected_fields = capsule.get("native_validation_fields")
                actual_fields = actual.get("native_validation_fields")
                differences = identity_differences(expected_fields, actual_fields)
                diagnostic = {"instance_id": instance_id,
                    "checkpoint_id": checkpoint.get("checkpoint_id"),
                    "expected_hash": capsule.get("native_validation_hash"),
                    "actual_hash": actual.get("native_validation_hash"),
                    "differences": differences, "field_evidence_available": isinstance(expected_fields, list)}
                # Control metadata is operator-only, never journal/provider context.
                self.control.update_match_lifecycle(match_id, "error", metadata={"recovery_identity_diagnostic": diagnostic})
                detail = json.dumps(response, separators=(",", ":"))[:1000]
                raise WorkerManagerError(
                    f"checkpoint_semantic_identity_restore_failed:{instance_id}:{detail}"
                )
            restored_identity.append({
                "instance_id": instance_id,
                "handle_count": response.get("handle_count"),
            })
        # A collector publishes durable observations immediately on startup.
        # Keep every sidecar absent until ALL native identity capsules have
        # been restored; otherwise temporary handles become false deaths/births.
        restored_mcp = []
        for seat in seats:
            instance_id = seat.get("instance_id")
            if not isinstance(instance_id, str) or not instance_id:
                continue
            if seat.get("metadata", {}).get("delegation_status") == "active":
                continue
            spec = self.control.get_worker_spec(instance_id)
            if self.control_data_volume and spec["network"].get("controller_kind", "agent") == "agent":
                endpoint = self.start_mcp_sidecar(instance_id)
                restored_mcp.append(endpoint)
                if result.get("worker", {}).get("instance_id") == instance_id:
                    result["worker"]["mcp"] = endpoint
        result["restored_mcp_endpoints"] = restored_mcp
        result["match"] = self.control.update_match_lifecycle(
            match_id, "running", metadata={"recovery_required": False,
                                           "incident_quarantine": {},
                                           "pending_roster_transition": None,
                                           "pending_host_transition": None,
                                           "last_recovery_operation_id": operation_id,
                                           "last_recovery_checkpoint_id": checkpoint.get("checkpoint_id"),
                                           "maintenance_operation_in_progress": None,
                                           "last_recovered_unix": time.time(),
                                           "last_recovered_slot": logical_slot},
        )
        if refresh_runtime or any(item.get("changed") for item in runtime_refresh):
            result["runtime_refresh"] = runtime_refresh
        result["memory_restore"] = memory_restore
        result["native_semantic_identity_restore"] = restored_identity
        # A standalone clean-yield incident has no capability-gap ID to pass
        # to retry-after-update. Clear only this condition after normal
        # verified native/AI recovery and collector startup have all succeeded.
        result["recovered_incidents"] = self.control.recover_supervision_incidents(
            match_id, kinds=("harness_clean_yield_no_progress",),
        )
        return result

    def retry_match_after_update(self, match_id: str, incident_id: str) -> dict[str, Any]:
        """Recover a capability or clean-yield stopped match using current images.

        The active incident remains latched throughout checkpoint restoration.
        It is marked recovered only after every managed native seat has
        restarted successfully from the verified save.  A failed attempt is
        therefore visible and safe to retry rather than silently resuming an
        autonomous caller against a partially restored match.
        """
        with self._lifecycle_lock:
            return self._retry_match_after_update_locked(match_id, incident_id)

    def _retry_match_after_update_locked(
        self, match_id: str, incident_id: str,
    ) -> dict[str, Any]:
        incident = self.control.get_supervision_incident(incident_id)
        if incident["match_id"] != match_id:
            raise WorkerManagerError("incident_match_mismatch")
        incident_kind = str(incident["incident_kind"])
        if (not incident_kind.startswith("capability_gap:")
                and incident_kind not in {
                    "harness_clean_yield_no_progress", "operator_pause",
                }):
            raise WorkerManagerError("capability_incident_required")
        if incident["status"] not in {"open", "operator_required"}:
            match = self.control.get_match(match_id)
            if incident["status"] == "recovered" and match["status"] == "running":
                return {
                    "ok": True, "match": match, "already_recovered": True,
                    "recovered_incidents": [incident], "runtime_refresh": [],
                }
            raise WorkerManagerError("active_capability_incident_required")
        if incident_kind == "operator_pause":
            active = self.control.list_supervision_incidents(
                match_id=match_id, active_only=True,
            )
            if any(row["incident_kind"] != "operator_pause" for row in active):
                raise WorkerManagerError("unresolved_incident_blocks_operator_resume")
        recovered = self.recover_match(
            match_id, refresh_runtime=True,
            operator_pause_incident_id=(incident_id
                                        if incident_kind == "operator_pause" else None),
        )
        incidents = self.control.recover_supervision_incidents(
            match_id,
            kinds=(incident_kind, "harness_clean_yield_no_progress"),
        )
        recovered.update({
            "incident_id": incident_id,
            "recovered_incidents": incidents,
            "operator_attention_cleared": True,
        })
        return recovered

    def start_mcp_sidecar(self, instance_id: str, *, timeout: float = 90.0) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._start_mcp_sidecar_locked(instance_id, timeout=timeout)

    def _start_mcp_sidecar_locked(self, instance_id: str, *, timeout: float = 90.0) -> dict[str, Any]:
        if not self.control_data_volume:
            raise WorkerManagerError("managed_mcp_not_configured")
        spec = self.control.get_worker_spec(instance_id)
        if spec["observed_status"] != "running":
            raise WorkerManagerError("game_worker_not_running")
        game = self.docker.inspect_container(spec["container_name"])
        self.docker.require_owned(game, self.installation_id, purpose="game-worker")
        if not game.get("State", {}).get("Running"):
            raise WorkerManagerError("game_worker_not_running")
        session_id = str(
            game.get("Config", {}).get("Labels", {}).get("io.smacx.session") or ""
        )
        if not session_id:
            raise WorkerManagerError("game_worker_session_identity_unavailable")
        self.docker.inspect_image(self.mcp_image)
        self.docker.inspect_volume(self.control_data_volume)
        for volume_name, purpose in (
            (spec["data_volume"], "worker-data"),
            (spec["network"]["secret_volume"], "worker-secret"),
        ):
            resource = self.docker.inspect_volume(volume_name)
            self.docker.require_owned(resource, self.installation_id, purpose=purpose)

        container_name = self._name("mcp", instance_id)
        try:
            old = self.docker.inspect_container(container_name)
            self.docker.require_owned(old, self.installation_id, purpose="mcp-sidecar")
            if old.get("State", {}).get("Running"):
                binding = old.get("NetworkSettings", {}).get("Ports", {}).get("47815/tcp")
                host_port = int(binding[0]["HostPort"]) if isinstance(binding, list) and binding else None
                health = old.get("State", {}).get("Health", {}).get("Status")
                if host_port and health == "healthy":
                    network = dict(spec["network"])
                    network.update({
                        "mcp_container_name": container_name,
                        "mcp_status": "running",
                        "mcp_host_port": host_port,
                        "mcp_url": f"http://127.0.0.1:{host_port}/mcp",
                    })
                    self.control.update_worker_network(instance_id, network)
                    return {
                        "ok": True, "status": "running", "container_name": container_name,
                        "host_port": host_port, "url": network["mcp_url"],
                    }
                self.docker.stop_container(container_name, timeout=10)
            self.docker.remove_container(container_name)
        except DockerNotFound:
            pass

        bridge_host = spec["container_name"]
        if not self.network_name:
            networks = game.get("NetworkSettings", {}).get("Networks", {})
            addresses = [
                value.get("IPAddress") for value in networks.values()
                if isinstance(value, Mapping) and value.get("IPAddress")
            ] if isinstance(networks, Mapping) else []
            if not addresses:
                raise WorkerManagerError("game_worker_network_address_unavailable")
            bridge_host = str(addresses[0])
        labels = self._labels(
            "mcp-sidecar", **{
                "io.smacx.instance": instance_id,
                "io.smacx.match": spec["match_id"],
            },
        )
        active_timeline = self.store.active_timeline_id(MemoryScope(
            str(spec["match_id"]), str(spec["agent_id"]), str(spec["perspective_id"]),
        ))
        config = {
            "Image": self.mcp_image,
            "Entrypoint": ["/usr/bin/tini", "--", "/usr/local/bin/smacx-mcp"],
            "Cmd": [],
            "Env": [
                "HOME=/tmp",
                "SMACX_MANAGED_ATTACHED=1",
                "SMACX_DIAGNOSTICS_ENABLED=1",
                "SMACX_DIAGNOSTICS_ROOT=/var/lib/smacx/gameplay-diagnostics",
                f"SMACX_BRIDGE_HOST={bridge_host}",
                "SMACX_BRIDGE_PORT=47814",
                "SMACX_AGENT_TOKEN_FILE=/run/secrets/bridge-token",
                "SMACX_MCP_HOST=0.0.0.0",
                "SMACX_MCP_PORT=47815",
                "SMACX_DB_PATH=/var/lib/smacx/smacx.sqlite3",
                "SMACX_RUNTIME_ROOT=/worker-state",
                "SMACX_GAME_PATH=/worker-state/game",
                "SMACX_LEGACY_KNOWLEDGE_ROOT=/worker-state/legacy-knowledge",
                f"SMACX_REFERENCE_URL={os.environ.get('SMACX_REFERENCE_URL', 'http://knowledge-service:8090')}",
                f"SMACX_GRAPHITI_RECALL_URL={os.environ.get('SMACX_GRAPHITI_RECALL_URL', 'http://graphiti-projector:8091')}",
                "SMACX_CAPABILITY_GAP_LOG=/var/lib/smacx/capability-gaps.jsonl",
                f"SMACX_AGENT_MATCH_ID={spec['match_id']}",
                f"SMACX_AGENT_SESSION_ID={session_id}",
                f"SMACX_AGENT_ID={spec['agent_id']}",
                f"SMACX_PERSPECTIVE_ID={spec['perspective_id']}",
                f"SMACX_GAME_SOURCE_ID={spec['game_source_id']}",
                f"SMACX_TIMELINE_ID={active_timeline}",
            ],
            "Tty": True,
            "Labels": labels,
            "ExposedPorts": {"47815/tcp": {}, "47816/tcp": {}},
            "Healthcheck": {
                "Test": [
                    "CMD", "python3", "-c",
                    "import socket;s=socket.create_connection(('127.0.0.1',47815),2);s.close()",
                ],
                "Interval": 2_000_000_000,
                "Timeout": 3_000_000_000,
                # MCP opens only after initial active-world reconciliation.
                # Keep cold-start grace within the existing 90-second sidecar
                # startup budget; native/UI probe limits are unchanged.
                "StartPeriod": 60_000_000_000,
                "Retries": 10,
            },
            "HostConfig": {
                "NetworkMode": self.network_name or "bridge",
                "ReadonlyRootfs": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "Tmpfs": {
                    "/tmp": "rw,nosuid,nodev,size=128m,mode=1777",
                    "/run": "rw,nosuid,nodev,size=16m,mode=0755",
                },
                "PortBindings": {"47815/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]},
                "Mounts": [
                    {"Type": "volume", "Source": self.control_data_volume,
                     "Target": "/var/lib/smacx"},
                    {"Type": "volume", "Source": spec["data_volume"],
                     "Target": "/worker-state"},
                    {"Type": "volume", "Source": spec["network"]["secret_volume"],
                     "Target": "/run/secrets", "ReadOnly": True},
                ],
            },
        }
        identifier: str | None = None
        try:
            identifier = self.docker.create_container(container_name, config)
            self.docker.start_container(identifier)
            deadline = time.monotonic() + min(max(float(timeout), 15.0), 180.0)
            inspected: dict[str, Any] = {}
            while time.monotonic() < deadline:
                inspected = self.docker.inspect_container(identifier)
                state = inspected.get("State", {})
                health = state.get("Health", {}).get("Status")
                if health == "healthy":
                    break
                if not state.get("Running") or health == "unhealthy":
                    raise WorkerManagerError("mcp_sidecar_failed_healthcheck")
                time.sleep(0.5)
            else:
                raise WorkerManagerError("mcp_sidecar_health_timeout")
            binding = inspected.get("NetworkSettings", {}).get("Ports", {}).get("47815/tcp")
            host_port = int(binding[0]["HostPort"]) if isinstance(binding, list) and binding else None
            if not host_port:
                raise WorkerManagerError("mcp_sidecar_port_unavailable")
            network = dict(spec["network"])
            network.update({
                "mcp_container_name": container_name,
                "mcp_status": "running",
                "mcp_host_port": host_port,
                "mcp_url": f"http://127.0.0.1:{host_port}/mcp",
            })
            self.control.update_worker_network(instance_id, network)
            return {
                "ok": True, "status": "running", "container_name": container_name,
                "host_port": host_port, "url": network["mcp_url"],
            }
        except Exception as error:
            failure = self._capture_startup_failure(identifier, error) if identifier else {
                'schema': 'smacx.startup-failure.v1', 'captured_unix': time.time(),
                'reason': type(error).__name__, 'capture_complete': False,
                'capture_errors': [{'part': 'container', 'error': 'not_created'}]}
            # Persist before destructive cleanup. This is diagnostic metadata,
            # not journal authority or a recovery checkpoint.
            network = dict(spec['network'])
            network['mcp_startup_failure'] = failure
            try:
                self.control.update_worker_network(instance_id, network)
            except Exception as persistence_error:
                failure['capture_complete'] = False
                failure['capture_errors'].append({'part': 'persistence', 'error': type(persistence_error).__name__})
            from smacx_diagnostics import record
            record('mcp_startup_failed', failure, actor='control-worker',
                   match_id=spec['match_id'], correlation={'instance_id': instance_id})
            if identifier:
                try:
                    self._cleanup_container(identifier, "mcp-sidecar")
                except Exception:
                    pass
            network.update({
                "mcp_container_name": container_name,
                "mcp_status": "error",
                "mcp_host_port": None,
                "mcp_url": None,
            })
            self.control.update_worker_network(instance_id, network)
            raise

    def stop_mcp_sidecar(self, instance_id: str) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._stop_mcp_sidecar_locked(instance_id)

    def _stop_mcp_sidecar_locked(self, instance_id: str) -> dict[str, Any]:
        spec = self.control.get_worker_spec(instance_id)
        container_name = str(spec["network"].get("mcp_container_name") or self._name("mcp", instance_id))
        try:
            self._cleanup_container(container_name, "mcp-sidecar")
        except DockerNotFound:
            pass
        network = dict(spec["network"])
        network.update({
            "mcp_container_name": container_name,
            "mcp_status": "stopped",
            "mcp_host_port": None,
            "mcp_url": None,
        })
        self.control.update_worker_network(instance_id, network)
        return {"ok": True, "instance_id": instance_id, "status": "stopped"}

    def worker_status(self, instance_id: str) -> dict[str, Any]:
        spec = self.control.get_worker_spec(instance_id)
        try:
            container = self.docker.inspect_container(spec["container_name"])
            self.docker.require_owned(container, self.installation_id, purpose="game-worker")
        except DockerNotFound:
            container = {}
        state = container.get("State", {})
        result = {
            "ok": True, "instance_id": instance_id, "container_present": bool(container),
            "image_id": container.get("Image"), "image_ref": spec.get("image_ref"),
            "running": bool(state.get("Running")),
            "paused": bool(state.get("Paused")),
            "health": state.get("Health", {}).get("Status"),
            "exit_code": state.get("ExitCode"),
            "session_id": container.get("Config", {}).get("Labels", {}).get("io.smacx.session"),
            "spectator": {
                "enabled": bool(spec["network"].get("view_enabled")),
                "status": spec["network"].get("view_status") or "disabled",
                "host_port": spec["network"].get("view_host_port"),
                "path": spec["network"].get("view_path"),
                "mode": spec["network"].get("view_mode") or "view-only",
                "resolution_profile": spec["network"].get("resolution_profile") or "1280x800",
                "bitrate_kbps": spec["network"].get("stream_bitrate_kbps") or 3500,
                "encoder": "h264enc",
            },
        }
        mcp_name = spec["network"].get("mcp_container_name")
        if mcp_name:
            try:
                sidecar = self.docker.inspect_container(str(mcp_name))
                self.docker.require_owned(sidecar, self.installation_id, purpose="mcp-sidecar")
                result["mcp"] = {
                    "container_present": True,
                    "running": bool(sidecar.get("State", {}).get("Running")),
                    "paused": bool(sidecar.get("State", {}).get("Paused")),
                    "health": sidecar.get("State", {}).get("Health", {}).get("Status"),
                    "url": spec["network"].get("mcp_url"),
                }
            except DockerNotFound:
                result["mcp"] = {"container_present": False, "running": False}
        return result

    def semantic_progress(self, instance_id: str) -> dict[str, Any]:
        """Return a compact supervisor-only marker for autonomous progress."""
        worker = self.worker_status(instance_id)
        if not worker.get("running") or worker.get("paused") or worker.get("health") != "healthy":
            return {
                "available": False,
                "reason": "worker_not_healthy",
                "session_id": worker.get("session_id"),
            }
        try:
            result = self._native_request(instance_id, "semantic_snapshot")
        except WorkerManagerError as exc:
            return {"available": False, "reason": str(exc)[:240]}
        snapshot = result.get("snapshot")
        if not result.get("ok") or not isinstance(snapshot, Mapping):
            return {"available": False, "reason": "semantic_snapshot_unavailable"}
        protocol = snapshot.get("protocol") \
            if isinstance(snapshot.get("protocol"), Mapping) else {}
        outcome = snapshot.get("outcome") \
            if isinstance(snapshot.get("outcome"), Mapping) else {}
        # The mandatory briefing acknowledgement unlocks native actions but
        # does not mutate the native snapshot. Credit only its durable,
        # exact-session transition, never reads or repeated acknowledgements.
        acknowledgement = None
        session = self.store.get_session(str(snapshot.get("session_id") or ""))
        if session and session.get("instance_id") == instance_id and session.get("match_id") == snapshot.get("match_id"):
            with self.store.transaction() as connection:
                row = connection.execute(
                    "SELECT briefing_hash FROM match_briefing_acknowledgements "
                    "WHERE match_id=? AND agent_id=? AND perspective_id=? AND session_id=? "
                    "ORDER BY acknowledged_unix DESC, briefing_hash DESC LIMIT 1",
                    (session["match_id"], session["agent_id"], session["perspective_id"], session["session_id"]),
                ).fetchone()
            acknowledgement = row["briefing_hash"] if row else None
        native_fingerprint = _semantic_progress_fingerprint(snapshot)
        progress_fingerprint = hashlib.sha256(json.dumps(
            {"native": native_fingerprint, "briefing_acknowledgement": acknowledgement},
            sort_keys=True, separators=(",", ":"),
        ).encode()).hexdigest()
        return {
            "available": True,
            "match_id": snapshot.get("match_id"),
            "session_id": snapshot.get("session_id"),
            "revision": snapshot.get("revision"),
            "turn": snapshot.get("turn"),
            "year": snapshot.get("year"),
            "phase": protocol.get("phase"),
            "interaction_kind": snapshot.get("interaction", {}).get("kind"),
            "current_faction_id": snapshot.get("interaction", {}).get("engine_state", {}).get("current_faction_id"),
            "faction_id": snapshot.get("faction", {}).get("id"),
            "game_completed": outcome.get("game_completed") is True,
            "final_score_completed": outcome.get("final_score_completed") is True,
            "native_fingerprint": native_fingerprint,
            "briefing_acknowledgement": acknowledgement,
            "meaningful_fingerprint": progress_fingerprint,
        }

    def spectator_access(
        self, instance_id: str, *, interactive: bool = False,
        compatibility: bool = False,
    ) -> dict[str, Any]:
        """Return one short-lived caller's upstream stream credential."""
        spec = self.control.get_worker_spec(instance_id)
        if not spec["network"].get("view_enabled") or not spec.get("view_secret_id"):
            raise WorkerManagerError("spectator_not_enabled")
        status = self.worker_status(instance_id)
        port = spec["network"].get("view_host_port")
        if not status.get("running") or status.get("health") != "healthy" \
                or not isinstance(port, int):
            raise WorkerManagerError("spectator_not_running")
        credentials = json.loads(self.control.vault.read(
            str(spec["view_secret_id"]),
            purpose=f"worker.{instance_id}.view_passwords",
        ))
        requested_mode = str(spec["network"].get("view_mode") or "view-only")
        if interactive and requested_mode != "interactive":
            raise WorkerManagerError("interactive_stream_not_available")
        return {
            "ok": True,
            "instance_id": instance_id,
            "mode": requested_mode,
            "host_port": port,
            "path": str(spec["network"].get("view_path") or "/vnc.html"),
            "access_mode": "interactive" if interactive else "view-only",
            "password": credentials["control"] if interactive else credentials["viewer"],
            "container_name": spec["container_name"],
            "internal_port": 6081 if compatibility else 6080,
            "internal_base_url": (
                f"http://{spec['container_name']}:{6081 if compatibility else 6080}"
            ),
            "compatibility": compatibility,
        }

    def compact_worker_state(self, instance_id: str, *, completed: bool = False) -> dict[str, Any]:
        """Prune and zstd-compress a stopped seat's durable native saves."""
        if not hasattr(self.docker, "commit_container"):
            return {"ok": True, "skipped": "legacy_docker_test_double",
                    "final_preserved": False}
        spec = self.control.get_worker_spec(instance_id)
        volume = self.docker.inspect_volume(spec["data_volume"])
        self.docker.require_owned(volume, self.installation_id, purpose="worker-data")
        policy = self.control.storage_policy()
        name = self._name("compact", f"{instance_id}-{uuid.uuid4().hex}")
        mounts = [{"Type": "volume", "Source": spec["data_volume"], "Target": "/state"}]
        preserve_final = completed and bool(self.control_data_volume)
        if preserve_final:
            self.docker.inspect_volume(str(self.control_data_volume))
            mounts.append({"Type": "volume", "Source": self.control_data_volume,
                           "Target": "/control"})
        identifier = self.docker.create_container(name, {
            "Image": self.worker_image,
            "Entrypoint": ["python3", "/opt/smacx/compact_saves.py"],
            "Cmd": [], "Tty": True,
            "Env": [
                f"SMACX_MATCH_ID={spec['match_id']}", f"SMACX_INSTANCE_ID={instance_id}",
                f"SMACX_RECENT_SAVES={policy['recent_checkpoints']}",
                f"SMACX_MILESTONE_INTERVAL={policy['milestone_interval']}",
                "SMACX_RETAIN_FULL_HISTORY=" + ("1" if policy["retain_full_turn_history"] else "0"),
                "SMACX_COMPLETED_MATCH=" + ("1" if preserve_final else "0"),
            ],
            "Labels": self._labels("worker-state-compactor", **{
                "io.smacx.instance": instance_id, "io.smacx.match": str(spec["match_id"]),
            }),
            "HostConfig": {
                "NetworkMode": "none", "ReadonlyRootfs": True, "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "Tmpfs": {"/tmp": "rw,nosuid,nodev,size=64m,mode=1777"}, "Mounts": mounts,
            },
        })
        try:
            self.docker.start_container(identifier)
            stopped = self.docker.wait_container(identifier, timeout=180.0)
            logs = _clean_log(self.docker.container_logs(identifier, tail=40))
            if int(stopped.get("State", {}).get("ExitCode", -1)):
                raise WorkerManagerError(f"worker_state_compaction_failed:{logs[-1800:]}")
            result = self._last_json(logs)
            if result.get("ok") is not True:
                raise WorkerManagerError("worker_state_compaction_invalid_result")
            result["final_preserved"] = preserve_final
            harness_checkpoints = [
                {
                    "run_id": run.get("run_id"),
                    "harness_profile_id": run.get("harness_profile_id"),
                    "external_session_id": run.get("external_session_id"),
                    "native_session_id": run.get("native_session_id"),
                    "status": run.get("status"),
                }
                for run in self.control.list_harness_runs()
                if str(run.get("match_id")) == str(spec["match_id"])
            ]
            for scope in self.store.scopes_for_match(str(spec["match_id"])):
                try:
                    self.journal.append(
                        scope, "checkpoint.archive", {
                            "instance_id": instance_id,
                            "compression": result.get("compression"),
                            "recent_limit": result.get("recent_limit"),
                            "milestone_interval": result.get("milestone_interval"),
                            "retain_full_turn_history": result.get("retain_full_turn_history"),
                            "removed": result.get("removed"),
                            "saves": result.get("saves", []),
                            "final": result.get("final"),
                            "harness_checkpoints": harness_checkpoints,
                        }, commit_reason=("Finalize checkpoint archive" if completed
                                          else "Park checkpoint archive"),
                    )
                except JournalError as exc:
                    result.setdefault("journal_warnings", []).append(str(exc))
            return result
        finally:
            self._cleanup_container(identifier, "worker-state-compactor")

    def park_worker(self, instance_id: str) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._park_worker_locked(instance_id)

    def _park_worker_locked(self, instance_id: str) -> dict[str, Any]:
        spec = self.control.get_worker_spec(instance_id)
        self.stop_mcp_sidecar(instance_id)
        spec = self.control.get_worker_spec(instance_id)
        try:
            container = self.docker.inspect_container(spec["container_name"])
            self.docker.require_owned(container, self.installation_id, purpose="game-worker")
            if container.get("State", {}).get("Running"):
                self.docker.stop_container(spec["container_name"], timeout=20)
            self.docker.remove_container(spec["container_name"])
        except DockerNotFound:
            pass
        archive = self.compact_worker_state(instance_id)
        with self.store.transaction() as connection:
            session = connection.execute(
                "SELECT session_id FROM sessions WHERE instance_id=? AND status='running' "
                "ORDER BY started_unix DESC LIMIT 1", (instance_id,),
            ).fetchone()
        if session:
            self.store.close_session(str(session["session_id"]), status="parked")
        network = dict(spec["network"])
        if network.get("view_enabled"):
            network.update({
                "view_status": "parked",
                "view_host_port": None,
            })
            self.control.update_worker_network(instance_id, network)
        updated = self.control.update_worker_observation(
            instance_id, desired_status="parked", observed_status="parked", last_error="",
            bridge_host=None, bridge_port=None, instance_status="available",
        )
        return {"ok": True, "instance_id": instance_id, "status": updated["observed_status"],
                "save_archive": archive}
