"""Per-account authentication inspection, 1-year token setup, and concurrent API probing."""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import getpass
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any

from claude_hub.compat import IS_MACOS
from claude_hub.config import account_command
from claude_hub.paths import atomic_write_text, locked, resolve_home, shared_dir

PROBE_CACHE_TTL_SECONDS = 15 * 60  # 15 minutes
TOKEN_MIN_LENGTH = 60
TOKEN_PREFIX = "sk-ant-oat01-"


@dataclass(frozen=True)
class ProbeResult:
    account: str
    status: str  # OK | LIMITED | REVOKED | ERROR | TIMEOUT
    message: str
    probed_at: float
    token_fp: str
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "status": self.status,
            "message": self.message,
            "probed_at": self.probed_at,
            "token_fp": self.token_fp,
            "cached": self.cached,
        }


def read_token_file(config_dir: pathlib.Path) -> str:
    """Return the account's ``oauth_token`` with all whitespace removed (empty if absent).

    Same normalization as the launcher and router, so fingerprints agree across processes even
    for hand-edited token files that wrap or contain stray whitespace.
    """
    tf = config_dir / "oauth_token"
    try:
        if not tf.is_file():
            return ""
        return "".join(tf.read_text(encoding="utf-8", errors="ignore").split())
    except OSError:
        return ""


def token_fingerprint(config_dir: pathlib.Path) -> str:
    """Return a short non-reversible SHA-256 fingerprint of oauth_token (empty if absent)."""
    raw = read_token_file(config_dir)
    if not raw:
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _probe_fingerprint(config_dir: pathlib.Path) -> str:
    if os.getenv("CLAUDE_AUTH_MODE", "").lower() in ("keychain", "login"):
        return ""
    return token_fingerprint(config_dir)


