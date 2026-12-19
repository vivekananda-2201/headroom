"""Persistent SQLite (default) and PostgreSQL state store with atomic leasing."""

from contextlib import contextmanager
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator
import uuid

from .migrations import apply_platform_migrations
from .config import Config, NodeConfig
from .leases import (
    AcquireOutcome,
    Direction,
    FleetSnapshot,
    LeaseConflictError,
    LeaseNotFoundError,
    LeaseRecord,
    NoCapacityError,
    NodeBusyError,
    NodeNotFoundError,
    NodeStatusRecord,
    iso_utc,
    parse_iso,
    utc_now,
)

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS headroom_nodes (
        node_id              TEXT PRIMARY KEY,
        identity_hash        TEXT NOT NULL,
        verified_capacity    INTEGER NOT NULL DEFAULT 0,
        verified_fingerprint TEXT,
        qualified_at         TEXT,
        power_state          TEXT NOT NULL DEFAULT 'UNKNOWN',
        machine_type         TEXT,
        usable               BOOLEAN NOT NULL DEFAULT FALSE,
        ready                BOOLEAN NOT NULL DEFAULT FALSE,
        node_draining        BOOLEAN NOT NULL DEFAULT FALSE,
        draining             BOOLEAN NOT NULL DEFAULT FALSE,
        admin_draining       BOOLEAN NOT NULL DEFAULT FALSE,
        qualifying           BOOLEAN NOT NULL DEFAULT FALSE,
        boot_id              TEXT,
        release_tag          TEXT,
        worker_limit         INTEGER NOT NULL DEFAULT 0,
        idle_since           TEXT,
        cooldown_until       TEXT,
        boot_since           TEXT,
        retry_after          TEXT,
        armed                BOOLEAN NOT NULL DEFAULT TRUE,
        updated_at           TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS headroom_leases (
        lease_id           TEXT PRIMARY KEY,
        node_id            TEXT NOT NULL,
        direction          TEXT NOT NULL CHECK (direction IN ('inbound', 'outbound')),
        workload           TEXT NOT NULL,
        external_id        TEXT NOT NULL,
        state              TEXT NOT NULL CHECK (state IN ('provisional', 'active', 'released', 'expired')),
        active_ttl_seconds INTEGER NOT NULL,
        node_boot_id       TEXT,
        created_at         TEXT NOT NULL,
        activated_at       TEXT,
        expires_at         TEXT NOT NULL,
        released_at        TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_headroom_leases_live_ext
        ON headroom_leases (workload, external_id)
        WHERE state IN ('provisional', 'active')
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_leases_state_node
        ON headroom_leases (state, node_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_headroom_leases_expires
        ON headroom_leases (state, expires_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS headroom_kv (
        key        TEXT PRIMARY KEY,
        value_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)


def _fetch_dicts(cursor: Any) -> list[dict[str, Any]]:
    columns = [col[0] for col in (cursor.description or ())]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _fetch_one(cursor: Any) -> dict[str, Any] | None:
    columns = [col[0] for col in (cursor.description or ())]
    row = cursor.fetchone()
    return dict(zip(columns, row)) if row is not None else None


def _row_to_node(row: dict[str, Any]) -> NodeStatusRecord:
    return NodeStatusRecord(
        node_id=str(row["node_id"]),
        identity_hash=str(row["identity_hash"]),
        verified_capacity=int(row["verified_capacity"] or 0),
        verified_fingerprint=row.get("verified_fingerprint"),
        qualified_at=parse_iso(row.get("qualified_at")),
        power_state=str(row["power_state"]),
        machine_type=row.get("machine_type"),
        usable=bool(row["usable"]),
        ready=bool(row["ready"]),
        node_draining=bool(row["node_draining"]),
        draining=bool(row["draining"]),
        admin_draining=bool(row["admin_draining"]),
        qualifying=bool(row["qualifying"]),
        boot_id=row.get("boot_id"),
        release_tag=row.get("release_tag"),
        worker_limit=int(row["worker_limit"] or 0),
        idle_since=parse_iso(row.get("idle_since")),
        cooldown_until=parse_iso(row.get("cooldown_until")),
        boot_since=parse_iso(row.get("boot_since")),
        retry_after=parse_iso(row.get("retry_after")),
        armed=bool(row["armed"]),
        updated_at=parse_iso(row["updated_at"]) or utc_now(),
    )


def _row_to_lease(row: dict[str, Any]) -> LeaseRecord:
    return LeaseRecord(
        lease_id=str(row["lease_id"]),
        node_id=str(row["node_id"]),
        direction=row["direction"],
        workload=str(row["workload"]),
        external_id=str(row["external_id"]),
        state=row["state"],
        active_ttl_seconds=int(row["active_ttl_seconds"]),
        node_boot_id=row.get("node_boot_id"),
        created_at=parse_iso(row["created_at"]) or utc_now(),
        activated_at=parse_iso(row.get("activated_at")),
        expires_at=parse_iso(row["expires_at"]) or utc_now(),
        released_at=parse_iso(row.get("released_at")),
    )


class _Driver:
    """Thin DB-API dialect bridge for SQLite and PostgreSQL."""

    placeholder = "?"
    begin_sql = "BEGIN IMMEDIATE"
    supports_for_update = False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None: ...
    def try_leader_lock(self, lock_name: str) -> bool: ...
    def keepalive_leader(self, lock_name: str) -> bool: ...
    def release_leader_lock(self, lock_name: str) -> None: ...


class _SQLiteDriver(_Driver):
    placeholder = "?"
    begin_sql = "BEGIN IMMEDIATE"
    supports_for_update = False

    def __init__(self, path: str) -> None:
        self._path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
        self._lock_fh: Any = None
        self._leader_held = False

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        return self._conn.execute(sql, params)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self.release_leader_lock("")
        self._conn.close()

    def try_leader_lock(self, lock_name: str) -> bool:
        if self._path == ":memory:":
            self._leader_held = True
            return True
        lock_file = Path(f"{self._path}.{lock_name}.lock")
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_file.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._lock_fh = fh
        self._leader_held = True
        return True

    def keepalive_leader(self, lock_name: str) -> bool:
        if not self._leader_held:
            return False
        self._conn.execute("SELECT 1").fetchone()
        return True

    def release_leader_lock(self, lock_name: str) -> None:
        self._leader_held = False
        if self._lock_fh is not None:
            try:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_fh.close()
                self._lock_fh = None


class _PostgresDriver(_Driver):
    placeholder = "%s"
    begin_sql = "BEGIN"
    supports_for_update = True

    def __init__(self, dsn: str) -> None:
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError("psycopg is required for store.backend='postgres'; install headroom[postgres]") from exc
        self._psycopg = psycopg
        self._dsn = dsn
        self._conn = psycopg.connect(dsn, autocommit=True)
        self._leader_conn: Any = None
        self._held_lock_name: str | None = None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> Any:
        return self._conn.execute(sql, params)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self.release_leader_lock("")
        self._conn.close()

    def try_leader_lock(self, lock_name: str) -> bool:
        self._leader_conn = self._psycopg.connect(self._dsn, autocommit=True)
        row = self._leader_conn.execute(
            "SELECT pg_try_advisory_lock(hashtext(%s)) AS locked",
            (lock_name,),
        ).fetchone()
        locked = bool(row[0]) if row else False
        if not locked:
            self._leader_conn.close()
            self._leader_conn = None
            self._held_lock_name = None
        else:
            self._held_lock_name = lock_name
        return locked

    def keepalive_leader(self, lock_name: str) -> bool:
        if self._leader_conn is None:
            return False
        self._leader_conn.execute("SELECT 1").fetchone()
        return True

    def release_leader_lock(self, lock_name: str) -> None:
        name = lock_name or self._held_lock_name
        if self._leader_conn is not None:
            try:
                if name:
                    self._leader_conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (name,))
            except Exception:
                pass
            finally:
                self._leader_conn.close()
                self._leader_conn = None
                self._held_lock_name = None


class StateStore:
    """Thread-safe persistent orchestrator state store shared across HTTP API and controller."""

    def __init__(self, driver: _Driver, advisory_lock_name: str = "headroom-orchestrator") -> None:
        self._driver = driver
        self._lock_name = advisory_lock_name
        self._mutex = threading.RLock()

    def _q(self, sql: str) -> str:
        if self._driver.placeholder == "?":
            return sql
        return sql.replace("?", self._driver.placeholder)

    @contextmanager
    def _transaction(self, *, lock_nodes: bool = False) -> Iterator[_Driver]:
        with self._mutex:
            self._driver.execute(self._driver.begin_sql)
            try:
                if lock_nodes and self._driver.supports_for_update:
                    self._driver.execute("SELECT node_id FROM headroom_nodes ORDER BY node_id FOR UPDATE")
                yield self._driver
                self._driver.commit()
            except Exception:
                self._driver.rollback()
                raise

    def ensure_schema(
        self,
        *,
        slot_start: int = 770001,
        slot_count: int = 30,
    ) -> None:
        with self._transaction() as conn:
            for stmt in _SCHEMA_STATEMENTS:
                conn.execute(stmt)
            apply_platform_migrations(
                conn,
                placeholder=self._driver.placeholder,
                slot_start=slot_start,
                slot_count=slot_count,
            )

    def try_acquire_leader(self) -> bool:
        with self._mutex:
            return self._driver.try_leader_lock(self._lock_name)

    def keepalive_leader(self) -> bool:
        with self._mutex:
            return self._driver.keepalive_leader(self._lock_name)

    def release_leader(self) -> None:
        with self._mutex:
            self._driver.release_leader_lock(self._lock_name)

    def close(self) -> None:
        with self._mutex:
            self._driver.release_leader_lock(self._lock_name)
            self._driver.close()

    def _expire_provisional_in_tx(self, conn: _Driver, now_s: str) -> int:
        cur = conn.execute(
            self._q(
                """
                UPDATE headroom_leases
                SET state = 'expired', released_at = ?
                WHERE state = 'provisional' AND expires_at <= ?
                """
            ),
            (now_s, now_s),
        )
        return int(cur.rowcount or 0)

    def sync_config_nodes(self, nodes: tuple[NodeConfig, ...], now: datetime) -> None:
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            for node in nodes:
                id_hash = node.identity_hash()
                cur = conn.execute(
                    self._q("SELECT node_id, identity_hash, verified_fingerprint FROM headroom_nodes WHERE node_id = ?"),
                    (node.id,),
                )
                existing = _fetch_one(cur)
                if existing is None:
                    init_cap = node.verified_concurrency if (node.verified_concurrency and node.verified_fingerprint) else 0
                    init_fp = node.verified_fingerprint if init_cap else None
                    conn.execute(
                        self._q(
                            """
                            INSERT INTO headroom_nodes (
                                node_id, identity_hash, verified_capacity, verified_fingerprint,
                                power_state, usable, ready, node_draining, draining, admin_draining,
                                qualifying, armed, updated_at
                            ) VALUES (?, ?, ?, ?, 'UNKNOWN', FALSE, FALSE, FALSE, FALSE, FALSE, FALSE, TRUE, ?)
                            """
                        ),
                        (node.id, id_hash, init_cap, init_fp, now_s),
                    )
                elif existing["identity_hash"] != id_hash:
                    init_cap = node.verified_concurrency if (node.verified_concurrency and node.verified_fingerprint) else 0
                    init_fp = node.verified_fingerprint if init_cap else None
                    conn.execute(
                        self._q(
                            """
                            UPDATE headroom_nodes
                            SET identity_hash = ?,
                                verified_capacity = ?,
                                verified_fingerprint = ?,
                                qualified_at = NULL,
                                qualifying = FALSE,
                                updated_at = ?
                            WHERE node_id = ?
                            """
                        ),
                        (id_hash, init_cap, init_fp, now_s, node.id),
                    )
                else:
                    conn.execute(
                        self._q("UPDATE headroom_nodes SET qualifying = FALSE, updated_at = ? WHERE node_id = ?"),
                        (now_s, node.id),
                    )

    def get_node(self, node_id: str) -> NodeStatusRecord | None:
        with self._mutex:
            cur = self._driver.execute(self._q("SELECT * FROM headroom_nodes WHERE node_id = ?"), (node_id,))
            row = _fetch_one(cur)
            return _row_to_node(row) if row else None

    def list_nodes(self, node_order: tuple[str, ...]) -> list[NodeStatusRecord]:
        with self._mutex:
            cur = self._driver.execute("SELECT * FROM headroom_nodes")
            by_id = {row["node_id"]: _row_to_node(row) for row in _fetch_dicts(cur)}
            return [by_id[node_id] for node_id in node_order if node_id in by_id]

    def update_node_offline(
        self,
        node_id: str,
        power_state: str,
        machine_type: str | None,
        now: datetime,
    ) -> int:
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            cur = conn.execute(
                self._q(
                    """
                    UPDATE headroom_nodes
                    SET power_state = ?, machine_type = ?, usable = FALSE, ready = FALSE,
                        node_draining = FALSE, draining = FALSE, idle_since = NULL, updated_at = ?
                    WHERE node_id = ?
                    """
                ),
                (power_state, machine_type, now_s, node_id),
            )
            if not cur.rowcount:
                return 0
            # An offline/stopped VM cannot retain live calls across restarts.
            expired = conn.execute(
                self._q(
                    """
                    UPDATE headroom_leases
                    SET state = 'expired', released_at = ?
                    WHERE node_id = ? AND state IN ('provisional', 'active')
                    """
                ),
                (now_s, node_id),
            )
            return int(expired.rowcount or 0)

    def update_node_running(
        self,
        node_id: str,
        *,
        machine_type: str,
        health: dict[str, Any] | None,
        computed_fingerprint: str | None,
        now: datetime,
    ) -> tuple[NodeStatusRecord, int]:
        """Update node live runtime status; expire prior leases if boot_id changed."""
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            cur = conn.execute(self._q("SELECT * FROM headroom_nodes WHERE node_id = ?"), (node_id,))
            existing = _fetch_one(cur)
            if existing is None:
                raise NodeNotFoundError(f"Unknown node {node_id!r}")

            if health is None:
                conn.execute(
                    self._q(
                        """
                        UPDATE headroom_nodes
                        SET power_state = 'RUNNING', machine_type = ?, usable = FALSE, ready = FALSE, updated_at = ?
                        WHERE node_id = ?
                        """
                    ),
                    (machine_type, now_s, node_id),
                )
                row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_nodes WHERE node_id = ?"), (node_id,)))
                assert row is not None
                return _row_to_node(row), 0

            usable = bool(health.get("usable", False))
            ready = bool(health.get("ready", False))
            node_draining = bool(health.get("draining", False))
            boot_id = str(health["boot_id"]) if health.get("boot_id") else None
            release_tag = str(health["release"]) if health.get("release") else None
            worker_limit = int(health.get("worker_limit") or 0)

            invalidated_leases = 0
            old_boot_id = existing.get("boot_id")
            if boot_id and old_boot_id and boot_id != old_boot_id:
                exp = conn.execute(
                    self._q(
                        """
                        UPDATE headroom_leases
                        SET state = 'expired', released_at = ?
                        WHERE node_id = ?
                          AND state IN ('provisional', 'active')
                          AND (node_boot_id IS NULL OR node_boot_id != ?)
                        """
                    ),
                    (now_s, node_id, boot_id),
                )
                invalidated_leases = int(exp.rowcount or 0)

            verified_capacity = int(existing["verified_capacity"] or 0)
            verified_fp = existing.get("verified_fingerprint")
            qualified_at = existing.get("qualified_at")
            if usable and computed_fingerprint and verified_fp != computed_fingerprint:
                verified_capacity = 0

            clear_auto_drain = not bool(existing["admin_draining"]) and not bool(existing["qualifying"])
            new_draining = False if clear_auto_drain else bool(existing["draining"])

            conn.execute(
                self._q(
                    """
                    UPDATE headroom_nodes
                    SET power_state = 'RUNNING',
                        machine_type = ?,
                        usable = ?,
                        ready = ?,
                        node_draining = ?,
                        draining = ?,
                        boot_id = COALESCE(?, boot_id),
                        release_tag = COALESCE(?, release_tag),
                        worker_limit = ?,
                        verified_capacity = ?,
                        boot_since = CASE WHEN ? THEN NULL ELSE boot_since END,
                        updated_at = ?
                    WHERE node_id = ?
                    """
                ),
                (
                    machine_type,
                    usable,
                    ready,
                    node_draining,
                    new_draining,
                    boot_id,
                    release_tag,
                    worker_limit,
                    verified_capacity,
                    usable,
                    now_s,
                    node_id,
                ),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_nodes WHERE node_id = ?"), (node_id,)))
            assert row is not None
            return _row_to_node(row), invalidated_leases

    def set_node_timers(
        self,
        node_id: str,
        now: datetime,
        *,
        idle_since: datetime | None | object = ...,
        cooldown_until: datetime | None | object = ...,
        boot_since: datetime | None | object = ...,
        retry_after: datetime | None | object = ...,
        armed: bool | object = ...,
        power_state: str | object = ...,
        ready: bool | object = ...,
        node_draining: bool | object = ...,
    ) -> None:
        now_s = iso_utc(now)
        assert now_s is not None
        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [now_s]

        time_fields = {
            "idle_since": idle_since,
            "cooldown_until": cooldown_until,
            "boot_since": boot_since,
            "retry_after": retry_after,
        }
        for col, val in time_fields.items():
            if val is not ...:
                updates.append(f"{col} = ?")
                params.append(iso_utc(val))  # type: ignore[arg-type]

        scalar_fields = {
            "armed": armed,
            "power_state": power_state,
            "ready": ready,
            "node_draining": node_draining,
        }
        for col, val in scalar_fields.items():
            if val is not ...:
                updates.append(f"{col} = ?")
                params.append(val)

        params.append(node_id)
        with self._transaction(lock_nodes=True) as conn:
            conn.execute(self._q(f"UPDATE headroom_nodes SET {', '.join(updates)} WHERE node_id = ?"), tuple(params))

    def set_admin_drain(
        self,
        node_id: str,
        drain: bool,
        now: datetime,
        *,
        remote_draining: bool | None = None,
    ) -> NodeStatusRecord:
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            cur = conn.execute(self._q("SELECT * FROM headroom_nodes WHERE node_id = ?"), (node_id,))
            existing = _fetch_one(cur)
            if existing is None:
                raise NodeNotFoundError(f"Unknown node {node_id!r}")
            new_node_drain = bool(existing["node_draining"]) if remote_draining is None else bool(remote_draining)
            new_ready = False if drain else (False if new_node_drain else bool(existing["usable"]))
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_nodes
                    SET admin_draining = ?,
                        node_draining = ?,
                        ready = ?,
                        updated_at = ?
                    WHERE node_id = ?
                    """
                ),
                (drain, new_node_drain, new_ready, now_s, node_id),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_nodes WHERE node_id = ?"), (node_id,)))
            assert row is not None
            return _row_to_node(row)

    def begin_auto_drain_for_stop(self, node_id: str, now: datetime) -> bool:
        """Atomically lock node against new leases only if live_leases == 0 and not qualifying."""
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            self._expire_provisional_in_tx(conn, now_s)
            node_row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_nodes WHERE node_id = ?"), (node_id,)))
            if node_row is None or bool(node_row["qualifying"]) or str(node_row["power_state"]) != "RUNNING":
                return False
            count_row = _fetch_one(
                conn.execute(
                    self._q(
                        """
                        SELECT COUNT(*) AS cnt
                        FROM headroom_leases
                        WHERE node_id = ? AND state IN ('provisional', 'active')
                        """
                    ),
                    (node_id,),
                )
            )
            if int((count_row or {}).get("cnt") or 0) > 0:
                return False
            conn.execute(
                self._q("UPDATE headroom_nodes SET draining = TRUE, updated_at = ? WHERE node_id = ?"),
                (now_s, node_id),
            )
            return True

    def rollback_auto_drain(self, node_id: str, now: datetime, *, remote_draining: bool = False) -> None:
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_nodes
                    SET draining = FALSE,
                        node_draining = ?,
                        updated_at = ?
                    WHERE node_id = ?
                    """
                ),
                (remote_draining, now_s, node_id),
            )

    def mark_node_stopped(self, node_id: str, cooldown_until: datetime, now: datetime) -> None:
        now_s = iso_utc(now)
        cd_s = iso_utc(cooldown_until)
        assert now_s is not None and cd_s is not None
        with self._transaction(lock_nodes=True) as conn:
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_nodes
                    SET power_state = 'STOPPING',
                        usable = FALSE,
                        ready = FALSE,
                        draining = FALSE,
                        node_draining = FALSE,
                        idle_since = NULL,
                        cooldown_until = ?,
                        updated_at = ?
                    WHERE node_id = ?
                    """
                ),
                (cd_s, now_s, node_id),
            )

    def begin_qualification(self, node_id: str, now: datetime, *, remote_active_calls: int = 0) -> NodeStatusRecord:
        """Atomically exclude node from lease allocation before launching a qualification probe."""
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            self._expire_provisional_in_tx(conn, now_s)
            nodes = _fetch_dicts(conn.execute("SELECT * FROM headroom_nodes"))
            by_id = {str(r["node_id"]): r for r in nodes}
            target = by_id.get(node_id)
            if target is None:
                raise NodeNotFoundError(f"Unknown node {node_id!r}")
            if str(target["power_state"]) != "RUNNING" or not bool(target["usable"]):
                raise NodeBusyError(f"Node '{node_id}' is not running and usable for qualification")
            if any(bool(r["qualifying"]) for r in nodes):
                raise NodeBusyError("A qualification probe is already running on the fleet")
            count_row = _fetch_one(
                conn.execute(
                    self._q(
                        """
                        SELECT COUNT(*) AS cnt
                        FROM headroom_leases
                        WHERE node_id = ? AND state IN ('provisional', 'active')
                        """
                    ),
                    (node_id,),
                )
            )
            if int((count_row or {}).get("cnt") or 0) > 0 or remote_active_calls > 0:
                raise NodeBusyError(f"Node '{node_id}' cannot be qualified while live calls or leases are active")

            conn.execute(
                self._q("UPDATE headroom_nodes SET qualifying = TRUE, updated_at = ? WHERE node_id = ?"),
                (now_s, node_id),
            )
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_nodes WHERE node_id = ?"), (node_id,)))
            assert row is not None
            return _row_to_node(row)

    def finish_qualification(
        self,
        node_id: str,
        *,
        capacity: int | None,
        fingerprint: str | None,
        retry_after: datetime | None,
        now: datetime,
    ) -> None:
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            if capacity is not None and capacity > 0 and fingerprint:
                conn.execute(
                    self._q(
                        """
                        UPDATE headroom_nodes
                        SET qualifying = FALSE,
                            verified_capacity = ?,
                            verified_fingerprint = ?,
                            qualified_at = ?,
                            retry_after = NULL,
                            updated_at = ?
                        WHERE node_id = ?
                        """
                    ),
                    (int(capacity), fingerprint, now_s, now_s, node_id),
                )
            else:
                conn.execute(
                    self._q(
                        """
                        UPDATE headroom_nodes
                        SET qualifying = FALSE,
                            retry_after = ?,
                            updated_at = ?
                        WHERE node_id = ?
                        """
                    ),
                    (iso_utc(retry_after), now_s, node_id),
                )

    def acquire_lease(
        self,
        *,
        node_order: tuple[str, ...],
        direction: Direction,
        workload: str,
        external_id: str,
        active_ttl_seconds: int,
        provisional: bool,
        provisional_ttl_seconds: int,
        reserved_inbound_slots: int,
        retry_after_seconds: int,
        preferred_node_id: str | None = None,
        now: datetime | None = None,
    ) -> AcquireOutcome:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None

        with self._transaction(lock_nodes=True) as conn:
            self._expire_provisional_in_tx(conn, now_s)

            dup = _fetch_one(
                conn.execute(
                    self._q(
                        """
                        SELECT * FROM headroom_leases
                        WHERE workload = ? AND external_id = ? AND state IN ('provisional', 'active')
                        """
                    ),
                    (workload, external_id),
                )
            )
            if dup is not None:
                if dup["direction"] != direction:
                    raise LeaseConflictError(
                        f"external_id {external_id!r} for workload {workload!r} is already active under direction {dup['direction']!r}"
                    )
                node_rows = _fetch_dicts(conn.execute("SELECT * FROM headroom_nodes"))
                live_counts = self._live_counts_by_node(conn)
                sched = [n for n in self._ordered_schedulable(node_rows, node_order)]
                fleet_free = sum(max(0, int(n["verified_capacity"]) - live_counts.get(n["node_id"], 0)) for n in sched)
                return AcquireOutcome(
                    lease=_row_to_lease(dup),
                    created=False,
                    needs_urgent_wake=False,
                    fleet_free_after=fleet_free,
                    ready_nodes=len(sched),
                )

            node_rows = _fetch_dicts(conn.execute("SELECT * FROM headroom_nodes"))
            by_id = {str(r["node_id"]): r for r in node_rows}
            waking_node_id = self._next_sleeping_node_id(by_id, node_order)
            schedulable = self._ordered_schedulable(node_rows, node_order)
            live_counts = self._live_counts_by_node(conn)

            if not schedulable:
                raise NoCapacityError(
                    "No ready voice nodes currently available",
                    retry_after_seconds=retry_after_seconds,
                    waking_node_id=waking_node_id,
                )

            free_by_node = {
                str(n["node_id"]): max(0, int(n["verified_capacity"]) - live_counts.get(str(n["node_id"]), 0))
                for n in schedulable
            }
            fleet_free = sum(free_by_node.values())

            if fleet_free <= 0:
                raise NoCapacityError(
                    "All ready voice node slots are occupied",
                    retry_after_seconds=retry_after_seconds,
                    waking_node_id=waking_node_id,
                )

            if direction == "outbound" and (fleet_free - 1) < reserved_inbound_slots:
                raise NoCapacityError(
                    f"Outbound lease denied to preserve {reserved_inbound_slots} inbound headroom slot(s)",
                    retry_after_seconds=retry_after_seconds,
                    waking_node_id=waking_node_id,
                )

            chosen: dict[str, Any] | None = None
            if preferred_node_id:
                pref = by_id.get(preferred_node_id)
                if pref is not None and free_by_node.get(preferred_node_id, 0) > 0:
                    chosen = pref
            if chosen is None:
                chosen = next((n for n in schedulable if free_by_node[str(n["node_id"])] > 0), None)

            if chosen is None:
                raise NoCapacityError(
                    "No ready node has a free slot",
                    retry_after_seconds=retry_after_seconds,
                    waking_node_id=waking_node_id,
                )

            ttl = provisional_ttl_seconds if provisional else active_ttl_seconds
            state = "provisional" if provisional else "active"
            expires_at = current_time + timedelta(seconds=ttl)
            activated_at = None if provisional else current_time
            lease_id = f"ls_{uuid.uuid4().hex[:16]}"
            boot_id = chosen.get("boot_id")

            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_leases (
                        lease_id, node_id, direction, workload, external_id, state,
                        active_ttl_seconds, node_boot_id, created_at, activated_at, expires_at, released_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """
                ),
                (
                    lease_id,
                    chosen["node_id"],
                    direction,
                    workload,
                    external_id,
                    state,
                    active_ttl_seconds,
                    boot_id,
                    now_s,
                    iso_utc(activated_at),
                    iso_utc(expires_at),
                ),
            )
            conn.execute(
                self._q("UPDATE headroom_nodes SET idle_since = NULL, updated_at = ? WHERE node_id = ?"),
                (now_s, chosen["node_id"]),
            )
            inserted = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))
            assert inserted is not None

            fleet_free_after = fleet_free - 1
            needs_urgent = direction == "inbound" and fleet_free_after < reserved_inbound_slots
            return AcquireOutcome(
                lease=_row_to_lease(inserted),
                created=True,
                needs_urgent_wake=needs_urgent,
                fleet_free_after=fleet_free_after,
                ready_nodes=len(schedulable),
            )

    @staticmethod
    def _live_counts_by_node(conn: _Driver) -> dict[str, int]:
        rows = _fetch_dicts(
            conn.execute(
                """
                SELECT node_id, COUNT(*) AS cnt
                FROM headroom_leases
                WHERE state IN ('provisional', 'active')
                GROUP BY node_id
                """
            )
        )
        return {str(r["node_id"]): int(r["cnt"]) for r in rows}

    @staticmethod
    def _ordered_schedulable(node_rows: list[dict[str, Any]], node_order: tuple[str, ...]) -> list[dict[str, Any]]:
        by_id = {str(r["node_id"]): r for r in node_rows}
        ordered: list[dict[str, Any]] = []
        for nid in node_order:
            row = by_id.get(nid)
            if row is not None and _row_to_node(row).is_schedulable:
                ordered.append(row)
        return ordered

    @staticmethod
    def _next_sleeping_node_id(by_id: dict[str, dict[str, Any]], node_order: tuple[str, ...]) -> str | None:
        for nid in node_order:
            row = by_id.get(nid)
            if row is not None and str(row["power_state"]) in {"TERMINATED", "STARTING"}:
                return nid
        return None

    def get_lease(self, lease_id: str, now: datetime | None = None) -> LeaseRecord | None:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            self._expire_provisional_in_tx(conn, now_s)
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))
            return _row_to_lease(row) if row else None

    def activate_lease(self, lease_id: str, ttl_seconds: int | None = None, now: datetime | None = None) -> LeaseRecord:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            self._expire_provisional_in_tx(conn, now_s)
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))
            if row is None:
                raise LeaseNotFoundError(f"Lease {lease_id!r} not found")
            if row["state"] == "active":
                return _row_to_lease(row)
            if row["state"] != "provisional":
                raise LeaseConflictError(f"Cannot activate lease {lease_id!r} in state {row['state']!r}")

            ttl = int(ttl_seconds or row["active_ttl_seconds"])
            new_expires = iso_utc(current_time + timedelta(seconds=ttl))
            conn.execute(
                self._q(
                    """
                    UPDATE headroom_leases
                    SET state = 'active',
                        active_ttl_seconds = ?,
                        activated_at = ?,
                        expires_at = ?
                    WHERE lease_id = ?
                    """
                ),
                (ttl, now_s, new_expires, lease_id),
            )
            updated = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))
            assert updated is not None
            return _row_to_lease(updated)

    def heartbeat_lease(self, lease_id: str, ttl_seconds: int | None = None, now: datetime | None = None) -> LeaseRecord:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            self._expire_provisional_in_tx(conn, now_s)
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))
            if row is None:
                raise LeaseNotFoundError(f"Lease {lease_id!r} not found")
            if row["state"] != "active":
                raise LeaseConflictError(f"Heartbeat requires an active lease (current state: {row['state']!r})")

            ttl = int(ttl_seconds or row["active_ttl_seconds"])
            new_expires = iso_utc(current_time + timedelta(seconds=ttl))
            conn.execute(
                self._q("UPDATE headroom_leases SET expires_at = ? WHERE lease_id = ?"),
                (new_expires, lease_id),
            )
            updated = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))
            assert updated is not None
            return _row_to_lease(updated)

    def release_lease(self, lease_id: str, now: datetime | None = None) -> LeaseRecord:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            row = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))
            if row is None:
                raise LeaseNotFoundError(f"Lease {lease_id!r} not found")
            if row["state"] in ("released", "expired"):
                return _row_to_lease(row)
            conn.execute(
                self._q("UPDATE headroom_leases SET state = 'released', released_at = ? WHERE lease_id = ?"),
                (now_s, lease_id),
            )
            updated = _fetch_one(conn.execute(self._q("SELECT * FROM headroom_leases WHERE lease_id = ?"), (lease_id,)))
            assert updated is not None
            return _row_to_lease(updated)

    def list_leases(
        self,
        *,
        node_id: str | None = None,
        direction: str | None = None,
        workload: str | None = None,
        state_filter: str = "live",
        now: datetime | None = None,
    ) -> list[LeaseRecord]:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None
        with self._transaction() as conn:
            self._expire_provisional_in_tx(conn, now_s)
            clauses: list[str] = []
            params: list[Any] = []
            if state_filter == "live":
                clauses.append("state IN ('provisional', 'active')")
            elif state_filter != "all":
                clauses.append("state = ?")
                params.append(state_filter)
            if node_id:
                clauses.append("node_id = ?")
                params.append(node_id)
            if direction:
                clauses.append("direction = ?")
                params.append(direction)
            if workload:
                clauses.append("workload = ?")
                params.append(workload)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = _fetch_dicts(
                conn.execute(self._q(f"SELECT * FROM headroom_leases {where} ORDER BY created_at ASC"), tuple(params))
            )
            return [_row_to_lease(r) for r in rows]

    def expire_stale_provisional(self, now: datetime | None = None) -> int:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            return self._expire_provisional_in_tx(conn, now_s)

    def list_expired_active_leases(self, now: datetime | None = None) -> list[LeaseRecord]:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None
        with self._mutex:
            rows = _fetch_dicts(
                self._driver.execute(
                    self._q("SELECT * FROM headroom_leases WHERE state = 'active' AND expires_at <= ?"),
                    (now_s,),
                )
            )
            return [_row_to_lease(r) for r in rows]

    def expire_lease(self, lease_id: str, now: datetime) -> bool:
        now_s = iso_utc(now)
        assert now_s is not None
        with self._transaction(lock_nodes=True) as conn:
            cur = conn.execute(
                self._q(
                    """
                    UPDATE headroom_leases
                    SET state = 'expired', released_at = ?
                    WHERE lease_id = ? AND state IN ('provisional', 'active')
                    """
                ),
                (now_s, lease_id),
            )
            return bool(cur.rowcount)

    def extend_reconciled_lease(self, lease_id: str, extend_seconds: int, now: datetime) -> None:
        new_exp = iso_utc(now + timedelta(seconds=extend_seconds))
        assert new_exp is not None
        with self._transaction(lock_nodes=True) as conn:
            conn.execute(
                self._q("UPDATE headroom_leases SET expires_at = ? WHERE lease_id = ? AND state = 'active'"),
                (new_exp, lease_id),
            )

    def fleet_snapshot(
        self,
        node_order: tuple[str, ...],
        reserved_inbound_slots: int,
        now: datetime | None = None,
    ) -> FleetSnapshot:
        current_time = now or utc_now()
        now_s = iso_utc(current_time)
        assert now_s is not None
        with self._transaction() as conn:
            self._expire_provisional_in_tx(conn, now_s)
            node_rows = {str(r["node_id"]): _row_to_node(r) for r in _fetch_dicts(conn.execute("SELECT * FROM headroom_nodes"))}
            grouped = _fetch_dicts(
                conn.execute(
                    """
                    SELECT node_id, state, direction, COUNT(*) AS cnt
                    FROM headroom_leases
                    WHERE state IN ('provisional', 'active')
                    GROUP BY node_id, state, direction
                    """
                )
            )
            counts: dict[str, dict[tuple[str, str], int]] = {}
            for row in grouped:
                bucket = counts.setdefault(str(row["node_id"]), {})
                bucket[(str(row["state"]), str(row["direction"]))] = int(row["cnt"])

            node_views: list[dict[str, Any]] = []
            total_cap = 0
            ready_nodes = 0
            nodes_waking = 0
            act_in = act_out = prov_in = prov_out = 0
            schedulable_free = 0

            for nid in node_order:
                node = node_rows.get(nid)
                if node is None:
                    continue
                c = counts.get(nid, {})
                n_act_in = c.get(("active", "inbound"), 0)
                n_act_out = c.get(("active", "outbound"), 0)
                n_prov_in = c.get(("provisional", "inbound"), 0)
                n_prov_out = c.get(("provisional", "outbound"), 0)
                occupied = n_act_in + n_act_out + n_prov_in + n_prov_out

                act_in += n_act_in
                act_out += n_act_out
                prov_in += n_prov_in
                prov_out += n_prov_out

                if node.power_state == "STARTING":
                    nodes_waking += 1

                free_slots = max(0, node.verified_capacity - occupied) if node.is_schedulable else 0
                if node.is_schedulable:
                    ready_nodes += 1
                    total_cap += node.verified_capacity
                    schedulable_free += free_slots

                node_views.append(
                    {
                        "id": node.node_id,
                        "power_state": node.power_state,
                        "machine_type": node.machine_type,
                        "usable": node.usable,
                        "ready": node.ready,
                        "schedulable": node.is_schedulable,
                        "draining": node.draining,
                        "admin_draining": node.admin_draining,
                        "node_draining": node.node_draining,
                        "qualifying": node.qualifying,
                        "verified_capacity": node.verified_capacity,
                        "fingerprint": node.verified_fingerprint,
                        "boot_id": node.boot_id,
                        "release": node.release_tag,
                        "active_inbound": n_act_in,
                        "active_outbound": n_act_out,
                        "provisional_inbound": n_prov_in,
                        "provisional_outbound": n_prov_out,
                        "occupied_slots": occupied,
                        "free_slots": free_slots,
                        "idle_since": iso_utc(node.idle_since),
                        "cooldown_until": iso_utc(node.cooldown_until),
                        "retry_after": iso_utc(node.retry_after),
                    }
                )

            return FleetSnapshot(
                nodes=node_views,
                total_capacity=total_cap,
                ready_nodes=ready_nodes,
                active_inbound=act_in,
                active_outbound=act_out,
                provisional_inbound=prov_in,
                provisional_outbound=prov_out,
                available_inbound_headroom=schedulable_free,
                available_outbound_slots=max(0, schedulable_free - reserved_inbound_slots),
                nodes_waking=nodes_waking,
            )

    def set_kv(self, key: str, value: dict[str, Any], now: datetime) -> None:
        now_s = iso_utc(now)
        assert now_s is not None
        payload = json.dumps(value, sort_keys=True)
        with self._transaction() as conn:
            conn.execute(
                self._q(
                    """
                    INSERT INTO headroom_kv (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT (key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """
                ),
                (key, payload, now_s),
            )

    def get_kv(self, key: str) -> dict[str, Any] | None:
        with self._mutex:
            row = _fetch_one(self._driver.execute(self._q("SELECT value_json FROM headroom_kv WHERE key = ?"), (key,)))
            return json.loads(row["value_json"]) if row else None


def create_store(config: Config) -> StateStore:
    """Instantiate StateStore configured for SQLite (default) or PostgreSQL."""
    if config.store.backend == "sqlite":
        driver: _Driver = _SQLiteDriver(config.store.sqlite_path)
    elif config.store.backend == "postgres":
        dsn = os.getenv(config.store.postgres_dsn_env, "").strip()
        if not dsn:
            raise RuntimeError(f"Environment variable {config.store.postgres_dsn_env!r} must be set for postgres backend")
        driver = _PostgresDriver(dsn)
    else:
        raise ValueError(f"Unsupported store backend: {config.store.backend!r}")
    return StateStore(driver, advisory_lock_name=config.store.advisory_lock_name)
