"""CN Daily 的合成场次、时序隔离、校正状态及本地应用契约。"""

import copy
import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

APP = Path(__file__).resolve().parents[1] / "examples/local_app"
sys.path.insert(0, str(APP))
import app
import data_source
import engine
from cn_daily import state
from cn_daily.curves import HOUR, TIERS, restore_order
from cn_daily.daily import adjust, forecast
from cn_daily.history import WARMUP, History
from cn_daily.inputs import Unavailable, panel_at

NOW = 99999 * HOUR


def synthetic(index, *, step=3, duration=120):
    # 故意把编号倒排。校正历史必须始终依照赛程处理。
    start = (index + 1) * 144 * HOUR
    end = start + duration * HOUR
    tiers = {}
    for tier, multiplier in zip(TIERS, (14, 11, 9, 7)):

        def score(h):
            return multiplier * (h * (1900 + index) + 3 * h**2 + 150)

        rows = [dict(time=start + h * HOUR, ep=score(h)) for h in range(1, duration, step)]
        tiers[str(tier)] = dict(
            points=rows, label=dict(time=end + 1000, ep=score(duration), isFinal=True)
        )
    return dict(
        event_id=8000 - index,
        server="cn",
        era="voice500_1500",
        event_type="story",
        start_at=start,
        end_at=end,
        tiers=tiers,
    )


def seed(source="hhwx", step=3):
    data = History(source)
    for index in range(WARMUP):
        data.append(synthetic(index, step=step), NOW)
    return data


def make_panel(history, event, left):
    panel = panel_at(event, event["end_at"] - left * HOUR, history.events)
    return dict(panel, source=history.source)


