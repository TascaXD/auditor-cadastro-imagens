@echo off
cd /d "%~dp0"
set "PY_CMD=python"
if exist ".venv\Scripts\python.exe" (
    set "PY_CMD=.venv\Scripts\python.exe"
)
echo ============================================================
echo   Auditor Syma - Suite de Testes Automatizados
echo ============================================================
echo.
"%PY_CMD%" -m unittest discover -s tests -v
set "EXIT_CODE=%errorlevel%"
echo.
if %EXIT_CODE% equ 0 (
    echo [OK] Todos os testes passaram!
) else (
    echo [FALHA] Alguns testes falharam (codigo %EXIT_CODE%).
)
pause
exit /b %EXIT_CODE%
