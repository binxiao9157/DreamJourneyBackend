from __future__ import annotations

import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from threading import Lock
from typing import Any, List, Optional
from uuid import uuid4

_DSN_ENV = "TEST_LIVE_RECOVERY_DSN"
_ORIGINAL_UOW_ENV = "TEST_ORIGINAL_UOW_PATH"
_WARNING_FRAGMENT = "there is already a transaction in progress"


def _load_module_from_file(module_name: str, path: Path) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load module {module_name} from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _load_uow_symbols():
    try:
        from app.db.pool import ConnectionPoolExhausted, PsycopgConnectionPool
        from app.db.uow import DatabaseUnitOfWork, UnitOfWorkMetrics
    except ModuleNotFoundError:
        base_dir = Path(__file__).resolve().parent
        if "app" not in sys.modules:
            app_pkg = types.ModuleType("app")
            app_pkg.__path__ = [str(base_dir)]
            sys.modules["app"] = app_pkg
        if "app.db" not in sys.modules:
            db_pkg = types.ModuleType("app.db")
            db_pkg.__path__ = [str(base_dir)]
            sys.modules["app.db"] = db_pkg
        pool_mod = _load_module_from_file("app.db.pool", base_dir / "pool.py")
        uow_mod = _load_module_from_file("app.db.uow", base_dir / "uow.py")
        ConnectionPoolExhausted = pool_mod.ConnectionPoolExhausted
        PsycopgConnectionPool = pool_mod.PsycopgConnectionPool
        DatabaseUnitOfWork = uow_mod.DatabaseUnitOfWork
        UnitOfWorkMetrics = uow_mod.UnitOfWorkMetrics
    return (
        ConnectionPoolExhausted,
        PsycopgConnectionPool,
        DatabaseUnitOfWork,
        UnitOfWorkMetrics,
    )


def _format_diagnostic(diag: Any) -> str:
    severity = getattr(diag, "severity", None)
    message = getattr(diag, "message_primary", None) or str(diag)
    return f"{severity}: {message}" if severity else message


def _load_optional_original_uow(path_str: str):
    path = Path(path_str).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"{_ORIGINAL_UOW_ENV} does not exist: {path}")
    module = _load_module_from_file("_uow_warning_baseline_original", path)
    return module.DatabaseUnitOfWork


class _InstrumentedPoolAdapter:
    """Thin psycopg_pool adapter recording notices and pre-putconn tx status."""

    def __init__(
        self,
        dsn: str,
        *,
        psycopg_pool_cls: Any,
        pool_timeout_exc: type[BaseException],
        exhausted_exc: type[BaseException],
        autocommit: bool = False,
        min_size: int = 1,
        max_size: int = 1,
        timeout: float = 2.0,
    ) -> None:
        self._lock = Lock()
        self._pool_timeout_exc = pool_timeout_exc
        self._exhausted_exc = exhausted_exc
        self.notices: List[str] = []
        self.returned_statuses: List[Any] = []
        self.last_checkout_pid: Optional[int] = None

        def _configure(conn: Any) -> None:
            conn.add_notice_handler(self._record_notice)

        self._pool = psycopg_pool_cls(
            conninfo=dsn,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
            open=True,
            check=psycopg_pool_cls.check_connection,
            configure=_configure,
            kwargs={"autocommit": autocommit},
            name="uow-warning-pg-test",
        )

    def _record_notice(self, diag: Any) -> None:
        formatted = _format_diagnostic(diag)
        with self._lock:
            self.notices.append(formatted)

    def clear_notices(self) -> None:
        with self._lock:
            self.notices.clear()

    def snapshot_notices(self) -> List[str]:
        with self._lock:
            return list(self.notices)

    def getconn(self, *, timeout: Optional[float] = None):
        try:
            conn = self._pool.getconn(timeout=timeout)
        except Exception as exc:
            if isinstance(exc, self._pool_timeout_exc):
                raise self._exhausted_exc("database connection pool exhausted") from exc
            raise
        self.last_checkout_pid = getattr(getattr(conn, "info", None), "backend_pid", None)
        return conn

    def putconn(self, connection: Any) -> None:
        status = getattr(getattr(connection, "info", None), "transaction_status", None)
        with self._lock:
            self.returned_statuses.append(status)
        self._pool.putconn(connection)

    def close(self) -> None:
        self._pool.close()


