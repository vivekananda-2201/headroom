"""In-memory ring-buffer logging handler with non-blocking SSE fan-out."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
import logging
import threading
from typing import Any


class LogRingBufferHandler(logging.Handler):
    """Captures formatted log records into a bounded deque and broadcasts to SSE queues.

    Slow subscribers never block voice calls: when a subscriber queue is full, its oldest
    buffered event is dropped before inserting the newest entry.
    """

    def __init__(self, *, maxlen: int = 2500, subscriber_queue_size: int = 256) -> None:
        super().__init__()
        self._buffer: deque[dict[str, Any]] = deque(maxlen=max(100, maxlen))
        self._seq = 0
        self._lock = threading.Lock()
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()
        self._sub_queue_size = max(16, subscriber_queue_size)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = record.getMessage()
            if record.exc_info:
                formatter = self.formatter or logging.Formatter()
                msg = f"{msg}\n{formatter.formatException(record.exc_info)}"
            ts = datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat()
            with self._lock:
                self._seq += 1
                entry = {
                    "seq": self._seq,
                    "ts": ts,
                    "level": record.levelname,
                    "logger": record.name,
                    "message": msg[:4000],
                }
                self._buffer.append(entry)
                subs = list(self._subscribers)
            for loop, queue in subs:
                if loop.is_closed():
                    continue
                loop.call_soon_threadsafe(self._push_drop_oldest, queue, entry)
        except Exception:
            self.handleError(record)

    @staticmethod
    def _push_drop_oldest(queue: asyncio.Queue[dict[str, Any]], entry: dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(entry)
        except asyncio.QueueFull:
            pass

    @staticmethod
    def matches(entry: dict[str, Any], *, level: str = "", search: str = "") -> bool:
        lvl = level.strip().upper()
        if lvl and lvl != "ALL":
            order = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "WARN": 30, "ERROR": 40, "CRITICAL": 50}
            want = order.get(lvl, 0)
            got = order.get(str(entry.get("level") or "").upper(), 0)
            if got < want:
                return False
        needle = search.strip().lower()
        if needle:
            hay = f"{entry.get('logger', '')} {entry.get('message', '')}".lower()
            if needle not in hay:
                return False
        return True

    def history(self, *, limit: int = 300, level: str = "", search: str = "") -> list[dict[str, Any]]:
        clamped = max(1, min(2000, int(limit or 300)))
        with self._lock:
            items = list(self._buffer)
        filtered = [e for e in items if self.matches(e, level=level, search=search)]
        return filtered[-clamped:]

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._sub_queue_size)
        with self._lock:
            self._subscribers.add((loop, queue))
        return loop, queue

    def unsubscribe(self, token: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]) -> None:
        with self._lock:
            self._subscribers.discard(token)
