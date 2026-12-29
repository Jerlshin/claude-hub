"""Global Claude account identity, profile binding, and collision prevention (ADR-006).

Strictly separates six orthogonal identifiers:
  1. ``global_account_id`` — stable, pseudonymous canonical account identifier
     (``acct_v1_<hash>`` when verified via native ``oauthAccount``, ``acct_link_<id>`` when
     explicitly confirmed by the user, or ``acct_local_<hash>`` when unverified/local-only).
  2. ``local_profile`` — machine-local profile name (e.g. ``default``, ``work``, ``backup``).
  3. ``machine_id`` — stable per-computer identifier (never shared).
  4. ``credential_generation`` — local setup-token fingerprint or ``"login"`` (used ONLY for
     local auth health & revocation, NEVER as the primary key of global quota windows).
  5. ``quota_scope_id`` — provider quota scope (org digest or model-specific scope ID).
  6. ``machine_auth_status`` — per-machine credential health so a local 401 never falsely
     invalidates the global account on other machines with healthy credentials.
"""

from __future__ import annotations

import contextlib
import dataclasses
import difflib
import hashlib
import json
import pathlib
import re
import time
import uuid
from typing import Any

from .config import account_map, save_registry
from .errors import ConfigurationError
from .paths import machine_id, resolve_home


def _digest(domain: str, value: str, length: int = 16) -> str:
    return hashlib.sha256(f"claude-hub:v1:{domain}:{value}".encode()).hexdigest()[:length]


def hash_org_uuid(org_uuid: str) -> str:
    return f"org_v1_{_digest('org', org_uuid.strip().lower(), 16)}"


def hash_account_uuid(account_uuid: str) -> str:
    return f"usr_v1_{_digest('usr', account_uuid.strip().lower(), 16)}"


def hash_email(email: str) -> str:
    return f"em_v1_{_digest('email', email.strip().lower(), 16)}"


def hash_project(project: str | None) -> str | None:
    """Convert any local filesystem path or repo name into a privacy-preserving project label."""
    if not project:
        return None
    raw = str(project).strip()
    if not raw:
        return None
    # Strip any directory hierarchy so absolute paths never cross the wire
    base = pathlib.PurePosixPath(raw.replace("\\", "/")).name or raw
    # Preserve clean short repo slug plus deterministic short hash to avoid collisions
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")[:32] or "project"
    return f"{clean}#{_digest('proj', base.lower(), 6)}"


def verified_global_account_id(org_uuid: str, account_uuid: str | None = None) -> str:
    """Deterministic global ID derived from verified native Claude account + org UUIDs."""
    org_norm = org_uuid.strip().lower()
    acct_norm = (account_uuid or "").strip().lower()
    return f"acct_v1_{_digest('acct', f'{org_norm}:{acct_norm}', 16)}"


def unverified_local_global_id(mid: str, local_profile: str) -> str:
    """Distinct machine-scoped global ID for unverified setup-token-only profiles before linking."""
    return f"acct_local_{_digest('local', f'{mid}:{local_profile.strip().lower()}', 16)}"


@dataclasses.dataclass(frozen=True)
class AccountIdentity:
    local_profile: str
    global_account_id: str
    display_slug: str
    org_hash: str | None = None
    account_hash: str | None = None
    email_hash: str | None = None
    quota_scope_id: str | None = None
    billing_type: str | None = None
    rate_limit_tier: str | None = None
    verification_level: str = "unverified"  # verified | confirmed | unverified
    confirmed_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def read_native_oauth_metadata(acc: dict[str, Any], home: pathlib.Path | None = None) -> dict[str, str | None]:
    """Read native Claude Code ``oauthAccount`` fields without ever reading OAuth secrets."""
    h = home or resolve_home()
    cdir = pathlib.Path(acc["config_dir"])
    cfg = (h / ".claude.json") if not acc.get("export_config_dir", True) else (cdir / ".claude.json")
    out: dict[str, str | None] = {
        "org_uuid": None,
        "account_uuid": None,
        "email": None,
        "billing_type": None,
        "rate_limit_tier": None,
        "org_type": None,
    }
    if cfg.is_file():
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(cfg.read_text(encoding="utf-8"))
            oa = data.get("oauthAccount") if isinstance(data, dict) else None
            if isinstance(oa, dict):
                for dst, keys in (
                    ("org_uuid", ("organizationUuid",)),
                    ("account_uuid", ("accountUuid",)),
                    ("email", ("emailAddress",)),
                    ("billing_type", ("billingType", "subscriptionType")),
                    ("rate_limit_tier", ("organizationRateLimitTier", "userRateLimitTier")),
                    ("org_type", ("organizationType",)),
                ):
                    for k in keys:
                        v = oa.get(k)
                        if isinstance(v, str) and v.strip():
                            out[dst] = v.strip()
                            break
    # Fallback email hint from registry or oauth_token.meta (never overrides verified .claude.json email)
    if not out["email"]:
        reg_email = str(acc.get("email") or "").strip()
        if reg_email:
            out["email"] = reg_email
        else:
            mf = cdir / "oauth_token.meta"
            if mf.is_file():
                with contextlib.suppress(OSError):
                    for line in mf.read_text(encoding="utf-8", errors="replace").splitlines():
                        if line.startswith("email=") and line.split("=", 1)[1].strip():
                            out["email"] = line.split("=", 1)[1].strip()
                            break
    return out


