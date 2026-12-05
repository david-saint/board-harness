"""Server-Sent Events bus backed by SQLite with Last-Event-ID replay and resync."""
from __future__ import annotations

import asyncio
import contextlib
import json
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from board_harness.core.db import Database
from board_harness.core.models import utc_now_iso
from board_harness.core.scrubber import TokenScrubber


def _scrub_value(value: Any, scrubber: TokenScrubber | None) -> Any:
    if scrubber is None:
        return value
    if isinstance(value, str):
        return scrubber.scrub(value)
    if isinstance(value, dict):
        return {k: _scrub_value(v, scrubber) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_value(item, scrubber) for item in value]
    return value


@dataclass(frozen=True)
class SSEEvent:
    id: int
    event_type: str
    payload_json: str
    created_at: str

    def format_frame(self) -> str:
        return f"id: {self.id}\nevent: {self.event_type}\ndata: {self.payload_json}\n\n"


class SSEBus:
    """Thread-safe SSE event bus with SQLite replay window and live async subscribers."""

    DEFAULT_REPLAY_LIMIT: int = 1000

    def __init__(
        self,
        db: Database,
        *,
        replay_limit: int | None = None,
        scrubber: TokenScrubber | None = None,
        heartbeat_interval_s: float = 15.0,
    ) -> None:
        self.db = db
        self.replay_limit = (
            self.DEFAULT_REPLAY_LIMIT if replay_limit is None else max(1, int(replay_limit))
        )
        self._scrubber = scrubber
        self.heartbeat_interval_s = heartbeat_interval_s
        self._lock = threading.RLock()
        self._closed = False
        self._subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[SSEEvent | None]]] = []

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def close(self) -> None:
        """Close all active SSE subscriber streams cleanly (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, None)

    def set_scrubber(self, scrubber: TokenScrubber | None) -> None:
        with self._lock:
            self._scrubber = scrubber

    def last_event_id(self) -> int:
        row = self.db.query_one("SELECT COALESCE(MAX(id), 0) AS max_id FROM sse_events")
        return int(row["max_id"]) if row is not None else 0

    def publish(self, event_type: str, payload: dict[str, Any] | BaseModel) -> SSEEvent:
        raw_obj: Any = payload.model_dump(mode="json") if isinstance(payload, BaseModel) else payload
        with self._lock:
            cleaned = _scrub_value(raw_obj, self._scrubber)
            payload_json = json.dumps(cleaned, separators=(",", ":"), ensure_ascii=False)
            now = utc_now_iso()
            with self.db.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO sse_events (event_type, payload_json, created_at) VALUES (?, ?, ?)",
                    (event_type, payload_json, now),
                )
                event_id = int(cur.lastrowid)  # type: ignore[arg-type]
                cutoff = event_id - self.replay_limit
                if cutoff > 0:
                    conn.execute("DELETE FROM sse_events WHERE id <= ?", (cutoff,))

            event = SSEEvent(
                id=event_id,
                event_type=event_type,
                payload_json=payload_json,
                created_at=now,
            )
            dead: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[SSEEvent | None]]] = []
            for loop, queue in list(self._subscribers):
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, event)
                except RuntimeError:
                    dead.append((loop, queue))
            for item in dead:
                if item in self._subscribers:
                    self._subscribers.remove(item)
            return event

    def _plan_replay(self, last_event_id_raw: str | None) -> tuple[bool, list[SSEEvent], int]:
        """Compute replay events and initial high-water mark under lock.

        Returns ``(resync_required, replay_events, high_water_id)``.
        """
        bounds = self.db.query_one(
            "SELECT MIN(id) AS min_id, MAX(id) AS max_id FROM sse_events"
        )
        newest = int(bounds["max_id"]) if bounds is not None and bounds["max_id"] is not None else 0
        oldest = int(bounds["min_id"]) if bounds is not None and bounds["min_id"] is not None else 0

        if last_event_id_raw is None or last_event_id_raw == "":
            return False, [], newest

        raw = last_event_id_raw.strip()
        if not raw.isdigit():
            return True, [], newest

        last_id = int(raw)
        if last_id > newest:
            return True, [], newest

        if last_id == newest:
            return False, [], newest

        # Client needs events starting at (last_id + 1).
        if oldest > 0 and (last_id + 1) < oldest:
            return True, [], newest

        rows = self.db.query_all(
            "SELECT id, event_type, payload_json, created_at FROM sse_events "
            "WHERE id > ? ORDER BY id ASC",
            (last_id,),
        )
        events = [
            SSEEvent(
                id=int(r["id"]),
                event_type=str(r["event_type"]),
                payload_json=str(r["payload_json"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]
        high_water = events[-1].id if events else newest
        return False, events, high_water

    async def subscribe(
        self,
        last_event_id: str | None = None,
    ) -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[SSEEvent | None] = asyncio.Queue()
        subscriber = (loop, queue)

        with self._lock:
            if self._closed:
                return
            self._subscribers.append(subscriber)
            resync_required, replay_events, high_water = self._plan_replay(last_event_id)

        try:
            if resync_required:
                payload = json.dumps(
                    {"reason": "last_event_id_out_of_range", "last_event_id": last_event_id},
                    separators=(",", ":"),
                )
                yield f"event: resync_required\ndata: {payload}\n\n"
            else:
                for ev in replay_events:
                    yield ev.format_frame()

            while True:
                try:
                    next_ev: SSEEvent | None = await asyncio.wait_for(
                        queue.get(), timeout=self.heartbeat_interval_s
                    )
                except TimeoutError:
                    if self.is_closed:
                        break
                    yield ": ping\n\n"
                    continue
                if next_ev is None:
                    break
                if next_ev.id <= high_water:
                    continue
                high_water = next_ev.id
                yield next_ev.format_frame()
        finally:
            with self._lock:
                if subscriber in self._subscribers:
                    self._subscribers.remove(subscriber)