class _SingleConnNoCheckPool:
    """Deliberately bypasses check_connection to simulate a dirty checkout."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.returned: List[Any] = []
        self.returned_statuses: List[Any] = []

    def getconn(self, *, timeout: Optional[float] = None):
        _ = timeout
        return self.connection

    def putconn(self, connection: Any) -> None:
        self.returned.append(connection)
        self.returned_statuses.append(
            getattr(getattr(connection, "info", None), "transaction_status", None)
        )


class LivePostgresUnitOfWorkWarningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        dsn = os.environ.get(_DSN_ENV, "").strip()
        if not dsn:
            raise unittest.SkipTest(f"{_DSN_ENV} is not set")
        try:
            import psycopg
            from psycopg.pq import TransactionStatus
            from psycopg_pool import ConnectionPool, PoolTimeout
        except ImportError as exc:
            raise unittest.SkipTest(f"psycopg/psycopg_pool not installed: {exc}") from exc

        (
            exhausted_exc,
            psycopg_pool_cls,
            uow_cls,
            metrics_cls,
        ) = _load_uow_symbols()

        cls.dsn = dsn
        cls.psycopg = psycopg
        cls.TransactionStatus = TransactionStatus
        cls.ConnectionPool = ConnectionPool
        cls.PoolTimeout = PoolTimeout
        cls.ConnectionPoolExhausted = exhausted_exc
        cls.PsycopgConnectionPool = psycopg_pool_cls
        cls.DatabaseUnitOfWork = uow_cls
        cls.UnitOfWorkMetrics = metrics_cls
        cls.table_name = f"tmp_uow_warn_{uuid4().hex}"

        cls.observer = psycopg.connect(dsn, autocommit=True)
        with cls.observer.cursor() as cur:
            cur.execute(
                f"CREATE TABLE {cls.table_name} ("
                "id TEXT PRIMARY KEY, "
                "payload TEXT NOT NULL)"
            )

    @classmethod
    def tearDownClass(cls) -> None:
        observer = getattr(cls, "observer", None)
        if observer is not None:
            try:
                with observer.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS {cls.table_name}")
            finally:
                observer.close()

    def setUp(self) -> None:
        with self.observer.cursor() as cur:
            cur.execute(f"TRUNCATE TABLE {self.table_name}")

    def _new_pool(
        self,
        *,
        autocommit: bool = False,
        min_size: int = 1,
        max_size: int = 1,
        timeout: float = 2.0,
    ) -> _InstrumentedPoolAdapter:
        pool = _InstrumentedPoolAdapter(
            self.dsn,
            psycopg_pool_cls=self.ConnectionPool,
            pool_timeout_exc=self.PoolTimeout,
            exhausted_exc=self.ConnectionPoolExhausted,
            autocommit=autocommit,
            min_size=min_size,
            max_size=max_size,
            timeout=timeout,
        )
        self.addCleanup(pool.close)
        return pool

    def _insert_row(self, conn: Any, row_id: str, payload: str = "value") -> None:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {self.table_name} (id, payload) VALUES (%s, %s)",
                (row_id, payload),
            )

    def _observer_fetch(self, row_id: str) -> Optional[str]:
        with self.observer.cursor() as cur:
            cur.execute(
                f"SELECT payload FROM {self.table_name} WHERE id = %s",
                (row_id,),
            )
            row = cur.fetchone()
        return row[0] if row is not None else None

    def test_baseline_explicit_begin_emits_already_in_transaction_warning(self) -> None:
        original_path = os.environ.get(_ORIGINAL_UOW_ENV, "").strip()
        if original_path:
            original_uow_cls = _load_optional_original_uow(original_path)
            pool = self._new_pool(autocommit=False, min_size=1, max_size=1)
            pool.clear_notices()
            metrics = self.UnitOfWorkMetrics()
            with original_uow_cls(
                pool,
                metrics,
                correlation_id="baseline-corr",
                command_id="baseline-cmd",
            ) as uow:
                self.assertEqual(
                    uow.connection.info.transaction_status,
                    self.TransactionStatus.INTRANS,
                )
            notices = pool.snapshot_notices()
        else:
            notices = []
            conn = self.psycopg.connect(self.dsn, autocommit=False)
            self.addCleanup(conn.close)
            conn.add_notice_handler(lambda diag: notices.append(_format_diagnostic(diag)))
            with conn.cursor() as cur:
                cur.execute("BEGIN")
            self.assertEqual(
                conn.info.transaction_status,
                self.TransactionStatus.INTRANS,
            )
            conn.rollback()
            self.assertEqual(
                conn.info.transaction_status,
                self.TransactionStatus.IDLE,
            )

        self.assertTrue(
            any(_WARNING_FRAGMENT in msg.lower() for msg in notices),
            f"expected baseline warning containing {_WARNING_FRAGMENT!r}, got {notices!r}",
        )

    def test_autocommit_off_and_on_zero_notices_commit_rollback_and_nested_savepoint(
        self,
    ) -> None:
        for autocommit in (False, True):
            with self.subTest(autocommit=autocommit):
                pool = self._new_pool(autocommit=autocommit, min_size=1, max_size=1)
                metrics = self.UnitOfWorkMetrics()

                # 1. Commit visible from second connection; zero notices; IDLE on return.
                commit_id = f"commit-{autocommit}"
                pool.clear_notices()
                with self.DatabaseUnitOfWork(
                    pool,
                    metrics,
                    correlation_id=f"corr-commit-{autocommit}",
                    command_id=f"cmd-commit-{autocommit}",
                ) as uow:
                    self.assertEqual(
                        uow.connection.info.transaction_status,
                        self.TransactionStatus.INTRANS,
                    )
                    self._insert_row(uow.connection, commit_id, "committed")
                    self.assertIsNone(self._observer_fetch(commit_id))

                self.assertTrue(uow.committed)
                self.assertEqual(pool.snapshot_notices(), [])
                self.assertEqual(self._observer_fetch(commit_id), "committed")
                self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

                # 2. Nested savepoint success does NOT commit before root UoW exits,
                #    and root rollbackOnly rolls back the nested write.
                nested_rb_id = f"nested-rb-{autocommit}"
                pool.clear_notices()
                with self.DatabaseUnitOfWork(
                    pool,
                    metrics,
                    correlation_id=f"corr-nested-rb-{autocommit}",
                    command_id=f"cmd-nested-rb-{autocommit}",
                ) as uow:
                    self.assertEqual(
                        uow.connection.info.transaction_status,
                        self.TransactionStatus.INTRANS,
                    )
                    with uow.connection.transaction():
                        self._insert_row(uow.connection, nested_rb_id, "inner")
                    self.assertIsNone(self._observer_fetch(nested_rb_id))
                    uow.mark_rollback("rollbackAfterNestedSavepoint")

                self.assertFalse(uow.committed)
                self.assertEqual(pool.snapshot_notices(), [])
                self.assertIsNone(self._observer_fetch(nested_rb_id))
                self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

                # 3. Caught nested savepoint error rolls back only inner write;
                #    outer write commits cleanly on UoW exit.
                outer_id = f"outer-{autocommit}"
                inner_fail_id = f"inner-fail-{autocommit}"
                pool.clear_notices()
                with self.DatabaseUnitOfWork(
                    pool,
                    metrics,
                    correlation_id=f"corr-nested-err-{autocommit}",
                    command_id=f"cmd-nested-err-{autocommit}",
                ) as uow:
                    self._insert_row(uow.connection, outer_id, "outer")
                    try:
                        with uow.connection.transaction():
                            self._insert_row(uow.connection, inner_fail_id, "inner-fail")
                            raise RuntimeError("inner failure")
                    except RuntimeError:
                        pass
                    self.assertIsNone(self._observer_fetch(outer_id))

                self.assertTrue(uow.committed)
                self.assertEqual(pool.snapshot_notices(), [])
                self.assertEqual(self._observer_fetch(outer_id), "outer")
                self.assertIsNone(self._observer_fetch(inner_fail_id))
                self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

                # 4. Unhandled exception rolls back and leaves connection IDLE.
                err_id = f"err-{autocommit}"
                pool.clear_notices()
                with self.assertRaisesRegex(RuntimeError, "boom"):
                    with self.DatabaseUnitOfWork(
                        pool,
                        metrics,
                        correlation_id=f"corr-err-{autocommit}",
                        command_id=f"cmd-err-{autocommit}",
                    ) as uow:
                        self._insert_row(uow.connection, err_id, "boom")
                        raise RuntimeError("boom")

                self.assertFalse(uow.committed)
                self.assertEqual(pool.snapshot_notices(), [])
                self.assertIsNone(self._observer_fetch(err_id))
                self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

                self.assertEqual(
                    metrics.snapshot(),
                    {
                        "schemaVersion": 1,
                        "active": 0,
                        "checkouts": 4,
                        "committed": 2,
                        "rolledBack": 2,
                        "failed": 1,
                        "poolExhausted": 0,
                        "connectionReturnFailures": 0,
                    },
                )

    def test_connection_reuse_stays_idle_across_sql_error_and_zero_notices(self) -> None:
        pool = self._new_pool(autocommit=False, min_size=1, max_size=1)
        metrics = self.UnitOfWorkMetrics()
        pids: List[Optional[int]] = []

        # Checkout 1: commit
        pool.clear_notices()
        with self.DatabaseUnitOfWork(
            pool,
            metrics,
            correlation_id="reuse-1",
            command_id="reuse-1",
        ) as uow:
            pids.append(uow.connection.info.backend_pid)
            self._insert_row(uow.connection, "reuse-1", "ok")
        self.assertEqual(pool.snapshot_notices(), [])
        self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

        # Checkout 2: exception rollback
        pool.clear_notices()
        with self.assertRaisesRegex(RuntimeError, "abort-2"):
            with self.DatabaseUnitOfWork(
                pool,
                metrics,
                correlation_id="reuse-2",
                command_id="reuse-2",
            ) as uow:
                pids.append(uow.connection.info.backend_pid)
                self._insert_row(uow.connection, "reuse-2", "nope")
                raise RuntimeError("abort-2")
        self.assertEqual(pool.snapshot_notices(), [])
        self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

        # Checkout 3: rollbackOnly
        pool.clear_notices()
        with self.DatabaseUnitOfWork(
            pool,
            metrics,
            correlation_id="reuse-3",
            command_id="reuse-3",
        ) as uow:
            pids.append(uow.connection.info.backend_pid)
            self._insert_row(uow.connection, "reuse-3", "rb-only")
            uow.mark_rollback("syntheticRollbackOnly")
        self.assertEqual(pool.snapshot_notices(), [])
        self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

        # Checkout 4: real SQL error (aborted PG transaction)
        pool.clear_notices()
        with self.assertRaises(self.psycopg.errors.DivisionByZero):
            with self.DatabaseUnitOfWork(
                pool,
                metrics,
                correlation_id="reuse-4",
                command_id="reuse-4",
            ) as uow:
                pids.append(uow.connection.info.backend_pid)
                self._insert_row(uow.connection, "reuse-4", "sql-error")
                with uow.connection.cursor() as cur:
                    cur.execute("SELECT 1 / 0")
        self.assertEqual(pool.snapshot_notices(), [])
        self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

        # Checkout 5: commit on same reused backend
        pool.clear_notices()
        with self.DatabaseUnitOfWork(
            pool,
            metrics,
            correlation_id="reuse-5",
            command_id="reuse-5",
        ) as uow:
            pids.append(uow.connection.info.backend_pid)
            self._insert_row(uow.connection, "reuse-5", "recovered")
        self.assertEqual(pool.snapshot_notices(), [])
        self.assertEqual(pool.returned_statuses[-1], self.TransactionStatus.IDLE)

        self.assertEqual(len(set(pids)), 1, f"expected single reused backend pid, got {pids!r}")
        self.assertEqual(self._observer_fetch("reuse-1"), "ok")
        self.assertIsNone(self._observer_fetch("reuse-2"))
        self.assertIsNone(self._observer_fetch("reuse-3"))
        self.assertIsNone(self._observer_fetch("reuse-4"))
        self.assertEqual(self._observer_fetch("reuse-5"), "recovered")
        self.assertEqual(
            metrics.snapshot(),
            {
                "schemaVersion": 1,
                "active": 0,
                "checkouts": 5,
                "committed": 2,
                "rolledBack": 3,
                "failed": 2,
                "poolExhausted": 0,
                "connectionReturnFailures": 0,
            },
        )

    def test_dirty_connection_with_existing_tx_fails_closed_without_commit(self) -> None:
        conn = self.psycopg.connect(self.dsn, autocommit=False)
        self.addCleanup(conn.close)
        self._insert_row(conn, "dirty-preexisting", "must-not-commit")
        self.assertEqual(
            conn.info.transaction_status,
            self.TransactionStatus.INTRANS,
        )

        pool = _SingleConnNoCheckPool(conn)
        metrics = self.UnitOfWorkMetrics()
        uow = self.DatabaseUnitOfWork(
            pool,
            metrics,
            correlation_id="corr-dirty",
            command_id="cmd-dirty",
        )

        with self.assertRaisesRegex(RuntimeError, "not idle"):
            with uow:
                self.fail("must not enter UoW when checkout already has a transaction")

        self.assertFalse(uow.committed)
        self.assertIsNone(uow.connection)
        self.assertEqual(pool.returned, [conn])
        self.assertEqual(pool.returned_statuses, [self.TransactionStatus.IDLE])
        self.assertIsNone(self._observer_fetch("dirty-preexisting"))
        self.assertEqual(
            metrics.snapshot(),
            {
                "schemaVersion": 1,
                "active": 0,
                "checkouts": 1,
                "committed": 0,
                "rolledBack": 1,
                "failed": 1,
                "poolExhausted": 0,
                "connectionReturnFailures": 0,
            },
        )

    def test_pool_exhaustion_and_psycopg_connection_pool_integration(self) -> None:
        pool = self.PsycopgConnectionPool(
            self.dsn,
            min_size=1,
            max_size=1,
            timeout_seconds=0.2,
        )
        pool.open(wait=True)
        self.addCleanup(pool.close)
        metrics = self.UnitOfWorkMetrics()

        with self.DatabaseUnitOfWork(
            pool,
            metrics,
            correlation_id="pool-outer",
            command_id="pool-outer",
        ) as outer_uow:
            notices: List[str] = []
            outer_uow.connection.add_notice_handler(
                lambda diag: notices.append(_format_diagnostic(diag))
            )
            self.assertEqual(
                outer_uow.connection.info.transaction_status,
                self.TransactionStatus.INTRANS,
            )
            with self.assertRaises(self.ConnectionPoolExhausted):
                with self.DatabaseUnitOfWork(
                    pool,
                    metrics,
                    correlation_id="pool-exhausted",
                    command_id="pool-exhausted",
                    checkout_timeout_seconds=0.2,
                ):
                    self.fail("must not run when pool is exhausted")

            self.assertEqual(metrics.snapshot()["poolExhausted"], 1)
            self.assertEqual(metrics.snapshot()["active"], 1)
            self._insert_row(outer_uow.connection, "pool-ok", "committed")
            self.assertEqual(notices, [])

        self.assertTrue(outer_uow.committed)
        self.assertEqual(self._observer_fetch("pool-ok"), "committed")
        self.assertEqual(
            metrics.snapshot(),
            {
                "schemaVersion": 1,
                "active": 0,
                "checkouts": 1,
                "committed": 1,
                "rolledBack": 0,
                "failed": 0,
                "poolExhausted": 1,
                "connectionReturnFailures": 0,
            },
        )


if __name__ == "__main__":
    unittest.main()
