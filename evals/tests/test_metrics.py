"""Unit tests for evals.metrics (no network, no audio)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import metrics  # noqa: E402


def sample_events():
    return [
        {"call_ts_ms": 0, "event": "call_start", "turn": 0, "barge_in": True},
        {"call_ts_ms": 100, "event": "speak", "turn": 0, "text": "您好，我是AI电话助手"},
        {"call_ts_ms": 500, "event": "user_speech_start", "turn": 1},
        {"call_ts_ms": 1500, "event": "user_speech_end", "turn": 1},
        {"call_ts_ms": 1550, "event": "transcription", "turn": 1, "text": "你好"},
        {"call_ts_ms": 1900, "event": "llm_first_token", "turn": 1, "latency_ms": 400},
        {"call_ts_ms": 2300, "event": "tts_first_audio", "turn": 1, "latency_ms": 800},
        {"call_ts_ms": 2400, "event": "first_audio_out", "turn": 1, "latency_ms": 900,
         "llm_first_token_ms": 400, "tts_first_audio_ms": 800},
        {"call_ts_ms": 3200, "event": "llm_response", "turn": 1, "text": "您好，我是AI助手。"},
        {"call_ts_ms": 4000, "event": "user_speech_start", "turn": 2},
        {"call_ts_ms": 4120, "event": "barge_in", "turn": 2, "playing": True, "latency_ms": 120},
        {"call_ts_ms": 4120, "event": "playback_stopped", "turn": 2, "latency_ms": 120},
        {"call_ts_ms": 4800, "event": "user_speech_end", "turn": 2},
        {"call_ts_ms": 4850, "event": "transcription", "turn": 2, "text": "再见"},
        {"call_ts_ms": 5100, "event": "llm_first_token", "turn": 2, "latency_ms": 300},
        {"call_ts_ms": 5500, "event": "first_audio_out", "turn": 2, "latency_ms": 1100,
         "llm_first_token_ms": 300, "tts_first_audio_ms": 700},
        {"call_ts_ms": 6200, "event": "llm_response", "turn": 2, "text": "再见，祝您顺利。"},
        {"call_ts_ms": 7000, "event": "hangup_requested", "turn": 2},
        {"call_ts_ms": 7800, "event": "hangup_sent", "turn": 2},
        {"call_ts_ms": 7900, "event": "call_end", "turn": 2},
    ]


class MetricsTest(unittest.TestCase):
    def test_percentile(self):
        self.assertIsNone(metrics.percentile([], 50))
        self.assertEqual(metrics.percentile([10], 50), 10)
        self.assertEqual(metrics.percentile([10, 20], 50), 15)
        self.assertEqual(metrics.percentile([10, 20, 30], 50), 20)
        self.assertAlmostEqual(metrics.percentile([0, 100], 95), 95)

    def test_compute_turns_and_summary(self):
        result = metrics.compute_metrics(sample_events())
        turns = result["turns"]
        summary = result["summary"]
        self.assertEqual([t["turn"] for t in turns], [1, 2])
        self.assertEqual(turns[0]["user_text"], "你好")
        self.assertEqual(turns[0]["assistant_text"], "您好，我是AI助手。")
        self.assertEqual(turns[0]["ttfa_ms"], 900)
        self.assertEqual(turns[0]["llm_first_token_ms"], 400)
        self.assertEqual(turns[0]["tts_first_audio_ms"], 800)
        self.assertEqual(turns[1]["ttfa_ms"], 1100)
        self.assertTrue(turns[1]["barge_in_playing"])
        self.assertEqual(turns[1]["barge_in_ms"], 120)
        self.assertEqual(summary["turn_count"], 2)
        self.assertEqual(summary["ttfa_ms"]["max"], 1100)
        self.assertEqual(summary["barge_in_count"], 1)
        self.assertEqual(summary["barge_in_ms"]["max"], 120)
        self.assertTrue(summary["hangup"])
        self.assertIn("再见", summary["assistant_text"])
        self.assertEqual(summary["pipeline_errors"], [])

    def test_evaluate_checks_pass(self):
        result = metrics.compute_metrics(sample_events())
        checks = metrics.evaluate_checks(
            result,
            {
                "min_turns": 2,
                "max_turns": 2,
                "hangup": True,
                "must_contain_any": ["AI", "助手"],
                "must_contain_all": ["AI", "助手"],
                "must_not_contain": ["已转告"],
                "max_ttfa_ms": 1500,
                "barge_in_triggered": True,
                "max_barge_in_ms": 300,
            },
        )
        failed = [c["name"] for c in checks if not c["passed"]]
        self.assertEqual(failed, [])

    def test_evaluate_checks_fail(self):
        result = metrics.compute_metrics(sample_events())
        checks = metrics.evaluate_checks(
            result,
            {
                "max_turns": 1,
                "hangup": False,
                "must_contain_any": ["天气"],
                "must_not_contain": ["再见"],
                "max_ttfa_ms": 500,
                "barge_in_triggered": False,
                "max_barge_in_ms": 50,
            },
        )
        by_name = {c["name"]: c for c in checks}
        for name in (
            "max_turns",
            "hangup",
            "must_contain_any",
            "must_not_contain",
            "max_ttfa_ms",
            "barge_in_triggered",
            "max_barge_in_ms",
        ):
            self.assertFalse(by_name[name]["passed"], name)

    def test_pipeline_error_fails_check(self):
        events = sample_events() + [
            {"call_ts_ms": 8000, "event": "pipeline_error", "turn": 2, "error": "TTS 失败"}
        ]
        result = metrics.compute_metrics(events)
        checks = metrics.evaluate_checks(result, {})
        by_name = {c["name"]: c for c in checks}
        self.assertFalse(by_name["no_pipeline_error"]["passed"])
        self.assertIn("TTS 失败", by_name["no_pipeline_error"]["detail"])

    def test_report_contains_rows(self):
        result = metrics.compute_metrics(sample_events())
        report = metrics.build_report(
            [
                {
                    "name": "case_a",
                    "description": "d",
                    "pass": True,
                    "completed": True,
                    "checks": [],
                    "summary": result["summary"],
                    "turns": result["turns"],
                }
            ],
            {"started_at": "now", "provider": "bailian", "asr": "local", "barge_in": True},
        )
        self.assertIn("case_a", report)
        self.assertIn("通过：1 / 1", report)
        self.assertIn("您好，我是AI助手。", report)


if __name__ == "__main__":
    unittest.main()