def resolve_account_identity(
    acc: dict[str, Any],
    *,
    home: pathlib.Path | None = None,
    stored_row: dict[str, Any] | None = None,
) -> AccountIdentity:
    """Resolve the canonical ``AccountIdentity`` for one registered local profile."""
    h = home or resolve_home()
    mid = machine_id(h)
    name = str(acc["name"])
    meta = read_native_oauth_metadata(acc, h)

    org_uuid = meta["org_uuid"]
    acct_uuid = meta["account_uuid"]
    email = meta["email"]

    o_hash = hash_org_uuid(org_uuid) if org_uuid else None
    a_hash = hash_account_uuid(acct_uuid) if acct_uuid else None
    e_hash = hash_email(email) if email else None
    slug = str(acc.get("global_slug") or (stored_row or {}).get("display_slug") or name)

    # Tier 1: Cryptographically verified native identity from .claude.json oauthAccount
    if org_uuid:
        gid = verified_global_account_id(org_uuid, acct_uuid)
        return AccountIdentity(
            local_profile=name,
            global_account_id=gid,
            display_slug=slug,
            org_hash=o_hash,
            account_hash=a_hash,
            email_hash=e_hash,
            quota_scope_id=o_hash,
            billing_type=meta["billing_type"],
            rate_limit_tier=meta["rate_limit_tier"],
            verification_level="verified",
            confirmed_at=float((stored_row or {}).get("confirmed_at") or time.time()),
        )

    # Tier 2: Explicitly confirmed link (from accounts.json or SQLite account_identities)
    explicit_gid = str(acc.get("global_account_id") or "").strip()
    if not explicit_gid and stored_row and stored_row.get("verification_level") == "confirmed":
        explicit_gid = str(stored_row.get("global_account_id") or "").strip()
    if explicit_gid and not explicit_gid.startswith("acct_local_"):
        return AccountIdentity(
            local_profile=name,
            global_account_id=explicit_gid,
            display_slug=slug,
            org_hash=(stored_row or {}).get("org_hash"),
            account_hash=(stored_row or {}).get("account_hash"),
            email_hash=e_hash or (stored_row or {}).get("email_hash"),
            quota_scope_id=(stored_row or {}).get("quota_scope_id"),
            billing_type=meta["billing_type"] or (stored_row or {}).get("billing_type"),
            rate_limit_tier=meta["rate_limit_tier"],
            verification_level="confirmed",
            confirmed_at=float((stored_row or {}).get("confirmed_at") or time.time()),
        )

    # Tier 3: Unverified local-only identity (safe default — prevents accidental cross-machine merges!)
    return AccountIdentity(
        local_profile=name,
        global_account_id=unverified_local_global_id(mid, name),
        display_slug=slug,
        org_hash=None,
        account_hash=None,
        email_hash=e_hash,
        quota_scope_id=None,
        billing_type=meta["billing_type"],
        rate_limit_tier=meta["rate_limit_tier"],
        verification_level="unverified",
        confirmed_at=None,
    )


