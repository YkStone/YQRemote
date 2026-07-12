# YQRemote

[![Python check](https://github.com/YkStone/YQRemote/actions/workflows/python-check.yml/badge.svg)](https://github.com/YkStone/YQRemote/actions/workflows/python-check.yml)

YQRemote — локальная веб-панель для просмотра состояния и удалённого управления компьютером с Windows. Сервер FastAPI отдаёт адаптивный интерфейс, а Windows-agent выполняет команды в пользовательской сессии.

Публичная версия запускается в безопасном демонстрационном режиме: команды управления, запуск и закрытие программ только имитируются. Проект предназначен для портфолио, изучения FastAPI и локального тестирования интерфейса.

## Возможности

- вход по шестизначному PIN-коду;
- адаптивная веб-панель;
- отображение CPU, RAM и батареи;
- управление громкостью, медиа, блокировкой и приложениями;
- отдельный Windows-agent и очередь команд;
- локальный доступ и поддержка частной сети Tailscale;
- безопасный демонстрационный режим, включённый по умолчанию.

## Технологии

Python 3.11+, FastAPI, Uvicorn, Pydantic, psutil, pycaw, comtypes и plain HTML/CSS/JavaScript.

## Структура

```text
YQRemote/
├── main.py
├── control/
├── agent/
├── static/
├── scripts/
├── *.example.json
├── requirements.txt
└── README.md
```

## Требования и установка

Для полного режима нужны Windows 10/11, Python 3.11+ и PowerShell. Интерфейс и demo mode можно изучать без Windows-agent. Linux и macOS подходят только для демонстрационного запуска: системные функции ориентированы на Windows.

```powershell
git clone https://github.com/YkStone/YQRemote.git
cd YQRemote
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
Copy-Item .\config.example.json .\config.json
Copy-Item .\apps.example.json .\apps.json
$env:YQREMOTE_DEMO_MODE = "true"
python -m uvicorn main:app --host 127.0.0.1 --port 8000
```

## Запуск

- адрес интерфейса: `http://127.0.0.1:8000`;
- документация API: `http://127.0.0.1:8000/docs`;
- демонстрационный PIN: `123456`.

Demo PIN `123456` опубликован намеренно и не является настоящим секретом. При первом запуске приложение создаёт локальный `pin.json` с его хешем. Сразу задайте другой PIN через настройки, если отключаете demo mode или открываете доступ по сети.

## Конфигурация и demo mode

`config.json`, `apps.json` и `pin.json` локальны и исключены из Git. Начните с файлов-примеров.

- `YQREMOTE_HOST=127.0.0.1` задаёт адрес при запуске `python main.py`.
- `YQREMOTE_DEMO_MODE=true` включает безопасную имитацию действий: опасные системные команды, запуск и закрытие программ не выполняются.

Чтобы осознанно включить реальные Windows-команды, задайте `YQREMOTE_DEMO_MODE=false`, настройте собственный PIN и проверьте разрешённые функции в `config.json`. Группа `shutdown` по умолчанию отключена. Не рекомендуется открывать приложение напрямую в публичный интернет.

Скрипты установки службы изменяют Windows-службы, планировщик и брандмауэр. Они не нужны для demo-запуска; анализируйте их и запускайте от администратора только осознанно. NSSM не включён в репозиторий.

## Проверка

```powershell
python -m compileall .
python -c "from main import app; print(app.title)"
```

Автоматизированных pytest-тестов в исходной версии нет.

## Безопасность

Никогда не добавляйте реальные PIN-коды, токены, cookies, сессии, логи, базы данных или пользовательские конфиги. Не коммитьте `.env`, `config.json`, `apps.json` и `pin.json`. Подробности находятся в `SECURITY.md`.

## Скриншоты

### Вход в систему

![Страница входа](docs/screenshots/login.png)

### Настройки

![Настройки — экран 1](docs/screenshots/setting_1.png)

![Настройки — экран 2](docs/screenshots/setting_2.png)

### Мониторинг компьютера

![Мониторинг](docs/screenshots/monitoring.png)

### Управление

![Управление](docs/screenshots/controls.png)
## Автор

YQ

## Лицензия

Проект распространяется под лицензией MIT. См. `LICENSE`.
