@echo off
call py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if errorlevel 1 goto use_python
py -3 "%~dp0agent-walker-search.py" %*
exit /b %ERRORLEVEL%

:use_python
call python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1
if errorlevel 1 goto no_python
python "%~dp0agent-walker-search.py" %*
exit /b %ERRORLEVEL%

:no_python
echo agent-walker-search: no Python 3.9 or newer found (tried py -3, python); install Python 3.9 or newer. 1>&2
exit /b 1
