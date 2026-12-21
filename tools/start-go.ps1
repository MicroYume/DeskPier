# Source checkout only. Never replace a live worker or silently open a Python instance.
[CmdletBinding()]
param([switch]$BuildOnly)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$output = Join-Path $root '.tmp\go-dev'
$engine = $env:DESKPIER_MCP_ENGINE
$cgo = $env:CGO_ENABLED
Push-Location -LiteralPath $root
try {
    if (!$BuildOnly) {
        if (!(Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Run the project dependency installer first.' }
        & $python -B -X utf8 -c 'from gateway.control import online; raise SystemExit(10 if online() else 0)'
        if ($LASTEXITCODE -eq 10) { throw 'DeskPier is already running. Stop it from the tray before switching engines.' }
        if ($LASTEXITCODE) { throw 'Could not check gateway status.' }
    }
    $env:CGO_ENABLED = '0'
    # Compile all three entry points together. Avoid embedding checkout and
    # toolchain paths, local VCS metadata or unused debug symbols in the exes.
    [void][IO.Directory]::CreateDirectory($output)
    & "$PSScriptRoot\go-dev.ps1" build -mod=readonly -trimpath -buildvcs=false '-ldflags=-s -w' -o $output `
        ./cmd/deskpier-stdio ./cmd/deskpier-http ./cmd/deskpier-job
    if ($LASTEXITCODE) { throw 'Go build failed. No services were started.' }
    if (!$BuildOnly) {
        $env:DESKPIER_MCP_ENGINE = 'go'
        & $python -B -X utf8 -m gateway.control open
        if ($LASTEXITCODE) { throw 'DeskPier launch failed.' }
    }
} finally {
    $env:DESKPIER_MCP_ENGINE = $engine
    $env:CGO_ENABLED = $cgo
    Pop-Location
}
