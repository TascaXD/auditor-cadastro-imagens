@echo off
cd /d "%~dp0"
echo ============================================================
echo   Auditor Syma - Painel de Conferencia (QA)
echo ============================================================
echo.

set "PY_CMD=python"
if exist ".venv\Scripts\python.exe" (
    set "PY_CMD=.venv\Scripts\python.exe"
)

where %PY_CMD% >nul 2>&1
if errorlevel 1 (
    if not exist ".venv\Scripts\python.exe" (
        echo [ERRO] Python nao encontrado no PATH. Instale Python 3.10+ em https://www.python.org/
        pause
        exit /b 1
    )
)

"%PY_CMD%" -c "import flask, PIL" >nul 2>&1
if errorlevel 1 (
    echo Instalando dependencias necessarias: flask, pillow...
    "%PY_CMD%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERRO] Falha ao instalar dependencias.
        pause
        exit /b 1
    )
)

echo Iniciando Auditor Syma em http://127.0.0.1:8765 ...
start "" /b cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8765"
"%PY_CMD%" app.py
pause
