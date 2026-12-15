<#
.SYNOPSIS
    Safe C: drive cleanup with a report of how much space was cleaned.
    Removes temp files, caches, crash dumps and the Recycle Bin.
    Does NOT touch Downloads, Documents, games, apps, or Program Files.

.USAGE
    1. Right-click Start > "Terminal (Admin)" or "PowerShell (Admin)"
    2. Allow the script for this session only:
         Set-ExecutionPolicy -Scope Process Bypass
    3. Preview first (deletes nothing):
         .\clean-c-drive.ps1 -DryRun
    4. Run for real:
         .\clean-c-drive.ps1

    A report is saved to your Desktop as CleanupReport_<date>.txt
#>

param(
    [switch]$DryRun
)

# --- Require admin ---
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "Please run this script as Administrator." -ForegroundColor Red
    exit 1
}

$freeBefore = (Get-PSDrive C).Free
$report = New-Object System.Collections.Generic.List[object]
if ($DryRun) { Write-Host "*** DRY RUN: nothing will be deleted ***`n" -ForegroundColor Yellow }

function Get-FolderSize($path) {
    if (-not (Test-Path $path)) { return 0 }
    $sum = (Get-ChildItem $path -Recurse -Force -File -ErrorAction SilentlyContinue |
            Measure-Object Length -Sum).Sum
    if ($null -eq $sum) { 0 } else { [long]$sum }
}

function Format-Size($bytes) {
    if ($bytes -ge 1GB) { return ("{0:N2} GB" -f ($bytes / 1GB)) }
    return ("{0:N1} MB" -f ($bytes / 1MB))
}

function Add-Report($label, $bytes) {
    $report.Add([pscustomobject]@{ Item = $label; Bytes = [long]$bytes })
    $tag = if ($DryRun) { "[preview]" } else { "[cleaned]" }
    $color = if ($DryRun) { "Gray" } else { "Green" }
    Write-Host ("{0} {1,-28} {2,12}" -f $tag, $label, (Format-Size $bytes)) -ForegroundColor $color
}

function Clear-Folder($path, $label) {
    if (-not (Test-Path $path)) { return }
    $before = Get-FolderSize $path
    if (-not $DryRun) {
        Get-ChildItem $path -Force -ErrorAction SilentlyContinue |
            Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        $freed = $before - (Get-FolderSize $path)   # only count what was really removed
    } else {
        $freed = $before
    }
    Add-Report $label $freed
}

# --- Temp files ---
Clear-Folder $env:TEMP                                          "User temp"
Clear-Folder "$env:WINDIR\Temp"                                 "Windows temp"

# --- Caches ---
Clear-Folder "$env:LOCALAPPDATA\Microsoft\Windows\INetCache"    "Internet cache"
Clear-Folder "$env:LOCALAPPDATA\CrashDumps"                     "App crash dumps"
Clear-Folder "$env:LOCALAPPDATA\Microsoft\Windows\WER"          "Error reports (user)"
Clear-Folder "$env:ProgramData\Microsoft\Windows\WER"           "Error reports (system)"
Clear-Folder "$env:LOCALAPPDATA\D3DSCache"                      "DirectX shader cache"

# --- Thumbnail cache ---
$thumbs = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\Windows\Explorer" -Filter "thumbcache_*.db" -Force -ErrorAction SilentlyContinue
if ($thumbs) {
    $size = ($thumbs | Measure-Object Length -Sum).Sum
    if (-not $DryRun) { $thumbs | Remove-Item -Force -ErrorAction SilentlyContinue }
    Add-Report "Thumbnail cache" $size
}

# --- Memory dumps ---
$dump = "$env:WINDIR\MEMORY.DMP"
if (Test-Path $dump) {
    $size = (Get-Item $dump -Force).Length
    if (-not $DryRun) { Remove-Item $dump -Force -ErrorAction SilentlyContinue }
    Add-Report "Memory dump" $size
}
Clear-Folder "$env:WINDIR\Minidump" "Minidumps"

# --- Windows Update download cache ---
$wu = "$env:WINDIR\SoftwareDistribution\Download"
if (Test-Path $wu) {
    if ($DryRun) {
        Add-Report "Windows Update cache" (Get-FolderSize $wu)
    } else {
        Stop-Service wuauserv -Force -ErrorAction SilentlyContinue
        Stop-Service bits -Force -ErrorAction SilentlyContinue
        Clear-Folder $wu "Windows Update cache"
        Start-Service bits -ErrorAction SilentlyContinue
        Start-Service wuauserv -ErrorAction SilentlyContinue
    }
}

# --- Recycle Bin ---
$bin = "C:\`$Recycle.Bin"
$binSize = Get-FolderSize $bin
if (-not $DryRun) { Clear-RecycleBin -DriveLetter C -Force -ErrorAction SilentlyContinue }
Add-Report "Recycle Bin" $binSize

# --- Report ---
$totalBytes = ($report | Measure-Object Bytes -Sum).Sum
if ($null -eq $totalBytes) { $totalBytes = 0 }
$freeAfter = (Get-PSDrive C).Free
$driveTotal = (Get-PSDrive C).Used + (Get-PSDrive C).Free
$mode = if ($DryRun) { "DRY RUN (nothing deleted)" } else { "CLEANUP COMPLETE" }

$lines = @()
$lines += "=============================================="
$lines += " C: DRIVE CLEANUP REPORT - $mode"
$lines += " $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
$lines += "=============================================="
foreach ($r in ($report | Sort-Object Bytes -Descending)) {
    $lines += ("{0,-28} {1,12}" -f $r.Item, (Format-Size $r.Bytes))
}
$lines += "----------------------------------------------"
$lines += ("{0,-28} {1,12}" -f $(if ($DryRun) { "TOTAL THAT WOULD BE CLEANED" } else { "TOTAL CLEANED" }), (Format-Size $totalBytes))
if (-not $DryRun) {
    $lines += ""
    $lines += ("Free space before : {0}" -f (Format-Size $freeBefore))
    $lines += ("Free space after  : {0}" -f (Format-Size $freeAfter))
    $lines += ("Drive size        : {0}" -f (Format-Size $driveTotal))
}
$lines += "=============================================="

Write-Host ""
$lines | ForEach-Object { Write-Host $_ -ForegroundColor Cyan }

if (-not $DryRun) {
    $file = Join-Path ([Environment]::GetFolderPath("Desktop")) ("CleanupReport_{0}.txt" -f (Get-Date -Format "yyyyMMdd_HHmm"))
    $lines | Out-File $file -Encoding UTF8
    Write-Host "`nReport saved to: $file" -ForegroundColor Green
} else {
    Write-Host "`nRun again without -DryRun to clean." -ForegroundColor Yellow
}
