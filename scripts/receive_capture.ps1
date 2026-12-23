# Export one closed capture using the debug app's sandbox on this HDC target.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Target,
    [Parameter(Mandatory)][ValidatePattern('^capture_[\p{L}\p{Nd}_.-]+$')][string]$Name,
    [string]$Hdc = 'C:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\toolchains\hdc.exe',
    [switch]$InspectInterrupted
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$app = 'com.example.ar_enginevideo'
$remote = "data/storage/el2/base/haps/entry/files/$Name"
$validator = Join-Path $root 'scripts\validate_capture.py'
if (!(Test-Path -LiteralPath $Hdc -PathType Leaf)) { throw "hdc missing: $Hdc" }
$targets = @(& $Hdc list targets | ForEach-Object { $_.Trim() })
if ($LASTEXITCODE -ne 0 -or $Target -notin $targets) { throw 'Requested HDC device is not connected.' }
if (!$InspectInterrupted) {
    $raw = (& $Hdc -t $Target shell -b $app cat "$remote/manifest.json" | Out-String)
    if ($LASTEXITCODE -ne 0 -or $raw -notmatch '^\s*\{') { throw 'Cannot read capture manifest.' }
    $state = $raw | ConvertFrom-Json
    if ($state.session_id -cne $Name -or $state.status -notin @('completed','aborted')) {
        throw 'Wait for capture finalization. For a crashed session use -InspectInterrupted.'
    }
}
$dest = Join-Path $root ('captures\device_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dest | Out-Null
& $Hdc -t $Target file recv -b $app $remote $dest
if ($LASTEXITCODE -ne 0) { throw "HDC transfer failed. Inspect $dest" }
$bundle = Join-Path $dest $Name
if (!(Test-Path -LiteralPath $bundle -PathType Container)) { $bundle = $dest }
if (!(Test-Path -LiteralPath (Join-Path $bundle 'frames.jsonl') -PathType Leaf)) {
    throw "Export incomplete. Inspect $dest"
}
Write-Host "BUNDLE_PATH=$bundle"
if ($InspectInterrupted -or $state.status -eq 'aborted') {
    & python -B $validator $bundle --inspect-interrupted
} else {
    & python -B $validator $bundle --strict-v1-2
}
exit $LASTEXITCODE
