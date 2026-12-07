@echo off
rem One command for the local beta: the Windows counterpart of scripts/morrow.
setlocal
set "MORROW_LAUNCHER=%~dp0morrow_launcher.py"
set "MORROW_PYTHON=%~dp0..\venv\Scripts\python.exe"
if exist "%MORROW_PYTHON%" goto venv
where py >nul 2>&1 && goto py
where python >nul 2>&1 && goto python
echo Python 3 is required to run Morrow. 1>&2
exit /b 1

:venv
"%MORROW_PYTHON%" "%MORROW_LAUNCHER%" %*
exit /b %ERRORLEVEL%

:py
py -3 "%MORROW_LAUNCHER%" %*
exit /b %ERRORLEVEL%

:python
python "%MORROW_LAUNCHER%" %*
exit /b %ERRORLEVEL%
