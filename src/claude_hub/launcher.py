"""Pure-Python account launcher (``claude-hub launch <account> [claude args...]``).

This is a faithful, cross-platform port of the POSIX ``claude-profile`` shell launcher. It powers
the generated Windows ``.cmd`` wrappers and PowerShell functions, and is used for every
programmatic launch on Windows (handoff, pool, stop). On macOS/Linux the ``/bin/sh`` launcher
stays the default because it starts a few milliseconds faster, but both share identical rules:

1. Clear any inherited ``CLAUDE_CODE_OAUTH_TOKEN`` (zero cross-account leakage).
2. Isolate ``CLAUDE_CONFIG_DIR`` per profile (unset for ``default``).
3. Inject the profile's 1-year ``oauth_token`` only into the launched process, unless
   ``--keychain``/``--login``, ``CLAUDE_AUTH_MODE=keychain``, ``setup-token`` or
   ``auth login|logout`` is used.
4. Point ``CLAUDE_CODE_TMPDIR`` at the persistent shared scratchpad (never a link).
5. Route API traffic through the local loopback ``claude-hub`` router by default so live
   sessions support zero-restart account switching, proactive rotation, and reactive failover
   (opt out with ``--direct``, ``CLAUDE_HUB_PROXY=0``, or an external ``ANTHROPIC_BASE_URL``).
6. Keep Claude Code's own permission checks unless ``--skip-permissions`` or
   ``CLAUDE_HUB_SKIP_PERMISSIONS=1`` is explicitly enabled.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from claude_hub.compat import IS_WINDOWS, exec_replace, is_executable_file, is_link, pid_alive
from claude_hub.config import ACCOUNT_NAME_RE, detect_claude_binary, registry_path
from claude_hub.paths import resolve_home, shared_dir

# Claude Code subcommands that are not inference sessions: never route or add permission flags.
MGMT_COMMANDS: frozenset[str] = frozenset(
    {
        "setup-token",
        "auth",
        "stop",
        "kill",
        "rm",
        "agents",
        "logs",
        "attach",
        "doctor",
        "install",
        "update",
        "upgrade",
        "accept-program",
        "purge",
        "mcp",
        "plugin",
        "plugins",
        "gateway",
        "auto-mode",
        "import",
        "respawn",
        "-v",
        "--version",
        "-h",
        "--help",
    }
)
PERMISSION_FLAGS: tuple[str, ...] = (
    "--dangerously-skip-permissions",
    "--permission-mode",
    "--restricted",
    "--safe-mode",
)
FALSY: frozenset[str] = frozenset({"0", "false", "off", "no"})
ROUTER_URL_RE = re.compile(r"^http://127\.0\.0\.1:\d+/r/")
HUB_INTERNAL_ENV: tuple[str, ...] = ("CLAUDE_HUB_EXE", "CLAUDE_HUB_PYTHON")


class LaunchError(RuntimeError):
    """A launch precondition failed; ``code`` is the process exit status to use."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class LaunchSpec:
    account: str
    argv: list[str]
    env: dict[str, str]
    profile_dir: pathlib.Path
    routed: bool = False
    slot: str | None = None
    notes: list[str] = field(default_factory=list)


def _load_registry_raw(home: pathlib.Path) -> dict[str, Any]:
    rp = registry_path(home)
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _registry_account(reg: dict[str, Any], account: str) -> dict[str, Any] | None:
    for acc in reg.get("accounts") or []:
        if isinstance(acc, dict) and acc.get("name") == account:
            return acc
    return None


