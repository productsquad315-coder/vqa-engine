@echo off
setlocal

set "VQA_ROOT=%~dp0"

if exist "%VQA_ROOT%.vqa-runtime\Scripts\qa.exe" (
  "%VQA_ROOT%.vqa-runtime\Scripts\qa.exe" %*
  exit /b %errorlevel%
)

if exist "%VQA_ROOT%.venv\Scripts\qa.exe" (
  "%VQA_ROOT%.venv\Scripts\qa.exe" %*
  exit /b %errorlevel%
)

if exist "%VQA_ROOT%.qa-venv-real\Scripts\qa.exe" (
  "%VQA_ROOT%.qa-venv-real\Scripts\qa.exe" %*
  exit /b %errorlevel%
)

echo VQA runtime was not found.
echo Run scripts\install-windows.ps1 from PowerShell, then retry this command.
exit /b 1
