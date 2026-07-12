"""
control/agent_queue.py
======================
Очередь команд для Windows Agent (YQRemote V2).

Схема работы:
  1. POST /action (frontend) → handle_action() → добавляет в очередь
  2. Agent делает GET /api/agent/poll → получает следующую команду
  3. Agent выполняет команду в Session 1
  4. Agent делает POST /api/agent/result → помечает как выполненную
  5. POST /action возвращает результат (с ожиданием до RESULT_TIMEOUT сек)

Если агент не подключён — dispatcher возвращает fallback (старый метод).
"""

import asyncio
import uuid
from datetime import datetime, timedelta
from typing import Any

# ──────────────────────────────────────────────
# СОСТОЯНИЕ АГЕНТА
# ──────────────────────────────────────────────

class AgentState:
    """Синглтон — состояние Windows Agent."""

    def __init__(self):
        self.connected:   bool          = False
        self.last_seen:   datetime|None = None
        self.version:     str           = "?"
        self.session_id:  int           = -1
        self.pid:         int           = -1
        # Очередь команд: list of dict
        self._queue:      list[dict]    = []
        # Ожидающие результаты: id → asyncio.Future
        self._pending:    dict[str, asyncio.Future] = {}

    # ── Регистрация ──

    def register(self, version: str, session_id: int, pid: int) -> None:
        self.connected  = True
        self.last_seen  = datetime.now()
        self.version    = version
        self.session_id = session_id
        self.pid        = pid

    def heartbeat(self) -> None:
        self.last_seen = datetime.now()
        self.connected = True

    def is_alive(self, timeout_sec: int = 10) -> bool:
        """Агент жив если poll был не более timeout_sec секунд назад."""
        if not self.connected or not self.last_seen:
            return False
        return (datetime.now() - self.last_seen).total_seconds() < timeout_sec

    # ── Очередь команд ──

    def enqueue(self, action: str) -> str:
        """Добавить команду в очередь. Возвращает id команды."""
        cmd_id = str(uuid.uuid4())
        self._queue.append({
            "id":       cmd_id,
            "action":   action,
            "queued_at": datetime.now().isoformat(timespec="milliseconds"),
        })
        return cmd_id

    def dequeue(self) -> dict | None:
        """Получить следующую команду из очереди (FIFO). None если пусто."""
        self.heartbeat()
        if self._queue:
            return self._queue.pop(0)
        return None

    def register_waiter(self, cmd_id: str) -> asyncio.Future:
        """Зарегистрировать Future для ожидания результата команды."""
        loop   = asyncio.get_event_loop()
        future = loop.create_future()
        self._pending[cmd_id] = future
        return future

    def resolve(self, cmd_id: str, result: dict) -> bool:
        """Отметить команду как выполненную — разбудить ожидающего."""
        future = self._pending.pop(cmd_id, None)
        if future and not future.done():
            future.set_result(result)
            return True
        return False

    def cleanup(self) -> None:
        """Удалить устаревшие pending futures (агент не ответил)."""
        stale = [k for k, f in self._pending.items() if f.done()]
        for k in stale:
            self._pending.pop(k, None)

    def status_dict(self) -> dict:
        return {
            "connected":  self.is_alive(),
            "last_seen":  self.last_seen.isoformat(timespec="seconds") if self.last_seen else None,
            "version":    self.version,
            "session_id": self.session_id,
            "pid":        self.pid,
            "queue_len":  len(self._queue),
        }


# Глобальный синглтон
agent_state = AgentState()


# ──────────────────────────────────────────────
# КОНСТАНТЫ
# ──────────────────────────────────────────────

# Сколько секунд ждать результата от агента
# (если агент не ответит — fallback на dispatcher)
RESULT_TIMEOUT = 3.0