class DailyTests(unittest.TestCase):
    def setUp(self):
        self.history = seed()
        self.event = synthetic(WARMUP)
        self.issue = self.event["end_at"] - 24 * HOUR

    def test_synthetic_daily_forecast(self):
        data = forecast(self.history, self.event, self.issue)
        self.assertEqual(data["display"], [4213969, 2740861, 2269700, 1924934])
        self.assertEqual(data["sampled_at"], [self.issue - 2 * HOUR] * 4)
        self.assertEqual(data["raw"], data["ordered"])
        self.assertEqual(
            list(map(math.ceil, data["baseline"])), [4213969, 2750861, 2279700, 1924934]
        )

    def test_three_reports_and_single_quote_boundaries(self):
        for delta, status in (
            (-6 * HOUR - 1, "outside_window"),
            (-6 * HOUR, "three_reports"),
            (0, "three_reports"),
            (6 * HOUR, "three_reports"),
            (6 * HOUR + 1, "outside_window"),
        ):
            with self.subTest(delta=delta):
                data = forecast(self.history, self.event, self.issue + delta)
                self.assertEqual(data["status"], status)
                if status == "outside_window":
                    self.assertEqual(data["ordered"], data["baseline"])
                self.assertEqual(data["display"], list(map(math.ceil, data["ordered"])))
                self.assertEqual(data["ordered"], sorted(data["ordered"], reverse=True))
                self.assertTrue(all(v >= x for v, x in zip(data["ordered"], data["observed"])))
                self.assertEqual(data["ordered"][3], data["baseline"][3])

    def test_adjustment_caps_room_missing_event_and_order(self):
        observed = [300000, 200000, 100000, 50000]
        old = [500000, 300000, 290000, 130000]
        current = [500000, 400000, 210000, 120000]
        self.assertEqual(
            adjust([old, old, current], observed, False), [500000, 390000, 215000, 120000]
        )
        self.assertEqual(
            adjust([old, old, current], observed, True), [500000, 390000, 210000, 120000]
        )
        self.assertEqual(
            adjust([old, old, current], [300000, 399980, 209990, 50000], False),
            [500000, 399998, 210001, 120000],
        )
        self.assertEqual(restore_order([400, 240, 260, 200]), [400, 260, 260, 200])
        self.assertTrue(
            forecast(self.history, synthetic(WARMUP + 1), self.issue + 144 * HOUR)["history_gap"]
        )

    def test_no_target_or_future_read_in_any_of_three_reports(self):
        clean = forecast(self.history, self.event, self.issue)
        for tier in self.event["tiers"].values():
            tier["label"]["ep"] = -1
            for row in tier["points"]:
                if row["time"] > self.issue:
                    row["ep"] = 10**11
            tier["points"].extend(
                [
                    dict(time=self.issue, ep=10**12, available_at=self.issue + 1),
                    dict(time=self.issue, ep=10**12, isFinal=True),
                ]
            )
        self.assertEqual(forecast(self.history, self.event, self.issue), clean)

    def test_late_second_report_falls_back_without_changing_current(self):
        point = self.event["tiers"]["1500"]["points"][23]
        self.assertEqual(point["time"], self.issue - 26 * HOUR)
        point["available_at"] = self.issue - 24 * HOUR + 1
        data = forecast(self.history, self.event, self.issue)
        self.assertEqual(data["status"], "missing_history")
        self.assertEqual(data["ordered"], data["baseline"])
        point["available_at"] -= 1
        self.assertEqual(forecast(self.history, self.event, self.issue)["status"], "three_reports")

    def test_no_current_fallback_or_future_substitution(self):
        # 末次测量恰好三小时前仍然有效，再晚一毫秒就必须拒报。
        cutoff = self.issue + HOUR
        for tier in self.event["tiers"].values():
            tier["points"] = [p for p in tier["points"] if p["time"] < cutoff]
        forecast(self.history, self.event, cutoff)
        with self.assertRaises(Unavailable):
            forecast(self.history, self.event, cutoff + 1)
        with self.assertRaises(Unavailable):
            forecast(self.history, self.event, self.event["start_at"] + HOUR)
        with self.assertRaises(ValueError):
            forecast(self.history, self.event, self.event["end_at"])

    def test_dense_trajectory_and_isolated_1500(self):
        original = seed(step=1)
        changed = History("hhwx")
        for i in range(WARMUP):
            event = synthetic(i, step=1)
            tier = event["tiers"]["1000"]
            for p in [*tier["points"], tier["label"]]:
                p["ep"] *= 1.07
            changed.append(event, NOW)
        target = synthetic(WARMUP, step=1)
        before = forecast(original, target, self.issue)
        for p in target["tiers"]["1000"]["points"]:
            p["ep"] *= 0.9
        after = forecast(changed, target, self.issue)
        self.assertNotEqual(before["ordered"][1], after["ordered"][1])
        for key in ("baseline", "raw", "ordered"):
            self.assertEqual(before[key][2:], after[key][2:])

    def test_invalid_points_and_mismatched_tasks_raise(self):
        for bad in (False, float("inf"), -1, 0):
            event = copy.deepcopy(self.event)
            event["tiers"]["1000"]["points"][31]["ep"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                forecast(self.history, event, self.issue)
        panel = make_panel(self.history, self.event, 24)
        panel["tasks"][0]["issued_at"] -= 1
        with self.assertRaises(ValueError):
            engine.predict(panel, {}, "cn_daily", cn_history=self.history)

    def test_source_and_target_isolation(self):
        panel = make_panel(self.history, self.event, 24)
        with self.assertRaises(ValueError):
            engine.predict(panel, {}, "cn_daily")
        with self.assertRaises(ValueError):
            engine.predict(panel, {}, "cn_daily", cn_history=seed("bestdori"))
        for changes in (
            dict(source="bestdori"),
            dict(server="jp"),
            dict(era="voice1000"),
            dict(event_id=8000),
            dict(start_at=HOUR),
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                forecast(self.history, dict(self.event, **changes), self.issue)

    def test_legacy_history_and_late_final_rejected(self):
        with self.assertRaises(ValueError):
            forecast(History("hhwx"), self.event, self.issue)
        history = History("hhwx")
        for i in range(WARMUP - 1):
            history.append(synthetic(i), NOW)
        event = synthetic(WARMUP - 1)
        event["tiers"]["1000"]["label"]["available_at"] = self.event["start_at"] + 1
        history.append(event, NOW)
        with self.assertRaisesRegex(ValueError, "未全部发布"):
            forecast(history, self.event, self.issue)
        for label in (
            dict(isFinal=False),
            dict(time=event["end_at"] - 1),
            dict(ep=1),
            dict(available_at=NOW + 1),
        ):
            altered = copy.deepcopy(event)
            altered["tiers"]["1000"]["label"].update(label)
            with self.subTest(label=label), self.assertRaises(ValueError):
                History("hhwx").append(altered, NOW)

    def test_ordered_control_and_no_synthetic_bands(self):
        panel = make_panel(self.history, self.event, 24)
        result = engine.predict(panel, {}, "cn_daily", cn_history=self.history)
        self.assertEqual(result["cn_daily"]["status"], "three_reports")
        self.assertEqual(result["control"], dict(zip(TIERS, result["cn_daily"]["display"])))
        self.assertEqual(result["uncertainty"], "point_forecast_only")
        self.assertEqual(result["members"], [])
        self.assertNotIn("rank_order_adjustment", result)
        self.assertFalse(result["member_p10"] or result["member_p90"])
        self.assertEqual(result["logic_mode"], "CN Daily")


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        output = tempfile.TemporaryDirectory()
        self.addCleanup(output.cleanup)
        self.root = Path(output.name)
        self.rows = [synthetic(i) for i in range(WARMUP)]
        self.raw, self.profiles = state.paths(self.root, "hhwx")
        self.write(self.rows)

    def write(self, rows, source="hhwx"):
        self.raw.write_text(json.dumps(dict(source=source, reference_events=rows)), encoding="utf8")

    def prepare(self):
        return state.load(self.root, "hhwx", prepare=True, now_ms=NOW)

    def test_build_reversed_history_and_append_same_as_rebuild(self):
        self.write(self.rows[::-1])
        initial, digest = self.prepare()
        self.assertEqual(list(initial.events), [e["event_id"] for e in self.rows])
        self.assertEqual(len(initial.profiles), 0)
        self.assertNotIn('"label"', self.profiles.read_text(encoding="utf8"))
        self.assertNotIn('"points"', self.profiles.read_text(encoding="utf8"))
        self.rows.append(synthetic(WARMUP))
        self.write(self.rows)
        with self.assertRaisesRegex(ValueError, "长度"):
            state.load(self.root, "hhwx", now_ms=NOW)
        updated, changed = self.prepare()
        self.assertNotEqual(changed, digest)
        self.assertEqual(list(updated.profiles), [self.rows[-1]["event_id"]])
        with patch("cn_daily.history.summarize", side_effect=AssertionError):
            self.assertEqual(self.prepare(), (updated, changed))
        other = self.root / "fresh"
        other.mkdir()
        (other / "hhwx.json").write_bytes(self.raw.read_bytes())
        self.assertEqual(state.load(other, "hhwx", prepare=True, now_ms=NOW), (updated, changed))

    def test_input_and_snapshot_mismatch_leave_previous_file_alone(self):
        self.prepare()
        before = self.profiles.read_bytes()
        for data in (
            self.rows[:-1],
            self.rows + [self.rows[1]],
            [dict(self.rows[0], source="bestdori")] + self.rows[1:],
        ):
            self.write(data)
            with self.assertRaises(ValueError):
                self.prepare()
            self.assertEqual(before, self.profiles.read_bytes())
        self.rows[1]["tiers"]["1000"]["label"]["ep"] += 1
        self.write(self.rows)
        with self.assertRaisesRegex(ValueError, "前缀"):
            self.prepare()
        self.assertEqual(self.profiles.read_bytes(), before)
        self.profiles.write_text("{}", encoding="utf8")
        with self.assertRaisesRegex(ValueError, "校验"):
            self.prepare()
        self.assertEqual(self.profiles.read_text(encoding="utf8"), "{}")

    def test_failed_replace_preserves_previous_file(self):
        self.prepare()
        before = self.profiles.read_bytes()
        self.write(self.rows + [synthetic(WARMUP)])
        with (
            patch.object(state.os, "replace", side_effect=OSError("disk full")),
            self.assertRaises(OSError),
        ):
            self.prepare()
        self.assertEqual(before, self.profiles.read_bytes())
        self.assertEqual(set(self.root.iterdir()), {self.raw, self.profiles})

    def test_no_evidence_means_no_vote(self):
        event = synthetic(WARMUP)
        for tier in event["tiers"].values():
            tier["points"] = tier["points"][:5]
        self.write(self.rows + [event])
        data, _ = self.prepare()
        row = data.profiles[event["event_id"]]
        self.assertIsNone(row["medians"])
        self.assertEqual(row["stages"]["closing"]["n"], 0)
        self.assertIsNone(row["stages"]["closing"]["q75_1500"])

    def test_application_only_reads_configured_source(self):
        with patch.object(app, "load_or_create", return_value=({}, None, None)):
            default = app.LocalApp(
                self.root / "model.json", self.root / "reports", self.root / "seed.json"
            )
        with (
            patch.object(app, "live_panel", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            default.generate("hhwx", None, "cn_daily")
        data, digest = self.prepare()
        default.cn_daily_dir = self.root
        self.assertEqual(state.available_sources(self.root), ["hhwx"])
        target = synthetic(WARMUP)
        panel = make_panel(data, target, 24)
        with (
            patch.object(app, "live_panel", side_effect=AssertionError),
            self.assertRaises(ValueError),
        ):
            default.generate("bestdori", None, "cn_daily")

        def render(snapshot, path, site):
            self.assertEqual(site, "HHWX")
            self.assertIn("cn_daily", snapshot)
            path.write_bytes(b"test")

        with (
            patch.object(app.time, "time", return_value=panel["issued_at"] / 1000),
            patch.object(app, "live_panel", return_value=(panel, [])) as live,
            patch.dict(sys.modules, {"plot": type("Plot", (), {"render": render})}),
        ):
            result = default.generate("hhwx", target["event_id"], "cn_daily")
        live.assert_called_once_with(
            "hhwx", target["event_id"], panel["issued_at"], keep_publication=True
        )
        self.assertEqual(result["cn_daily"]["status"], "three_reports")
        path = default.output_dir / result["report_id"]
        report = state.read_json(path.with_suffix(".json"))
        self.assertEqual(report["model_state_sha256"], digest)
        self.assertEqual(report["model_id"], "tsukushi-cn-daily")
        self.assertNotIn('"label"', json.dumps(report))
        html = path.with_suffix(".html").read_text(encoding="utf8")
        self.assertIn("CN Daily", html)
        self.assertIn("不提供概率区间", html)
        self.assertNotIn("Nanami", html)
        for j in (1, 2):
            base = math.ceil(result["cn_daily"]["baseline"][j])
            change = result["cn_daily"]["display"][j] - base
            self.assertIn(f"单次估计 {base:,d} PT · 三报修正 {change:+,d} PT", html)
        self.assertFalse(default.state)

    def test_tracker_retains_earliest_publication_only_for_daily(self):
        rows = [
            dict(time=10, ep=10, available_at=25),
            dict(time=10, ep=10, available_at=20),
            dict(time=30, ep=30),
            dict(time=40, ep=40, available_at=41),
        ]
        with patch.object(data_source, "fetch_json", return_value=dict(result=True, cutoffs=rows)):
            regular, _ = data_source.tracker("hhwx", 100, 1000, 40)
            self.assertEqual(regular, [dict(time=10, ep=10), dict(time=30, ep=30)])
            rows.append(dict(time=39, ep=110, isFinal=True))
            daily, _ = data_source.tracker("hhwx", 100, 1000, 40, keep_publication=True)
            self.assertEqual(
                daily,
                [dict(time=10, ep=10, available_at=20), dict(time=30, ep=30, available_at=30)],
            )
            rows.append(dict(time=35, ep=40, available_at=32))
            with self.assertRaises(ValueError):
                data_source.tracker("hhwx", 100, 1000, 40, keep_publication=True)

    def test_error_direction_uses_only_forecasts_with_that_sign(self):
        from compare_cn_daily import score

        rows = [dict(actual=100, cn_daily=value) for value in (90, 96, 100, 108)]
        result = score(rows, "cn_daily")
        self.assertEqual((result["under"], result["mean_under"], result["worst_under"]), (2, 7, 10))
        self.assertEqual((result["over"], result["mean_over"]), (1, 8))
        self.assertEqual(result["mae"], 5.5)
        self.assertIsNone(score(rows[:2], "cn_daily")["mean_over"])
        self.assertIsNone(score(rows[2:], "cn_daily")["mean_under"])

    def test_compare_keeps_missing_events_separate(self):
        from compare_cn_daily import compare

        incomplete = synthetic(WARMUP)
        incomplete["tiers"]["2000"]["points"].pop(23)
        sample = self.rows + [incomplete, synthetic(WARMUP + 1)]
        result = compare(sample, "hhwx")
        self.assertEqual(result["eligible_events"], 1)
        self.assertEqual(len(result["skipped_events"]), 1)
        self.assertEqual(result["skipped_events"][0]["missing"][0]["hours"], 48)
        self.assertEqual({x["n"] for x in result["scores"]["all"].values()}, {6})
        self.assertEqual(result["scores"]["24h"]["cn_daily"]["n"], 2)
        self.assertNotIn('"actual"', json.dumps(result))


if __name__ == "__main__":
    unittest.main()
