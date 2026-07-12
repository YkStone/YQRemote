"""
control/config.py
=================
Менеджер конфигурации YQRemote V2.

Хранит все настройки в config.json рядом с pin.json.
Обратно совместим: PIN по-прежнему читается из pin.json,
config.json добавляет поверх — features, pc_name, session_ttl и т.д.

Структура config.json:
{
  "features": {
    "lock":          true,
    "volume":        true,
    "media":         true,
    "shutdown":      true,
    "apps":          true
  },
  "session_ttl_hours": 8,
  "pc_name": "MyPC"         # дублируется из pin.json для удобства
}

Изменение PIN остаётся в pin.json (совместимость с существующим кодом).
"""

import json
import os
import socket
from pathlib import Path
from typing import Any

# ──────────────────────────────────────────────
# ПУТИ
# ──────────────────────────────────────────────
_BASE_DIR   = Path(__file__).parent.parent
_CONFIG_FILE = _BASE_DIR / "config.json"
_PIN_FILE    = _BASE_DIR / "pin.json"

# ──────────────────────────────────────────────
# ДЕФОЛТНАЯ КОНФИГУРАЦИЯ
# ──────────────────────────────────────────────
_DEFAULT_CONFIG: dict[str, Any] = {
    "features": {
        "lock":     True,
        "volume":   True,
        "media":    True,
        "shutdown": False,
        "apps":     True,
    },
    "session_ttl_hours": 8,
    "pc_name": "",
}

# Маппинг: action → group
ACTION_FEATURE_MAP: dict[str, str] = {
    "lock":        "lock",
    "volume_up":   "volume",
    "volume_down": "volume",
    "mute":        "volume",
    "unmute":      "volume",
    "play_pause":  "media",
    "next":        "media",
    "prev":        "media",
    "shutdown":    "shutdown",
    "reboot":      "shutdown",
    "hibernate":   "shutdown",
    "sleep":       "shutdown",
    "dnd_on":      "media",
    "dnd_off":     "media",
    "dnd_status":  "media",
}


# ══════════════════════════════════════════════
# ЧТЕНИЕ / ЗАПИСЬ
# ══════════════════════════════════════════════

def _read_raw() -> dict[str, Any]:
    """Читает config.json, возвращает dict (без merge с дефолтами)."""
    if not _CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_raw(data: dict[str, Any]) -> None:
    _CONFIG_FILE.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _merge(base: dict, override: dict) -> dict:
    """Рекурсивный merge: override поверх base."""
    result = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _merge(result[k], v)
        else:
            result[k] = v
    return result


def load_config() -> dict[str, Any]:
    """Полная конфигурация с дефолтами."""
    raw = _read_raw()
    cfg = _merge(_DEFAULT_CONFIG, raw)

    # pc_name: приоритет config.json > pin.json > hostname
    if not cfg.get("pc_name"):
        try:
            pin_data = json.loads(_PIN_FILE.read_text(encoding="utf-8"))
            cfg["pc_name"] = pin_data.get("pc_name", "") or os.environ.get(
                "COMPUTERNAME", socket.gethostname()
            )
        except Exception:
            cfg["pc_name"] = os.environ.get("COMPUTERNAME", socket.gethostname())

    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    """Сохраняет конфигурацию (только изменённые поля поверх существующих)."""
    existing = _read_raw()
    merged   = _merge(existing, cfg)
    _write_raw(merged)


# ══════════════════════════════════════════════
# ПУБЛИЧНЫЙ API
# ══════════════════════════════════════════════

def get_features() -> dict[str, bool]:
    """Возвращает dict {feature_name: enabled}."""
    return dict(load_config().get("features", _DEFAULT_CONFIG["features"]))


def is_feature_enabled(feature: str) -> bool:
    """Проверить, включена ли функция."""
    return get_features().get(feature, True)


def is_action_allowed(action: str) -> bool:
    """Проверить, разрешено ли действие (по маппингу action→feature)."""
    feature = ACTION_FEATURE_MAP.get(action.lower())
    if feature is None:
        return True   # неизвестные действия не блокируем
    return is_feature_enabled(feature)


def set_feature(feature: str, enabled: bool) -> None:
    """Включить / выключить функцию."""
    valid = set(_DEFAULT_CONFIG["features"].keys())
    if feature not in valid:
        raise ValueError(f"Unknown feature: {feature!r}. Valid: {sorted(valid)}")
    save_config({"features": {feature: enabled}})


def get_pc_name() -> str:
    return load_config().get("pc_name", "") or os.environ.get(
        "COMPUTERNAME", socket.gethostname()
    )


def set_pc_name(name: str) -> None:
    name = name.strip()[:32]
    save_config({"pc_name": name})
    # Синхронизируем в pin.json тоже (обратная совместимость)
    try:
        data: dict = {}
        if _PIN_FILE.exists():
            data = json.loads(_PIN_FILE.read_text(encoding="utf-8"))
        data["pc_name"] = name
        _PIN_FILE.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


def get_public_settings() -> dict[str, Any]:
    """
    Возвращает настройки для фронтенда.
    Никогда не включает PIN-хэш.
    """
    cfg = load_config()
    return {
        "features":          cfg.get("features", _DEFAULT_CONFIG["features"]),
        "session_ttl_hours": cfg.get("session_ttl_hours", 8),
        "pc_name":           cfg.get("pc_name", ""),
    }
