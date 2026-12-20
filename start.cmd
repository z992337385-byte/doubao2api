@echo off
setlocal
cd /d "%~dp0"

if "%1"=="--cli" (
  shift
  python doubao_server.py %1 %2 %3 %4 %5 %6 %7 %8 %9
  exit /b %ERRORLEVEL%
)

set "PYW="
for %%V in (Python314 Python313 Python312 Python311 Python310) do (
  if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\%%V\pythonw.exe" (
    set "PYW=%LOCALAPPDATA%\Programs\Python\%%V\pythonw.exe"
  )
)
if not defined PYW (
  for /f "delims=" %%I in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%I"
)
if not defined PYW (
  for /f "delims=" %%I in ('py -3 -c "import os,sys;p=os.path.join(os.path.dirname(sys.executable),'pythonw.exe');print(p if os.path.isfile(p) else sys.executable)" 2^>nul') do set "PYW=%%I"
)
if not defined PYW (
  echo [ERROR] Python not found. Install Python 3.10+ and run again.
  pause
  exit /b 1
)

if "%1"=="--refresh" (
  shift
  start "" "%PYW%" "%~dp0doubao_gui.py" --refresh-session %1 %2 %3 %4 %5 %6 %7 %8 %9
  exit /b 0
)

start "" "%PYW%" "%~dp0doubao_gui.py" %*
exit /b 0
