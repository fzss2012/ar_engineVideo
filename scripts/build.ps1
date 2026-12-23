# Build the HarmonyOS HAP with the DevEco Studio SDK.
$ErrorActionPreference = "Stop"

$sdk = "C:\Program Files\Huawei\DevEco Studio\sdk"
$hvigor = "C:\Program Files\Huawei\DevEco Studio\tools\hvigor\bin\hvigorw.bat"
if (-not (Test-Path $sdk)) {
    throw "DevEco SDK not found: $sdk"
}
if (-not (Test-Path $hvigor)) {
    throw "hvigorw not found: $hvigor"
}

$env:DEVECO_SDK_HOME = $sdk
Push-Location (Split-Path -Parent $PSScriptRoot)
$exitCode = 0
$previousErrorAction = $ErrorActionPreference
try {
    # hvigorw is a .bat wrapper that writes JVM warnings to stderr. Run it
    # through cmd.exe so PowerShell does not turn those warnings into errors.
    $commandLine = "`"$hvigor`" --mode module -p product=default -p buildMode=debug assembleHap --no-daemon"
    $process = Start-Process -FilePath "cmd.exe" -ArgumentList @("/c", $commandLine) -NoNewWindow -Wait -PassThru
    $exitCode = $process.ExitCode
} finally {
    $ErrorActionPreference = $previousErrorAction
    Pop-Location
}
if ($exitCode -ne 0) {
    throw "hvigor build failed with exit code $exitCode"
}
$global:LASTEXITCODE = $exitCode
