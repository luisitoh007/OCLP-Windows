@echo off
rem Abre o OpenCore Legacy Patcher para Windows (janela). Com argumentos, funciona como linha de comando.
setlocal
set "SCRIPT=%~dp0OpenCore-Patcher-Windows.py"

where py >nul 2>nul
if not errorlevel 1 (
    py -3 "%SCRIPT%" %*
    goto :finished
)

where python >nul 2>nul
if not errorlevel 1 (
    python "%SCRIPT%" %*
    goto :finished
)

echo Python 3 nao foi encontrado neste computador.
echo Instale pelo site https://www.python.org/downloads/ e abra este arquivo de novo.
pause
exit /b 1

:finished
if errorlevel 1 pause