def resolve_windows_shim(claude_bin: str) -> list[str]:
    """Turn an npm ``claude.cmd`` shim into a direct native/Node invocation.

    Running ``.cmd``/``.bat`` files sends every argument through ``cmd.exe`` re-parsing, which
    mangles prompts containing ``%``, ``^``, ``&`` or quotes. Prefer the package's native binary
    (or its Node entry point) when the shim is an npm global install.
    """
    p = pathlib.Path(claude_bin)
    if p.suffix.lower() not in (".cmd", ".bat"):
        return [claude_bin]
    pkg = p.parent / "node_modules" / "@anthropic-ai" / "claude-code"
    native = pkg / "bin" / "claude.exe"
    if native.is_file():
        return [str(native)]
    node = shutil.which("node") or (str(p.parent / "node.exe") if (p.parent / "node.exe").is_file() else None)
    for entry in ("cli.js", "cli-wrapper.cjs"):
        script = pkg / entry
        if node and script.is_file():
            return [node, str(script)]
    return [claude_bin]


def _resolve_claude_bin(env: Mapping[str, str], reg: dict[str, Any], home: pathlib.Path) -> list[str]:
    candidates = [env.get("CLAUDE_HUB_CLAUDE_BIN") or "", str(reg.get("claude_bin") or "")]
    for cand in candidates:
        if cand and is_executable_file(cand):
            return resolve_windows_shim(cand) if IS_WINDOWS else [cand]
    found = detect_claude_binary(home)
    if found == "claude" and not shutil.which("claude"):
        raise LaunchError(
            "could not locate the 'claude' binary. Install Claude Code, set CLAUDE_HUB_CLAUDE_BIN, "
            "or run 'claude-hub doctor'.",
            127,
        )
    return resolve_windows_shim(found) if IS_WINDOWS else [found]


def _parse_leading_flags(args: list[str], env: Mapping[str, str]) -> tuple[list[str], str, str, str]:
    auth_mode = env.get("CLAUDE_AUTH_MODE", "auto") or "auto"
    use_proxy = env.get("CLAUDE_HUB_PROXY", "1") or "1"
    skip_perms = env.get("CLAUDE_HUB_SKIP_PERMISSIONS", "0") or "0"
    rest = list(args)
    while rest:
        flag = rest[0]
        if flag in ("--keychain", "--login"):
            auth_mode = "keychain"
        elif flag in ("--direct", "--no-proxy"):
            use_proxy = "0"
        elif flag in ("--safe-permissions", "--ask-permissions", "--no-skip-permissions"):
            skip_perms = "0"
        elif flag == "--skip-permissions":
            skip_perms = "1"
        else:
            break
        rest.pop(0)
    return rest, auth_mode, use_proxy, skip_perms


def _router_endpoint(home: pathlib.Path) -> tuple[int, int, str] | None:
    from claude_hub.router import _read_endpoint

    ep = _read_endpoint(home)
    if ep and pid_alive(ep[0]):
        return ep
    return None


