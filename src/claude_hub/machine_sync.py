"""Local-first encrypted cross-machine synchronization (macOS, Windows, Linux).

Architecture:
  * Each machine writes ONLY to its own immutable append-only encrypted delta files under
    ``<sync_root>/peers/<machine_id>/seg-<seq>-<hlc>.enc`` and ``heartbeat.enc``.
  * Because no two machines ever modify the same file, cloud-synced folders (Syncthing,
    iCloud Drive, OneDrive, Dropbox, Google Drive, NAS) and private Git repositories
    synchronize with zero file-level merge conflicts.
  * Authenticated encryption uses AES-256-GCM (``cryptography``) with a 256-bit key stored
    strictly locally at ``~/.claude-shared/local/sync.key`` (0600, never synced) or derived
    via scrypt from a user passphrase.
  * Strict credential & machine-local firewall blocks OAuth tokens, refresh tokens, API
    keys, router secrets, PIDs, sockets, and local config paths on BOTH export and import.
  * Deterministic merge: component-wise MAX CRDT on hashed message IDs (zero double-count),
    set-union on unique ``op_id`` for events/switches/quota samples, HLC LWW for metadata
    and preferences, bounded future-skew clamping for quota observations, and short-TTL
    machine-tagged leases for cross-machine reservation visibility.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import platform
import re
import secrets
import socket
import subprocess
import time
from typing import Any

from .compat import secure_chmod
from .config import load_registry, save_registry
from .errors import SyncCryptoError, SyncError, SyncFirewallError
from .ledger import (
    acquire_lease,
    database,
    event,
    record_message,
    record_quota_sample,
    record_switch_event,
    upsert_model_capability,
    upsert_window,
)
from .paths import (
    atomic_write_text,
    ensure_private_real_dir,
    local_dir,
    machine_id,
    resolve_home,
    shared_dir,
)

SYNC_MAGIC = b"CHSYNC01"
SYNC_FORMAT_VERSION = 1
MAX_FUTURE_SKEW_S = 120.0

FORBIDDEN_SYNC_KEYS: frozenset[str] = frozenset(
    {
        "oauth_token",
        "accesstoken",
        "access_token",
        "refreshtoken",
        "refresh_token",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passphrase",
        "authorization",
        "pid",
        "fg_pids",
        "bg_pids",
        "proc_starts",
        "config_dir",
        "tmpdir",
        "claude_bin",
    }
)

_SECRET_VALUE_RE = re.compile(
    r"sk-ant-(?:oat|ort|api)[0-9]{2}-[A-Za-z0-9_-]{12,}"
    r"|Bearer\s+[A-Za-z0-9._-]{20,}"
    r"|/r/[0-9a-fA-F]{32}/",
    re.I,
)


def sync_config_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "sync.json"


def sync_key_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return local_dir(home) / "sync.key"


# ---------------------------------------------------------------------------
# Hybrid Logical Clock (HLC) for cross-machine clock-skew-safe ordering
# ---------------------------------------------------------------------------


def next_hlc(db: Any, mid: str, *, now: float | None = None) -> str:
    """Advance and persist this machine's monotonic Hybrid Logical Clock string."""
    wall_ms = int((time.time() if now is None else now) * 1000)
    row = db.execute("SELECT value FROM sync_state WHERE key='hlc'").fetchone()
    last_wall, last_cnt = 0, 0
    if row and row[0]:
        parts = str(row[0]).split("-")
        if len(parts) >= 2:
            with contextlib.suppress(ValueError):
                last_wall, last_cnt = int(parts[0]), int(parts[1])
    if wall_ms > last_wall:
        cur_wall, cur_cnt = wall_ms, 0
    else:
        cur_wall, cur_cnt = last_wall, last_cnt + 1
    hlc = f"{cur_wall:016d}-{cur_cnt:06d}-{mid}"
    db.execute("INSERT OR REPLACE INTO sync_state(key, value) VALUES('hlc', ?)", (hlc,))
    return hlc


def observe_remote_hlc(db: Any, mid: str, remote_hlc: str, *, now: float | None = None) -> None:
    """Fold a remote HLC into local clock state (bounded against pathological future clocks)."""
    if not remote_hlc:
        return
    parts = remote_hlc.split("-")
    if len(parts) < 2:
        return
    try:
        r_wall, r_cnt = int(parts[0]), int(parts[1])
    except ValueError:
        return
    wall_ms = int((time.time() if now is None else now) * 1000)
    clamped_r_wall = min(r_wall, wall_ms + int(MAX_FUTURE_SKEW_S * 1000))
    row = db.execute("SELECT value FROM sync_state WHERE key='hlc'").fetchone()
    l_wall, l_cnt = 0, 0
    if row and row[0]:
        lp = str(row[0]).split("-")
        if len(lp) >= 2:
            with contextlib.suppress(ValueError):
                l_wall, l_cnt = int(lp[0]), int(lp[1])
    best_wall = max(wall_ms, l_wall, clamped_r_wall)
    best_cnt = (max(l_cnt, r_cnt) + 1) if best_wall == l_wall == clamped_r_wall else (
        l_cnt + 1 if best_wall == l_wall else (r_cnt + 1 if best_wall == clamped_r_wall else 0)
    )
    hlc = f"{best_wall:016d}-{best_cnt:06d}-{mid}"
    db.execute("INSERT OR REPLACE INTO sync_state(key, value) VALUES('hlc', ?)", (hlc,))


# ---------------------------------------------------------------------------
# AES-256-GCM Authenticated Encryption & Strict Credential Firewall
# ---------------------------------------------------------------------------


