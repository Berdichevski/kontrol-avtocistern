from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from tanker_watch.second_stage_report import SecondStageReportStore


@contextmanager
def locked_connection():
    raise sqlite3.OperationalError("database is locked")
    yield  # pragma: no cover


class SecondStageReportLockingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = SecondStageReportStore(Path(self.temporary.name) / "report.sqlite3")

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_periodic_prune_skips_lock_without_raising(self) -> None:
        with patch.object(self.store, "_connect", locked_connection):
            self.assertFalse(self.store.prune())

    def test_record_skips_lock_without_stopping_detector(self) -> None:
        frame = np.zeros((32, 64, 3), dtype=np.uint8)
        with patch.object(self.store, "_connect", locked_connection):
            report_id = self.store.record(
                frame,
                label="tank truck",
                first_confidence=0.75,
                box=(0, 0, 64, 32),
                accepted=True,
                positive_similarity=0.8,
                negative_similarity=0.2,
                margin=0.6,
            )
        self.assertIsNone(report_id)

    def test_dashboard_reads_do_not_run_retention_deletes(self) -> None:
        with patch.object(
            self.store,
            "_prune_connection",
            side_effect=AssertionError("read path attempted a DELETE"),
        ):
            self.assertEqual(self.store.recent(), [])
            self.assertIsNone(self.store.image(123))


if __name__ == "__main__":
    unittest.main()
