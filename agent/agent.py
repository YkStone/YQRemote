"""
YQ Remote — Windows Agent v2.0
================================
Запускается в пользовательской сессии Windows (НЕ как служба).
Периодически опрашивает FastAPI backend за командами,
выполняет их напрямую через Win32 API (SendInput, LockWorkStation и т.д.)
и отчитывается о результате.

Запуск:
    python agent/agent.py

Или через agent/start_agent.bat (рекомендуется для автозапуска через
Планировщик задач при входе пользователя).

Связь с backend:
    GET  /api/agent/poll        → получить следующую команду из очереди
    POST /api/agent/result      → отчитаться о выполнении
    POST /api/agent/register    → зарегистрироваться (при старте)

Безопасность:
    Агент работает только с localhost (127.0.0.1:8000).
    Общаться с внешней сетью он не может — это делает FastAPI.
"""

import ctypes
import json
import logging
import os
import subprocess
import sys
import time
import winreg
from datetime import datetime
from pathlib import Path

# ──────────────────────────────────────────────
# КОНФИГУРАЦИЯ
# ──────────────────────────────────────────────
BACKEND_URL   = "http://127.0.0.1:8000"
POLL_INTERVAL = 0.8   # секунд между опросами
AGENT_VERSION = "2.0.0"
LOG_FILE      = Path(__file__).parent.parent / "logs" / "agent.log"
LOG_FILE.parent.mkdir(exist_ok=True)

# ──────────────────────────────────────────────
# LOGGING
# ──────────────────────────────────────────────
_log_handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
if sys.stdout is not None:
    _log_handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [AGENT] %(levelname)s %(message)s",
    handlers=_log_handlers,
)
log = logging.getLogger("yqremote.agent")


# ──────────────────────────────────────────────
# HTTP клиент (только stdlib, без requests)
# ──────────────────────────────────────────────
import urllib.request
import urllib.error

def _http_get(path: str) -> dict | None:
    """GET запрос к backend, возвращает dict или None при ошибке."""
    try:
        url = BACKEND_URL + path
        req = urllib.request.Request(url, headers={"X-Agent": "1"})
        with urllib.request.urlopen(req, timeout=3) as r:
            if r.status == 204:
                return {"empty": True}
            payload = r.read()
            return json.loads(payload) if payload else {"empty": True}
    except urllib.error.HTTPError as e:
        if e.code == 204:
            return {"empty": True}
        log.debug(f"HTTP {e.code} on GET {path}")
        return None
    except Exception as e:
        log.debug(f"GET {path} error: {e}")
        return None


def _http_post(path: str, data: dict) -> dict | None:
    """POST запрос к backend."""
    try:
        url     = BACKEND_URL + path
        payload = json.dumps(data).encode("utf-8")
        req     = urllib.request.Request(
            url, data=payload,
            headers={"Content-Type": "application/json", "X-Agent": "1"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as r:
            return json.loads(r.read())
    except Exception as e:
        log.debug(f"POST {path} error: {e}")
        return None


# ══════════════════════════════════════════════
# ВЫПОЛНЕНИЕ КОМАНД (прямой Win32 в Session 1)
# ══════════════════════════════════════════════

# Виртуальные клавиши
_VK = {
    "volume_up":   0xAF,
    "volume_down": 0xAE,
    "mute":        0xAD,
    "unmute":      0xAD,
    "play_pause":  0xB3,
    "next":        0xB0,
    "prev":        0xB1,
}


def _press_key(vk: int) -> None:
    """Прямой SendInput — работает в интерактивной сессии."""
    INPUT_KEYBOARD  = 1
    KEYEVENTF_KEYUP = 0x0002

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk",         ctypes.c_ushort),
            ("wScan",       ctypes.c_ushort),
            ("dwFlags",     ctypes.c_ulong),
            ("time",        ctypes.c_ulong),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [
            ("type",    ctypes.c_ulong),
            ("ki",      KEYBDINPUT),
            ("padding", ctypes.c_ubyte * 8),
        ]

    extra = ctypes.c_ulong(0)
    ptr   = ctypes.pointer(extra)
    down  = INPUT(INPUT_KEYBOARD, KEYBDINPUT(wVk=vk, dwExtraInfo=ptr))
    up    = INPUT(INPUT_KEYBOARD, KEYBDINPUT(wVk=vk, dwFlags=KEYEVENTF_KEYUP, dwExtraInfo=ptr))
    ctypes.windll.user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))
    ctypes.windll.user32.SendInput(1, ctypes.byref(up),   ctypes.sizeof(INPUT))


def _do_lock() -> None:
    """Блокировка рабочей станции — прямой вызов в сессии пользователя."""
    ctypes.windll.user32.LockWorkStation()


def _do_sleep() -> None:
    """Сон через PowerShell (надёжно из сессии пользователя)."""
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "[System.Windows.Forms.Application]::SetSuspendState('Sleep',$false,$false)"
    )
    subprocess.Popen(
        ["powershell", "-WindowStyle", "Hidden", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", ps],
        shell=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )


_PC_CMDS: dict[str, list[str]] = {
    "shutdown":  ["shutdown", "/s", "/f", "/t", "10"],
    "reboot":    ["shutdown", "/r", "/f", "/t", "10"],
    "hibernate": ["shutdown", "/h"],
}

# DND registry
_DND_REG_PATH  = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Notifications\Settings"
_DND_REG_VALUE = "NOC_GLOBAL_SETTING_TOASTS_ENABLED"


def _do_dnd(enabled: bool) -> None:
    try:
        key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, _DND_REG_PATH)
        winreg.SetValueEx(key, _DND_REG_VALUE, 0, winreg.REG_DWORD, 0 if enabled else 1)
        winreg.CloseKey(key)
    except OSError:
        pass