def sync_local_identities(
    reg: dict[str, Any],
    home: pathlib.Path | None = None,
    *,
    enqueue_sync: bool = True,
) -> list[AccountIdentity]:
    """Refresh SQLite ``account_identities`` and ``global_accounts`` for all local profiles.

    If an unverified local profile later acquires verified native ``oauthAccount`` metadata,
    its local telemetry rows are cleanly migrated from ``acct_local_*`` to ``acct_v1_*``.
    """
    from .ledger import database, enqueue_outbox, upsert_account_identity

    h = home or resolve_home()
    mid = machine_id(h)
    now = time.time()
    identities: list[AccountIdentity] = []

    with database(h, write=True) as db:
        stored_map = {
            str(r["local_profile"]): dict(r)
            for r in db.execute("SELECT * FROM account_identities")
        }
        for acc in reg.get("accounts", []):
            name = str(acc["name"])
            prev = stored_map.get(name)
            ident = resolve_account_identity(acc, home=h, stored_row=prev)
            identities.append(ident)

            old_gid = str(prev["global_account_id"]) if prev else None
            # Auto-upgrade local unverified ID -> newly verified native ID cleanly
            if (
                old_gid
                and old_gid != ident.global_account_id
                and old_gid.startswith("acct_local_")
                and ident.verification_level == "verified"
            ):
                _remap_global_account_id(db, old_gid, ident.global_account_id)

            changed = (
                prev is None
                or prev.get("global_account_id") != ident.global_account_id
                or prev.get("org_hash") != ident.org_hash
                or prev.get("email_hash") != ident.email_hash
                or prev.get("verification_level") != ident.verification_level
                or prev.get("display_slug") != ident.display_slug
            )
            upsert_account_identity(
                db,
                ident,
                priority=int(acc.get("priority", 99)),
                five_hour_applicable=bool(acc.get("five_hour_applicable", True)),
                now=now,
            )
            if enqueue_sync and changed:
                enqueue_outbox(
                    db,
                    "account_identity",
                    {
                        "global_account_id": ident.global_account_id,
                        "display_slug": ident.display_slug,
                        "local_profile": ident.local_profile,
                        "org_hash": ident.org_hash,
                        "account_hash": ident.account_hash,
                        "email_hash": ident.email_hash,
                        "billing_type": ident.billing_type,
                        "priority": int(acc.get("priority", 99)),
                        "five_hour_applicable": bool(acc.get("five_hour_applicable", True)),
                        "verification_level": ident.verification_level,
                        "machine_id": mid,
                    },
                    urgency="immediate",
                    now=now,
                )
    return identities


def _remap_global_account_id(db: Any, old_gid: str, new_gid: str) -> None:
    """Losslessly move local telemetry/windows from an unverified ID to a verified/confirmed ID."""
    if not old_gid or not new_gid or old_gid == new_gid:
        return
    for table in ("messages", "events", "quota_samples", "leases"):
        db.execute(f"UPDATE {table} SET global_account_id=? WHERE global_account_id=?", (new_gid, old_gid))
    db.execute("UPDATE switches SET from_global_id=? WHERE from_global_id=?", (new_gid, old_gid))
    db.execute("UPDATE switches SET to_global_id=? WHERE to_global_id=?", (new_gid, old_gid))
    # Merge global_windows without violating PRIMARY KEY
    for r in db.execute("SELECT * FROM global_windows WHERE global_account_id=?", (old_gid,)).fetchall():
        exists = db.execute(
            "SELECT 1 FROM global_windows WHERE global_account_id=? AND window_name=? AND scope_id=?",
            (new_gid, r["window_name"], r["scope_id"]),
        ).fetchone()
        if not exists:
            db.execute(
                "UPDATE global_windows SET global_account_id=? WHERE global_account_id=? AND window_name=? AND scope_id=?",
                (new_gid, old_gid, r["window_name"], r["scope_id"]),
            )
        else:
            db.execute(
                "DELETE FROM global_windows WHERE global_account_id=? AND window_name=? AND scope_id=?",
                (old_gid, r["window_name"], r["scope_id"]),
            )
    for r in db.execute("SELECT * FROM global_model_capabilities WHERE global_account_id=?", (old_gid,)).fetchall():
        exists = db.execute(
            "SELECT 1 FROM global_model_capabilities WHERE global_account_id=? AND model_family=?",
            (new_gid, r["model_family"]),
        ).fetchone()
        if not exists:
            db.execute(
                "UPDATE global_model_capabilities SET global_account_id=? WHERE global_account_id=? AND model_family=?",
                (new_gid, old_gid, r["model_family"]),
            )
        else:
            db.execute(
                "DELETE FROM global_model_capabilities WHERE global_account_id=? AND model_family=?",
                (old_gid, r["model_family"]),
            )
    db.execute("DELETE FROM global_accounts WHERE global_account_id=?", (old_gid,))


