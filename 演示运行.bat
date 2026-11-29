@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ==========================================
echo   adb_tool  DEMO MODE  (no device needed)
echo   Simulate: device dies on round 4
echo             -> auto recover -> back online
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 goto try_py
set "PYEXE=python"
goto run

:try_py
where py >nul 2>nul
if errorlevel 1 goto no_python
set "PYEXE=py"
goto run

:no_python
echo [ERROR] Python not found.
echo Install it from https://www.python.org/downloads/
echo IMPORTANT: check "Add python.exe to PATH" during setup.
echo.
pause
exit /b 1

:run
set PYTHONUTF8=1
echo Using: %PYEXE%
echo.
%PYEXE% adb_tool.py watch --mock --rounds 6 --interval 1

echo.
echo ==========================================
echo   Done.
echo   To use real devices, edit this .bat and change the line above to:
echo   %PYEXE% adb_tool.py watch --config config.json
echo ==========================================
pause
