# YQRemote V2 — Architecture

## Обзор

```
[Телефон/Браузер]
      │  HTTP (WiFi)
      ▼
[FastAPI  :8000]  ← запускается через NSSM (Session 0, служба)
      │
      │  Агент жив? → очередь команд (HTTP localhost)
      │  Агент мёртв? → fallback dispatcher (старый метод)
      ▼
[Windows Agent]   ← запускается через Планировщик задач (Session 1, пользователь)
      │
      │  Win32 API напрямую
      ▼
[SendInput / LockWorkStation / shutdown.exe]
```

## Компоненты

### 1. FastAPI Backend (`main.py`)
- Порт 8000, запускается через NSSM как служба
- Обрабатывает аутентификацию, API, статус системы
- **V2:** содержит очередь команд для Windows Agent
- **V2:** автоматический fallback на dispatcher если агент не подключён

### 2. Windows Agent (`agent/agent.py`)  
- Запускается через Планировщик задач при входе пользователя
- Работает в Session 1 (интерактивный рабочий стол)
- Опрашивает backend каждые 0.8 сек: `GET /api/agent/poll`
- Выполняет команды через Win32 API напрямую (без wmic-workarounds)
- Отчитывается о результате: `POST /api/agent/result`

### 3. Frontend (`static/`)
- Без изменений — кнопки и API-вызовы те же
- Ответ содержит поле `_via: "agent" | "dispatcher"` (для диагностики)

## API Endpoints (новые в V2)

| Метод | Путь | Описание |
|-------|------|----------|
| POST | `/api/agent/register` | Агент регистрируется при старте |
| GET  | `/api/agent/poll`     | Агент забирает следующую команду |
| POST | `/api/agent/result`   | Агент отчитывается о выполнении |
| GET  | `/api/agent/status`   | Статус агента (для UI/мониторинга) |

Все `/api/agent/*` endpoint'ы доступны только с localhost.

## Установка и запуск

### Backend (уже работает)
```bat
# Уже настроен через NSSM — ничего не меняется
sc start YQRemote
```

### Windows Agent (новый)
```powershell
# Однократная установка задачи в Планировщик
.\agent\install_agent_task.ps1

# Запустить сейчас (не дожидаясь перезагрузки)
Start-ScheduledTask -TaskName "YQRemote_Agent"
```

Или запустить вручную для теста:
```bat
agent\start_agent.bat
```

## Режимы работы

### Режим V2 (агент подключён)
- `POST /action` → команда идёт в очередь
- Агент забирает за ≤0.8 сек
- Агент выполняет через Win32 (без задержек, без wmic)
- Результат возвращается в ответе с `"_via": "agent"`

### Режим V1 Fallback (агент не подключён)
- `POST /action` → выполняется через dispatcher напрямую
- Старый код (wmic/PowerShell workarounds) — как раньше
- Ответ содержит `"_via": "dispatcher"`

## Откат к V1

Если что-то сломалось — останови агент и перезапусти только NSSM-службу.
Backend автоматически перейдёт в режим dispatcher.

```powershell
# Остановить агент
Stop-ScheduledTask -TaskName "YQRemote_Agent"
# или просто закрыть окно агента

# Backend продолжит работать в режиме V1 fallback
# Никаких изменений в main.py не нужно
```

Для полного отката к V1 кода:
```powershell
# Восстановить backup
Copy-Item -Force backup_v1\main.py main.py
Copy-Item -Recurse -Force backup_v1\control control
# Перезапустить службу
sc stop YQRemote; sc start YQRemote
```

## Диагностика

```bash
# Статус агента (в браузере после логина)
GET http://localhost:8000/api/agent/status

# Логи агента
logs/agent.log

# Логи сервера
logs/out.log
logs/err.log

# Audit log (все команды)
logs/audit.log
```