def _get_dnd() -> bool:
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _DND_REG_PATH, 0, winreg.KEY_READ)
        val, _ = winreg.QueryValueEx(key, _DND_REG_VALUE)
        winreg.CloseKey(key)
        return val == 0
    except OSError:
        return False


def _get_volume() -> tuple[int, bool]:
    """Получить текущую громкость через pycaw (Session 1)."""
    try:
        from pycaw.pycaw import AudioUtilities
        devices = AudioUtilities.GetSpeakers()
        vol     = devices.EndpointVolume
        level   = round(vol.GetMasterVolumeLevelScalar() * 100)
        muted   = bool(vol.GetMute())
        return level, muted
    except Exception as e:
        log.warning(f"pycaw get_volume error: {e}")
        return 50, False


def _set_volume(value: int) -> None:
    """Установить громкость 0-100 через pycaw (Session 1)."""
    try:
        from pycaw.pycaw import AudioUtilities
        devices = AudioUtilities.GetSpeakers()
        vol     = devices.EndpointVolume
        scalar  = max(0.0, min(1.0, value / 100.0))
        vol.SetMasterVolumeLevelScalar(scalar, None)
    except Exception as e:
        log.warning(f"pycaw set_volume error: {e}")


def execute_command(action: str, cmd_params: dict | None = None) -> dict:
    """
    Выполняет команду напрямую в пользовательской сессии.
    Возвращает {"status": "ok"|"error", "action": str, ...}
    """
    a = action.strip().lower()
    log.info(f"Executing: {a}")

    try:
        # Медиа / клавиши
        if a in _VK:
            _press_key(_VK[a])
            return {"status": "ok", "action": a, "method": "SendInput"}

        # Блокировка
        if a == "lock":
            _do_lock()
            return {"status": "ok", "action": "lock", "method": "LockWorkStation"}

        # Сон
        if a == "sleep":
            _do_sleep()
            return {"status": "ok", "action": "sleep", "method": "SetSuspendState"}

        # shutdown / reboot / hibernate
        if a in _PC_CMDS:
            subprocess.Popen(
                _PC_CMDS[a],
                shell=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            return {"status": "ok", "action": a, "method": "shutdown.exe"}

        # DND
        if a == "dnd_on":
            _do_dnd(True)
            return {"status": "ok", "action": a, "dnd": True}

        if a == "dnd_off":
            _do_dnd(False)
            return {"status": "ok", "action": a, "dnd": False}

        if a == "dnd_status":
            dnd = _get_dnd()
            return {"status": "ok", "action": a, "dnd": dnd}

        # Абсолютная громкость (pycaw — работает в Session 1)
        if a == "volume_set":
            value = int((cmd_params or {}).get("value", 50))
            value = max(0, min(100, value))
            _set_volume(value)
            return {"status": "ok", "action": a, "value": value, "method": "pycaw"}

        if a == "volume_get":
            level, muted = _get_volume()
            return {"status": "ok", "action": a, "value": level, "muted": muted}

        return {"status": "error", "action": a, "detail": f"Unknown action: '{a}'"}

    except Exception as exc:
        log.error(f"Error executing {a}: {exc}")
        return {"status": "error", "action": a, "detail": str(exc)}


# ══════════════════════════════════════════════
# ГЛАВНЫЙ ЦИКЛ АГЕНТА
# ══════════════════════════════════════════════

def get_session_id() -> int:
    """Возвращает SessionId текущего процесса."""
    try:
        session = ctypes.c_ulong(0)
        ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
        return session.value
    except Exception:
        return -1


def main():
    session_id = get_session_id()
    log.info(f"YQRemote Windows Agent v{AGENT_VERSION} starting")
    log.info(f"Session ID: {session_id} ({'user session' if session_id > 0 else 'WARNING: Session 0!'})")
    log.info(f"Backend: {BACKEND_URL}")

    if session_id == 0:
        log.warning(
            "Agent is running in Session 0 (service context)! "
            "This won't work correctly. Run agent as the logged-in user."
        )

    # Регистрация у backend
    reg = _http_post("/api/agent/register", {
        "version":    AGENT_VERSION,
        "session_id": session_id,
        "pid":        os.getpid(),
    })
    if reg:
        log.info(f"Registered with backend: {reg}")
    else:
        log.warning("Could not register with backend (will retry on next commands)")

    # Основной цикл
    consecutive_errors = 0
    MAX_ERRORS = 10

    while True:
        try:
            data = _http_get("/api/agent/poll")

            if data is None:
                consecutive_errors += 1
                if consecutive_errors >= MAX_ERRORS:
                    log.warning(f"Backend unreachable ({consecutive_errors} errors). Retrying...")
                    consecutive_errors = 0
                    time.sleep(5)
                else:
                    time.sleep(POLL_INTERVAL)
                continue

            consecutive_errors = 0

            # Нет команд — ждём
            if data.get("empty") or data.get("action") is None:
                time.sleep(POLL_INTERVAL)
                continue

            # Есть команда
            cmd_id     = data.get("id")
            action     = data.get("action", "")
            cmd_params = data.get("params")

            log.info(f"Got command: id={cmd_id} action={action!r} params={cmd_params}")

            result = execute_command(action, cmd_params=cmd_params)
            result["id"] = cmd_id

            # Отчитываемся о результате
            _http_post("/api/agent/result", result)

            log.info(f"Command done: {action} → {result['status']}")

        except KeyboardInterrupt:
            log.info("Agent stopped by user")
            break
        except Exception as e:
            log.error(f"Main loop error: {e}")
            time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
