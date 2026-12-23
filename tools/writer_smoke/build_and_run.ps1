# Compile production codecs and writer in a fresh directory for every run.
param(
    [ValidateSet("object", "free")] [string]$Mode = "object",
    [ValidateSet("fallback", "photo", "mixed")] [string]$PathMode = "fallback",
    [ValidateSet("none","empty","decode","timestamp","format","mixed","size","jpeg","rename","journal","manifest","cancel")]
    [string]$Fault = "none",
    [switch]$DepthProbeFail,
    [switch]$Depth,
    [switch]$DepthSquare,
    [switch]$WithImu,
    [switch]$SkipValidate,
    [switch]$Suite,
    [switch]$Orbit,
    [switch]$Detail,
    [string]$LLVM = "C:\Program Files\LLVM\bin",
    [string]$ZlibInclude = "C:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\native\sysroot\usr\include",
    [string]$ZlibDll = "C:\Program Files\Git\mingw64\bin\zlib1.dll"
)

$ErrorActionPreference = "Stop"
if ($Suite -and ($Orbit -or $Detail)) {
    throw "-Suite already includes the -Orbit and -Detail cases"
}
if (-not $Suite -and ($Orbit -or $Detail)) {
    if ($Orbit -and $Detail) { throw "Use either -Orbit or -Detail, not both" }
    if ($Mode -ne "object" -or $PathMode -ne "fallback" -or $Fault -ne "none" -or
        $Depth -or $DepthSquare -or $WithImu -or $DepthProbeFail) {
        throw "-Orbit and -Detail run the object-mode fixtures alone; omit depth, IMU, photo and fault options"
    }
}
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$captureDir = Join-Path $repo "entry\src\main\cpp\src\capture"
$buildDir = Join-Path $PSScriptRoot ("build\" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $buildDir | Out-Null
Write-Host "Test directory: $buildDir"

& (Join-Path $PSScriptRoot "prepare_zlib.ps1") -BuildDir $buildDir -LLVM $LLVM -ZlibInclude $ZlibInclude -ZlibDll $ZlibDll
$library = Join-Path $buildDir "zlib.lib"

$executable = Join-Path $buildDir "writer_smoke.exe"
$compileArgs = @(
    "-std=c++17", "-O1", "-Wall", "-Wextra", "-Wno-unused-parameter",
    "-include", (Join-Path $PSScriptRoot "stub\host_compat.h"),
    "-I$(Join-Path $PSScriptRoot 'stub')", "-I$buildDir", "-I$captureDir",
    "-I$(Join-Path $repo 'entry\src\main\cpp\thirdparty\stb')",
    (Join-Path $captureDir "capture_writer.cpp"),
    (Join-Path $captureDir "image_utils.cpp"),
    (Join-Path $captureDir "png_writer.cpp"),
    (Join-Path $captureDir "stb_impl.cpp"),
    (Join-Path $PSScriptRoot "main.cpp"),
    $library, "-o", $executable
)
& (Join-Path $LLVM "clang++.exe") @compileArgs
if ($LASTEXITCODE -ne 0) { throw "Cannot compile writer smoke test" }

$runArgs = @("-B", (Join-Path $PSScriptRoot "run_cases.py"), $executable)
if ($Suite) { $runArgs += "--suite" }
if ($SkipValidate) { $runArgs += "--skip-validate" }
if ($PathMode -eq "mixed") { $Fault = "mixed" }
$runArgs += @("--fault", $Fault)
if ($PathMode -eq "photo") { $runArgs += "--photo" }
if ($DepthProbeFail) { $runArgs += "--depth-probe-fail" }
if ($Depth) { $runArgs += "--depth" }
if ($DepthSquare) { $runArgs += "--depth-square" }
if ($WithImu) { $runArgs += "--imu" }
if ($Mode -eq "free") { $runArgs += "--free" }
if ($Orbit) { $runArgs += "--orbit" }
if ($Detail) { $runArgs += "--detail" }
& python @runArgs
if ($LASTEXITCODE -ne 0) { throw "Writer smoke test failed" }
