# Installs ClaudeBrain for Claude Code (CLI + desktop app) on Windows (Linux, macOS: install-claude.sh):
# venv + memory in %USERPROFILE%\.claudebrain, daemon on 127.0.0.1:47812.
# Adds: MCP server "claudebrain" (user scope), hooks in ~/.claude/settings.json, /brain /review /remember,
# and the Chat tab MCP server in Claude Desktop's config.
# Run in PowerShell:  powershell -ExecutionPolicy Bypass -File install-claude.ps1
$ErrorActionPreference = "Stop"
$Here  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Brain = if ($env:CLAUDEBRAIN_HOME) { $env:CLAUDEBRAIN_HOME } else { Join-Path $env:USERPROFILE ".claudebrain" }
$Port  = if ($env:CLAUDEBRAIN_PORT) { $env:CLAUDEBRAIN_PORT } else { "47812" }
$CC    = if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $env:USERPROFILE ".claude" }

# Python 3.11+: the py launcher first, else python on PATH
$PyExe = $null; $PyArgs = @()
foreach ($c in @(@{ exe = "py"; args = @("-3") }, @{ exe = "python"; args = @() })) {
  if (-not (Get-Command $c.exe -ErrorAction SilentlyContinue)) { continue }
  $a = $c.args
  & $c.exe @a -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
  if ($LASTEXITCODE -eq 0) { $PyExe = $c.exe; $PyArgs = $a; break }
}
if (-not $PyExe) { throw "Python 3.11+ is required: install it from python.org (tick 'Add to PATH') or run: winget install Python.Python.3.12" }
if (-not (Get-Command claude -ErrorAction SilentlyContinue)) { throw "claude (Claude Code CLI) not found on PATH" }

New-Item -ItemType Directory -Force -Path (Join-Path $Brain "bin") | Out-Null
$Venv = Join-Path $Brain "venv"
if (-not (Test-Path $Venv)) { & $PyExe @PyArgs -m venv $Venv }
$Py = Join-Path $Venv "Scripts\python.exe"
& $Py -m pip install -q -e $Here
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# optional meaning search: $env:CLAUDEBRAIN_EMBED = yes|no skips the question
$Embed = "$env:CLAUDEBRAIN_EMBED"
& $Py -c "import fastembed" 2>$null
if ($LASTEXITCODE -eq 0) { $Embed = "installed" }
elseif (-not $Embed -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected) {
  $Embed = Read-Host 'Install meaning search (fastembed, ~250 MB with its model; finds "connection hangs" for "socket timeout")? [y/N]'
}
if ($Embed -match '^[yY]') {
  & $Py -m pip install -q fastembed
  if ($LASTEXITCODE -eq 0) { $Embed = "yes" } else { Write-Host "fastembed install failed: keyword search only"; $Embed = "no" }
} elseif ($Embed -ne "installed") { $Embed = "no" }

# optional tray icon: $env:CLAUDEBRAIN_TRAY = yes|no skips the question
$Tray = "$env:CLAUDEBRAIN_TRAY"
& $Py -c "import pystray, PIL" 2>$null
if ($LASTEXITCODE -eq 0) { $Tray = "installed" }
elseif (-not $Tray -and [Environment]::UserInteractive -and -not [Console]::IsInputRedirected) {
  $Tray = Read-Host 'Install the tray icon (pystray + pillow, ~10 MB; starts at login)? [y/N]'
}
if ($Tray -match '^[yY]') {
  & $Py -m pip install -q pystray pillow
  if ($LASTEXITCODE -eq 0) { $Tray = "yes" } else { Write-Host "tray install failed: skipped"; $Tray = "no" }
} elseif ($Tray -ne "installed") { $Tray = "no" }

# a daemon still running the old code would get requests from the new hooks: stop it, the next hook starts the new one
$DaemonFile = Join-Path $Brain "run\daemon.json"
if (Test-Path $DaemonFile) {
  $Old = (Get-Content $DaemonFile -Raw | ConvertFrom-Json).pid
  $Proc = Get-CimInstance Win32_Process -Filter "ProcessId = $Old" -ErrorAction SilentlyContinue
  if ($Proc -and $Proc.CommandLine -match "claudebrain") {
    Stop-Process -Id $Old -Force
    Write-Host "stopped the running claudebrain daemon (pid $Old); the next Claude Code prompt starts the new one"
  }
}

$Config = Join-Path $Brain "config.toml"
if (-not (Test-Path $Config)) {
  (Get-Content (Join-Path $Here "config.example.toml")) -replace '^port = [0-9]+', "port = $Port" |
    Set-Content -Encoding UTF8 $Config
}

# wrappers pin CLAUDEBRAIN_HOME; -P: never import from the current folder
$Bin = Join-Path $Brain "bin"
$Wrappers = @{ "claudebrain.cmd" = "claudebrain %*"; "claudebrain-hook.cmd" = "claudebrain.claudecode";
               "claudebrain-mcp.cmd" = "claudebrain.mcp_stdio" }
foreach ($name in $Wrappers.Keys) {
  Set-Content -Encoding ASCII (Join-Path $Bin $name) "@echo off`r`nset `"CLAUDEBRAIN_HOME=$Brain`"`r`n`"$Py`" -P -m $($Wrappers[$name])`r`n"
}

$Token = (& (Join-Path $Bin "claudebrain.cmd") token | Out-String).Trim()
claude mcp remove -s user claudebrain 2>$null | Out-Null
claude mcp add -s user -t http claudebrain "http://127.0.0.1:$Port/mcp" -H "Authorization: Bearer $Token"

# Claude Code runs hooks and !`...` through Git Bash: forward slashes work there and in cmd.
# shortcut: a space in the user folder name breaks the unquoted /brain command; quote it if that bites.
$Fwd = { param($p) $p -replace '\\', '/' }
& $Py -m claudebrain.setup_claude --cc $CC `
  --cli (& $Fwd (Join-Path $Bin "claudebrain.cmd")) `
  --hook (& $Fwd (Join-Path $Bin "claudebrain-hook.cmd")) `
  --desktop-command $Py --desktop-home $Brain
if ($LASTEXITCODE -ne 0) { throw "setting up Claude Code failed" }

if ($Embed -eq "yes") {
  Write-Host "downloading the embedding model (once)..."
  & (Join-Path $Bin "claudebrain.cmd") rebuild
  if ($LASTEXITCODE -ne 0) { Write-Host "model download failed: run claudebrain rebuild later" }
}

if ($Tray -eq "yes" -or $Tray -eq "installed") {
  & (Join-Path $Bin "claudebrain.cmd") tray --install
  if ($LASTEXITCODE -ne 0) { Write-Host "tray setup failed: run claudebrain tray --install later" }
}

Write-Host @"
Installed ClaudeBrain for Claude Code.
  memory + venv : $Brain   (daemon on 127.0.0.1:$Port)
  CLI           : $Bin\claudebrain.cmd
  MCP server    : claudebrain (user scope)   hooks: $CC\settings.json (backup: settings.json.bak-claudebrain)
  commands      : /brain /review /remember
  tray icon     : $Tray   (later: $Venv\Scripts\pip.exe install pystray pillow, then claudebrain tray --install)
  meaning search: $Embed   (later: $Venv\Scripts\pip.exe install fastembed, then claudebrain rebuild)

Background model (lessons, consolidation, review): Claude through the claude CLI and your Claude login
(Pro plan works, counts toward its usage limits). No API key needed.
"@