def keychain_lookups_disabled() -> bool:
    """True when the macOS Keychain must not be touched (test runs or ``CLAUDE_HUB_NO_KEYCHAIN=1``)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return os.environ.get("CLAUDE_HUB_NO_KEYCHAIN", "").strip().lower() not in ("", "0", "false", "no")


def keychain_service_name(config_dir: pathlib.Path | str, *, export_config_dir: bool) -> str:
    """Claude Code's Keychain service for a profile.

    ``Claude Code-credentials`` when ``CLAUDE_CONFIG_DIR`` is not exported (the default profile),
    otherwise ``Claude Code-credentials-<first 8 hex of sha256(CLAUDE_CONFIG_DIR)>``.
    """
    if not export_config_dir:
        return "Claude Code-credentials"
    h8 = hashlib.sha256(str(config_dir).encode("utf-8")).hexdigest()[:8]
    return f"Claude Code-credentials-{h8}"


def keychain_item_exists(service: str, *, timeout: float = 3.0) -> bool | None:
    """Whether a generic-password Keychain item exists (metadata lookup only, never ``-w``).

    Returns ``None`` when it cannot be determined (not macOS, lookups disabled, or ``security``
    failed to run), so callers can fall back to an unverified answer.
    """
    if not IS_MACOS or keychain_lookups_disabled():
        return None
    try:
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", service],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0:
        return True
    if proc.returncode == 44:  # errSecItemNotFound
        return False
    return None


def read_token_meta(config_dir: pathlib.Path) -> dict[str, str]:
    meta: dict[str, str] = {}
    mp = config_dir / "oauth_token.meta"
    if mp.is_file():
        for line in mp.read_text(encoding="utf-8", errors="replace").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                meta[k.strip()] = v.strip()
    return meta


def describe_auth_source(
    config_dir: pathlib.Path,
    *,
    export_config_dir: bool | None = None,
) -> tuple[str, str | None]:
    """Return (kind, expiry_or_detail) without ever touching or exposing secret bytes.

    Kinds: ``1yr-token`` (claude-hub managed setup-token), ``keychain`` (macOS Keychain login),
    ``login`` (Claude Code's ``.credentials.json`` OAuth login), or ``none``.

    On macOS the Keychain item is checked by metadata only (no password read). When
    ``export_config_dir`` is not given, a profile directory named ``.claude`` is treated as the
    default profile (no ``CLAUDE_CONFIG_DIR``), matching the registry defaults.
    """
    tf = config_dir / "oauth_token"
    try:
        if os.getenv("CLAUDE_AUTH_MODE", "").lower() not in ("keychain", "login") and tf.is_file() and tf.stat().st_size > 0:
            meta = read_token_meta(config_dir)
            exp = meta.get("approx_expires")
            return ("1yr-token", exp)
    except OSError:
        pass
    if IS_MACOS:
        exported = export_config_dir if export_config_dir is not None else pathlib.Path(config_dir).name != ".claude"
        found = keychain_item_exists(keychain_service_name(config_dir, export_config_dir=exported))
        if found is not False:
            return ("keychain", None)  # present, or unverifiable (keep the historical answer)
    if (config_dir / ".credentials.json").is_file():
        return ("login", None)
    return ("none", None)


def probe_cache_path(home: pathlib.Path | None = None) -> pathlib.Path:
    return shared_dir(home) / ".probe-cache.json"


def load_probe_cache(home: pathlib.Path | None = None) -> dict[str, dict[str, Any]]:
    cp = probe_cache_path(home)
    if not cp.is_file():
        return {}
    try:
        data = json.loads(cp.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): v for k, v in data.items() if isinstance(v, dict)}


def save_probe_cache(cache: dict[str, dict[str, Any]], home: pathlib.Path | None = None) -> None:
    cp = probe_cache_path(home)
    atomic_write_text(cp, json.dumps(cache, indent=2) + "\n", mode=0o600)


def update_probe_cache(
    updates: dict[str, dict[str, Any]] | None = None,
    *,
    remove: list[str] | None = None,
    home: pathlib.Path | None = None,
) -> None:
    """Atomically merge/remove probe-cache entries under a cross-process lock."""
    cp = probe_cache_path(home)
    with locked(cp):
        cache = load_probe_cache(home)
        for name in remove or []:
            cache.pop(name, None)
        cache.update(updates or {})
        save_probe_cache(cache, home)


def invalidate_probe_cache(account: str, home: pathlib.Path | None = None) -> None:
    if account in load_probe_cache(home):
        update_probe_cache(remove=[account], home=home)


def get_cached_probe(
    account: str,
    config_dir: pathlib.Path,
    *,
    home: pathlib.Path | None = None,
    ttl: float = PROBE_CACHE_TTL_SECONDS,
    now: float | None = None,
) -> ProbeResult | None:
    cache = load_probe_cache(home)
    entry = cache.get(account)
    if not isinstance(entry, dict):
        return None
    now = time.time() if now is None else now
    try:
        probed_at = float(entry.get("probed_at") or 0.0)
    except (TypeError, ValueError):
        return None
    if now - probed_at > ttl:
        return None
    cur_fp = _probe_fingerprint(config_dir)
    if entry.get("token_fp", "") != cur_fp:
        # Token rotated or removed -> invalidate stale cache automatically
        return None
    return ProbeResult(
        account=account,
        status=str(entry.get("status", "ERROR")),
        message=str(entry.get("message", "")),
        probed_at=probed_at,
        token_fp=cur_fp,
        cached=True,
    )


def format_age(ts: float) -> str:
    delta = max(0, int(time.time() - ts))
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    return f"{delta // 3600}h ago"


def _classify_probe_output(returncode: int, combined: str) -> tuple[str, str]:
    low = combined.lower()
    if returncode == 0:
        return ("OK", "authenticated")
    if "revoked" in low:
        return ("REVOKED", "OAuth token revoked — run `claude-hub token <account>`")
    for line in combined.splitlines():
        ll = line.lower().strip()
        if not ll or ll.startswith("ignoring "):
            continue
        if "limit" in ll or "resets" in ll:
            return ("LIMITED", "Claude reported a usage limit")
        if "failed to authenticate" in ll or "not logged in" in ll or "unauthorized" in ll:
            return ("ERROR", "Claude authentication failed")
    for line in combined.splitlines():
        s = line.strip()
        if s and not s.lower().startswith("ignoring "):
            return ("ERROR", f"Claude exited with status {returncode}")
    return ("ERROR", f"exit code {returncode}")


def probe_account(
    acc: dict[str, Any],
    *,
    home: pathlib.Path | None = None,
    timeout: int = 25,
) -> ProbeResult:
    """Run a live, non-persistent minimal auth/quota probe for a single account."""
    h = home or resolve_home()
    argv = account_command(acc, h)
    cdir = pathlib.Path(acc["config_dir"])
    fp = _probe_fingerprint(cdir)
    now = time.time()

    if len(argv) == 1 and not pathlib.Path(argv[0]).is_file():
        return ProbeResult(
            account=acc["name"],
            status="ERROR",
            message=f"missing wrapper {argv[0]} (run `claude-hub sync`)",
            probed_at=now,
            token_fp=fp,
        )

    # Probe the account itself: never through the local router, whose proactive switching or
    # 429 failover could answer with a *different* account (and which it would otherwise start).
    env = os.environ.copy()
    env["CLAUDE_HUB_PROBING"] = "1"
    env["CLAUDE_HUB_PROXY"] = "0"
    env.pop("CLAUDE_HUB_SLOT_FOR_EXEC", None)
    try:
        proc = subprocess.run(
            [*argv, "--direct", "-p", "ok", "--max-turns", "1", "--no-session-persistence"],
            env=env,
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
        status, msg = _classify_probe_output(proc.returncode, f"{proc.stdout}\n{proc.stderr}")
    except subprocess.TimeoutExpired:
        status, msg = ("TIMEOUT", f"probe timed out ({timeout}s)")
    except (OSError, subprocess.SubprocessError) as exc:
        status, msg = ("ERROR", str(exc))

    if status == "REVOKED":
        action = f"token {acc['name']}" if fp else f"launch {acc['name']} --login auth login"
        msg = f"Authorization revoked — run `claude-hub {action}`"
    if status == "OK" and not fp:
        from .ledger import database

        with database(h, write=True) as db:
            db.execute(
                "DELETE FROM windows WHERE account=? AND name='auth' AND generation='' AND seen<=?",
                (acc["name"], now),
            )

    return ProbeResult(
        account=acc["name"],
        status=status,
        message=msg,
        probed_at=time.time(),
        token_fp=fp,
        cached=False,
    )


def probe_accounts_concurrent(
    accounts: list[dict[str, Any]],
    *,
    home: pathlib.Path | None = None,
    timeout: int = 25,
) -> dict[str, ProbeResult]:
    """Probe all accounts in parallel and persist results to the TTL probe cache."""
    if not accounts:
        return {}
    workers = min(8, len(accounts))
    results: dict[str, ProbeResult] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(probe_account, acc, home=home, timeout=timeout): acc["name"] for acc in accounts}
        for fut in concurrent.futures.as_completed(futs):
            name = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:  # never let one broken profile abort the whole probe
                res = ProbeResult(
                    account=name,
                    status="ERROR",
                    message=str(exc)[:160],
                    probed_at=time.time(),
                    token_fp="",
                )
            results[res.account] = res

    with contextlib.suppress(OSError, TimeoutError):
        update_probe_cache({name: res.to_dict() for name, res in results.items()}, home=home)
    return results


def is_quota_block_likely_stale(detail: str, updated_at: float) -> bool:
    """Return True if a historical quota-limit note from jobs/*/state.json has almost certainly expired."""
    if not detail or not updated_at:
        return False
    low = detail.lower()
    age = time.time() - updated_at
    if "5-hour limit" in low and age > 5.5 * 3600:
        return True
    return bool("weekly limit" in low and age > 7.5 * 86400)


def validate_oauth_token_format(raw: str) -> str:
    token = re.sub(r"[\s\"']+", "", raw)
    if not token:
        raise ValueError("Empty token.")
    if not token.startswith(TOKEN_PREFIX) or len(token) < TOKEN_MIN_LENGTH:
        raise ValueError(
            f"Invalid 1-year setup token format (expected '{TOKEN_PREFIX}...' with length >= {TOKEN_MIN_LENGTH}, got len={len(token)})."
        )
    if not re.fullmatch(r"sk-ant-oat01-[A-Za-z0-9_-]+", token):
        raise ValueError("Token contains unexpected characters.")
    return token


def save_account_token(
    reg: dict[str, Any],
    account_name: str,
    raw_token: str,
    *,
    home: pathlib.Path | None = None,
) -> tuple[pathlib.Path, pathlib.Path, str]:
    """Validate, deduplicate, and atomically store a 1-year OAuth token (0o600)."""
    with locked(shared_dir(home or resolve_home()) / "setup"):
        return _save_token(reg, account_name, raw_token, home=home)


def _save_token(reg, account_name, raw_token, *, home):
    token = validate_oauth_token_format(raw_token)
    acc = next((a for a in reg["accounts"] if a["name"] == account_name), None)
    if acc is None:
        raise KeyError(f"Unknown account: {account_name}")

    cdir = pathlib.Path(acc["config_dir"])
    cdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    token_file = cdir / "oauth_token"
    meta_file = cdir / "oauth_token.meta"

    # Guard against accidentally pasting another account's token
    for other in reg["accounts"]:
        if other["name"] == account_name:
            continue
        odir = pathlib.Path(other["config_dir"])
        if read_token_file(odir) == token:
            raise ValueError(
                f"This exact token is already stored for account '{other['name']}' ({odir / 'oauth_token'}). "
                f"Please mint a distinct token for '{account_name}'."
            )

    atomic_write_text(token_file, token + "\n", mode=0o600)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    try:
        exp_dt = now_utc.replace(year=now_utc.year + 1)
    except ValueError:
        exp_dt = now_utc + datetime.timedelta(days=365)

    meta_text = (
        f"account={account_name}\n"
        f"alias={acc['command']}\n"
        f"email={acc.get('email', '')}\n"
        f"created_at={now_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}\n"
        f"approx_expires={exp_dt.strftime('%Y-%m-%d')}\n"
    )
    atomic_write_text(meta_file, meta_text, mode=0o600)
    invalidate_probe_cache(account_name, home=home)
    # Also invalidate cached usage telemetry so rotated tokens re-check immediately
    from claude_hub.usage import invalidate_usage_cache

    invalidate_usage_cache(account_name, home=home)

    return token_file, meta_file, mask_token(token)


def mask_token(token: str) -> str:
    """Display form of a token: the public ``sk-ant-oat01-`` prefix plus only the last 4 characters."""
    tail = token[-4:] if len(token) > len(TOKEN_PREFIX) + 8 else ""
    prefix = TOKEN_PREFIX if token.startswith(TOKEN_PREFIX) else ""
    return f"{prefix}…{tail}"


class SetupTokenError(RuntimeError):
    """``claude setup-token`` failed; ``returncode`` carries its exit status."""

    def __init__(self, message: str, returncode: int) -> None:
        super().__init__(message)
        self.returncode = returncode


# Inherited variables that would redirect or override the interactive token flow.
_SETUP_TOKEN_SCRUB_ENV = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_HUB_SLOT",
    "CLAUDE_HUB_SLOT_FOR_EXEC",
)


def interactive_setup_token(
    reg: dict[str, Any],
    account_name: str,
    *,
    home: pathlib.Path | None = None,
) -> tuple[pathlib.Path, pathlib.Path, str]:
    """Run `claude setup-token` isolated to `account_name` and save the resulting 1-year token."""
    acc = next((a for a in reg["accounts"] if a["name"] == account_name), None)
    if acc is None:
        raise KeyError(f"Unknown account: {account_name}")

    email = acc.get("email") or account_name
    cdir = acc["config_dir"]
    claude_bin = reg["claude_bin"]

    if not sys.stdin.isatty():
        raise RuntimeError(
            "Interactive token setup needs a terminal. Pipe an existing token instead: "
            f"`claude-hub token {account_name} --from-stdin` (or `--file <path>`)."
        )

    print(f"Claude Code 1-Year Token Setup — {account_name} ({email})")
    print("Ensure your browser signs into the matching account (use incognito if needed).")
    try:
        input("Press Enter to launch `claude setup-token`... ")
    except EOFError as exc:
        raise RuntimeError("Token setup cancelled (no input).") from exc

    env = os.environ.copy()
    for var in _SETUP_TOKEN_SCRUB_ENV:
        env.pop(var, None)
    if acc.get("export_config_dir", True):
        env["CLAUDE_CONFIG_DIR"] = cdir
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)

    try:
        proc = subprocess.run([claude_bin, "setup-token"], env=env, check=False)
    except OSError as exc:
        raise RuntimeError(f"Could not launch Claude Code ({claude_bin}): {exc}. Run `claude-hub doctor`.") from exc
    if proc.returncode != 0:
        raise SetupTokenError(
            f"`claude setup-token` exited with code {proc.returncode}; no token was saved.",
            proc.returncode,
        )
    print()
    for _ in range(5):
        try:
            raw = getpass.getpass(f"Paste the generated 'sk-ant-oat01-...' token for {email} (hidden): ")
        except EOFError as exc:
            raise RuntimeError("Token setup cancelled (no input).") from exc
        try:
            return save_account_token(reg, account_name, raw, home=home)
        except ValueError as exc:
            print(f"  Error: {exc} Try again (or Ctrl+C to cancel).")
    raise RuntimeError("Too many invalid token attempts; nothing was saved.")
