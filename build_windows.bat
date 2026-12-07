@echo off
setlocal
set "CSV_AUTOMATION_BUILD_MODE=onedir"
if not "%~1"=="" set "CSV_AUTOMATION_BUILD_MODE=%~1"
if not "%~2"=="" goto usage
if "%CSV_AUTOMATION_BUILD_MODE%"=="onedir" goto build
if not "%CSV_AUTOMATION_BUILD_MODE%"=="onefile" goto usage

:build
pushd "%~dp0" || exit /b 1
set "PYTHON=.venv-windows\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo Run py -3.12 -m venv .venv-windows first.
    popd
    exit /b 1
)
"%PYTHON%" -m PyInstaller --clean --noconfirm --workpath "build\%CSV_AUTOMATION_BUILD_MODE%" --distpath "dist\%CSV_AUTOMATION_BUILD_MODE%" csv_automation.spec
set "BUILD_EXIT=%ERRORLEVEL%"
popd
exit /b %BUILD_EXIT%

:usage
echo Usage: build_windows.bat [onedir^|onefile]
exit /b 2
