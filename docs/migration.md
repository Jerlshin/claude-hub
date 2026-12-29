# Migration & Rollback Guide (v0.4 / v0.5 / v1.0 → v1.1)

Upgrading to `claude-hub v1.1.0` is non-destructive, preserves all existing accounts, tokens, shared transcripts, tasks, scratchpads, router configs, encrypted folder/Git sync stores, and SQLite analytics, and includes automatic pre-migration backups (`activity.sqlite3.v1.bak` / `activity.sqlite3.v2.bak`) with verified rollback.

---

## Upgrading from v1.0.x to v1.1.0

1. **Install v1.1.0**:
   ```sh
   uv tool install --force https://github.com/Jerlshin/claude-hub/releases/download/v1.1.0/claude_hub-1.1.0-py3-none-any.whl
   ```
   (From a local checkout: `uv tool install --force --editable .` or `./scripts/install.sh` / `.\scripts\install.ps1`.)
2. **Refresh launchers & verify**:
   ```sh
   claude-hub --version
   claude-hub sync
   claude-hub doctor
   claude-hub accounts identity
   ```
   - On first DB open, `activity.sqlite3` automatically backs up Schema v2 to `~/.claude-shared/local/activity.sqlite3.v2.bak` (`0600`) and upgrades losslessly to **Schema v3** (WAL mode).
   - If the live router is running, upgrade it without dropping streams via `claude-router upgrade`.
3. **Optional — enable real-time Cloudflare Free-tier coordination**:
   See [docs/cloud-deployment.md](cloud-deployment.md) to deploy `cloud/` ($0/month), enroll your computers (`sync init https://...` / `sync invite` / `sync join`), and confirm any setup-token-only profile links via `claude-hub accounts link`.

### Rollback from v1.1.0 to v1.0.0

```sh
claude-hub sync daemon stop
claude-hub router stop
python3 -c "from claude_hub.ledger import rollback_v3_to_v2; print(rollback_v3_to_v2())"
uv tool install --force https://github.com/Jerlshin/claude-hub/releases/download/v1.0.0/claude_hub-1.0.0-py3-none-any.whl
claude-hub sync
claude-hub doctor
```

---

## Upgrading from v0.5.x to v1.1.0

1. **Optional private backup**: Copy `~/.claude-shared/local/activity.sqlite3` privately if desired (`v1.0.0` also creates `~/.claude-shared/local/activity.sqlite3.v1.bak` automatically with mode `0600` before altering any table).
2. **Install v1.0.0**:
   ```sh
   uv tool install --force https://github.com/Jerlshin/claude-hub/releases/download/v1.0.0/claude_hub-1.0.0-py3-none-any.whl
   ```
   (From a local checkout: `uv tool install --force --editable .` or `./scripts/install.sh` / `.\scripts\install.ps1`.)
3. **Refresh launchers & verify**:
   ```sh
   claude-hub --version
   claude-hub sync
   claude-hub doctor
   ```
   - On first DB open, `activity.sqlite3` automatically migrates from Schema v1 to Schema v2 (WAL mode) while retaining every historical message, event, window, and offset row.
   - `claude-hub sync` updates `claude-profile` and all `claude-<account>` wrappers to re-enable live loopback routing by default (`CLAUDE_HUB_PROXY=1`).
4. **Verify live routing & analytics**:
   ```sh
   claude-hub run --dry-run --json
   claude-hub stats --range 7d
   claude-hub tui
   ```
5. **Optional — enable encrypted cross-machine sync**:
   ```sh
   claude-hub sync init ~/Sync/claude-hub --backend folder   # on Machine 1
   claude-hub sync join ~/Sync/claude-hub                    # on Machine 2
   claude-hub sync now
   ```

---

## Upgrading from v0.4.x to v1.0.0

1. **Finish or pause active v0.4 routed work**, then stop the v0.4 router once idle:
   ```sh
   claude-router stop
   ```
   (Routers from `v0.4.0` support zero-downtime handover once `v1.0.0` is installed via `claude-router upgrade`, though stopping cleanly before a major upgrade is safest.)
2. **Install v1.0.0** and refresh generated assets:
   ```sh
   uv tool install --force https://github.com/Jerlshin/claude-hub/releases/download/v1.0.0/claude_hub-1.0.0-py3-none-any.whl
   claude-hub sync
   claude-hub doctor
   ```
3. **Note on permissions default**: Inherited from `v0.5.0`, `v1.0.0` respects Claude Code's native permission defaults (`CLAUDE_HUB_SKIP_PERMISSIONS=0`) rather than silently injecting `--dangerously-skip-permissions`. Pass `--dangerously-skip-permissions`, `--skip-permissions`, or set `CLAUDE_HUB_SKIP_PERMISSIONS=1` explicitly when desired.
4. **Optional native telemetry**: Run `claude-hub statusline --install` and `claude-hub observe --install` so direct (`--direct`) sessions also feed the SQLite analytics ledger.

---

## Rollback to v0.5.0 or v0.4.0

If you ever need to downgrade:

1. **Stop the v1.0.0 router** (drains in-flight responses gracefully):
   ```sh
   claude-hub router stop
   ```
2. **Restore SQLite Schema v1** (when downgrading to `v0.5.0`, using the automatic backup created before migration):
   ```sh
   python3 -c "from claude_hub.ledger import rollback_v2_to_v1; print(rollback_v2_to_v1())"
   ```
   *(Or manually copy `~/.claude-shared/local/activity.sqlite3.v1.bak` over `~/.claude-shared/local/activity.sqlite3` and remove `-wal`/`-shm` sidecars.)*
3. **Reinstall the previous wheel and refresh wrappers**:
   ```sh
   uv tool install --force https://github.com/Jerlshin/claude-hub/releases/download/v0.5.0/claude_hub-0.5.0-py3-none-any.whl
   claude-hub sync
   claude-hub doctor
   ```

Profiles (`~/.claude*`), OAuth tokens, shared transcripts, tasks, and scratchpads are untouched by upgrades or rollbacks.
