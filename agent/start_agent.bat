@echo off
:: YQRemote Windows Agent — запуск в пользовательской сессии
:: Добавить в Автозапуск или Планировщик задач (при входе пользователя)
:: НЕ запускать через NSSM как службу

cd /d "%~dp0.."
call venv\Scripts\activate.bat
echo [YQRemote Agent] Starting...
python agent\agent.py
echo [YQRemote Agent] Stopped. Press any key to restart...
pause
