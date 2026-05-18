@echo off
REM ============================================================
REM  GptWallpaperTray - one-file Windows build script
REM ============================================================
setlocal
pushd "%~dp0"

where pyinstaller >NUL 2>&1
if errorlevel 1 (
    echo [build] installing pyinstaller ...
    python -m pip install --upgrade pyinstaller
)

if exist build rmdir /S /Q build
if exist dist  rmdir /S /Q dist
if exist GptWallpaperTray.spec del /Q GptWallpaperTray.spec

python -m PyInstaller ^
    --onefile ^
    --noconsole ^
    --name GptWallpaperTray ^
    --collect-submodules apscheduler ^
    --collect-submodules pystray ^
    --collect-submodules openai ^
    --collect-data openai ^
    --hidden-import apscheduler.triggers.cron ^
    --hidden-import apscheduler.executors.pool ^
    --hidden-import pystray._win32 ^
    --hidden-import PIL._tkinter_finder ^
    --hidden-import openai ^
    --hidden-import socksio ^
    --hidden-import httpx ^
    tray_app.py

if errorlevel 1 (
    echo [build] FAILED
    popd
    exit /b 1
)

echo.
echo [build] done. exe at: %~dp0dist\GptWallpaperTray.exe
popd
endlocal
