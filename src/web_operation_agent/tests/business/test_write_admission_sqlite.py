"""Tests for SQLiteWriteRateLimit persistence across restarts, rolling windows, and actor isolation."""
from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from web_operation_agent.business.write_admission import (
    SQLiteWriteRateLimit,
    WriteAdmission,
    WriteRateLimited,
)


def _ctx(tenant: str, actor: str, workspace: str = "default"):
    return SimpleNamespace(
        principal=SimpleNamespace(tenant_id=tenant, workspace_id=workspace, actor_id=actor)
    )


class SQLiteWriteRateLimitTests(unittest.TestCase):
    def test_persists_across_restarts_and_expires_after_window(self):
        now = [1_700_000_000.0]
        clock = lambda: now[0]
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "write-rate.sqlite3"
            limiter1 = SQLiteWriteRateLimit(2, path=db_path, window_s=60, clock=clock)
            admission1 = WriteAdmission(rate=limiter1)

            alice = _ctx("t1", "alice")
            bob = _ctx("t1", "bob")
            admission1.admit(alice)
            admission1.record(alice)
            now[0] += 10.0
            admission1.admit(alice)
            admission1.record(alice)

            # Simulate process restart with brand new SQLiteWriteRateLimit instance
            limiter2 = SQLiteWriteRateLimit(2, path=db_path, window_s=60, clock=clock)
            admission2 = WriteAdmission(rate=limiter2)

            with self.assertRaises(WriteRateLimited):
                admission2.admit(alice)

            # Other actor is unaffected
            admission2.admit(bob)
            admission2.record(bob)

            # First write expires after 60s
            now[0] += 51.0
            admission2.admit(alice)
            admission2.record(alice)
            with self.assertRaises(WriteRateLimited):
                admission2.admit(alice)

            # Confirm WAL journal mode
            con = sqlite3.connect(db_path)
            try:
                mode = con.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")
            finally:
                con.close()

    def test_concurrent_records_are_thread_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "concurrent.sqlite3"
            limiter = SQLiteWriteRateLimit(100, path=db_path, window_s=3600)
            actor = _ctx("t1", "worker")
            errors: list[BaseException] = []

            def worker():
                try:
                    for _ in range(10):
                        limiter.admit(actor)
                        limiter.record(actor)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)

            self.assertEqual(errors, [])
            # Reload with limit=40 -> must now be at capacity
            reloaded = SQLiteWriteRateLimit(40, path=db_path, window_s=3600)
            with self.assertRaises(WriteRateLimited):
                reloaded.admit(actor)


if __name__ == "__main__":
    unittest.main()
