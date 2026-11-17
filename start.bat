@echo off
setlocal
cd /d "%~dp0"

rem Segredo compartilhado entre servidor e sidecar (dev). Em producao defina WA_SIDECAR_SECRET antes.
if not defined WA_SIDECAR_SECRET set "WA_SIDECAR_SECRET=dev-sidecar-secret-change-me-0123456789"

rem Primeira vez: cria o ambiente Python e instala as dependencias.
if not exist ".venv\Scripts\python.exe" (
  echo [setup] Criando ambiente Python...
  python -m venv .venv || goto :erro
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || goto :erro
)
if not exist "sidecar\node_modules" (
  echo [setup] Instalando dependencias do sidecar...
  pushd sidecar
  call npm install --no-audit --no-fund || (popd & goto :erro)
  popd
)
if not exist "data\sessions" mkdir "data\sessions"

echo [sidecar] Iniciando WhatsApp (porta 3010) em outra janela...
start "WA-agent sidecar" /D "%~dp0sidecar" cmd /k "set WA_AGENT_URL=http://127.0.0.1:8000&& set DATA_DIR=..\data\sessions&& set PORT=3010&& node src\server.js"

echo [servidor] Painel em http://127.0.0.1:8000  (senha dev: admin)  -  Ctrl+C para parar
start "" "http://127.0.0.1:8000"
".venv\Scripts\python.exe" -m uvicorn app.main:app_factory --factory --host 127.0.0.1 --port 8000

echo.
echo Servidor encerrado. Feche a janela "WA-agent sidecar" para parar o WhatsApp.
pause
exit /b 0

:erro
echo.
echo Falha na preparacao. Confira se Python 3.12+ e Node 22+ estao instalados.
pause
exit /b 1
