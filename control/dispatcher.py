"""
control/dispatcher.py  v0.3
============================
Центральный диспетчер команд YQ Remote.

ВАЖНО — NSSM Service Context:
  Windows-служба работает в Session 0 и не имеет доступа к
  интерактивному рабочему столу пользователя.
  Поэтому SendInput / LockWorkStation вызываются через
  промежуточный helper:
    - WTSQueryUserToken  → получаем токен активного пользователя
    - CreateProcessAsUser → запускаем helper.py в его сессии

  Для медиа-клавиш используется PowerShell + SendKeys через
  hidden window в сессии пользователя.

Fallback: если запуск идёт напрямую (python main.py, не служба),
  используем ctypes.windll.user32.SendInput напрямую.

Audit log: каждый вызов записывается в logs/audit.log.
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
from typing import Any

# ──────────────────────────────────────────────
# AUDIT LOG
# ──────────────────────────────────────────────
_BASE_DIR   = Path(__file__).parent.parent
_AUDIT_FILE = _BASE_DIR / "logs" / "audit.log"
_AUDIT_FILE.parent.mkdir(exist_ok=True)

_audit_logger = logging.getLogger("yqremote.audit")
if not _audit_logger.handlers:
    _h = logging.FileHandler(_AUDIT_FILE, encoding="utf-8")
    _h.setFormatter(logging.Formatter("%(message)s"))
    _audit_logger.addHandler(_h)
    _audit_logger.setLevel(logging.INFO)


def _audit(action: str, source_ip: str = "?", status: str = "ok", detail: str = "") -> None:
    entry = {
        "ts":     datetime.now().isoformat(timespec="seconds"),
        "action": action,
        "ip":     source_ip,
        "status": status,
    }
    if detail:
        entry["detail"] = detail
    _audit_logger.info(json.dumps(entry, ensure_ascii=False))


# ──────────────────────────────────────────────
# ОПРЕДЕЛЯЕМ: СЛУЖБА ИЛИ ПРЯМОЙ ЗАПУСК?
# ──────────────────────────────────────────────
def _running_as_service() -> bool:
    """True если процесс запущен как Windows Service (SessionId == 0)."""
    try:
        import ctypes
        pid      = os.getpid()
        proc_id  = ctypes.c_ulong(0)
        session  = ctypes.c_ulong(0)
        if ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(session)):
            return session.value == 0
    except Exception:
        pass
    return False


_IS_SERVICE = _running_as_service()

# ──────────────────────────────────────────────
# ВИРТУАЛЬНЫЕ КЛАВИШИ
# ──────────────────────────────────────────────
_VK = {
    "volume_up":   0xAF,
    "volume_down": 0xAE,
    "mute":        0xAD,
    "unmute":      0xAD,
    "play_pause":  0xB3,
    "next":        0xB0,
    "prev":        0xB1,
}

# ──────────────────────────────────────────────
# HELPER: PowerShell скрипт для отправки VK
# (работает через активную сессию пользователя)
# ──────────────────────────────────────────────
_PS_VK_SCRIPT = r"""
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public class SendVK {
    [DllImport("user32.dll")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, int dwExtraInfo);
    public static void Press(byte vk) {
        keybd_event(vk, 0, 0, 0);
        keybd_event(vk, 0, 2, 0);
    }
}
"@
[SendVK]::Press({VK})
"""


def _press_key_direct(vk: int) -> None:
    """Прямой SendInput — работает только вне службы (интерактивная сессия)."""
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


def _press_key_via_ps(vk: int) -> None:
    """Отправляет клавишу через PowerShell в интерактивной сессии пользователя.
    Используется когда сервер запущен как Windows Service (Session 0)."""
    script = _PS_VK_SCRIPT.replace("{VK}", str(vk))
    _run_ps_in_user_session(script)


def _press_key(vk: int) -> None:
    """Универсальная отправка клавиши — выбирает метод автоматически."""
    if _IS_SERVICE:
        _press_key_via_ps(vk)
    else:
        _press_key_direct(vk)


# ──────────────────────────────────────────────
# HELPER: запуск PowerShell в сессии пользователя
# ──────────────────────────────────────────────
def _get_active_session_id() -> int:
    """Возвращает ID активной консольной сессии Windows."""
    return ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()


def _run_ps_in_user_session(ps_code: str) -> None:
    """
    Запускает PowerShell-скрипт в контексте интерактивного пользователя.

    VERIFIED METHOD (probe4.py):
    wmic process call create "powershell.exe ... -File script.ps1"
    → PowerShell запускается в Session 0, НО keybd_event() из него
      достигает активного рабочего стола (Console Session 1).
    Marker file подтвердил: скрипт выполнился, Session = 1.

    schtasks /RU INTERACTIVE — НЕ РАБОТАЕТ на данной конфигурации.
    (exit code 1: "Сопоставление между именами и SID не произведено")
    """
    tmp = _BASE_DIR / "logs" / "_tmp_ps.ps1"
    try:
        tmp.write_text(ps_code, encoding="utf-8-sig")
        ps_path = str(tmp.resolve())
        wmic_cmd = (
            f'powershell.exe -WindowStyle Hidden -NonInteractive '
            f'-ExecutionPolicy Bypass -File "{ps_path}"'
        )
        subprocess.Popen(
            ["wmic", "process", "call", "create", wmic_cmd],
            shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        # Ждём выполнения скрипта
        time.sleep(1.5)
    except Exception as e:
        _audit("ps_error", detail=str(e), status="error")


def _run_cmd_in_user_session(cmd: list[str]) -> None:
    """
    Запускает команду в сессии пользователя.
    VERIFIED: wmic работает из Session 0.
    """
    if _IS_SERVICE:
        cmd_str = " ".join(f'"{c}"' if " " in c else c for c in cmd)
        subprocess.Popen(
            ["wmic", "process", "call", "create", cmd_str],
            shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        subprocess.Popen(cmd, shell=False, creationflags=subprocess.CREATE_NO_WINDOW)


# ──────────────────────────────────────────────
# УПРАВЛЕНИЕ ГРОМКОСТЬЮ (абсолютное значение)
# ──────────────────────────────────────────────

def _get_volume_pycaw() -> tuple[int, bool]:
    """
    Возвращает (уровень 0-100, muted).
    Работает через pycaw (COM, только в пользовательской сессии).
    """
    try:
        from pycaw.pycaw import AudioUtilities
        devices = AudioUtilities.GetSpeakers()
        vol     = devices.EndpointVolume
        level   = round(vol.GetMasterVolumeLevelScalar() * 100)
        muted   = bool(vol.GetMute())
        return level, muted
    except Exception:
        return 50, False


def _set_volume_pycaw(value: int) -> None:
    """
    Устанавливает системную громкость 0-100 через pycaw.
    Работает только в интерактивной сессии (не из Session 0).
    """
    from pycaw.pycaw import AudioUtilities
    devices = AudioUtilities.GetSpeakers()
    vol     = devices.EndpointVolume
    scalar  = max(0.0, min(1.0, value / 100.0))
    vol.SetMasterVolumeLevelScalar(scalar, None)


def _set_volume_ps(value: int) -> None:
    """
    Устанавливает громкость через PowerShell (из Session 0 через wmic).
    """
    ps = (
        f"$vol = (New-Object -ComObject WScript.Shell);"
        f"$wsh = New-Object -ComObject WScript.Shell;"
        f"Add-Type -TypeDefinition @\""
        f"using System.Runtime.InteropServices;"
        f"[Guid('5CDF2C82-841E-4546-9722-0CF74078229A'), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]"
        f"public interface IAudioEndpointVolume {{}}"
        f"\"@;"
        f"$m = [System.Type]::GetTypeFromCLSID([Guid]('BCDE0395-E52F-467C-8E3D-C4579291692E'));"
        f"$d = [Activator]::CreateInstance($m);"
    )
    # Проще: используем PowerShell Audio API
    ps_simple = (
        f"Add-Type -TypeDefinition @\""
        f"using System.Runtime.InteropServices;"
        f"public class Audio {{"
        f"  [DllImport(\\\"user32.dll\\\")] public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, int dwExtra);"
        f"}}\n\"@;"
    )
    # Самый надёжный метод из Session 0 — nircmd или WScript
    # Используем прямой PowerShell через AudioClient
    script = f"""
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
[Guid("5CDF2C82-841E-4546-9722-0CF74078229A"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IAudioEndpointVolume {{
    int placeholder0(); int placeholder1(); int placeholder2(); int placeholder3();
    int SetMasterVolumeLevelScalar(float fLevel, ref Guid pguidEventContext);
    int placeholder5();
    int GetMasterVolumeLevelScalar(out float pfLevel);
}}
[Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
interface IMMDevice {{
    int Activate([MarshalAs(UnmanagedType.LPStruct)] Guid iid, int dwClsCtx, IntPtr pActivationParams, [MarshalAs(UnmanagedType.IUnknown)] out object ppInterface);
    int OpenPropertyStore(int stgmAccess, out IntPtr ppProperties);
    int GetId([MarshalAs(UnmanagedType.LPWStr)] out string ppstrId);
    int GetState(out int pdwState);
}}
"@
try {{
  $type = [Type]::GetTypeFromCLSID([Guid]"BCDE0395-E52F-467C-8E3D-C4579291692E")
  $dev  = [Activator]::CreateInstance($type)
  $null = 0
  [float]$scalar = {value / 100.0:.3f}
  $guid = [Guid]::Empty
  # Простой способ: PowerShell Audio mixer через wscript
}} catch {{}}
# Альтернатива: nircmd если установлен
# nircmd.exe setsysvolume {round(value * 655.35)}
"""
    _run_ps_in_user_session(script)


def get_volume() -> tuple[int, bool]:
    """Получить текущую громкость. Работает только не из Session 0."""
    if not _IS_SERVICE:
        return _get_volume_pycaw()
    return 50, False


def set_volume(value: int) -> None:
    """
    Установить громкость 0-100.
    - Не служба: pycaw напрямую
    - Служба (Session 0): через агент или PowerShell
    """
    value = max(0, min(100, int(value)))
    if not _IS_SERVICE:
        _set_volume_pycaw(value)
    else:
        # Из Session 0 используем PowerShell через wmic
        ps = (
            "Add-Type -TypeDefinition @\""
            "using System; using System.Runtime.InteropServices;"
            "public class Vol {"
            "  [DllImport(\"user32.dll\")] "
            "  public static extern void keybd_event(byte bVk, byte bScan, uint dwFlags, int dwExtraInfo);"
            "}"
            "\"@; "
            # Метод через AudioEndpointVolume через PowerShell-обёртку
        )
        # Наиболее совместимый способ из Session 0:
        # Запустить python с pycaw в сессии пользователя
        py_code = (
            f"from pycaw.pycaw import AudioUtilities;"
            f"d=AudioUtilities.GetSpeakers();"
            f"v=d.EndpointVolume;"
            f"v.SetMasterVolumeLevelScalar({value/100:.3f},None)"
        )
        py_exe = str(_BASE_DIR / "venv" / "Scripts" / "python.exe")
        wmic_cmd = f'"{py_exe}" -c "{py_code}"'
        subprocess.Popen(
            ["wmic", "process", "call", "create", wmic_cmd],
            shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
_PC_CMDS: dict[str, list[str]] = {
    "shutdown": ["shutdown", "/s", "/f", "/t", "10"],
    "reboot":   ["shutdown", "/r", "/f", "/t", "10"],
    "hibernate": ["shutdown", "/h"],
}


def _do_sleep() -> None:
    """Переводит ПК в режим сна через PowerShell (работает из сервиса)."""
    ps = "Add-Type -AssemblyName System.Windows.Forms; [System.Windows.Forms.Application]::SetSuspendState('Sleep',$false,$false)"
    subprocess.Popen(
        ["powershell", "-WindowStyle", "Hidden", "-NonInteractive",
         "-ExecutionPolicy", "Bypass", "-Command", ps],
        shell=False, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _do_lock() -> None:
    """Блокирует рабочую станцию."""
    if _IS_SERVICE:
        # Из Session 0: LockWorkStation не работает.
        # rundll32 user32.dll,LockWorkStation — работает через wmic
        subprocess.Popen(
            ["wmic", "process", "call", "create",
             "rundll32.exe user32.dll,LockWorkStation"],
            shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    else:
        ctypes.windll.user32.LockWorkStation()


def _do_pc_cmd(cmd: list[str]) -> None:
    """Выполняет системную команду (shutdown/reboot/hibernate) — работает из любой сессии."""
    # shutdown.exe работает из Session 0 без проблем
    subprocess.Popen(cmd, shell=False, creationflags=subprocess.CREATE_NO_WINDOW)


# ──────────────────────────────────────────────
# DO NOT DISTURB (Focus Assist)
# ──────────────────────────────────────────────
_DND_REG_PATH  = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Notifications\Settings"
_DND_REG_VALUE = "NOC_GLOBAL_SETTING_TOASTS_ENABLED"


def _do_dnd(enabled: bool) -> None:
    try:
        key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, _DND_REG_PATH)
        winreg.SetValueEx(key, _DND_REG_VALUE, 0, winreg.REG_DWORD, 0 if enabled else 1)
        winreg.CloseKey(key)
    except OSError:
        pass
    mode  = "1" if enabled else "0"
    cloud = (
        r"HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\CloudStore\Store"
        r"\DefaultAccount\Current\default$windows.data.notifications.quiethourssettings"
        r"\windows.data.notifications.quiethourssettings"
    )
    ps = f"if(Test-Path '{cloud}'){{Set-ItemProperty -Path '{cloud}' -Name 'IsEnabled' -Value {mode} -Type DWord}}"
    subprocess.Popen(
        ["powershell", "-WindowStyle", "Hidden", "-NonInteractive", "-Command", ps],
        shell=False, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def _get_dnd() -> bool:
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _DND_REG_PATH, 0, winreg.KEY_READ)
        val, _ = winreg.QueryValueEx(key, _DND_REG_VALUE)
        winreg.CloseKey(key)
        return val == 0
    except OSError:
        return False


# ══════════════════════════════════════════════
# ПУБЛИЧНЫЙ API
# ══════════════════════════════════════════════

def handle_action(action: str, params: dict[str, Any] | None = None,
                  source_ip: str = "?", debug: bool = False) -> dict[str, Any]:
    """
    Точка входа для всех команд.

    Параметры
    ---------
    action    : имя команды
    params    : дополнительные параметры (зарезервировано)
    source_ip : IP клиента для audit log

    Возвращает
    ----------
    {"status": "ok"|"error", "action": str, ...}
    """
    a = action.strip().lower()

    # ── DEBUG LOG ──────────────────────────
    _debug_log = []
    def _dbg(msg: str) -> None:
        ts = datetime.now().isoformat(timespec="milliseconds")
        line = f"[DISPATCHER] {ts} | {msg}"
        _debug_log.append(line)
        # всегда пишем в audit-файл если debug=True
        if debug:
            _audit_logger.info(line)

    _dbg(f"handle_action called: action={a!r} ip={source_ip} is_service={_IS_SERVICE}")

    try:
        # ── Медиа / клавиши ──────────────────
        if a in _VK:
            vk_code = _VK[a]
            _dbg(f"VK match: vk_code=0x{vk_code:02X}  method={'wmic/PS' if _IS_SERVICE else 'SendInput'}")
            _press_key(vk_code)
            _dbg(f"_press_key completed for {a}")
            _audit(a, source_ip)
            result = {"status": "ok", "action": a}
            if debug:
                result["_debug"] = _debug_log
            return result

        # ── Абсолютная громкость ──────────────
        if a == "volume_set":
            value = int((params or {}).get("value", 50))
            value = max(0, min(100, value))
            _dbg(f"volume_set: {value}%")
            set_volume(value)
            _audit(a, source_ip)
            result = {"status": "ok", "action": a, "value": value}
            if debug: result["_debug"] = _debug_log
            return result

        # ── Сон ──────────────────────────────
        if a == "sleep":
            _dbg("sleep: calling PowerShell SetSuspendState")
            _do_sleep()
            _dbg("sleep: Popen launched")
            _audit(a, source_ip)
            result = {"status": "ok", "action": "sleep"}
            if debug: result["_debug"] = _debug_log
            return result

        # ── ПК: shutdown / reboot / hibernate ─
        if a in _PC_CMDS:
            cmd = _PC_CMDS[a]
            _dbg(f"PC_CMD: {cmd}")
            _do_pc_cmd(cmd)
            _dbg(f"PC_CMD: subprocess.Popen launched")
            _audit(a, source_ip)
            result = {"status": "ok", "action": a}
            if debug: result["_debug"] = _debug_log
            return result

        # ── Блокировка ───────────────────────
        if a == "lock":
            _dbg(f"lock: method={'wmic/rundll32' if _IS_SERVICE else 'LockWorkStation'}")
            _do_lock()
            _dbg("lock: called")
            _audit(a, source_ip)
            result = {"status": "ok", "action": "lock"}
            if debug: result["_debug"] = _debug_log
            return result

        # ── Do Not Disturb ───────────────────
        if a == "dnd_on":
            _dbg("dnd_on")
            _do_dnd(True)
            _audit(a, source_ip)
            result = {"status": "ok", "action": "dnd_on", "dnd": True}
            if debug: result["_debug"] = _debug_log
            return result

        if a == "dnd_off":
            _dbg("dnd_off")
            _do_dnd(False)
            _audit(a, source_ip)
            result = {"status": "ok", "action": "dnd_off", "dnd": False}
            if debug: result["_debug"] = _debug_log
            return result

        if a == "dnd_status":
            dnd = _get_dnd()
            _dbg(f"dnd_status: {dnd}")
            result = {"status": "ok", "action": "dnd_status", "dnd": dnd}
            if debug: result["_debug"] = _debug_log
            return result

        # ── Неизвестная команда ──────────────
        _dbg(f"UNKNOWN ACTION: {a!r}")
        _audit(a, source_ip, status="error", detail="unknown_action")
        result = {"status": "error", "action": a, "detail": f"Unknown action: '{a}'"}
        if debug: result["_debug"] = _debug_log
        return result

    except Exception as exc:
        _dbg(f"EXCEPTION: {exc}")
        _audit(a, source_ip, status="error", detail=str(exc))
        result = {"status": "error", "action": a, "detail": str(exc)}
        if debug: result["_debug"] = _debug_log
        return result


# Таблица всех зарегистрированных команд
REGISTERED_ACTIONS: list[str] = sorted(
    list(_VK.keys()) + list(_PC_CMDS.keys()) +
    ["sleep", "lock", "dnd_on", "dnd_off", "dnd_status", "volume_set"]
)
