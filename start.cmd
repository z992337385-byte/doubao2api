@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "SILENT=0"
set "MODE=gui"
set "EXTRA_ARGS="

:parse_args
if "%~1"=="" goto :args_done
if /i "%~1"=="--silent" goto :arg_silent
if /i "%~1"=="--cli" goto :arg_cli
if /i "%~1"=="--refresh" goto :arg_refresh
set EXTRA_ARGS=%EXTRA_ARGS% %1
shift
goto :parse_args

:arg_silent
set "SILENT=1"
shift
goto :parse_args

:arg_cli
set "MODE=cli"
shift
goto :parse_args

:arg_refresh
set EXTRA_ARGS=%EXTRA_ARGS% --refresh-session
shift
goto :parse_args

:args_done
rem Unified Python discovery (shared by GUI and --cli):
rem   1) .venv\Scripts\pythonw.exe
rem   2) venv\Scripts\pythonw.exe
rem   3) python\pythonw.exe
rem   4) py -3 real interpreter path
rem   5) %LOCALAPPDATA%\Programs\Python\Python314..310
rem   6) PATH (skipping Microsoft Store WindowsApps fake stubs)
set "PYW="

if exist "%~dp0.venv\Scripts\pythonw.exe" set "PYW=%~dp0.venv\Scripts\pythonw.exe"
if not defined PYW if exist "%~dp0venv\Scripts\pythonw.exe" set "PYW=%~dp0venv\Scripts\pythonw.exe"
if not defined PYW if exist "%~dp0python\pythonw.exe" set "PYW=%~dp0python\pythonw.exe"

if not defined PYW (
  for /f "delims=" %%I in ('py -3 -c "import os,sys;d=os.path.dirname(os.path.realpath(sys.executable));p=os.path.join(d,'pythonw.exe');print(p if os.path.isfile(p) else os.path.realpath(sys.executable))" 2^>nul') do (
    if not defined PYW call :accept_candidate "%%~I"
  )
)

for %%V in (Python314 Python313 Python312 Python311 Python310) do (
  if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\%%V\pythonw.exe" (
    set "PYW=%LOCALAPPDATA%\Programs\Python\%%V\pythonw.exe"
  )
)

if not defined PYW (
  for /f "delims=" %%I in ('where pythonw 2^>nul') do (
    if not defined PYW call :accept_candidate "%%~I"
  )
)

if not defined PYW (
  for /f "delims=" %%I in ('where python 2^>nul') do (
    if not defined PYW call :accept_candidate "%%~I"
  )
)

if not defined PYW (
  call :fail "Python 3.10+ not found. Please install Python 3.10+ or create .venv and try again."
  exit /b 1
)

for %%I in ("%PYW%") do set "PY_DIR=%%~dpI"
set "PY_CLI=%PY_DIR%python.exe"
if not exist "%PY_CLI%" set "PY_CLI=%PYW%"

if /i "%MODE%"=="cli" goto :run_cli

if not exist "%~dp0doubao_gui.py" (
  call :fail "doubao_gui.py not found in application directory."
  exit /b 1
)

start "" "%PYW%" "%~dp0doubao_gui.py"%EXTRA_ARGS%
if errorlevel 1 (
  call :fail "Failed to launch Doubao2API GUI."
  exit /b 1
)
exit /b 0

:run_cli
if not exist "%~dp0doubao_server.py" (
  call :fail "doubao_server.py not found in application directory."
  exit /b 1
)
"%PY_CLI%" "%~dp0doubao_server.py"%EXTRA_ARGS%
exit /b %ERRORLEVEL%

:accept_candidate
set "_CAND=%~1"
if not defined _CAND exit /b 0
if not exist "%_CAND%" exit /b 0
if /i not "%_CAND:\WindowsApps\=%"=="%_CAND%" exit /b 0
for %%D in ("%_CAND%") do (
  if exist "%%~dpDpythonw.exe" (
    set "PYW=%%~dpDpythonw.exe"
  ) else (
    set "PYW=%_CAND%"
  )
)
exit /b 0

:fail
set "_ERR=%~1"
if not "%SILENT%"=="1" goto :fail_console
where wscript >nul 2>nul
if errorlevel 1 goto :fail_mshta
set "_VBS=%TEMP%\doubao2api_err_%RANDOM%_%RANDOM%.vbs"
>"%_VBS%" echo If WScript.Arguments.Count ^> 0 Then MsgBox WScript.Arguments(0), 16, "Doubao2API"
wscript //nologo "%_VBS%" "%_ERR%"
del /q "%_VBS%" 2>nul
exit /b 1

:fail_mshta
where mshta >nul 2>nul
if not errorlevel 1 mshta "javascript:try{new ActiveXObject('WScript.Shell').Popup('%_ERR%',0,'Doubao2API',16);}catch(e){}close();"
exit /b 1

:fail_console
echo [ERROR] %_ERR%
if /i not "%MODE%"=="cli" pause
exit /b 1