def build_launch(
    account: str,
    args: list[str],
    *,
    env: Mapping[str, str] | None = None,
    home: pathlib.Path | None = None,
    ensure_router: bool = True,
) -> LaunchSpec:
    """Compute the exact argv/env for launching Claude Code as ``account`` (no side effects
    besides creating the shared tmpdir and, when routing, starting the router daemon)."""
    account = (account or "").strip().lower()
    if account != "default" and not ACCOUNT_NAME_RE.match(account):
        raise LaunchError(f"invalid account name '{account}'", 2)

    out_env: dict[str, str] = dict(os.environ if env is None else env)
    hub_home = out_env.get("CLAUDE_HUB_HOME")
    if home is None:
        home = pathlib.Path(hub_home).expanduser() if hub_home else resolve_home()
    if hub_home:
        out_env["HOME"] = str(home)
        if IS_WINDOWS:
            out_env["USERPROFILE"] = str(home)
    for key in HUB_INTERNAL_ENV:
        out_env.pop(key, None)

    rest, auth_mode, use_proxy, skip_perms = _parse_leading_flags(args, out_env)
    shared = shared_dir(home)
    reg = _load_registry_raw(home)
    claude_cmd = _resolve_claude_bin(out_env, reg, home)

    # Persistent shared tmpdir (must be a real directory: Claude Code opens it with O_NOFOLLOW)
    tmp = pathlib.Path(out_env.get("CLAUDE_CODE_TMPDIR") or reg.get("tmpdir") or (shared / "tmp"))
    if is_link(tmp):
        raise LaunchError(f"refusing symlink CLAUDE_CODE_TMPDIR: {tmp}")
    try:
        tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise LaunchError(f"cannot create CLAUDE_CODE_TMPDIR {tmp}: {exc}") from exc

    # Profile directory & CLAUDE_CONFIG_DIR isolation
    acc = _registry_account(reg, account)
    if account == "default" or (acc is not None and not acc.get("export_config_dir", True)):
        profile_dir = pathlib.Path(acc["config_dir"]) if acc and acc.get("config_dir") else home / ".claude"
        out_env.pop("CLAUDE_CONFIG_DIR", None)
    else:
        profile_dir = home / f".claude-{account}"
        if not profile_dir.is_dir() and acc and acc.get("config_dir"):
            profile_dir = pathlib.Path(acc["config_dir"])
        if not profile_dir.is_dir():
            raise LaunchError(
                f"unknown account '{account}' (missing {profile_dir}). Run 'claude-hub status' to list "
                f"accounts or 'claude-hub add {account} <email>' to create one."
            )
        out_env["CLAUDE_CONFIG_DIR"] = str(profile_dir)

    out_env["CLAUDE_CODE_TMPDIR"] = str(tmp)
    out_env["CLAUDE_ACCOUNT_PROFILE"] = account
    for key in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_HUB_SETUP_FP", "CLAUDE_HUB_SLOT", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"):
        out_env.pop(key, None)

    first = rest[0] if rest else ""
    second = rest[1] if len(rest) > 1 else ""
    skip_token = (
        auth_mode.lower() in ("keychain", "login")
        or first == "setup-token"
        or (first == "auth" and second in ("login", "logout"))
    )
    if not skip_token:
        tf = profile_dir / "oauth_token"
        try:
            token = "".join(tf.read_text(encoding="utf-8", errors="ignore").split()) if tf.is_file() else ""
        except OSError:
            token = ""
        if token:
            if (base := out_env.get("ANTHROPIC_BASE_URL")) and not ROUTER_URL_RE.match(base):
                raise LaunchError("Refusing to inject a setup token into an external gateway. Unset ANTHROPIC_BASE_URL.", 1)
            out_env["CLAUDE_CODE_OAUTH_TOKEN"] = token
            out_env["CLAUDE_HUB_SETUP_FP"] = hashlib.sha256(token.encode()).hexdigest()[:12]

    out_env["CLAUDE_HUB_AUTH_SOURCE"] = "setup" if out_env.get("CLAUDE_CODE_OAUTH_TOKEN") else "login"
    is_mgmt = first in MGMT_COMMANDS
    skip_proxy = use_proxy.strip().lower() in FALSY or is_mgmt
    base_url = out_env.get("ANTHROPIC_BASE_URL", "")
    if base_url:
        if ROUTER_URL_RE.match(base_url):
            out_env.pop("ANTHROPIC_BASE_URL", None)  # inherited router slot from a parent session
        else:
            skip_proxy = True  # external gateway (LiteLLM, corporate proxy): preserve untouched

    preset_slot = out_env.pop("CLAUDE_HUB_SLOT_FOR_EXEC", "")
    spec = LaunchSpec(account=account, argv=[], env=out_env, profile_dir=profile_dir)

    if not skip_proxy:
        ep = _router_endpoint(home)
        if ep is None and ensure_router:
            try:
                from claude_hub.router import ensure_router_running

                ensure_router_running(home)
            except Exception as exc:  # router is resilient: fall back to direct mode if bind fails
                spec.notes.append(f"router unavailable, launching direct ({exc})")
            ep = _router_endpoint(home)
        if ep is not None:
            _, port, secret = ep
            slot = preset_slot or f"p{os.getpid()}-{int(time.time())}"
            out_env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{port}/r/{secret}/{account}/{slot}"
            out_env["CLAUDE_HUB_SLOT"] = slot
            out_env.setdefault("CLAUDE_CODE_GATEWAY_HINT_HEADERS", "1")
            spec.routed = True
            spec.slot = slot

    inject = not is_mgmt and skip_perms in ("1", "yes", "true", "on")
    if inject:
        for arg in rest:
            if arg in PERMISSION_FLAGS or arg.startswith("--permission-mode="):
                inject = False
                break

    spec.argv = [*claude_cmd, *(["--dangerously-skip-permissions"] if inject else []), *rest]
    return spec


