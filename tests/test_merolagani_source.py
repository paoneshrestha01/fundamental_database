import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import merolagani_quarterlies as reports


class VerifiedSourceTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript(
            "CREATE TABLE stocks(symbol, name);"
            "CREATE TABLE fundamentals(symbol, fiscal_year, quarter, announcementDate);"
        )
        self.conn.executemany("INSERT INTO stocks VALUES (?,?)",
                              [(s, n) for s, n, *_ in reports.VERIFIED_SOURCE_NOTICES.values()])
        self.conn.executemany("INSERT INTO fundamentals VALUES (?,'083/084','q1',NULL)",
                              [(s,) for s, *_ in reports.VERIFIED_SOURCE_NOTICES.values()])
        self.records = {
            key: {"announcementDetail": f"{n} has published its financial statement for the 1st quarter of the fiscal year 2083/84",
                  "announcementDateAD": date + "T00:00:00"}
            for key, (_, n, _, _, date) in reports.VERIFIED_SOURCE_NOTICES.items()
        }

    def status(self, apply):
        return {r["symbol"]: r["status"]
                for r in reports.replay_verified_sources(self.conn, self.records, apply)}

    def test_read_only_preview_apply_and_replay(self):
        self.assertEqual(set(self.status(False).values()), {"would_fill"})
        self.assertEqual(sum(v is not None for v in reports.snapshot(self.conn).values()), 0)
        self.assertEqual(set(self.status(True).values()), {"filled"})
        self.assertEqual(set(self.status(True).values()), {"already_confirmed"})

    def test_conflict_duplicate_missing_and_changed_source_are_skipped(self):
        self.conn.execute("UPDATE fundamentals SET announcementDate='2026-11-15' WHERE symbol='JSLBB'")
        self.conn.execute("INSERT INTO fundamentals VALUES ('DORDI','2083/84','q1',NULL)")
        self.conn.execute("DELETE FROM fundamentals WHERE symbol='IGI'")
        self.records["68449"]["announcementDetail"] += " (revised)"
        self.assertEqual(self.status(True), {"JSLBB": "existing_conflict",
                         "DORDI": "ambiguous_database_period", "IGI": "missing_database_row",
                         "CHDC": "source_mismatch"})
        self.assertEqual(reports.snapshot(self.conn)["JSLBB", "083/084", "q1"], "2026-11-15")

    def test_full_reconciliation_uses_source_before_ai(self):
        self.conn.execute("UPDATE fundamentals SET announcementDate='2026-11-15' WHERE symbol='JSLBB'")
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"ISSUER_AI": "1"}), \
                patch.object(reports, "infer_batches") as infer:
            reports.reconcile(self.conn, self.records, reports.snapshot(self.conn), Path(folder))
            infer.assert_not_called()
            self.assertIn("source_symbol", (Path(folder) / "merolagani_quarterly_announcements.csv").read_text())
            self.assertIn("verified_date_conflict", (Path(folder) / "merolagani_date_audit.csv").read_text())
        self.assertEqual(reports.snapshot(self.conn)["JSLBB", "083/084", "q1"], "2026-11-15")
        self.assertEqual(reports.snapshot(self.conn)["CHDC", "083/084", "q1"], "2026-11-16")


if __name__ == "__main__":
    unittest.main()
