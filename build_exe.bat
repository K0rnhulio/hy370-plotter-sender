@echo off
setlocal
cd /d "%~dp0"

echo Checking for PyInstaller...
python -m PyInstaller --version >nul 2>nul
if errorlevel 1 (
    echo PyInstaller not found. Installing into current Python environment...
    python -m pip install pyinstaller
    if errorlevel 1 (
        echo Failed to install PyInstaller.
        pause
        exit /b 1
    )
)

echo Building standalone HY370_Sender.exe...
python -m PyInstaller --onefile --windowed --clean --name "HY370_Sender" hy370_sender.pyw
if errorlevel 1 (
    echo Build failed.
    pause
    exit /b 1
)

echo.
echo Build succeeded! Standalone executable:
echo   %~dp0dist\HY370_Sender.exe
pause