def link_profile_to_global(
    reg: dict[str, Any],
    local_profile: str,
    target: str,
    *,
    home: pathlib.Path | None = None,
    display_slug: str | None = None,
) -> AccountIdentity:
    """Explicitly confirm linking ``local_profile`` to a canonical global account ID or slug.

    Refuses to merge profiles with conflicting verified ``org_hash`` values.
    """
    from .ledger import database, enqueue_outbox, upsert_account_identity

    h = home or resolve_home()
    amap = account_map(reg)
    prof = local_profile.strip().lower()
    if prof not in amap:
        raise ConfigurationError(f"Unknown local profile '{local_profile}'.")
    acc = amap[prof]
    cur_ident = resolve_account_identity(acc, home=h)
    raw_target = target.strip()
    if not raw_target:
        raise ConfigurationError("Target global account ID or display slug is required.")

    now = time.time()
    mid = machine_id(h)
    with database(h, write=True) as db:
        # Look up existing global account by exact ID, display_slug, or remote binding local_profile
        target_row = db.execute(
            "SELECT * FROM global_accounts WHERE global_account_id=? OR lower(display_slug)=lower(?)",
            (raw_target, raw_target),
        ).fetchone()
        if target_row is None:
            bind_row = db.execute(
                "SELECT global_account_id FROM cloud_profile_bindings WHERE lower(local_profile)=lower(?) LIMIT 1",
                (raw_target,),
            ).fetchone()
            if bind_row:
                target_row = db.execute(
                    "SELECT * FROM global_accounts WHERE global_account_id=?",
                    (bind_row["global_account_id"],),
                ).fetchone()

        if target_row is not None:
            target_gid = str(target_row["global_account_id"])
            target_org = target_row["org_hash"]
            if cur_ident.org_hash and target_org and cur_ident.org_hash != target_org:
                raise ConfigurationError(
                    f"Refusing to link '{prof}' ({cur_ident.org_hash}) to '{target_gid}' ({target_org}): "
                    "verified organizations differ! These are distinct Claude accounts."
                )
            final_slug = display_slug or str(target_row["display_slug"] or prof)
            final_org = cur_ident.org_hash or target_org
            final_acct_hash = cur_ident.account_hash or target_row["account_hash"]
            final_email_hash = cur_ident.email_hash or target_row["email_hash"]
            ver_lvl = "verified" if final_org else "confirmed"
        else:
            # Creating a new user-confirmed global account slug/ID
            if raw_target.startswith(("acct_v1_", "acct_link_")):
                target_gid = raw_target
                final_slug = display_slug or prof
            else:
                target_gid = f"acct_link_{uuid.uuid4().hex[:16]}"
                final_slug = display_slug or raw_target
            final_org = cur_ident.org_hash
            final_acct_hash = cur_ident.account_hash
            final_email_hash = cur_ident.email_hash
            ver_lvl = "verified" if final_org else "confirmed"

        if cur_ident.global_account_id != target_gid:
            _remap_global_account_id(db, cur_ident.global_account_id, target_gid)

        linked = AccountIdentity(
            local_profile=prof,
            global_account_id=target_gid,
            display_slug=final_slug,
            org_hash=final_org,
            account_hash=final_acct_hash,
            email_hash=final_email_hash,
            quota_scope_id=final_org or cur_ident.quota_scope_id,
            billing_type=cur_ident.billing_type,
            rate_limit_tier=cur_ident.rate_limit_tier,
            verification_level=ver_lvl,
            confirmed_at=now,
        )
        upsert_account_identity(
            db,
            linked,
            priority=int(acc.get("priority", 99)),
            five_hour_applicable=bool(acc.get("five_hour_applicable", True)),
            now=now,
        )
        enqueue_outbox(
            db,
            "account_identity",
            {
                "global_account_id": linked.global_account_id,
                "display_slug": linked.display_slug,
                "local_profile": prof,
                "org_hash": linked.org_hash,
                "account_hash": linked.account_hash,
                "email_hash": linked.email_hash,
                "billing_type": linked.billing_type,
                "priority": int(acc.get("priority", 99)),
                "five_hour_applicable": bool(acc.get("five_hour_applicable", True)),
                "verification_level": linked.verification_level,
                "machine_id": mid,
            },
            urgency="immediate",
            now=now,
        )

    # Persist confirmed link in local accounts.json too so it survives local DB resets
    acc["global_account_id"] = linked.global_account_id
    acc["global_slug"] = linked.display_slug
    save_registry(reg, home=h)
    return linked


