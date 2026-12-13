@echo off
setlocal DisableDelayedExpansion
python -c "import sys; sys.exit(sys.version_info < (3, 10))"
if errorlevel 1 (
    echo Python 3.10 or newer is required. 1>&2
    exit /b 1
)
rem Preserve caller quoting for paths with spaces. Do not reparse arguments with CALL.
python "%~dp0..\conflux.py" --windows-wrapper %*
exit /b %errorlevel%
