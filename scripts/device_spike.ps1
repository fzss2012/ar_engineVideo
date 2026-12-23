# Install and launch the capture app on a connected HarmonyOS device.
# Run from the project root:  .\scripts\device_spike.ps1
param(
    [string]$Hap = "entry\build\default\outputs\default\entry-default-signed.hap",
    [string]$BundleName = "com.example.ar_enginevideo",
    [string]$Ability = "EntryAbility",
    [string]$Target = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$hdc = "C:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\toolchains\hdc.exe"
$hapPath = if ([System.IO.Path]::IsPathRooted($Hap)) { $Hap } else { Join-Path $root $Hap }

if (-not (Test-Path $hdc)) {
    throw "hdc not found: $hdc"
}
if (-not (Test-Path $hapPath)) {
    throw "HAP not found: $hapPath. Configure DevEco automatic signing, then run scripts\build.ps1."
}
if ($hapPath -match 'unsigned') {
    throw "Refusing to install an unsigned HAP. Configure DevEco automatic signing and use entry-default-signed.hap."
}
$profileText = Get-Content (Join-Path $root 'build-profile.json5') -Raw
if ($profileText -match '"signingConfigs"\s*:\s*\[\s*\]') {
    throw "signingConfigs is empty. Configure Project Structure -> Signing Configs -> Automatically generate signature, then rebuild."
}

$targets = @(& $hdc list targets | ForEach-Object { $_.Trim() } |
    Where-Object { $_ -and $_ -ne "[Empty]" -and $_ -notmatch '\s' })
if ($LASTEXITCODE -ne 0 -or $targets.Count -eq 0) {
    throw "No HarmonyOS device found. Connect the phone and allow USB debugging."
}
if (!$Target -and $targets.Count -ne 1) {
    throw "Multiple HDC targets. Specify one using -Target <connectkey>."
}
if (!$Target) { $Target = $targets[0] }
if ($Target -notin $targets) { throw "Requested device is not connected." }
Write-Host "Installing on the selected HDC target."

Write-Host "installing $hapPath ..."
$previousErrorAction = $ErrorActionPreference
$ErrorActionPreference = "Continue"
$installOutput = (& $hdc -t $Target install -r $hapPath 2>&1 | Out-String)
$installExit = $LASTEXITCODE
$ErrorActionPreference = $previousErrorAction
Write-Host $installOutput.Trim()
if ($installExit -ne 0 -or $installOutput -notmatch 'success' -or $installOutput -match 'failed|error:') {
    throw "hdc install failed (exit $installExit). See output above."
}

Write-Host "starting $BundleName/$Ability ..."
$startOutput = (& $hdc -t $Target shell aa start -a $Ability -b $BundleName 2>&1 | Out-String)
$startExit = $LASTEXITCODE
Write-Host $startOutput.Trim()
if ($startExit -ne 0 -or $startOutput -match 'error|failed') {
    throw "aa start failed (exit $startExit). See output above."
}

Write-Host ""
Write-Host "First run: select object mode with depth off. Wait for tracking."
Write-Host "Aim at one point from 45-50 cm away. After countdown, step sideways about 15 cm while keeping that point centred. Once located, orbit slowly and stop after 5-10 saved images."
Write-Host "Inspect the debug application sandbox (see docs/device_test.md):"
Write-Host "  & '$hdc' -t '$Target' shell -b '$BundleName' ls -l data/storage/el2/base/haps/entry/files"
Write-Host "  & '$hdc' -t '$Target' file recv -b '$BundleName' data/storage/el2/base/haps/entry/files/<capture_...> <local-dir>"
Write-Host "For each exported bundle:"
Write-Host "  python -B scripts/validate_capture.py <bundle-dir> --strict-v1-2"
Write-Host "For a full three-ring orbit only:"
Write-Host "  python -B scripts/validate_capture.py <bundle-dir> --capture-quality"
Write-Host "Live logs (Ctrl+C to stop):"
Write-Host "  & '$hdc' -t '$Target' hilog | Select-String 'ARSample|ARCapture|CaptureApp|CameraImage'"
