# Build the one-file Windows .exe.
#
#   .\build.ps1
#
# Steps:
#   1. Rebuild the Tailwind stylesheet (so bundled CSS is current).
#   2. Run PyInstaller against EmployeeShiftTracker.spec using the venv Python.
#
# Result: dist\EmployeeShiftTracker.exe  (single self-contained file).
# Copy that ONE file to the target PC and double-click it. On first run it
# creates a /data folder next to itself and opens the default browser.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$py = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "venv not found. Create it: py -3.12 -m venv .venv; then pip install -r requirements.txt"
}

# Stop before changing anything if the exe about to be replaced is running:
# Windows won't let a running exe be deleted. (A copy running from another
# folder, dist\demo included, is fine.)
$exe = Join-Path $PSScriptRoot "dist\EmployeeShiftTracker.exe"
$running = Get-Process -Name "EmployeeShiftTracker" -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -eq $exe }
if ($running) {
    throw "dist\EmployeeShiftTracker.exe is running. Close its window, then build again. Nothing was changed."
}

Write-Host "==> Building Tailwind CSS..." -ForegroundColor Cyan
& ".\tools\tailwindcss.exe" -c ".\tailwind.config.js" `
    -i ".\app\static\src\input.css" -o ".\app\static\css\tailwind.css" --minify

Write-Host "==> Cleaning previous build..." -ForegroundColor Cyan
# Remove only what this script made: the last exe and PyInstaller's work
# folder. Never empty dist: dist\data holds LIVE payroll data if the exe has
# ever been run in place, and dist\demo is the demo (tools\make_demo_data.py).
if (Test-Path $exe)      { Remove-Item -Force $exe }
if (Test-Path ".\build") { Remove-Item -Recurse -Force ".\build" }

Write-Host "==> Running PyInstaller (one-file)..." -ForegroundColor Cyan
& $py -m PyInstaller --noconfirm --clean ".\EmployeeShiftTracker.spec"

if (Test-Path $exe) {
    $mb = [math]::Round((Get-Item $exe).Length / 1MB, 1)
    Write-Host ""
    Write-Host "BUILD OK -> $exe ($mb MB)" -ForegroundColor Green
    Write-Host "Copy that single file to the target PC and double-click it." -ForegroundColor Green
    if (Test-Path ".\dist\data") {
        Write-Host "NOTE: dist\data was left as it was. Copy only the exe to the target PC, never this data folder over the one there." -ForegroundColor Yellow
    }
    if (Test-Path ".\dist\demo") {
        Write-Host "NOTE: dist\demo was left as it was, with its own earlier copy of the exe." -ForegroundColor Yellow
    }
} else {
    throw "Build failed: $exe not found."
}
