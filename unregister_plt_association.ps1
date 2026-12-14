# Removes the per-user .plt file association for HY370_Sender.exe.
$ErrorActionPreference = "Stop"

$progId = "HY370PlotterSender.plt"

if (Test-Path "HKCU:\Software\Classes\.plt") {
    $current = (Get-ItemProperty "HKCU:\Software\Classes\.plt" -ErrorAction SilentlyContinue)."(Default)"
    if ($current -eq $progId) {
        Remove-Item "HKCU:\Software\Classes\.plt" -Recurse -Force
    } elseif (Test-Path "HKCU:\Software\Classes\.plt\OpenWithProgids") {
        Remove-ItemProperty -Path "HKCU:\Software\Classes\.plt\OpenWithProgids" -Name $progId -ErrorAction SilentlyContinue
    }
}

Remove-Item "HKCU:\Software\Classes\$progId" -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item "HKCU:\Software\Classes\Applications\HY370_Sender.exe" -Recurse -Force -ErrorAction SilentlyContinue

if (Test-Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.plt\OpenWithProgids") {
    Remove-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.plt\OpenWithProgids" -Name $progId -ErrorAction SilentlyContinue
}

Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class ShellNotify {
    [DllImport("shell32.dll")]
    public static extern void SHChangeNotify(uint wEventId, uint uFlags, IntPtr dwItem1, IntPtr dwItem2);
}
"@
[ShellNotify]::SHChangeNotify(0x08000000, 0x0000, [IntPtr]::Zero, [IntPtr]::Zero)

Write-Host "Removed .plt association for HY370 Plotter Sender."
