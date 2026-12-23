# Supply zlib.lib and a matching zlib1.dll for a host executable in BuildDir.
param(
    [Parameter(Mandatory)] [string]$BuildDir,
    [string]$LLVM = "C:\Program Files\LLVM\bin",
    [string]$ZlibInclude = "C:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\native\sysroot\usr\include",
    [string]$ZlibDll = "C:\Program Files\Git\mingw64\bin\zlib1.dll"
)

$ErrorActionPreference = "Stop"
New-Item -ItemType Directory -Path $BuildDir -Force | Out-Null
# Keep the host C runtime separate from the ARM sysroot. Only copy the zlib
# headers needed to link against the installed Git for Windows zlib library.
foreach ($header in @("zlib.h", "zconf.h")) {
    Copy-Item -LiteralPath (Join-Path $ZlibInclude $header) -Destination $BuildDir
}
Copy-Item -LiteralPath $ZlibDll -Destination (Join-Path $BuildDir "zlib1.dll")
$definition = Join-Path $BuildDir "zlib.def"
@("LIBRARY zlib1.dll","EXPORTS","compressBound","compress2","crc32") | Set-Content -LiteralPath $definition -Encoding ASCII
$library = Join-Path $BuildDir "zlib.lib"
& (Join-Path $LLVM "llvm-dlltool.exe") -m i386:x86-64 -d $definition -l $library
if ($LASTEXITCODE -ne 0) { throw "Cannot create zlib import library" }
