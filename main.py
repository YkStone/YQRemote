"""
YQ Remote v0.3
==============
FastAPI-сервер для удалённого управления Windows-ноутбуком.

Изменения v0.3:
  - source_ip передаётся в dispatcher для audit log
  - samesite="lax" вместо "strict" — работает с телефона по IP
  - PC Name возвращается в /api/system/stats (для header UI)
  - Добавлен /api/ping endpoint
  - Safety: shutdown/reboot/sleep не блокируются на сервере
    (подтверждение реализовано на UI-уровне)
"""

import hashlib
import ipaddress
import json
import os
import secrets
import socket
import subprocess
import uuid
import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import psutil
import uvicorn
from fastapi import Cookie, Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

from control.dispatcher import handle_action, REGISTERED_ACTIONS, get_volume, set_volume
from control.agent_queue import agent_state, RESULT_TIMEOUT
from control.config import (
    get_public_settings, get_features, set_feature,
    is_action_allowed, get_pc_name, set_pc_name,
)

# ──────────────────────────────────────────────
# ПУТИ
# ──────────────────────────────────────────────
BASE_DIR = Path(__file__).parent
PIN_FILE = BASE_DIR / "pin.json"
APPS_FILE = BASE_DIR / "apps.json"

# ──────────────────────────────────────────────
# КОНФИГУРАЦИЯ
# ──────────────────────────────────────────────
APP_VERSION       = "0.3.0"
SESSION_TTL_HOURS = 8
MAX_ATTEMPTS      = 5
LOCKOUT_MINUTES   = 10
DEFAULT_PIN       = "123456"
DEMO_MODE         = os.getenv("YQREMOTE_DEMO_MODE", "true").strip().lower() in {"1", "true", "yes", "on"}

DEFAULT_APPS = [
    {
        "id": "anydesk",
        "name": "AnyDesk",
        "category": "Remote",
        "path": r"C:\Program Files (x86)\AnyDesk\AnyDesk.exe",
        "process": "AnyDesk.exe",
        "icon": "🟦",
        "favorite": True,
        "can_close": True,
    },
    {
        "id": "chrome",
        "name": "Chrome",
        "category": "Browser",
        "path": r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "process": "chrome.exe",
        "icon": "🌐",
        "favorite": True,
        "can_close": True,
    },
    {
        "id": "explorer",
        "name": "Explorer",
        "category": "System",
        "path": "explorer.exe",
        "process": "explorer.exe",
        "icon": "📁",
        "favorite": True,
        "can_close": False,
    },
]


def _access_urls() -> dict[str, str | None]:
    """Return LAN and Tailscale URLs without contacting external services."""
    local_ip = None
    tailscale_ip = None
    tailscale_net = ipaddress.ip_network("100.64.0.0/10")

    for interface, addresses in psutil.net_if_addrs().items():
        for address in addresses:
            if address.family != socket.AF_INET:
                continue
            try:
                ip = ipaddress.ip_address(address.address)
            except ValueError:
                continue
            if ip.is_loopback or ip.is_link_local:
                continue
            if ip in tailscale_net:
                tailscale_ip = str(ip)
                continue
            if ip.is_private and local_ip is None:
                local_ip = str(ip)

    return {
        "local_ip": local_ip,
        "tailscale_ip": tailscale_ip,
        "local_url": f"http://{local_ip}:8000" if local_ip else None,
        "tailscale_url": f"http://{tailscale_ip}:8000" if tailscale_ip else None,
    }


def _audit_app(action: str, request: Request, status: str = "ok", detail: str = "") -> None:
    from control.dispatcher import _audit as _disp_audit
    _disp_audit(action, _ip(request), status=status, detail=detail)


