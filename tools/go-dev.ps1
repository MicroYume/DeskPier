# Run Go for the isolated core without changing PATH or storing caches on the OS disk.
# Usage (from the repo root): .\tools\go-dev.ps1 test ./...
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$project = Join-Path $root '.tmp\go-dev'
$pointer = Join-Path $project 'home.txt'
$dev = $env:DESKPIER_GO_HOME
if (!$dev -and (Test-Path -LiteralPath $pointer -PathType Leaf)) {
    $dev = [IO.File]::ReadAllText($pointer).Trim()
    if (!$dev) { throw 'Empty .tmp/go-dev/home.txt. Specify a Go development directory.' }
}
$external = [bool]$dev
if (!$external) { $dev = $project }
if ($dev -notmatch '^[A-Za-z]:[\\/]' -or $dev -match '[;\r\n]') {
    throw 'Use an absolute local drive path for DESKPIER_GO_HOME or .tmp/go-dev/home.txt.'
}
$dev = [IO.Path]::GetFullPath($dev)
$go = Join-Path $dev 'go\bin\go.exe'
if (!(Test-Path -LiteralPath $go -PathType Leaf)) {
    if ($external) { throw 'Missing go/bin/go.exe. Check DESKPIER_GO_HOME or .tmp/go-dev/home.txt.' }
    $installed = Get-Command go.exe -CommandType Application -ErrorAction SilentlyContinue
    if (!$installed) { throw 'Install Go on PATH or set DESKPIER_GO_HOME to the directory containing go/bin/go.exe.' }
    $go = $installed.Source
}

$local = @{
    GOENV = 'off'; GOWORK = 'off'; GOTOOLCHAIN = 'local'
    GOCACHE = "$dev\cache"; GOPATH = "$dev\packages"; GOMODCACHE = "$dev\packages\pkg\mod"
    APPDATA = "$dev\profile"; LOCALAPPDATA = "$dev\profile"
    TEMP = "$dev\temp"; TMP = "$dev\temp"; GOTMPDIR = "$dev\temp"
    PATH = "$(Split-Path -Parent $go);$env:PATH"
    GOROOT = [System.Management.Automation.Language.NullString]::Value
}
foreach ($dir in $local.APPDATA, $local.TEMP) {
    [IO.Directory]::CreateDirectory($dir) | Out-Null
}
$saved = @{}
Push-Location -LiteralPath (Join-Path $root 'core')
try {
    foreach ($key in $local.Keys) {
        $saved[$key] = [Environment]::GetEnvironmentVariable($key)
        [Environment]::SetEnvironmentVariable($key, $local[$key])
    }
    & $go @args
    $exitCode = $LASTEXITCODE
} finally {
    foreach ($key in $saved.Keys) {
        # PowerShell can coerce $null to the empty string. On modern .NET
        # that leaves a new, empty environment variable in the caller.
        $value = $saved[$key]
        if ($null -eq $value) { $value = [System.Management.Automation.Language.NullString]::Value }
        [Environment]::SetEnvironmentVariable($key, $value)
    }
    Pop-Location
}
exit $exitCode
