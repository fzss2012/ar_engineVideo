# Fast syntax-only check for the native sources, using the DevEco SDK clang.
# This does not link and does not need a device; it is much faster than hvigor
# and is intended as a pre-build gate while iterating on C++.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\syntax_check.ps1
#   powershell ... -File scripts\syntax_check.ps1 -Files capture_app.cpp,capture_writer.cpp
param(
    [string[]]$Files = @()
)

$ErrorActionPreference = "Stop"

$sdk = "C:\Program Files\Huawei\DevEco Studio\sdk\default"
$clang = Join-Path $sdk "openharmony\native\llvm\bin\clang++.exe"
if (-not (Test-Path $clang)) {
    throw "clang++ not found: $clang"
}

$root = Split-Path -Parent $PSScriptRoot
$native = Join-Path $root "entry\src\main\cpp"
$sysroot = Join-Path $sdk "openharmony\native\sysroot"
$includeArgs = @(
    "--target=aarch64-linux-ohos",
    "--sysroot=$sysroot",
    "-std=c++17",
    "-Wall",
    "-Wextra",
    "-Wno-unused-parameter",
    "-fsyntax-only",
    "-I$(Join-Path $sysroot 'usr\include')",
    "-I$(Join-Path $sdk 'hms\native\sysroot\usr\include')",
    "-I$(Join-Path $native 'src')",
    "-I$(Join-Path $native 'src\utils')",
    "-I$(Join-Path $native 'src\graphic')",
    "-I$(Join-Path $native 'thirdparty\stb')"
)

if ($Files.Count -eq 0) {
    $Files = Get-ChildItem -Path (Join-Path $native "src") -Recurse -Filter "*.cpp" |
        ForEach-Object { $_.FullName }
} else {
    # Tolerate the `-Files a.cpp,b.cpp` form passed through `powershell -File`,
    # where the whole list arrives as one comma separated string.
    $expanded = @()
    foreach ($entry in $Files) {
        foreach ($part in ($entry -split ",")) {
            $trimmed = $part.Trim()
            if ($trimmed.Length -gt 0) {
                $expanded += $trimmed
            }
        }
    }
    $Files = $expanded
}

$failed = @()
$count = 0
foreach ($file in $Files) {
    $path = $file
    if (-not (Test-Path $path)) {
        $path = Join-Path $native "src\$file"
    }
    if (-not (Test-Path $path)) {
        $path = Join-Path $native "src\capture\$file"
    }
    if (-not (Test-Path $path)) {
        Write-Host "SKIP  $file (not found)"
        continue
    }
    $count++
    # Native tools write diagnostics to stderr; keep that from becoming a
    # terminating PowerShell error under $ErrorActionPreference = "Stop".
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $output = & $clang @includeArgs $path 2>&1
    $exit = $LASTEXITCODE
    $ErrorActionPreference = $previous
    if ($exit -ne 0) {
        $failed += $path
        Write-Host "FAIL  $path"
        $output | ForEach-Object { Write-Host "      $_" }
    } else {
        if ($output) {
            $output | ForEach-Object { Write-Host "WARN  $($_ -replace [regex]::Escape($path), (Split-Path $path -Leaf))" }
        }
        Write-Host "OK    $(Split-Path $path -Leaf)"
    }
}

if ($failed.Count -gt 0) {
    Write-Host "`n$($failed.Count)/$count file(s) failed syntax check" -ForegroundColor Red
    exit 1
}
Write-Host "`n$count file(s) passed syntax check" -ForegroundColor Green
exit 0
