# Builds FloatingControl.exe next to this script with the .NET Framework 4 C# compiler that ships with
# Windows (no SDK needed). The exe is COMMITTED: the machines have no build step, run-agent-loop.bat copies
# it to data\ and starts it. Rebuild + commit after every change to FloatingControl.cs.
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path $csc)) { $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe' }
if (-not (Test-Path $csc)) { throw "csc.exe not found under $env:WINDIR\Microsoft.NET" }
$src = Join-Path $root 'FloatingControl.cs'
$out = Join-Path $root 'FloatingControl.exe'

& $csc /nologo /target:winexe /optimize+ /platform:anycpu "/out:$out" "/win32manifest:$(Join-Path $root 'app.manifest')" `
  /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:System.Web.Extensions.dll $src
if ($LASTEXITCODE -ne 0) { throw "build failed ($LASTEXITCODE)" }
Write-Output "built $out ($((Get-Item $out).Length) bytes)"
