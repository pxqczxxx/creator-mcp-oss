@echo off
chcp 65001 >nul
setlocal EnableExtensions

REM Launch Edge/Chrome with remote debugging (CDP) and an isolated profile for creator-mcp.
REM Usage:
REM   launch_browser_cdp.cmd [account] [cdp_port]
REM Examples:
REM   launch_browser_cdp.cmd main 9322
REM   launch_browser_cdp.cmd secondary 9323

set "ACCOUNT=%~1"
if "%ACCOUNT%"=="" set "ACCOUNT=main"

set "PORT=%~2"
if "%PORT%"=="" (
    if /I "%ACCOUNT%"=="secondary" (
        set "PORT=9323"
    ) else (
        set "PORT=9322"
    )
)

set "SCRIPT_DIR=%~dp0"
set "PROFILE_DIR=%SCRIPT_DIR%profiles\%ACCOUNT%"
if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"

set "BROWSER_EXE="
for %%P in (
    "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
    "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
    "%ProgramFiles%\Google\Chrome\Application\chrome.exe"
    "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
) do (
    if not defined BROWSER_EXE if exist "%%~P" set "BROWSER_EXE=%%~P"
)

if not defined BROWSER_EXE (
    echo [ERROR] Could not find Microsoft Edge or Google Chrome.
    exit /b 1
)

echo [creator-mcp] Starting browser for account "%ACCOUNT%" on CDP port %PORT%
echo [creator-mcp] Profile dir: %PROFILE_DIR%
start "" "%BROWSER_EXE%" ^
    --remote-debugging-port=%PORT% ^
    --user-data-dir="%PROFILE_DIR%" ^
    --no-first-run ^
    --no-default-browser-check ^
    "https://member.bilibili.com/platform/upload/video/frame" ^
    "https://creator.douyin.com/creator-micro/content/upload" ^
    "https://creator.xiaohongshu.com/publish/publish" ^
    "https://channels.weixin.qq.com/platform/post/create"

endlocal
