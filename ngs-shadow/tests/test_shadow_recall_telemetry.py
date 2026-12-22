"""Exercise recall telemetry without a production vault or embedding service."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wrapper import Shadow


class RecallTelemetryTests(unittest.TestCase):
    def run_recall(self, fail):
        sql_title, ngs_title = "SQL fixture title", "NGS fixture title"
        query, error = "fixture query", "fixture backend error details"
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / "shadow-log.jsonl"
            shadow = Shadow(shadow_dir=tmp, sql_vault=tmp, log_path=log)
            shadow._cli = lambda *args: SimpleNamespace(
                returncode=0, stdout=json.dumps([{"id": 1, "title": sql_title}])
            )
            shadow._embed = lambda _text: [0.0]

            def ngs_recall(**_kwargs):
                if fail:
                    raise RuntimeError(error)
                return {
                    "hits": [
                        {"title": ngs_title, "body": "fixture body", "score": 0.9}
                    ],
                    "arms_complete": True,
                    "abstained": False,
                    "timed_out": False,
                }

            shadow._open_ngs = lambda: SimpleNamespace(recall=ngs_recall)
            result = shadow.recall(query)
            self.assertEqual(result["hits"][0]["id"], 1)
            self.assertEqual(result["hits"][0]["title"], sql_title)
            self.assertEqual(len(result["hits"][0]["body_hash"]), 64)
            self.assertEqual(result["source"], "sql-primary")
            for telemetry in (result["compare"], json.loads(log.read_text())):
                for phrase in (query, sql_title, ngs_title, error):
                    self.assertNotIn(phrase, json.dumps(telemetry))
                self.assertEqual(telemetry["sql_hit_count"], 1)
                self.assertIs(telemetry["ngs_ok"], not fail)
                if fail:
                    self.assertEqual(telemetry["ngs_err"], "RuntimeError")
                else:
                    self.assertEqual(telemetry["ngs_hit_count"], 1)
                    self.assertEqual(telemetry["title_overlap"], 0)

    def test_success_has_metrics_and_no_raw_text(self):
        self.run_recall(fail=False)

    def test_error_does_not_echo_exception_text(self):
        self.run_recall(fail=True)
