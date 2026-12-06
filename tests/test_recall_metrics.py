"""Recall hit-rate metrics: event log + report. No network, temp dir only."""
import json
import os
import tempfile
import unittest

from nougen_shards import recall_metrics as rm

T0 = 1_795_900_000.0  # fixed epoch


class RecallMetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["NOUGEN_METRICS_DIR"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("NOUGEN_METRICS_DIR", None)
        self.tmp.cleanup()

    def _recall(self, t, shards, tier="node", partial=False):
        rm.record_recall({"query": "secret prompt text", "tier": tier, "partial": partial, "elapsed_ms": 400,
                          "shards": [{"id": i, "db": d} for i, d in shards]}, now=t)

    def test_hit_needs_a_worked_mark_on_a_returned_shard_within_24h(self):
        self._recall(T0, [(10, 2), (11, 3)])          # hit: 11@3 marked worked 1 h later
        self._recall(T0 + 60, [(20, 1)])              # miss: marked not-worked
        self._recall(T0 + 120, [(30, 4)])             # miss: worked, but 2 days later
        self._recall(T0 + 180, [])                    # nothing found
        rm.record_mark(11, 3, True, now=T0 + 3600)
        rm.record_mark(20, 1, False, now=T0 + 3600)
        rm.record_mark(30, 4, True, now=T0 + 2 * 86400)
        rm.record_mark(10, 9, True, now=T0 + 10)      # same id, other db: not a hit
        r = rm.report(days=7, now=T0 + 3 * 86400)
        t = r["total"]
        self.assertEqual((t["recalls"], t["found"], t["hits"]), (4, 3, 1))
        self.assertEqual(t["hit_rate"], 0.25)
        self.assertEqual(t["found_rate"], 0.75)

    def test_degraded_tiers_are_counted(self):
        self._recall(T0, [(1, 1)], tier="keyword", partial=True)
        self._recall(T0 + 1, [], tier="none")
        self._recall(T0 + 2, [(2, 2)], tier="node")
        self.assertEqual(rm.report(days=1, now=T0 + 10)["total"]["degraded"], 2)

    def test_query_text_is_never_stored(self):
        self._recall(T0, [(1, 1)])
        raw = open(os.path.join(self.tmp.name, "recall.jsonl")).read()
        self.assertNotIn("secret prompt", raw)
        self.assertEqual(json.loads(raw)["qlen"], len("secret prompt text"))

    def test_short_messages_and_bad_input_are_skipped_silently(self):
        rm.record_recall({"reason": "message too short", "shards": []}, now=T0)
        rm.record_recall("not a dict", now=T0)
        rm.record_mark("x", None, True, now=T0)
        self.assertEqual(rm.report(days=1, now=T0 + 1)["total"]["recalls"], 0)

    def test_empty_queries_are_not_recalls(self):
        rm.record_recall({"query": "", "tier": "none", "shards": []}, now=T0)
        rm.record_recall({"query": "   ", "tier": "full", "shards": []}, now=T0)
        self.assertEqual(rm.report(days=1, now=T0 + 1)["total"]["recalls"], 0)

    def test_empty_log_reports_none_rates(self):
        r = rm.report(days=7, now=T0)
        self.assertIsNone(r["total"]["hit_rate"])
        self.assertIn("TOTAL", rm.format_report(r))

    def test_day_buckets_follow_eastern_daylight_saving(self):
        # 2026-07-01 23:30 EDT = 2026-07-02 03:30 UTC: must land on Jul 1, not Jul 2.
        summer = 1782963000.0
        self._recall(summer, [(1, 1)])
        r = rm.report(days=2, now=summer + 60)
        self.assertEqual([d["day"] for d in r["days"]], ["2026-07-01"])
        # 2026-12-01 23:30 EST = 2026-12-02 04:30 UTC: Dec 1.
        winter = 1796185800.0
        self._recall(winter, [(2, 2)])
        r = rm.report(days=1, now=winter + 60)
        self.assertEqual([d["day"] for d in r["days"]], ["2026-12-01"])

    def test_unwritable_dir_never_raises(self):
        os.environ["NOUGEN_METRICS_DIR"] = "/dev/null/nope"
        self._recall(T0, [(1, 1)])
        rm.record_mark(1, 1, True, now=T0)


if __name__ == "__main__":
    unittest.main()