def launch(
    account: str,
    args: list[str],
    *,
    env: Mapping[str, str] | None = None,
    home: pathlib.Path | None = None,
) -> int:
    """Launch Claude Code as ``account``. Replaces the process on POSIX; returns the exit code on Windows."""
    spec = build_launch(account, args, env=env, home=home)
    if os.environ.get("CLAUDE_HUB_DEBUG"):
        for note in spec.notes:
            print(f"claude-hub launch: {note}", file=sys.stderr)
    try:
        return exec_replace(spec.argv, spec.env)
    except FileNotFoundError as exc:
        raise LaunchError(f"could not execute {spec.argv[0]}: {exc}", 127) from exc
    except OSError as exc:
        raise LaunchError(f"could not execute {spec.argv[0]}: {exc}", 126) from exc


LAUNCH_USAGE = (
    "usage: claude-hub launch <account> [--login|--keychain] [--direct] [--safe-permissions]\n"
    "                         [claude args...]"
)


def launch_help_text() -> str:
    """Full help for ``claude-hub launch`` (it bypasses argparse so Claude Code's own flags pass through)."""
    wrapper = "claude-<account>.cmd" if IS_WINDOWS else "claude-<account>"
    return f"""{LAUNCH_USAGE}

Run Claude Code as one account. This is what every {wrapper} wrapper and shell
function calls (on macOS/Linux the wrappers use the equivalent /bin/sh launcher), so
`claude-hub launch work -p "hi"` behaves exactly like `claude-work -p "hi"`.

For each launch it:
  • clears any inherited CLAUDE_CODE_OAUTH_TOKEN and selects the account's profile
    (CLAUDE_CONFIG_DIR, unset for the default ~/.claude profile)
  • injects only that account's 1-year token, unless the interactive login is requested
  • points CLAUDE_CODE_TMPDIR at the persistent shared scratchpad
  • routes API traffic through the local claude-hub loopback router for zero-restart live
    account switching, proactive rotation and failover (opt out with --direct / CLAUDE_HUB_PROXY=0)
  • keeps Claude Code's native permission checks unless --skip-permissions is passed

claude-hub flags (must come right after the account; everything else goes to Claude Code):
  --login, --keychain       use Claude Code's interactive login (macOS Keychain, or
                            .credentials.json on Linux/Windows) instead of the 1-year token
  --direct, --no-proxy      bypass the router for this run
  --safe-permissions        don't add --dangerously-skip-permissions
  --skip-permissions        add it even when CLAUDE_HUB_SKIP_PERMISSIONS=0

Environment:
  CLAUDE_AUTH_MODE=keychain       always use the interactive login
  CLAUDE_HUB_PROXY=0              never route through the router
  CLAUDE_HUB_SKIP_PERMISSIONS=0   don't add --dangerously-skip-permissions by default
  CLAUDE_HUB_CLAUDE_BIN=<path>    use this Claude Code executable

Examples:
  claude-hub launch work
  claude-hub launch work --safe-permissions --model opus
  claude-hub launch work --direct -p "summarize this repo"
  claude-hub launch default --resume 3e9e32c0
  claude-hub launch backup --login --continue"""


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``claude-hub launch``/``exec``: arguments after the account pass through verbatim."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-h", "--help"):
        print(launch_help_text())
        return 0
    if not args:
        print(LAUNCH_USAGE, file=sys.stderr)
        print("Run `claude-hub help launch` for details.", file=sys.stderr)
        return 2
    try:
        return launch(args[0], args[1:])
    except LaunchError as exc:
        print(f"claude-hub launch: {exc}", file=sys.stderr)
        return exc.code
    except KeyboardInterrupt:
        return 130
