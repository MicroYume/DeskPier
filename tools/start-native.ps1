# Build a standalone Windows executable or open the local native gateway.
[CmdletBinding()]
param([switch]$BuildOnly,[switch]$Stop)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $root 'DeskPier.exe'
if ($BuildOnly -or (!(Test-Path -LiteralPath $exe -PathType Leaf) -and !$Stop)) {
    if (Get-Process -Name DeskPier -ErrorAction SilentlyContinue | Where-Object Path -EQ $exe) {
        throw 'Exit the native gateway before rebuilding.'
    }
    $cgo = [Environment]::GetEnvironmentVariable('CGO_ENABLED')
    try {
        $env:CGO_ENABLED = '0'
        & "$PSScriptRoot\go-dev.ps1" build -mod=readonly -trimpath -buildvcs=false '-ldflags=-s -w -H=windowsgui' -o $exe ./cmd/deskpier
        if ($LASTEXITCODE) { throw 'Native build failed.' }
    } finally {
        if ($null -eq $cgo) { $cgo=[System.Management.Automation.Language.NullString]::Value }
        [Environment]::SetEnvironmentVariable('CGO_ENABLED',$cgo)
    }
}
if ($BuildOnly) { return }
if ($Stop) { & $exe -stop | Out-Null; exit $LASTEXITCODE }
# Do not include tokens in the process arguments. A second launch reopens the panel.
Start-Process -FilePath $exe -WorkingDirectory $root -WindowStyle Hidden