def _ensure_apps_file() -> None:
    if not APPS_FILE.exists():
        APPS_FILE.write_text(
            json.dumps(DEFAULT_APPS, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def _load_apps() -> list[dict]:
    _ensure_apps_file()
    try:
        apps = json.loads(APPS_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"apps.json read error: {exc}")
    if not isinstance(apps, list):
        raise HTTPException(status_code=500, detail="apps.json must contain a list")
    normalized: list[dict] = []
    seen: set[str] = set()
    for item in apps:
        if not isinstance(item, dict):
            continue
        app_id = str(item.get("id", "")).strip().lower()
        name = str(item.get("name", "")).strip()
        path = str(item.get("path", "")).strip()
        process = str(item.get("process", "")).strip()
        if not app_id or not name or not path or not process or app_id in seen:
            continue
        seen.add(app_id)
        normalized.append({
            "id": app_id,
            "name": name,
            "category": str(item.get("category", "Other")).strip() or "Other",
            "path": path,
            "process": process,
            "icon": str(item.get("icon", "▣")).strip() or "▣",
            "favorite": bool(item.get("favorite", False)),
            "can_close": bool(item.get("can_close", False)),
        })
    return normalized


def _get_app(app_id: str) -> dict:
    app_id = app_id.strip().lower()
    for app_cfg in _load_apps():
        if app_cfg["id"] == app_id:
            return app_cfg
    raise HTTPException(status_code=404, detail="App not found")


def _matching_processes(process_name: str) -> list[psutil.Process]:
    target = process_name.strip().lower()
    matches: list[psutil.Process] = []
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info.get("name") or "").lower() == target:
                matches.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return matches


def _app_running(app_cfg: dict) -> bool:
    return bool(_matching_processes(app_cfg["process"]))


def _apps_with_status() -> list[dict]:
    result = []
    for app_cfg in _load_apps():
        public = {k: v for k, v in app_cfg.items() if k != "path"}
        public["running"] = _app_running(app_cfg)
        result.append(public)
    return result

# ──────────────────────────────────────────────
# IN-MEMORY ХРАНИЛИЩЕ
# ──────────────────────────────────────────────
_sessions: dict[str, dict] = {}
_attempts: dict[str, dict] = {}


# ══════════════════════════════════════════════
# PIN
# ══════════════════════════════════════════════

def _hash(pin: str) -> str:
    return hashlib.sha256(pin.encode()).hexdigest()

def _load_pin() -> str:
    if not PIN_FILE.exists():
        PIN_FILE.write_text(json.dumps({"h": _hash(DEFAULT_PIN)}), encoding="utf-8")
        return _hash(DEFAULT_PIN)
    data = json.loads(PIN_FILE.read_text(encoding="utf-8"))
    if "h" in data:
        return data["h"]
    if "pin_hash" in data:
        new_data = {"h": data["pin_hash"]}
        if "pc_name" in data:
            new_data["pc_name"] = data["pc_name"]
        PIN_FILE.write_text(json.dumps(new_data), encoding="utf-8")
        return new_data["h"]
    PIN_FILE.write_text(json.dumps({"h": _hash(DEFAULT_PIN)}), encoding="utf-8")
    return _hash(DEFAULT_PIN)

def _save_pin(pin: str) -> None:
    data = {}
    if PIN_FILE.exists():
        try:
            data = json.loads(PIN_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    data["h"] = _hash(pin)
    PIN_FILE.write_text(json.dumps(data), encoding="utf-8")

def _pin_ok(pin: str) -> bool:
    return secrets.compare_digest(_hash(pin), _load_pin())


# ══════════════════════════════════════════════
# BRUTE-FORCE
# ══════════════════════════════════════════════

def _ip(request: Request) -> str:
    fwd = request.headers.get("X-Forwarded-For")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")

def _locked(ip: str) -> bool:
    r = _attempts.get(ip)
    if not r:
        return False
    if r.get("until") and datetime.now() < r["until"]:
        return True
    if r.get("until") and datetime.now() >= r["until"]:
        _attempts.pop(ip, None)
    return False

def _fail(ip: str) -> int:
    r = _attempts.setdefault(ip, {"count": 0, "until": None})
    r["count"] += 1
    left = MAX_ATTEMPTS - r["count"]
    if r["count"] >= MAX_ATTEMPTS:
        r["until"] = datetime.now() + timedelta(minutes=LOCKOUT_MINUTES)
        return 0
    return max(left, 0)

def _reset(ip: str) -> None:
    _attempts.pop(ip, None)


# ══════════════════════════════════════════════
# СЕССИИ
# ══════════════════════════════════════════════

def _new_session(ip: str) -> str:
    token = str(uuid.uuid4())
    _sessions[token] = {"ip": ip, "expires": datetime.now() + timedelta(hours=SESSION_TTL_HOURS)}
    return token

def _valid(token: str | None) -> bool:
    if not token or token not in _sessions:
        return False
    if datetime.now() > _sessions[token]["expires"]:
        del _sessions[token]
        return False
    return True

def _del_session(token: str) -> None:
    _sessions.pop(token, None)

def require_auth(session_token: str | None = Cookie(default=None)) -> str:
    if not _valid(session_token):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Требуется авторизация")
    return session_token


# ══════════════════════════════════════════════
# FastAPI
# ══════════════════════════════════════════════
app = FastAPI(
    title="YQ Remote",
    version=APP_VERSION,
    docs_url="/docs",
    redoc_url=None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.get("/", response_class=FileResponse)
async def serve_index():
    return FileResponse(BASE_DIR / "static" / "index.html")


# ── Pydantic-модели ──────────────────────────

class LoginRequest(BaseModel):
    pin: str

class ActionRequest(BaseModel):
    action: str

    @field_validator("action")
    @classmethod
    def action_not_empty(cls, v: str) -> str:
        v = v.strip().lower()
        if not v:
            raise ValueError("action не может быть пустым")
        return v


# ══════════════════════════════════════════════
# AUTH
# ══════════════════════════════════════════════

@app.post("/api/auth/login")
async def login(req: LoginRequest, request: Request):
    ip = _ip(request)

    if _locked(ip):
        sec = int((_attempts[ip]["until"] - datetime.now()).total_seconds())
        return JSONResponse(status_code=429, content={
            "status": "locked", "retry_after": sec,
            "message": f"Слишком много попыток. Подождите {sec} сек."
        })

    pin = req.pin.strip()

    if not pin.isdigit() or len(pin) != 6:
        return JSONResponse(status_code=400, content={"status": "error", "message": "PIN — ровно 6 цифр"})

    if not _pin_ok(pin):
        left = _fail(ip)
        if left == 0:
            return JSONResponse(status_code=429, content={
                "status": "locked",
                "retry_after": LOCKOUT_MINUTES * 60,
                "message": f"Блокировка на {LOCKOUT_MINUTES} мин."
            })
        return JSONResponse(status_code=401, content={
            "status": "wrong_pin", "attempts_left": left, "message": "Неверный PIN"
        })

    _reset(ip)
    token = _new_session(ip)
    res   = JSONResponse({"status": "ok"})
    # samesite="lax" — работает с телефона по локальному IP (strict блокирует cross-origin fetch)
    res.set_cookie(
        "session_token", token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_HOURS * 3600,
        path="/",
    )
    return res


@app.post("/api/auth/logout")
async def logout(session_token: str | None = Cookie(default=None)):
    if session_token:
        _del_session(session_token)
    res = JSONResponse({"status": "ok"})
    res.delete_cookie("session_token", path="/")
    return res


@app.get("/api/auth/check")
async def auth_check(session_token: str | None = Cookie(default=None)):
    return JSONResponse({"authenticated": _valid(session_token)})


# ══════════════════════════════════════════════
# ЕДИНЫЙ ACTION ENDPOINT  (V2: Agent-first)
# ══════════════════════════════════════════════

@app.post("/action")
async def action_endpoint(
    body: ActionRequest,
    request: Request,
    _t: str = Depends(require_auth),
):
    """
    POST /action
    { "action": "volume_up" }
    → { "status": "ok", "action": "volume_up" }

    V2 логика:
    - Если Windows Agent подключён → отправляем команду через очередь,
      ждём результат RESULT_TIMEOUT сек.
    - Если агент не отвечает → fallback на dispatcher (старый метод).
    """
    source_ip = _ip(request)

    # ── Проверка: не заблокирована ли функция ─
    if DEMO_MODE:
        return JSONResponse({
            "status": "ok", "action": body.action, "_via": "demo",
            "message": "Demo mode: no system action was executed",
        })

    if not is_action_allowed(body.action):
        raise HTTPException(
            status_code=403,
            detail=f"Функция отключена в настройках: '{body.action}'"
        )

    # ── V2: попытка через агент ──────────────
    if agent_state.is_alive():
        cmd_id = agent_state.enqueue(body.action)
        future = agent_state.register_waiter(cmd_id)
        try:
            result = await asyncio.wait_for(
                asyncio.shield(future),
                timeout=RESULT_TIMEOUT,
            )
            result["_via"] = "agent"
            if result.get("status") == "error":
                raise HTTPException(status_code=400, detail=result.get("detail", "error"))
            return JSONResponse(result)
        except asyncio.TimeoutError:
            # Агент не ответил вовремя — убираем Future, идём в fallback
            agent_state._pending.pop(cmd_id, None)
            # Не ждём — fallback ниже

    # ── Fallback: старый dispatcher ──────────
    result = handle_action(body.action, source_ip=source_ip)
    result["_via"] = "dispatcher"

    if result.get("status") == "error":
        raise HTTPException(status_code=400, detail=result.get("detail", "error"))

    return JSONResponse(result)


@app.post("/action/debug")
async def action_debug_endpoint(
    body: ActionRequest,
    request: Request,
    _t: str = Depends(require_auth),
):
    """
    Отладочный endpoint — возвращает полный trace выполнения команды.
    POST /action/debug  { "action": "volume_up" }
    Включает _debug: [...] с пошаговым логом dispatcher.
    """
    source_ip = _ip(request)
    ts_received = datetime.now().isoformat(timespec="milliseconds")

    result = handle_action(body.action, source_ip=source_ip, debug=True)

    # Добавляем слой HTTP-трейса поверх dispatcher-трейса
    result["_http_trace"] = {
        "ts_received":  ts_received,
        "ts_responded": datetime.now().isoformat(timespec="milliseconds"),
        "endpoint":     "POST /action/debug",
        "action":       body.action,
        "source_ip":    source_ip,
        "http_status":  200 if result.get("status") == "ok" else 400,
    }

    return JSONResponse(result)


@app.get("/api/actions")
async def list_actions(_t: str = Depends(require_auth)):
    return JSONResponse({"actions": REGISTERED_ACTIONS})


# ══════════════════════════════════════════════
# VOLUME API  (V2 — абсолютное управление)
# ══════════════════════════════════════════════

class VolumeRequest(BaseModel):
    value: int

    @field_validator("value")
    @classmethod
    def value_in_range(cls, v: int) -> int:
        return max(0, min(100, int(v)))


@app.get("/api/volume")
async def volume_get(_t: str = Depends(require_auth)):
    """Получить текущую громкость и статус mute."""
    # Если агент подключён — запрашиваем через него
    if DEMO_MODE:
        return JSONResponse({"value": 50, "muted": False, "_via": "demo"})

    if agent_state.is_alive():
        cmd_id = agent_state.enqueue("volume_get")
        future = agent_state.register_waiter(cmd_id)
        try:
            result = await asyncio.wait_for(asyncio.shield(future), timeout=RESULT_TIMEOUT)
            if result.get("status") == "ok":
                return JSONResponse({
                    "value": result.get("value", 50),
                    "muted": result.get("muted", False),
                    "_via": "agent",
                })
        except asyncio.TimeoutError:
            agent_state._pending.pop(cmd_id, None)

    # Fallback: pycaw напрямую (работает если не Session 0)
    level, muted = get_volume()
    return JSONResponse({"value": level, "muted": muted, "_via": "dispatcher"})



@app.post("/api/volume")
async def volume_set_endpoint(
    body: VolumeRequest,
    request: Request,
    _t: str = Depends(require_auth),
):
    """
    Установить громкость абсолютным значением 0-100.
    Один запрос = одно действие, нет спама volume_up/volume_down.
    """
    from control.config import is_action_allowed
    if not is_action_allowed("volume"):   # проверяем feature "volume"
        raise HTTPException(status_code=403, detail="Функция volume отключена")

    source_ip = _ip(request)
    value     = body.value

    if DEMO_MODE:
        return JSONResponse({"status": "ok", "value": value, "_via": "demo"})

    # V2: через агент
    if agent_state.is_alive():
        cmd_id = agent_state.enqueue("volume_set")
        # Кладём params в очередь
        agent_state._queue[-1]["params"] = {"value": value}
        future = agent_state.register_waiter(cmd_id)
        try:
            result = await asyncio.wait_for(asyncio.shield(future), timeout=RESULT_TIMEOUT)
            result["_via"] = "agent"
            return JSONResponse(result)
        except asyncio.TimeoutError:
            agent_state._pending.pop(cmd_id, None)

    # Fallback: dispatcher
    result = handle_action("volume_set", params={"value": value}, source_ip=source_ip)
    result["_via"] = "dispatcher"
    if result.get("status") == "error":
        raise HTTPException(status_code=400, detail=result.get("detail", "error"))
    return JSONResponse(result)


# ══════════════════════════════════════════════
# SYSTEM STATS
# ══════════════════════════════════════════════

@app.get("/api/system/stats")
async def system_stats(_t: str = Depends(require_auth)):
    cpu = psutil.cpu_percent(interval=0.3)
    ram = psutil.virtual_memory()
    battery = psutil.sensors_battery()
    battery_data = None
    if battery is not None:
        battery_data = {
            "percent": round(float(battery.percent), 1),
            "power_plugged": bool(battery.power_plugged),
            "state": "charging" if battery.power_plugged else "discharging",
            "seconds_left": (
                int(battery.secsleft)
                if isinstance(battery.secsleft, (int, float)) and battery.secsleft >= 0
                else None
            ),
        }
    return JSONResponse({
        "cpu":          cpu,
        "ram_pct":      ram.percent,
        "ram_used_gb":  round(ram.used  / 1073741824, 1),
        "ram_total_gb": round(ram.total / 1073741824, 1),
        "pc_name":      get_pc_name(),
        "battery":      battery_data,
    })


# ══════════════════════════════════════════════
# PING
# ══════════════════════════════════════════════

@app.post("/action/test_notepad")
async def test_notepad(request: Request, _t: str = Depends(require_auth)):
    """
    Запускает notepad.exe в пользовательской сессии.
    Возвращает: метод запуска, PID, сессию процесса.
    """
    if DEMO_MODE:
        return JSONResponse({"status": "ok", "_via": "demo", "message": "Notepad was not started"})

    import ctypes
    import subprocess
    import re as _re

    source_ip = _ip(request)
    results = {}

    # Определяем сессию сервера
    sid = ctypes.c_ulong(0)
    ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid))
    console = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
    results["server_session"]  = sid.value
    results["console_session"] = console
    results["is_service"]      = (sid.value == 0)

    launched_pid     = None
    launched_session = None
    method_used      = None
    error            = None

    if sid.value == 0:
        # Session 0 → wmic
        method_used = "wmic"
        r = subprocess.run(
            ["wmic", "process", "call", "create", "notepad.exe"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        def _dec(b):
            for enc in ("utf-8", "cp1251", "cp866", "latin-1"):
                try: return b.decode(enc)
                except: pass
            return repr(b)
        out = _dec(r.stdout)
        err = _dec(r.stderr)
        results["wmic_rc"]     = r.returncode
        results["wmic_stdout"] = out[:300]
        results["wmic_stderr"] = err[:200]
        m = _re.search(r'ProcessId = (\d+)', out)
        if m:
            launched_pid = int(m.group(1))
            s2 = ctypes.c_ulong(0)
            ctypes.windll.kernel32.ProcessIdToSessionId(launched_pid, ctypes.byref(s2))
            launched_session = s2.value
        else:
            error = "wmic did not return PID"
    else:
        # Session 1 → прямой запуск
        method_used = "direct"
        r = subprocess.Popen(
            ["notepad.exe"],
            creationflags=subprocess.CREATE_NO_WINDOW
        )
        launched_pid = r.pid
        s2 = ctypes.c_ulong(0)
        ctypes.windll.kernel32.ProcessIdToSessionId(launched_pid, ctypes.byref(s2))
        launched_session = s2.value

    results["method"]           = method_used
    results["launched_pid"]     = launched_pid
    results["launched_session"] = launched_session
    results["in_user_session"]  = (launched_session == console) if launched_session is not None else False
    results["error"]            = error

    # Audit
    from control.dispatcher import _audit as _disp_audit
    _disp_audit("test_notepad", source_ip,
                status="ok" if results["in_user_session"] else "fail")

    return JSONResponse(results)


@app.get("/api/ping")
async def ping(_t: str = Depends(require_auth)):
    return JSONResponse({"pong": True, "ts": datetime.now().isoformat(timespec="seconds")})


# Apps Manager
@app.get("/api/apps")
async def apps_list(_t: str = Depends(require_auth)):
    if not get_features().get("apps", True):
        raise HTTPException(status_code=403, detail="Apps feature disabled")
    return JSONResponse({"apps": _apps_with_status()})


@app.get("/api/apps/running")
async def apps_running(_t: str = Depends(require_auth)):
    if not get_features().get("apps", True):
        raise HTTPException(status_code=403, detail="Apps feature disabled")
    running = [app_cfg for app_cfg in _apps_with_status() if app_cfg.get("running")]
    return JSONResponse({"apps": running})


@app.post("/api/apps/{app_id}/open")
async def apps_open(app_id: str, request: Request, _t: str = Depends(require_auth)):
    if not get_features().get("apps", True):
        raise HTTPException(status_code=403, detail="Apps feature disabled")

    app_cfg = _get_app(app_id)
    if DEMO_MODE:
        return JSONResponse({"success": True, "status": "ok", "message": "Demo mode: app was not started", "app": app_cfg["id"]})
    _audit_app("app_open_requested", request, detail=app_cfg["id"])

    if _app_running(app_cfg):
        _audit_app("app_already_running", request, detail=app_cfg["id"])
        return JSONResponse({
            "success": True,
            "status": "ok",
            "message": "Already running",
            "app": app_cfg["id"],
        })

    app_path = app_cfg["path"]
    path_obj = Path(app_path)
    if path_obj.is_absolute() and not path_obj.exists():
        detail = f"Path not found: {app_path}"
        _audit_app("app_open_error", request, status="error", detail=f"{app_cfg['id']}: {detail}")
        raise HTTPException(status_code=404, detail=detail)

    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            [app_path],
            shell=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except Exception as exc:
        _audit_app("app_open_error", request, status="error", detail=f"{app_cfg['id']}: {exc}")
        raise HTTPException(status_code=500, detail=f"Could not start app: {exc}")

    _audit_app("app_started", request, detail=app_cfg["id"])
    return JSONResponse({
        "success": True,
        "status": "ok",
        "message": "Started",
        "app": app_cfg["id"],
    })


@app.post("/api/apps/{app_id}/close")
async def apps_close(app_id: str, request: Request, _t: str = Depends(require_auth)):
    if not get_features().get("apps", True):
        raise HTTPException(status_code=403, detail="Apps feature disabled")

    app_cfg = _get_app(app_id)
    if DEMO_MODE:
        return JSONResponse({"success": True, "status": "ok", "message": "Demo mode: app was not closed", "app": app_cfg["id"], "closed": 0, "killed": 0})
    _audit_app("app_close_requested", request, detail=app_cfg["id"])

    if not app_cfg.get("can_close"):
        _audit_app("app_close_error", request, status="error", detail=f"{app_cfg['id']}: can_close=false")
        raise HTTPException(status_code=403, detail="App cannot be closed from UI")

    procs = _matching_processes(app_cfg["process"])
    if not procs:
        return JSONResponse({
            "success": True,
            "status": "ok",
            "message": "Not running",
            "app": app_cfg["id"],
            "closed": 0,
            "killed": 0,
        })

    closed = 0
    killed = 0
    errors: list[str] = []

    for proc in procs:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            errors.append(str(exc))

    gone, alive = psutil.wait_procs(procs, timeout=3)
    closed += len(gone)

    for proc in alive:
        try:
            proc.kill()
            killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            errors.append(str(exc))

    if alive:
        psutil.wait_procs(alive, timeout=2)

    if errors:
        _audit_app("app_close_error", request, status="error", detail=f"{app_cfg['id']}: {'; '.join(errors)}")
        raise HTTPException(status_code=500, detail="; ".join(errors))

    _audit_app("app_closed", request, detail=f"{app_cfg['id']}: closed={closed}, killed={killed}")
    return JSONResponse({
        "success": True,
        "status": "ok",
        "message": "Closed",
        "app": app_cfg["id"],
        "closed": closed,
        "killed": killed,
    })


# ══════════════════════════════════════════════
# SETTINGS  (V2 — расширено)
# ══════════════════════════════════════════════

@app.get("/api/settings/info")
async def settings_info(_t: str = Depends(require_auth)):
    """Краткая информация: версия + имя ПК (обратная совместимость)."""
    return JSONResponse({
        "version": APP_VERSION,
        "pc_name": get_pc_name(),
        "demo_mode": DEMO_MODE,
        **_access_urls(),
    })


@app.get("/api/settings/get")
async def settings_get(_t: str = Depends(require_auth)):
    """Полные настройки для страницы Settings."""
    data = get_public_settings()
    data["version"] = APP_VERSION
    data.update(_access_urls())
    return JSONResponse(data)


@app.post("/api/settings/set_pin")
async def settings_set_pin(request: Request, _t: str = Depends(require_auth)):
    """Изменить PIN. Требует передать current_pin для подтверждения."""
    body        = await request.json()
    current_pin = str(body.get("current_pin", "")).strip()
    new_pin     = str(body.get("pin", "")).strip()

    # Подтверждение текущего PIN
    if not _pin_ok(current_pin):
        raise HTTPException(status_code=401, detail="Текущий PIN неверен")

    if not new_pin.isdigit() or len(new_pin) != 6:
        raise HTTPException(status_code=400, detail="Новый PIN — ровно 6 цифр")

    if new_pin == current_pin:
        raise HTTPException(status_code=400, detail="Новый PIN совпадает с текущим")

    _save_pin(new_pin)
    return JSONResponse({"status": "ok", "message": "PIN успешно изменён"})


@app.post("/api/settings/pc_name")
async def settings_pc_name(request: Request, _t: str = Depends(require_auth)):
    """Изменить имя компьютера, отображаемое в header."""
    body = await request.json()
    name = str(body.get("name", "")).strip()[:32]
    set_pc_name(name)
    return JSONResponse({"status": "ok", "pc_name": name})


@app.post("/api/settings/enable_feature")
async def settings_enable_feature(request: Request, _t: str = Depends(require_auth)):
    """Включить функцию. Body: { "feature": "shutdown" }"""
    body    = await request.json()
    feature = str(body.get("feature", "")).strip().lower()
    try:
        set_feature(feature, True)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return JSONResponse({"status": "ok", "feature": feature, "enabled": True})


@app.post("/api/settings/disable_feature")
async def settings_disable_feature(request: Request, _t: str = Depends(require_auth)):
    """Выключить функцию. Body: { "feature": "shutdown" }"""
    body    = await request.json()
    feature = str(body.get("feature", "")).strip().lower()
    try:
        set_feature(feature, False)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return JSONResponse({"status": "ok", "feature": feature, "enabled": False})


# ══════════════════════════════════════════════
# WINDOWS AGENT API  (V2)
# ══════════════════════════════════════════════
#
# Эти endpoints НЕ требуют user auth — они используют X-Agent header.
# Они доступны только локально (агент работает на том же хосте).
# В production можно добавить AGENT_SECRET token.

class AgentRegisterRequest(BaseModel):
    version:    str
    session_id: int
    pid:        int

class AgentResultRequest(BaseModel):
    id:     str
    status: str
    action: str
    detail: str | None = None
    method: str | None = None
    dnd:    bool | None = None


def _require_agent(request: Request) -> None:
    """Проверяем что запрос идёт с localhost (агент локальный)."""
    ip = _ip(request)
    # Разрешаем localhost и 127.x.x.x
    if not (ip.startswith("127.") or ip == "::1" or ip == "localhost"):
        raise HTTPException(
            status_code=403,
            detail="Agent API доступен только с localhost"
        )


@app.post("/api/agent/register")
async def agent_register(body: AgentRegisterRequest, request: Request):
    """Windows Agent регистрируется при старте."""
    _require_agent(request)
    agent_state.register(
        version=body.version,
        session_id=body.session_id,
        pid=body.pid,
    )
    return JSONResponse({
        "status":  "ok",
        "message": f"Agent v{body.version} registered (session={body.session_id})",
    })


@app.get("/api/agent/poll")
async def agent_poll(request: Request):
    """
    Агент вызывает этот endpoint для получения следующей команды.
    Возвращает команду или 204 No Content если очередь пуста.
    """
    _require_agent(request)
    cmd = agent_state.dequeue()
    if cmd is None:
        from fastapi.responses import Response
        return Response(status_code=204)
    return JSONResponse(cmd)


@app.post("/api/agent/result")
async def agent_result(body: AgentResultRequest, request: Request):
    """Агент отчитывается о выполнении команды."""
    _require_agent(request)
    result = body.model_dump(exclude_none=True)
    resolved = agent_state.resolve(body.id, result)
    return JSONResponse({"status": "ok", "resolved": resolved})


@app.get("/api/agent/status")
async def agent_status(_t: str = Depends(require_auth)):
    """Статус Windows Agent — для UI и мониторинга."""
    return JSONResponse(agent_state.status_dict())


# ══════════════════════════════════════════════
# ТОЧКА ВХОДА
# ══════════════════════════════════════════════
if __name__ == "__main__":
    _load_pin()
    uvicorn.run(
        "main:app",
        host=os.getenv("YQREMOTE_HOST", "127.0.0.1"),
        port=8000,
        reload=False,
        log_level="warning",
        access_log=False,
    )