def derive_key_from_passphrase(passphrase: str, salt: bytes) -> bytes:
    if not passphrase or len(passphrase) < 8:
        raise SyncCryptoError("Sync passphrase must be at least 8 characters.")
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )


def generate_sync_key() -> bytes:
    return secrets.token_bytes(32)


def key_fingerprint(key: bytes) -> str:
    return hashlib.sha256(b"claude-hub-sync-key-id:" + key).hexdigest()[:16]


def save_local_sync_key(key: bytes, home: pathlib.Path | None = None) -> pathlib.Path:
    if len(key) != 32:
        raise SyncCryptoError("Sync key must be exactly 32 bytes (256 bits).")
    kp = sync_key_path(home)
    ensure_private_real_dir(kp.parent)
    atomic_write_text(kp, base64.b64encode(key).decode("ascii") + "\n", mode=0o600)
    return kp


def load_local_sync_key(home: pathlib.Path | None = None) -> bytes:
    kp = sync_key_path(home)
    if not kp.is_file():
        raise SyncCryptoError(f"Sync key not found at {kp}. Run `claude-hub sync init` or `sync join`.")
    try:
        raw = base64.b64decode(kp.read_text(encoding="ascii").strip(), validate=True)
    except Exception as exc:
        raise SyncCryptoError(f"Corrupt sync key at {kp}.") from exc
    if len(raw) != 32:
        raise SyncCryptoError(f"Invalid sync key length in {kp}.")
    return raw


def _assert_firewall_clean(obj: Any, path: str = "$") -> None:
    """Recursively ensure no credentials, tokens, or machine-local fields cross sync."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in FORBIDDEN_SYNC_KEYS:
                raise SyncFirewallError(f"Forbidden sync field '{k}' at {path}.{k}")
            _assert_firewall_clean(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            _assert_firewall_clean(item, f"{path}[{i}]")
    elif isinstance(obj, str) and _SECRET_VALUE_RE.search(obj):
        raise SyncFirewallError(f"Potential secret pattern blocked by sync firewall at {path}")


def encrypt_envelope(
    payload: dict[str, Any],
    key: bytes,
    *,
    aad_context: str,
) -> bytes:
    """Validate firewall, serialize canonical JSON, and seal with AES-256-GCM."""
    _assert_firewall_clean(payload)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    plaintext = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if _SECRET_VALUE_RE.search(plaintext.decode("utf-8", errors="ignore")):
        raise SyncFirewallError("Secret pattern detected in serialized sync envelope.")
    nonce = secrets.token_bytes(12)
    aad = f"v{SYNC_FORMAT_VERSION}|{aad_context}".encode()
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return SYNC_MAGIC + nonce + ct


def decrypt_envelope(
    blob: bytes,
    key: bytes,
    *,
    aad_context: str,
) -> dict[str, Any]:
    """Authenticate and decrypt an AES-256-GCM sync envelope, then run firewall check."""
    if not blob.startswith(SYNC_MAGIC) or len(blob) < len(SYNC_MAGIC) + 12 + 16:
        raise SyncCryptoError("Invalid or truncated sync envelope header.")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = blob[len(SYNC_MAGIC) : len(SYNC_MAGIC) + 12]
    ct = blob[len(SYNC_MAGIC) + 12 :]
    aad = f"v{SYNC_FORMAT_VERSION}|{aad_context}".encode()
    try:
        plaintext = AESGCM(key).decrypt(nonce, ct, aad)
    except Exception as exc:
        raise SyncCryptoError("Envelope decryption/authentication failed (wrong key or tampered file).") from exc
    try:
        data = json.loads(plaintext.decode("utf-8"))
    except ValueError as exc:
        raise SyncCryptoError("Decrypted sync payload is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise SyncCryptoError("Sync payload must be a JSON object.")
    _assert_firewall_clean(data)
    return data


# ---------------------------------------------------------------------------
# Sync Configuration & Initialization
# ---------------------------------------------------------------------------


def load_sync_config(home: pathlib.Path | None = None) -> dict[str, Any] | None:
    cp = sync_config_path(home)
    if not cp.is_file():
        return None
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def save_sync_config(cfg: dict[str, Any], home: pathlib.Path | None = None) -> pathlib.Path:
    cp = sync_config_path(home)
    ensure_private_real_dir(cp.parent)
    atomic_write_text(cp, json.dumps(cfg, indent=2) + "\n", mode=0o600)
    return cp


def init_machine_sync(
    target: str | pathlib.Path,
    *,
    backend: str = "folder",
    passphrase: str | None = None,
    key_bytes: bytes | None = None,
    include_transcripts: bool = False,
    home: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Initialize encrypted cross-machine sync targeting a shared folder or git repo."""
    if backend not in ("folder", "git"):
        raise SyncError(f"Unsupported sync backend '{backend}'. Choose 'folder' or 'git'.")
    h = home or resolve_home()
    root = pathlib.Path(target).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    (root / "peers").mkdir(parents=True, exist_ok=True)

    manifest_path = root / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        salt = base64.b64decode(manifest["salt"])
        if passphrase:
            key = derive_key_from_passphrase(passphrase, salt)
        elif key_bytes:
            key = key_bytes
        else:
            key = load_local_sync_key(h)
        if key_fingerprint(key) != manifest.get("key_id"):
            raise SyncCryptoError("Passphrase/key does not match this sync store's key_id.")
    else:
        salt = secrets.token_bytes(16)
        if key_bytes:
            key = key_bytes
        elif passphrase:
            key = derive_key_from_passphrase(passphrase, salt)
        else:
            key = generate_sync_key()
        manifest = {
            "format_version": SYNC_FORMAT_VERSION,
            "key_id": key_fingerprint(key),
            "salt": base64.b64encode(salt).decode("ascii"),
            "kdf": "scrypt" if passphrase else "raw256",
            "created_at": time.time(),
            "created_by": machine_id(h),
        }
        atomic_write_text(manifest_path, json.dumps(manifest, indent=2) + "\n", mode=0o600)

    save_local_sync_key(key, h)
    cfg = {
        "backend": backend,
        "target": str(root),
        "key_id": manifest["key_id"],
        "machine_id": machine_id(h),
        "hostname": socket.gethostname(),
        "platform": platform.system().lower(),
        "include_transcripts": bool(include_transcripts),
        "configured_at": time.time(),
    }
    save_sync_config(cfg, h)
    return cfg


