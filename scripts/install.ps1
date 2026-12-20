#Requires -Version 5.1
<#
.SYNOPSIS
    Installs claude-hub on Windows (PowerShell 5.1+ or PowerShell 7+).

.DESCRIPTION
    Installs claude-hub with uv (preferred), pipx, or pip --user, then makes sure
    %USERPROFILE%\.local\bin (where claude-hub writes its account wrappers) is on your user PATH.

        irm https://raw.githubusercontent.com/Jerlshin/claude-hub/main/scripts/install.ps1 | iex
        .\scripts\install.ps1            # from a local checkout

.PARAMETER Source
    Optional pip-compatible source (local path or git+https URL). Defaults to the local checkout
    when run from inside the repository, otherwise the GitHub repository.
#>
[CmdletBinding()]
param(
    [string]$Source = ''
)

function Install-ClaudeHub {
    param([string]$Source)

    # Scoped to this function: never leaks into the caller's session when run via `irm | iex`.
    $ErrorActionPreference = 'Stop'

    $repoUrl = if ($env:CLAUDE_HUB_REPO) { $env:CLAUDE_HUB_REPO } else { 'https://github.com/Jerlshin/claude-hub.git' }

    function Write-Step([string]$Message) { Write-Host '==> ' -ForegroundColor Cyan -NoNewline; Write-Host $Message }
    function Write-Warn([string]$Message) { Write-Host '!  ' -ForegroundColor Yellow -NoNewline; Write-Host $Message }

    if (-not $Source) {
        $Source = "git+$repoUrl"
        if ($PSScriptRoot) {
            $root = Split-Path -Parent $PSScriptRoot
            $pyproject = Join-Path $root 'pyproject.toml'
            if ((Test-Path $pyproject) -and (Select-String -Quiet -Path $pyproject -Pattern 'name = "claude-hub"')) {
                $Source = $root
            }
        }
    }

    Write-Step "Installing claude-hub from: $Source"
    if ($Source -like 'git+*' -and -not (Get-Command git -ErrorAction SilentlyContinue)) {
        throw 'git is required to install from GitHub (winget install --id Git.Git), or clone the repo and run .\scripts\install.ps1.'
    }

    function Test-Python([string]$Exe, [string[]]$PrefixArgs) {
        try {
            & $Exe @PrefixArgs -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>$null | Out-Null
            return ($LASTEXITCODE -eq 0)
        } catch {
            return $false
        }
    }

    if (Get-Command uv -ErrorAction SilentlyContinue) {
        & uv tool install --force $Source
    } elseif (Get-Command pipx -ErrorAction SilentlyContinue) {
        & pipx install --force $Source
    } elseif ((Get-Command py -ErrorAction SilentlyContinue) -and (Test-Python 'py' @('-3'))) {
        & py -3 -m pip install --user --upgrade $Source
    } elseif ((Get-Command python -ErrorAction SilentlyContinue) -and (Test-Python 'python' @())) {
        & python -m pip install --user --upgrade $Source
    } else {
        throw 'Python 3.10+ (or uv / pipx) is required. Recommended: powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"'
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Installation failed (exit code $LASTEXITCODE)."
    }

    # claude-hub writes its .cmd account wrappers to %USERPROFILE%\.local\bin: make sure it is on PATH.
    # The user PATH is edited in the registry with DoNotExpandEnvironmentNames and written back as
    # REG_EXPAND_SZ, so existing %VARIABLE% entries are preserved (the [Environment] API would expand them).
    $binDir = Join-Path $env:USERPROFILE '.local\bin'
    New-Item -ItemType Directory -Force -Path $binDir | Out-Null
    $envKey = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey('Environment', $true)
    if ($null -eq $envKey) { $envKey = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment') }
    try {
        $userPath = [string]$envKey.GetValue('Path', '', [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $entries = @()
        if ($userPath) { $entries = @($userPath -split ';' | Where-Object { $_ }) }
        $present = $entries | Where-Object {
            [Environment]::ExpandEnvironmentVariables($_).TrimEnd('\') -ieq $binDir.TrimEnd('\')
        }
        if (-not $present) {
            $newPath = (@($binDir) + $entries) -join ';'
            $envKey.SetValue('Path', $newPath, [Microsoft.Win32.RegistryValueKind]::ExpandString)
            # Broadcast WM_SETTINGCHANGE (via a throwaway variable) so new terminals see the change
            [Environment]::SetEnvironmentVariable('CLAUDE_HUB_PATH_REFRESH', '1', 'User')
            [Environment]::SetEnvironmentVariable('CLAUDE_HUB_PATH_REFRESH', $null, 'User')
            Write-Step "Added $binDir to your user PATH (open a new terminal to pick it up)."
        }
    } finally {
        $envKey.Close()
    }
    if (-not (($env:Path -split ';') -contains $binDir)) {
        $env:Path = "$binDir;$env:Path"
    }

    Write-Host ''
    Write-Host 'Installed claude-hub successfully!' -ForegroundColor Green

    if (-not (Get-Command claude-hub -ErrorAction SilentlyContinue)) {
        Write-Warn "claude-hub is not on PATH yet. For uv run 'uv tool update-shell'; for pipx run 'pipx ensurepath'; then open a new terminal."
    }
    if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
        Write-Warn "Claude Code ('claude') was not found on PATH. Install it first: https://docs.anthropic.com/en/docs/claude-code"
    }

    # Upgrades: refresh the launcher, wrappers and shell loaders generated by the previous version.
    $hubHome = if ($env:CLAUDE_HUB_HOME) { $env:CLAUDE_HUB_HOME } else { $env:USERPROFILE }
    if (Test-Path (Join-Path $hubHome '.claude-shared\accounts.json')) {
        $hub = Get-Command claude-hub -ErrorAction SilentlyContinue
        if ($hub) {
            Write-Step 'Existing setup found: refreshing generated launchers (claude-hub sync)'
            & $hub.Source sync
            if ($LASTEXITCODE -ne 0) { Write-Warn "'claude-hub sync' failed; run it manually after fixing the reported problem." }
        } else {
            Write-Warn "Existing setup found: run 'claude-hub sync' in a new terminal to refresh your launchers."
        }
    }

    Write-Host ''
    Write-Host 'Next steps' -ForegroundColor White
    Write-Host '  1. claude-hub init --install-shell --shell powershell   # discover profiles & hook your $PROFILE'
    Write-Host '  2. . $PROFILE                                            # reload (or open a new terminal)'
    Write-Host '  3. claude-hub doctor --probe                             # verify links & every account''s auth'
    Write-Host ''
    Write-Host 'Note: if PowerShell refuses to load your profile, run:' -ForegroundColor DarkGray
    Write-Host '  Set-ExecutionPolicy -Scope CurrentUser RemoteSigned' -ForegroundColor DarkGray
}

Install-ClaudeHub -Source $Source
