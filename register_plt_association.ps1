# Registers .plt files to open with HY370_Sender.exe (per-user, no admin required).
$ErrorActionPreference = "Stop"

$exePath = Join-Path $PSScriptRoot "HY370_Sender.exe"
if (-not (Test-Path $exePath)) {
    throw "HY370_Sender.exe not found at: $exePath"
}

$exePath = (Resolve-Path $exePath).Path
$progId = "HY370PlotterSender.plt"

# Clear Zone.Identifier if present
Unblock-File -Path $exePath -ErrorAction SilentlyContinue

# 1. Register ProgID
New-Item -Path "HKCU:\Software\Classes\$progId" -Force | Out-Null
Set-ItemProperty -Path "HKCU:\Software\Classes\$progId" -Name "(Default)" -Value "HY370 Plotter Cut File (.plt)"

New-Item -Path "HKCU:\Software\Classes\$progId\DefaultIcon" -Force | Out-Null
Set-ItemProperty -Path "HKCU:\Software\Classes\$progId\DefaultIcon" -Name "(Default)" -Value "`"$exePath`",0"

New-Item -Path "HKCU:\Software\Classes\$progId\shell\open" -Force | Out-Null
Set-ItemProperty -Path "HKCU:\Software\Classes\$progId\shell\open" -Name "(Default)" -Value "Open with HY370 Plotter Sender"

New-Item -Path "HKCU:\Software\Classes\$progId\shell\open\command" -Force | Out-Null
Set-ItemProperty -Path "HKCU:\Software\Classes\$progId\shell\open\command" -Name "(Default)" -Value "`"$exePath`" `"%1`""

# 2. Associate .plt extension with ProgID
New-Item -Path "HKCU:\Software\Classes\.plt" -Force | Out-Null
Set-ItemProperty -Path "HKCU:\Software\Classes\.plt" -Name "(Default)" -Value $progId

New-Item -Path "HKCU:\Software\Classes\.plt\OpenWithProgids" -Force | Out-Null
New-ItemProperty -Path "HKCU:\Software\Classes\.plt\OpenWithProgids" -Name $progId -PropertyType Binary -Value ([byte[]]@()) -Force | Out-Null

# 3. Register under Applications for "Open with" menu visibility
New-Item -Path "HKCU:\Software\Classes\Applications\HY370_Sender.exe" -Force | Out-Null
Set-ItemProperty -Path "HKCU:\Software\Classes\Applications\HY370_Sender.exe" -Name "FriendlyAppName" -Value "HY370 Plotter Sender"

New-Item -Path "HKCU:\Software\Classes\Applications\HY370_Sender.exe\shell\open\command" -Force | Out-Null
Set-ItemProperty -Path "HKCU:\Software\Classes\Applications\HY370_Sender.exe\shell\open\command" -Name "(Default)" -Value "`"$exePath`" `"%1`""

New-Item -Path "HKCU:\Software\Classes\Applications\HY370_Sender.exe\SupportedTypes" -Force | Out-Null
Set-ItemProperty -Path "HKCU:\Software\Classes\Applications\HY370_Sender.exe\SupportedTypes" -Name ".plt" -Value ""

# 4. Also add to Explorer FileExts OpenWithProgids
New-Item -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.plt\OpenWithProgids" -Force | Out-Null
New-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.plt\OpenWithProgids" -Name $progId -PropertyType Binary -Value ([byte[]]@()) -Force | Out-Null

# 5. Notify Windows Explorer of association change
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class ShellNotify {
    [DllImport("shell32.dll")]
    public static extern void SHChangeNotify(uint wEventId, uint uFlags, IntPtr dwItem1, IntPtr dwItem2);
}
"@
[ShellNotify]::SHChangeNotify(0x08000000, 0x0000, [IntPtr]::Zero, [IntPtr]::Zero)

Write-Host "Successfully associated .plt files with: $exePath"