def join_machine_sync(
    target: str | pathlib.Path,
    *,
    backend: str = "folder",
    passphrase: str | None = None,
    key_file: str | pathlib.Path | None = None,
    include_transcripts: bool = False,
    home: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Attach a second computer (macOS/Windows/Linux) to an existing encrypted sync store."""
    root = pathlib.Path(target).expanduser().resolve()
    if not (root / "manifest.json").is_file():
        raise SyncError(f"No claude-hub sync manifest found at {root / 'manifest.json'}.")
    key_bytes: bytes | None = None
    if key_file:
        raw_txt = pathlib.Path(key_file).expanduser().read_text(encoding="ascii").strip()
        key_bytes = base64.b64decode(raw_txt, validate=True)
    return init_machine_sync(
        root,
        backend=backend,
        passphrase=passphrase,
        key_bytes=key_bytes,
        include_transcripts=include_transcripts,
        home=home,
    )


# ---------------------------------------------------------------------------
# Delta Export (Push) & Idempotent Merge (Pull)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class SyncRunReport:
    machine_id: str
    backend: str
    target: str
    pushed_ops: int = 0
    pushed_segment: str | None = None
    pulled_segments: int = 0
    pulled_ops: int = 0
    skipped_duplicates: int = 0
    transcripts_pushed: int = 0
    transcripts_pulled: int = 0
    transcript_conflicts: int = 0
    peers_seen: int = 0
    max_clock_skew_ms: float = 0.0
    warnings: list[str] = dataclasses.field(default_factory=list)
    synced_at: float = dataclasses.field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def _git_run(root: pathlib.Path, args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)


def _collect_local_delta(home: pathlib.Path, mid: str) -> tuple[int, str, dict[str, Any]]:
    """Gather all local changes since our last pushed watermark (strictly excluding credentials)."""
    now = time.time()
    reg: dict[str, Any] = {}
    with contextlib.suppress(Exception):
        reg = load_registry(home)

    with database(home, write=True) as db:
        seq_row = db.execute("SELECT value FROM sync_state WHERE key='push_seq'").fetchone()
        last_seq = int(seq_row[0]) if (seq_row and seq_row[0]) else 0
        new_seq = last_seq + 1

        wm_row = db.execute("SELECT value FROM sync_state WHERE key='push_watermark_ts'").fetchone()
        wm_ts = float(wm_row[0]) if (wm_row and wm_row[0]) else 0.0
        hlc = next_hlc(db, mid, now=now)

        # 1. Accounts registry metadata (NO config_dir, NO credentials!)
        acct_meta: list[dict[str, Any]] = []
        for acc in reg.get("accounts", []):
            acct_meta.append(
                {
                    "account": str(acc["name"]),
                    "aliases": list(acc.get("aliases") or []),
                    "priority": int(acc.get("priority", 99)),
                    "five_hour_applicable": acc.get("five_hour_applicable", True),
                    "hlc": hlc,
                }
            )

        # 2. Quota windows updated since watermark (excluding machine-local auth rows)
        windows = [
            {
                "account": r["account"],
                "name": r["name"],
                "generation": r["generation"],
                "pct": r["pct"],
                "resets": r["resets"],
                "seen": r["seen"],
                "source": r["source"],
                "delta": r["delta"],
                "unavailable": bool(r["unavailable"]),
                "status": r["status"],
                "scope_id": r["scope_id"],
                "burn_rate": r["burn_rate"],
            }
            for r in db.execute(
                "SELECT * FROM windows WHERE name!='auth' AND (machine_id=? OR machine_id IS NULL) AND seen>=?",
                (mid, max(0.0, wm_ts - 5.0)),
            )
        ]

        # 3. Model capabilities updated since watermark
        model_caps = [
            {
                "account": r["account"],
                "model_family": r["model_family"],
                "state": r["state"],
                "reason": r["reason"],
                "resets_at": r["resets_at"],
                "seen": r["seen"],
                "source": r["source"],
                "scope_id": r["scope_id"],
            }
            for r in db.execute(
                "SELECT * FROM model_capabilities WHERE (machine_id=? OR machine_id IS NULL) AND seen>=?",
                (mid, max(0.0, wm_ts - 5.0)),
            )
        ]

        # 4. Deduplicated messages (token analytics) created/updated since watermark
        messages = [
            {
                "key": r["key"],
                "at": r["at"],
                "account": r["account"],
                "model": r["model"],
                "session": r["session"],
                "project": pathlib.Path(r["project"]).name if r["project"] else None,
                "input": r["input"],
                "output": r["output"],
                "creation": r["creation"],
                "reads": r["reads"],
                "cache_5m": r["cache_5m"],
                "cache_1h": r["cache_1h"],
                "thinking": r["thinking"],
                "source": r["source"],
            }
            for r in db.execute(
                "SELECT * FROM messages WHERE (machine_id=? OR machine_id IS NULL) AND at>=?",
                (mid, max(0.0, wm_ts - 5.0)),
            )
        ]

        # 5. Operational events (excluding raw local paths -> basename attribution only)
        events = [
            {
                "op_id": r["op_id"] or f"{mid}-ev-{r['id']}",
                "at": r["at"],
                "account": r["account"],
                "model": r["model"],
                "session": r["session"],
                "project": pathlib.Path(r["project"]).name if r["project"] else None,
                "outcome": r["outcome"],
                "reason": r["reason"],
                "first_ms": r["first_ms"],
                "total_ms": r["total_ms"],
                "attempts": r["attempts"],
                "delivered": r["delivered"],
                "acceptance": r["acceptance"],
                "request_class": r["request_class"],
                "thinking_continuity": r["thinking_continuity"],
                "output_tok_s": r["output_tok_s"],
            }
            for r in db.execute(
                "SELECT * FROM events WHERE (machine_id=? OR machine_id IS NULL) AND at>=?",
                (mid, max(0.0, wm_ts - 5.0)),
            )
        ]

        # 6. Switch events
        switches = [
            {
                "op_id": r["op_id"] or f"{mid}-sw-{r['id']}",
                "at": r["at"],
                "session": r["session"],
                "from_account": r["from_account"],
                "to_account": r["to_account"],
                "model": r["model"],
                "trigger": r["trigger"],
                "reason": r["reason"],
                "policy": r["policy"],
                "recovery_ms": r["recovery_ms"],
                "thinking_continuity": r["thinking_continuity"],
            }
            for r in db.execute(
                "SELECT * FROM switches WHERE (machine_id=? OR machine_id IS NULL) AND at>=?",
                (mid, max(0.0, wm_ts - 5.0)),
            )
        ]

        # 7. Quota history samples
        qsamples = [
            {
                "op_id": r["op_id"] or f"{mid}-qs-{r['id']}",
                "at": r["at"],
                "account": r["account"],
                "window": r["window"],
                "pct": r["pct"],
                "resets": r["resets"],
            }
            for r in db.execute(
                "SELECT * FROM quota_samples WHERE (machine_id=? OR machine_id IS NULL) AND at>=?",
                (mid, max(0.0, wm_ts - 5.0)),
            )
        ]

        # 8. Active short-TTL leases (cross-machine reservation visibility)
        leases = [
            {
                "lease_id": r["lease_id"] or f"{mid}-{r['account']}",
                "account": r["account"],
                "until": r["until"],
                "session": r["session"],
                "model": r["model"],
            }
            for r in db.execute(
                "SELECT * FROM leases WHERE until>? AND (machine_id=? OR machine_id IS NULL)",
                (now, mid),
            )
        ]

        # 9. Preferences
        prefs = [
            {"key": r["key"], "value": r["value"], "hlc": r["hlc"]}
            for r in db.execute("SELECT key, value, hlc FROM preferences")
        ]

    payload = {
        "format_version": SYNC_FORMAT_VERSION,
        "machine_id": mid,
        "hostname": socket.gethostname(),
        "platform": platform.system().lower(),
        "seq": new_seq,
        "hlc": hlc,
        "emitted_at": now,
        "account_meta": acct_meta,
        "windows": windows,
        "model_capabilities": model_caps,
        "messages": messages,
        "events": events,
        "switches": switches,
        "quota_samples": qsamples,
        "leases": leases,
        "preferences": prefs,
    }
    return new_seq, hlc, payload


def _count_payload_ops(payload: dict[str, Any]) -> int:
    return sum(
        len(payload.get(k) or [])
        for k in ("windows", "model_capabilities", "messages", "events", "switches", "quota_samples", "leases", "preferences")
    )


def _sync_transcripts_push(home: pathlib.Path, peer_dir: pathlib.Path, key: bytes, mid: str) -> int:
    """Encrypt and publish shared session transcripts when opt-in transcript sync is enabled."""
    proj_root = shared_dir(home) / "projects"
    if not proj_root.is_dir():
        return 0
    tdir = peer_dir / "transcripts"
    tdir.mkdir(parents=True, exist_ok=True)
    pushed = 0
    for jf in proj_root.glob("*/*.jsonl"):
        if ".conflict-" in jf.name:
            continue
        try:
            raw = jf.read_bytes()
        except OSError:
            continue
        if not raw or len(raw) > 16 * 1024 * 1024:
            continue
        digest = hashlib.sha256(raw).hexdigest()[:16]
        rel = f"{jf.parent.name}/{jf.name}"
        out_file = tdir / f"{jf.stem}-{digest}.enc"
        if out_file.exists():
            continue
        bundle = {
            "kind": "transcript",
            "machine_id": mid,
            "rel_path": rel,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "mtime": jf.stat().st_mtime,
            "content_b64": base64.b64encode(raw).decode("ascii"),
        }
        sealed = encrypt_envelope(bundle, key, aad_context=f"{mid}|transcript|{jf.stem}")
        tmp = out_file.with_suffix(".tmp")
        tmp.write_bytes(sealed)
        os.replace(tmp, out_file)
        pushed += 1
    return pushed


def _sync_transcripts_pull(home: pathlib.Path, peer_dir: pathlib.Path, key: bytes, remote_mid: str) -> tuple[int, int]:
    """Pull and deterministically merge remote transcripts (prefix-append or conflict copy)."""
    tdir = peer_dir / "transcripts"
    if not tdir.is_dir():
        return 0, 0
    proj_root = shared_dir(home) / "projects"
    proj_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    pulled = 0
    conflicts = 0
    for enc_file in sorted(tdir.glob("*.enc")):
        stem = enc_file.stem.rsplit("-", 1)[0]
        try:
            bundle = decrypt_envelope(enc_file.read_bytes(), key, aad_context=f"{remote_mid}|transcript|{stem}")
            raw = base64.b64decode(bundle["content_b64"])
            if hashlib.sha256(raw).hexdigest() != bundle["sha256"]:
                continue
            rel = pathlib.PurePosixPath(bundle["rel_path"])
            if len(rel.parts) != 2 or ".." in rel.parts:
                continue
            dst_dir = proj_root / rel.parts[0]
            dst_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            dst = dst_dir / rel.parts[1]
            if not dst.exists():
                tmp = dst.with_suffix(".sync.tmp")
                tmp.write_bytes(raw)
                secure_chmod(tmp, 0o600)
                os.replace(tmp, dst)
                pulled += 1
            else:
                local_bytes = dst.read_bytes()
                if local_bytes == raw or local_bytes.startswith(raw):
                    continue
                if raw.startswith(local_bytes):
                    with dst.open("ab") as fh:
                        fh.write(raw[len(local_bytes) :])
                    pulled += 1
                else:
                    cname = dst.with_name(f"{dst.stem}.conflict-{remote_mid[:8]}{dst.suffix}")
                    if not cname.exists() or cname.read_bytes() != raw:
                        tmp = cname.with_suffix(".sync.tmp")
                        tmp.write_bytes(raw)
                        secure_chmod(tmp, 0o600)
                        os.replace(tmp, cname)
                        conflicts += 1
        except Exception:
            continue
    return pulled, conflicts


def push_sync(home: pathlib.Path | None = None, *, force: bool = False) -> SyncRunReport:
    """Encrypt and write this machine's incremental delta segment to the configured sync store."""
    h = home or resolve_home()
    cfg = load_sync_config(h)
    if not cfg:
        raise SyncError("Cross-machine sync is not configured. Run `claude-hub sync init <dir>`.")
    key = load_local_sync_key(h)
    mid = machine_id(h)
    root = pathlib.Path(cfg["target"])
    peer_dir = root / "peers" / mid
    peer_dir.mkdir(parents=True, exist_ok=True)

    report = SyncRunReport(machine_id=mid, backend=cfg["backend"], target=str(root))
    new_seq, hlc, payload = _collect_local_delta(h, mid)
    op_count = _count_payload_ops(payload)

    if op_count > 0 or force:
        seg_name = f"seg-{new_seq:06d}-{hlc}.enc"
        seg_path = peer_dir / seg_name
        sealed = encrypt_envelope(payload, key, aad_context=f"{mid}|seg|{new_seq}")
        tmp = seg_path.with_suffix(".tmp")
        tmp.write_bytes(sealed)
        secure_chmod(tmp, 0o600)
        os.replace(tmp, seg_path)
        report.pushed_ops = op_count
        report.pushed_segment = seg_name

        with database(h, write=True) as db:
            db.execute("INSERT OR REPLACE INTO sync_state(key, value) VALUES('push_seq', ?)", (str(new_seq),))
            db.execute(
                "INSERT OR REPLACE INTO sync_state(key, value) VALUES('push_watermark_ts', ?)",
                (str(payload["emitted_at"]),),
            )
            db.execute(
                "INSERT OR REPLACE INTO sync_state(key, value) VALUES('last_push_at', ?)",
                (str(time.time()),),
            )

    if cfg.get("include_transcripts"):
        report.transcripts_pushed = _sync_transcripts_push(h, peer_dir, key, mid)

    # Always refresh encrypted peer heartbeat for freshness & clock-skew reporting
    hb = {
        "machine_id": mid,
        "hostname": socket.gethostname(),
        "platform": platform.system().lower(),
        "wall_ms": int(time.time() * 1000),
        "latest_seq": new_seq if (op_count > 0 or force) else max(0, new_seq - 1),
        "hlc": hlc,
    }
    hb_path = peer_dir / "heartbeat.enc"
    tmp_hb = hb_path.with_suffix(".tmp")
    tmp_hb.write_bytes(encrypt_envelope(hb, key, aad_context=f"{mid}|heartbeat|0"))
    secure_chmod(tmp_hb, 0o600)
    os.replace(tmp_hb, hb_path)

    if cfg["backend"] == "git":
        _git_run(root, ["add", "manifest.json", f"peers/{mid}"])
        rc, out = _git_run(root, ["commit", "-m", f"claude-hub sync {mid} seq {new_seq}"])
        if rc == 0:
            prc, pout = _git_run(root, ["push"])
            if prc != 0 and pout:
                report.warnings.append(f"git push deferred (offline?): {pout[:120]}")

    return report


def _apply_remote_segment(
    home: pathlib.Path,
    local_mid: str,
    remote_mid: str,
    payload: dict[str, Any],
) -> tuple[int, int]:
    """Deterministically and idempotently merge one remote segment into local SQLite."""
    now = time.time()
    applied = 0
    skipped = 0

    with database(home, write=True) as db:
        observe_remote_hlc(db, local_mid, str(payload.get("hlc") or ""), now=now)

        for am in payload.get("account_meta") or []:
            acct = str(am.get("account") or "")
            hlc = str(am.get("hlc") or "")
            if not acct:
                continue
            prev = db.execute("SELECT hlc FROM account_meta WHERE account=?", (acct,)).fetchone()
            if prev is not None and str(prev["hlc"] or "") >= hlc:
                skipped += 1
                continue
            db.execute(
                """INSERT OR REPLACE INTO account_meta(
                    account, alias, priority, five_hour_applicable, capabilities_json, hlc, machine_id
                ) VALUES(?,?,?,?,?,?,?)""",
                (
                    acct,
                    ",".join(am.get("aliases") or []),
                    int(am.get("priority", 99)),
                    int(bool(am.get("five_hour_applicable", True))),
                    json.dumps({"aliases": am.get("aliases") or []}),
                    hlc,
                    remote_mid,
                ),
            )
            applied += 1

        for w in payload.get("windows") or []:
            seen = min(float(w.get("seen") or 0.0), now + MAX_FUTURE_SKEW_S)
            ok = upsert_window(
                db,
                account=str(w["account"]),
                name=str(w["name"]),
                generation=str(w.get("generation") or ""),
                pct=w.get("pct"),
                resets=w.get("resets"),
                seen=seen,
                source=f"sync:{remote_mid[:8]}:{w.get('source') or ''}",
                delta=float(w.get("delta") or 0.0),
                unavailable=bool(w.get("unavailable")),
                status=w.get("status"),
                scope_id=w.get("scope_id"),
                burn_rate=w.get("burn_rate"),
                machine=remote_mid,
            )
            applied += int(ok)
            skipped += int(not ok)

        for mc in payload.get("model_capabilities") or []:
            seen = min(float(mc.get("seen") or 0.0), now + MAX_FUTURE_SKEW_S)
            ok = upsert_model_capability(
                db,
                account=str(mc["account"]),
                model_family=str(mc["model_family"]),
                state=str(mc["state"]),
                reason=str(mc.get("reason") or ""),
                resets_at=mc.get("resets_at"),
                seen=seen,
                source=f"sync:{remote_mid[:8]}",
                scope_id=mc.get("scope_id"),
                machine=remote_mid,
            )
            applied += int(ok)
            skipped += int(not ok)

        for msg in payload.get("messages") or []:
            record_message(
                db,
                message_id=str(msg["key"]),
                account=msg.get("account"),
                model=msg.get("model"),
                session=msg.get("session"),
                project=msg.get("project"),
                input_tokens=msg.get("input"),
                output_tokens=msg.get("output"),
                cache_creation_tokens=msg.get("creation"),
                cache_read_tokens=msg.get("reads"),
                cache_5m_tokens=msg.get("cache_5m"),
                cache_1h_tokens=msg.get("cache_1h"),
                thinking_tokens=msg.get("thinking"),
                machine=remote_mid,
                source=msg.get("source") or "sync",
                now=min(float(msg.get("at") or now), now + MAX_FUTURE_SKEW_S),
                key_is_hashed=True,
            )
            applied += 1

        for ev in payload.get("events") or []:
            oid = str(ev.get("op_id") or "")
            if oid and db.execute("SELECT 1 FROM sync_applied WHERE op_id=?", (oid,)).fetchone():
                skipped += 1
                continue
            event(
                db,
                str(ev.get("outcome") or "unknown"),
                account=ev.get("account"),
                model=ev.get("model"),
                session=ev.get("session"),
                project=ev.get("project"),
                reason=ev.get("reason"),
                first_ms=ev.get("first_ms"),
                total_ms=ev.get("total_ms"),
                attempts=ev.get("attempts"),
                delivered=ev.get("delivered"),
                acceptance=ev.get("acceptance"),
                machine=remote_mid,
                request_class=ev.get("request_class"),
                thinking_continuity=ev.get("thinking_continuity"),
                output_tok_s=ev.get("output_tok_s"),
                op_id=oid or None,
                now=min(float(ev.get("at") or now), now + MAX_FUTURE_SKEW_S),
            )
            if oid:
                db.execute("INSERT OR IGNORE INTO sync_applied(op_id, applied_at) VALUES(?,?)", (oid, now))
            applied += 1

        for sw in payload.get("switches") or []:
            oid = str(sw.get("op_id") or "")
            if oid and db.execute("SELECT 1 FROM sync_applied WHERE op_id=?", (oid,)).fetchone():
                skipped += 1
                continue
            record_switch_event(
                db,
                from_account=sw.get("from_account"),
                to_account=str(sw.get("to_account") or ""),
                session=sw.get("session"),
                model=sw.get("model"),
                trigger=str(sw.get("trigger") or "sync"),
                reason=str(sw.get("reason") or ""),
                policy=sw.get("policy"),
                recovery_ms=sw.get("recovery_ms"),
                thinking_continuity=sw.get("thinking_continuity"),
                machine=remote_mid,
                op_id=oid or None,
                at=min(float(sw.get("at") or now), now + MAX_FUTURE_SKEW_S),
            )
            if oid:
                db.execute("INSERT OR IGNORE INTO sync_applied(op_id, applied_at) VALUES(?,?)", (oid, now))
            applied += 1

        for qs in payload.get("quota_samples") or []:
            oid = str(qs.get("op_id") or "")
            if oid and db.execute("SELECT 1 FROM sync_applied WHERE op_id=?", (oid,)).fetchone():
                skipped += 1
                continue
            record_quota_sample(
                db,
                account=str(qs["account"]),
                window=str(qs["window"]),
                pct=float(qs["pct"]),
                resets=qs.get("resets"),
                at=min(float(qs.get("at") or now), now + MAX_FUTURE_SKEW_S),
                machine=remote_mid,
                op_id=oid or None,
                min_interval=0.0,
            )
            if oid:
                db.execute("INSERT OR IGNORE INTO sync_applied(op_id, applied_at) VALUES(?,?)", (oid, now))
            applied += 1

        for ls in payload.get("leases") or []:
            until = float(ls.get("until") or 0.0)
            if until > now:
                acquire_lease(
                    db,
                    account=str(ls["account"]),
                    ttl=min(300.0, max(1.0, until - now)),
                    session=ls.get("session"),
                    model=ls.get("model"),
                    machine=remote_mid,
                    lease_id=str(ls.get("lease_id") or f"{remote_mid}-{ls['account']}"),
                    now=now,
                )
                applied += 1

        for pr in payload.get("preferences") or []:
            k = str(pr.get("key") or "")
            hlc = str(pr.get("hlc") or "")
            if not k:
                continue
            prev = db.execute("SELECT hlc FROM preferences WHERE key=?", (k,)).fetchone()
            if prev is not None and str(prev["hlc"] or "") >= hlc:
                skipped += 1
                continue
            db.execute(
                "INSERT OR REPLACE INTO preferences(key, value, hlc, machine_id) VALUES(?,?,?,?)",
                (k, str(pr.get("value") or ""), hlc, remote_mid),
            )
            applied += 1

    # Sync non-local account metadata (aliases, priority, five_hour_applicable) into local registry if present
    with contextlib.suppress(Exception):
        reg = load_registry(home)
        changed = False
        by_acct = {a["name"]: a for a in reg.get("accounts", [])}
        for am in payload.get("account_meta") or []:
            acc = by_acct.get(str(am.get("account") or ""))
            if not acc:
                continue
            aliases = sorted(set(acc.get("aliases") or []) | set(am.get("aliases") or []))
            if aliases != (acc.get("aliases") or []):
                acc["aliases"] = aliases
                changed = True
            if "five_hour_applicable" in am and acc.get("five_hour_applicable") != am["five_hour_applicable"]:
                acc["five_hour_applicable"] = bool(am["five_hour_applicable"])
                changed = True
        if changed:
            save_registry(reg, home)

    return applied, skipped


def pull_sync(home: pathlib.Path | None = None) -> SyncRunReport:
    """Pull and deterministically merge all unseen encrypted peer segments."""
    h = home or resolve_home()
    cfg = load_sync_config(h)
    if not cfg:
        raise SyncError("Cross-machine sync is not configured. Run `claude-hub sync init <dir>`.")
    key = load_local_sync_key(h)
    mid = machine_id(h)
    root = pathlib.Path(cfg["target"])
    report = SyncRunReport(machine_id=mid, backend=cfg["backend"], target=str(root))

    if cfg["backend"] == "git":
        rc, out = _git_run(root, ["pull", "--rebase", "--autostash"])
        if rc != 0 and out:
            report.warnings.append(f"git pull warning (offline?): {out[:120]}")

    peers_root = root / "peers"
    if not peers_root.is_dir():
        return report

    now = time.time()
    for pdir in sorted(peers_root.iterdir()):
        if not pdir.is_dir():
            continue
        remote_mid = pdir.name
        if remote_mid == mid:
            continue
        report.peers_seen += 1

        # Read peer heartbeat for freshness & clock-skew visibility
        hostname = remote_mid
        plat = "unknown"
        skew_ms = 0.0
        hb_path = pdir / "heartbeat.enc"
        if hb_path.is_file():
            try:
                hb = decrypt_envelope(hb_path.read_bytes(), key, aad_context=f"{remote_mid}|heartbeat|0")
                hostname = str(hb.get("hostname") or remote_mid)
                plat = str(hb.get("platform") or "unknown")
                if hb.get("wall_ms"):
                    skew_ms = round(float(hb["wall_ms"]) - now * 1000.0, 1)
                    if abs(skew_ms) > abs(report.max_clock_skew_ms):
                        report.max_clock_skew_ms = skew_ms
            except SyncError as exc:
                report.warnings.append(f"peer {remote_mid}: heartbeat error ({exc})")

        with database(h, write=False) as db:
            prow = db.execute("SELECT last_pulled_seq FROM sync_peers WHERE machine_id=?", (remote_mid,)).fetchone()
            last_seq = int(prow["last_pulled_seq"] or 0) if prow else 0

        highest_seq = last_seq
        for seg_file in sorted(pdir.glob("seg-*.enc")):
            m = re.match(r"^seg-(\d+)-", seg_file.name)
            if not m:
                continue
            seq = int(m.group(1))
            if seq <= last_seq:
                continue
            try:
                payload = decrypt_envelope(seg_file.read_bytes(), key, aad_context=f"{remote_mid}|seg|{seq}")
                app_n, skip_n = _apply_remote_segment(h, mid, remote_mid, payload)
                report.pulled_segments += 1
                report.pulled_ops += app_n
                report.skipped_duplicates += skip_n
                highest_seq = max(highest_seq, seq)
            except SyncError as exc:
                report.warnings.append(f"{seg_file.name}: {exc}")

        if cfg.get("include_transcripts"):
            tp, tc = _sync_transcripts_pull(h, pdir, key, remote_mid)
            report.transcripts_pulled += tp
            report.transcript_conflicts += tc

        with database(h, write=True) as db:
            db.execute(
                """INSERT OR REPLACE INTO sync_peers(
                    machine_id, hostname, platform, last_seen, last_pulled_seq,
                    last_pulled_at, clock_skew_ms, status
                ) VALUES(?,?,?,?,?,?,?,?)""",
                (remote_mid, hostname, plat, now, highest_seq, now, skew_ms, "ok"),
            )
            db.execute("INSERT OR REPLACE INTO sync_state(key, value) VALUES('last_pull_at', ?)", (str(now),))

    return report


def sync_now(home: pathlib.Path | None = None) -> SyncRunReport:
    """Bidirectional incremental sync: pull peer updates then push local delta."""
    h = home or resolve_home()
    pull_r = pull_sync(h)
    push_r = push_sync(h)
    return SyncRunReport(
        machine_id=push_r.machine_id,
        backend=push_r.backend,
        target=push_r.target,
        pushed_ops=push_r.pushed_ops,
        pushed_segment=push_r.pushed_segment,
        pulled_segments=pull_r.pulled_segments,
        pulled_ops=pull_r.pulled_ops,
        skipped_duplicates=pull_r.skipped_duplicates,
        transcripts_pushed=push_r.transcripts_pushed,
        transcripts_pulled=pull_r.transcripts_pulled,
        transcript_conflicts=pull_r.transcript_conflicts,
        peers_seen=pull_r.peers_seen,
        max_clock_skew_ms=pull_r.max_clock_skew_ms,
        warnings=[*pull_r.warnings, *push_r.warnings],
    )


def sync_status(home: pathlib.Path | None = None) -> dict[str, Any]:
    """Return structured sync configuration, freshness, and peer health."""
    h = home or resolve_home()
    cfg = load_sync_config(h)
    if not cfg:
        return {"configured": False, "machine_id": machine_id(h), "peers": []}
    with database(h, write=False) as db:
        state = {r["key"]: r["value"] for r in db.execute("SELECT key, value FROM sync_state")}
        peers = [dict(r) for r in db.execute("SELECT * FROM sync_peers ORDER BY last_seen DESC")]
    now = time.time()
    last_push = float(state["last_push_at"]) if state.get("last_push_at") else None
    last_pull = float(state["last_pull_at"]) if state.get("last_pull_at") else None
    return {
        "configured": True,
        "machine_id": machine_id(h),
        "backend": cfg["backend"],
        "target": cfg["target"],
        "key_id": cfg.get("key_id"),
        "include_transcripts": bool(cfg.get("include_transcripts")),
        "push_seq": int(state.get("push_seq") or 0),
        "last_push_at": last_push,
        "last_pull_at": last_pull,
        "freshness_s": round(now - max(last_push or 0.0, last_pull or 0.0), 1)
        if (last_push or last_pull)
        else None,
        "peers": peers,
    }


def create_encrypted_backup(
    dest: str | pathlib.Path,
    *,
    passphrase: str | None = None,
    home: pathlib.Path | None = None,
) -> pathlib.Path:
    """Export a complete encrypted, credential-free backup bundle of analytics & metadata."""
    h = home or resolve_home()
    mid = machine_id(h)
    salt = secrets.token_bytes(16)
    key = derive_key_from_passphrase(passphrase, salt) if passphrase else load_local_sync_key(h)
    with database(h, write=False) as db:
        snapshot = {
            "kind": "full_backup",
            "format_version": SYNC_FORMAT_VERSION,
            "machine_id": mid,
            "created_at": time.time(),
            "windows": [dict(r) for r in db.execute("SELECT * FROM windows WHERE name!='auth'")],
            "model_capabilities": [dict(r) for r in db.execute("SELECT * FROM model_capabilities")],
            "messages": [dict(r) for r in db.execute("SELECT * FROM messages")],
            "events": [dict(r) for r in db.execute("SELECT * FROM events")],
            "switches": [dict(r) for r in db.execute("SELECT * FROM switches")],
            "quota_samples": [dict(r) for r in db.execute("SELECT * FROM quota_samples")],
            "preferences": [dict(r) for r in db.execute("SELECT * FROM preferences")],
        }
    # Sanitize absolute paths in backup events/messages
    for coll in ("messages", "events"):
        for item in snapshot[coll]:
            if item.get("project"):
                item["project"] = pathlib.Path(str(item["project"])).name
    sealed = encrypt_envelope(snapshot, key, aad_context="backup|full|0")
    out_path = pathlib.Path(dest).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    header = json.dumps({"salt": base64.b64encode(salt).decode("ascii"), "kdf": "scrypt" if passphrase else "local"}).encode("utf-8")
    blob = len(header).to_bytes(4, "big") + header + sealed
    tmp = out_path.with_suffix(".tmp")
    tmp.write_bytes(blob)
    secure_chmod(tmp, 0o600)
    os.replace(tmp, out_path)
    return out_path


def restore_encrypted_backup(
    src: str | pathlib.Path,
    *,
    passphrase: str | None = None,
    home: pathlib.Path | None = None,
) -> dict[str, int]:
    """Decrypt, authenticate, and idempotently merge a backup bundle into local SQLite."""
    h = home or resolve_home()
    mid = machine_id(h)
    blob = pathlib.Path(src).expanduser().resolve().read_bytes()
    if len(blob) < 8:
        raise SyncCryptoError("Invalid backup file.")
    hlen = int.from_bytes(blob[:4], "big")
    hdr = json.loads(blob[4 : 4 + hlen].decode("utf-8"))
    sealed = blob[4 + hlen :]
    salt = base64.b64decode(hdr["salt"])
    key = derive_key_from_passphrase(passphrase, salt) if passphrase else load_local_sync_key(h)
    snapshot = decrypt_envelope(sealed, key, aad_context="backup|full|0")
    applied, skipped = _apply_remote_segment(h, mid, str(snapshot.get("machine_id") or "backup"), snapshot)
    return {"applied": applied, "skipped": skipped}
