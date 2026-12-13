@echo off
setlocal
set "APP=%~dp0hy370_sender.pyw"

where pythonw >nul 2>nul
if %ERRORLEVEL%==0 (
    start "" pythonw "%APP%" %*
    exit /b 0
)

where pyw >nul 2>nul
if %ERRORLEVEL%==0 (
    start "" pyw "%APP%" %*
    exit /b 0
)

start "" python "%APP%" %*
