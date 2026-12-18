@echo off
REM Builds a standalone Lector.exe (no Python needed to run it afterwards).
REM Needs Python 3.9+ installed on this PC, with "Add Python to PATH" ticked.
cd /d "%~dp0"

echo Installing build tools...
python -m pip install --upgrade pip
python -m pip install pyinstaller edge-tts keyboard pyperclip
if errorlevel 1 goto :fail

echo.
echo Building Lector.exe (this takes a minute or two)...
python -m PyInstaller --noconsole --onefile --name Lector --icon lector.ico --collect-all edge_tts --collect-all certifi read_selection_ui.pyw
if errorlevel 1 goto :fail

echo.
echo Done!  Your program is here:  %~dp0dist\Lector.exe
echo You can copy Lector.exe anywhere and double-click it.
pause
exit /b 0

:fail
echo.
echo Something went wrong - scroll up to see the error message.
pause
exit /b 1
