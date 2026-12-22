# Installs CodeRAG for the current user: no admin rights, no Python needed.
#   %LOCALAPPDATA%\Programs\coderag   the program directory (swapped in, kept as .old until done), added to the user PATH
# Usage: powershell -ExecutionPolicy Bypass -File install.ps1 [-Uninstall]
param([switch]$Uninstall)
$ErrorActionPreference = 'Stop'

$root = Join-Path $env:LOCALAPPDATA 'Programs\coderag'

function Get-UserPath { [Environment]::GetEnvironmentVariable('Path', 'User') }
function Remove-FromUserPath {
    $kept = @((Get-UserPath) -split ';' | Where-Object { $_ -and ($_.TrimEnd('\') -ne $root) })
    [Environment]::SetEnvironmentVariable('Path', ($kept -join ';'), 'User')
}

if ($Uninstall) {
    if (Test-Path "$root\coderag.exe") {
        try { & "$root\coderag.exe" service uninstall } catch { Write-Host "service uninstall skipped: $_" }
    }
    Remove-FromUserPath
    Remove-Item -Recurse -Force $root, "$root.old", "$root.new" -ErrorAction SilentlyContinue
    Write-Host "Removed $root and its PATH entry."
    Write-Host "Indexes and config stay ($env:LOCALAPPDATA\coderag, $env:APPDATA\coderag); delete them by hand."
    exit 0
}

$src = Join-Path $PSScriptRoot 'coderag'
if (-not (Test-Path "$src\coderag.exe")) {
    throw "$src\coderag.exe not found: run this from the unpacked release"
}

# A running exe can't be replaced; name the culprit instead of failing half-way.
$running = @(Get-Process -ErrorAction SilentlyContinue | Where-Object {
        $_.Path -and $_.Path.StartsWith("$root\", [StringComparison]::OrdinalIgnoreCase)
    })
if ($running.Count -gt 0) {
    throw "coderag is running ($($running.Count) process(es) from $root): run 'coderag service stop' and close MCP clients, then retry"
}

New-Item -ItemType Directory -Force (Split-Path $root) | Out-Null
Remove-Item -Recurse -Force "$root.new", "$root.old" -ErrorAction SilentlyContinue
Copy-Item -Recurse $src "$root.new"
$hadOld = Test-Path $root
try {
    if ($hadOld) { Move-Item $root "$root.old" }
    Move-Item "$root.new" $root
    & "$root\coderag.exe" --version | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "the new program doesn't start" }
} catch {
    Remove-Item -Recurse -Force $root, "$root.new" -ErrorAction SilentlyContinue
    if ($hadOld) { Move-Item "$root.old" $root }
    throw "install failed ($_); the previous install was restored"
}
Remove-Item -Recurse -Force "$root.old" -ErrorAction SilentlyContinue

# Downloaded zips mark every file; SmartScreen would otherwise prompt per exe/dll.
Get-ChildItem -Recurse -File $root | Unblock-File

$onPath = (Get-UserPath) -split ';' | Where-Object { $_ -and ($_.TrimEnd('\') -eq $root) }
if (-not $onPath) {
    $cur = Get-UserPath
    $new = if ($cur) { "$cur;$root" } else { $root }
    [Environment]::SetEnvironmentVariable('Path', $new, 'User')
    Write-Host "Added $root to your user PATH (open a new terminal to pick it up)."
}

Write-Host "Installed $(& "$root\coderag.exe" --version) to $root"
Write-Host "Running MCP servers still use the old build: reconnect them (Claude Code: /mcp -> coderag -> reconnect, or restart the session)."
$example = Join-Path $PSScriptRoot 'contrib\config.example.toml'
Write-Host @"

Next steps:
  coderag init                 # choose the projects root to index and watch (default ~\Projects)
  coderag llama-install        # fetch llama.cpp's llama-server (the embedder)
  coderag embed-server --download-only   # fetch the embedding model
  coderag service install      # Task Scheduler: embed server + watcher
  coderag mcp-install --list   # then: coderag mcp-install <client>
The embed server picks a free port by itself and remembers it; nothing to configure.
Every other setting is optional; $example lists all keys.
Update later with: coderag update
"@
