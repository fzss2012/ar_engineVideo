param([string]$LLVM = "C:\Program Files\LLVM\bin")
$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$cpp = Join-Path $root "entry\src\main\cpp"
$src = Join-Path $cpp "src"
$cap = Join-Path $src "capture"
$smoke = Join-Path $root "tools\writer_smoke"
$build = Join-Path $PSScriptRoot ("build\" + [guid]::NewGuid().ToString("N"))
& "$smoke\prepare_zlib.ps1" -BuildDir $build -LLVM $LLVM
$exe = Join-Path $build "replay.exe"
$flags = @(
    "-std=c++17", "-O1", "-Wall", "-Wextra", "-Wno-unused-parameter",
    "-include", "$smoke\stub\host_compat.h", "-include", "$PSScriptRoot\stub\render.h",
    "-I$PSScriptRoot\stub", "-I$smoke\stub", "-I$build", "-I$cap", "-I$src", "-I$src\utils",
    "-I$cpp\thirdparty\stb", "$cap\capture_app.cpp", "$cap\capture_writer.cpp",
    "$cap\png_writer.cpp", "$cap\image_utils.cpp", "$cap\stb_impl.cpp", "$PSScriptRoot\main.cpp",
    "$build\zlib.lib", "-o", $exe
)
& "$LLVM\clang++.exe" @flags
if ($LASTEXITCODE -ne 0) { throw "Replay compilation failed" }
& $exe $build
if ($LASTEXITCODE -ne 0) { throw "Replay failed" }
$bundle = Get-ChildItem -LiteralPath $build -Directory -Filter "capture_orbit_*"
if (-not $bundle) { throw "Replay produced no bundle" }
& python -B "$root\scripts\validate_capture.py" $bundle.FullName --capture-quality
if ($LASTEXITCODE -ne 0) { throw "Replay bundle rejected by preflight" }
$matched = Get-ChildItem -LiteralPath $build -Directory -Filter "capture_samegrid_*"
if (!$matched) { throw "Missing same-grid replay" }
& python -B "$root\scripts\validate_capture.py" $matched.FullName --strict-v1-2
if ($LASTEXITCODE -ne 0) { throw "Invalid same-grid capture" }
$depth = Get-ChildItem -LiteralPath $build -Directory -Filter "capture_depth_*"
if (!$depth) { throw "Missing depth replay" }
& python -B "$root\scripts\validate_capture.py" $depth.FullName --strict-v1-2
if ($LASTEXITCODE -ne 0) { throw "Invalid depth capture" }
$detail = Get-ChildItem -LiteralPath $build -Directory -Filter "capture_detail_*"
if (!$detail) { throw "Missing detail-phase replay" }
& python -B "$root\scripts\validate_capture.py" $detail.FullName --strict-v1-2
if ($LASTEXITCODE -ne 0) { throw "Invalid detail capture" }
& python -B "$root\scripts\validate_capture.py" $detail.FullName --capture-quality
if ($LASTEXITCODE -ne 0) { throw "Detail capture rejected by capture quality" }