def inspect_identity_diagnostics(
    reg: dict[str, Any],
    home: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Return complete local-to-global mapping, suggested links, and profile-name collision alerts."""
    from .ledger import database

    h = home or resolve_home()
    mid = machine_id(h)
    local_idents = sync_local_identities(reg, h, enqueue_sync=False)

    with database(h, write=False) as db:
        global_accts = [dict(r) for r in db.execute("SELECT * FROM global_accounts ORDER BY priority, display_slug")]
        bindings = [dict(r) for r in db.execute("SELECT * FROM cloud_profile_bindings ORDER BY machine_id, local_profile")]

    g_by_id = {g["global_account_id"]: g for g in global_accts}
    suggestions: list[dict[str, Any]] = []
    collisions: list[dict[str, Any]] = []

    # Detect profile-name collisions across machines (same local_profile name, different verified orgs!)
    by_profile_name: dict[str, list[dict[str, Any]]] = {}
    for b in bindings:
        by_profile_name.setdefault(str(b["local_profile"]), []).append(b)
    for prof_name, rows in by_profile_name.items():
        distinct_gids = sorted({str(r["global_account_id"]) for r in rows})
        if len(distinct_gids) > 1:
            distinct_orgs = {
                g_by_id.get(g, {}).get("org_hash")
                for g in distinct_gids
                if g_by_id.get(g, {}).get("org_hash")
            }
            if len(distinct_orgs) > 1:
                collisions.append(
                    {
                        "local_profile": prof_name,
                        "global_account_ids": distinct_gids,
                        "message": (
                            f"Local profile name '{prof_name}' maps to different verified organizations across machines "
                            "(kept safely separate; never auto-merged)."
                        ),
                    }
                )

    # Suggest links for unverified local profiles against remote global accounts
    local_gids = {i.global_account_id for i in local_idents}
    for ident in local_idents:
        if ident.verification_level != "unverified":
            continue
        for g in global_accts:
            gid = str(g["global_account_id"])
            if gid in local_gids:
                continue
            reason = None
            if ident.email_hash and g.get("email_hash") and ident.email_hash == g["email_hash"]:
                reason = "matching email hash"
            else:
                slug = str(g.get("display_slug") or "").lower()
                lp = ident.local_profile.lower()
                ratio = difflib.SequenceMatcher(None, lp, slug).ratio()
                if lp == slug or ratio >= 0.72 or (len(lp) >= 4 and (lp in slug or slug in lp)):
                    reason = f"similar profile name ('{ident.local_profile}' ~ '{slug}')"
            if reason:
                suggestions.append(
                    {
                        "local_profile": ident.local_profile,
                        "candidate_global_id": gid,
                        "candidate_slug": g.get("display_slug"),
                        "reason": reason,
                        "command": f"claude-hub accounts link {ident.local_profile} {g.get('display_slug') or gid}",
                    }
                )

    return {
        "machine_id": mid,
        "local_identities": [i.to_dict() for i in local_idents],
        "global_accounts": global_accts,
        "profile_bindings": bindings,
        "suggestions": suggestions,
        "collisions": collisions,
    }


def local_to_global_map(reg: dict[str, Any], home: pathlib.Path | None = None) -> dict[str, str]:
    """Fast lookup ``local_profile -> global_account_id`` without triggering network or sync."""
    from .ledger import database

    h = home or resolve_home()
    stored: dict[str, dict[str, Any]] = {}
    with contextlib.suppress(Exception), database(h, write=False) as db:
        stored = {str(r["local_profile"]): dict(r) for r in db.execute("SELECT * FROM account_identities")}
    out: dict[str, str] = {}
    for acc in reg.get("accounts", []):
        name = str(acc["name"])
        ident = resolve_account_identity(acc, home=h, stored_row=stored.get(name))
        out[name] = ident.global_account_id
    return out


def global_to_local_map(reg: dict[str, Any], home: pathlib.Path | None = None) -> dict[str, str]:
    """Reverse lookup ``global_account_id -> local_profile`` for accounts present on this machine."""
    return {gid: prof for prof, gid in local_to_global_map(reg, home).items()}
