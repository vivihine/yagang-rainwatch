"""雨量数据接口 V3（rain_latest / 月度历史 / manifest）、西南涌格点、负值清洗 测试。"""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

from rainwatch import compute, interface, render
from rainwatch.sources import openmeteo

NOW = datetime(2026, 12, 21, 18, 0)


def fake_cfg(tmp: str):
    points = [
        {"id": "A", "name": "测试点A", "district": "花都", "channel": "测试",
         "approx": False, "lat": 23.40, "lon": 113.22},
        {"id": "B", "name": "测试点B", "district": "白云", "channel": "测试",
         "approx": False, "lat": 23.30, "lon": 113.20},
    ]
    cfg = SimpleNamespace(
        rain_mm=[0.1, 10.0, 25.0, 50.0, 100.0, 250.0],
        rain_names=["小雨", "中雨", "大雨", "暴雨", "大暴雨", "特大暴雨"],
        concern_mm=[10.0, 25.0, 50.0, 100.0],
        concern_names=["关注", "显著", "高风险", "极高风险"],
        agreement={"ok_mm": 5.0, "warn_mm": 10.0},
        alerts={"event_min_level": "中雨", "event_jump_mm": 10.0, "max_event_push_per_day": 4},
        general={"forecast_days": 5, "rolling_hours": [24, 72, 120],
                 "timezone": "Asia/Shanghai", "data_dir": str(Path(tmp) / "data"),
                 "docs_dir": str(Path(tmp) / "docs")},
        districts=["花都", "白云"],
        display_districts=["花都", "白云"],
        page_title="鸦岗断面周边降雨预报-清积存提醒",
        page_subtitle="（广州市环科院）",
        message_title_prefix="鸦岗断面周边降雨预报",
        event_title_prefix="鸦岗断面周边降雨提醒",
        dashboard_url="",
        repo_url="",
        points=points,
        primary_source="openmeteo",
        grid_points=[{"id": "XN-01", "name": "西南涌", "lat": 23.24, "lon": 113.15,
                      "note": "佛山南海和顺大桥附近", "day_definition": "00:00-24:00"}],
        admin_email="",
    )
    cfg.summary = lambda: "测试配置"
    cfg.data_dir = Path(tmp) / "data"
    cfg.docs_dir = Path(tmp) / "docs"
    cfg.state_path = cfg.data_dir / "state.json"
    return cfg


def _series(start: datetime, hours: int, value_fn):
    return {"ecmwf_ifs025": [(start + timedelta(hours=i), value_fn(start + timedelta(hours=i)))
                             for i in range(hours)]}


def fake_openmeteo():
    start = datetime(2026, 12, 18, 0, 0)  # 过去 3 天 + 今天起 16 天（逐小时，供小时历史/预报）
    hours = 24 * 19  # 12-18 .. 2027-01-05 23:00
    series = {"A": _series(start, hours, lambda t: 1.0),
              "B": _series(start, hours, lambda t: 1.0)}
    return {"source": "openmeteo", "fetched_at": "2026-12-21T18:00",
            "models": ["ecmwf_ifs025"], "series": series}


def fake_grid():
    start = datetime(2026, 12, 18, 0, 0)  # 今天-3 起（past）到 2027-01-05 23:00
    hours = 24 * 19
    return {"source": "openmeteo_grid", "fetched_at": "2026-12-21T18:00",
            "models": ["ecmwf_ifs025"], "past_days": 60,
            "series": {"XN-01": _series(start, hours, lambda t: 0.5)}}


def build_report(cfg, grid=True):
    return compute.build_report(cfg, NOW, fake_openmeteo(), None, None, fake_grid() if grid else None)


class TestGridAndNegative(unittest.TestCase):
    def test_grid_calendar_day_and_independent(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fake_cfg(tmp)
            report = build_report(cfg)
            g = report["grid"]["西南涌"]
            self.assertEqual(g["day_definition"], "00:00-24:00")
            self.assertAlmostEqual(g["daily"]["2026-12-21"], 12.0, places=1)
            self.assertAlmostEqual(g["daily"]["2026-12-18"], 12.0, places=1)
            self.assertEqual(g["rolling"][24], 12.0)
            # 区级仍是水文日 08–08（1mm/h → 24mm）
            self.assertAlmostEqual(report["districts"]["花都"]["daily"][0]["mm"], 24.0, places=1)
            # 西南涌不混入区级 districts
            self.assertNotIn("西南涌", report["districts"])
            # 扩展区级（15 天）供接口使用
            self.assertEqual(len(report["forecast_ext"]), 15)
            self.assertEqual(min(report["forecast_ext"]), "2026-12-21")
            self.assertEqual(max(report["forecast_ext"]), "2027-01-04")
            # 小时序列（同一 OM 源 / 网格）：花都=区级逐小时 1.0，西南涌=格点 0.5
            self.assertAlmostEqual(report["hourly"]["花都"]["2026-12-22 03:00"], 1.0, places=1)
            self.assertAlmostEqual(report["hourly"]["白云"]["2026-12-22 03:00"], 1.0, places=1)
            self.assertAlmostEqual(report["hourly"]["西南涌"]["2026-12-22 03:00"], 0.5, places=1)
            self.assertIn("2026-12-18 00:00", report["hourly"]["西南涌"])
            self.assertNotIn("从化", report["hourly"])

    def test_negative_hourly_clamped(self):
        series = openmeteo._parse_series(
            [{"hourly": {"time": ["2026-12-21T00:00", "2026-12-21T01:00"],
                         "precipitation_ecmwf_ifs025": [-0.1, 1.2]}}],
            ["X"], ["ecmwf_ifs025"], "测试")
        self.assertEqual(series["X"]["ecmwf_ifs025"][0][1], 0.0)
        self.assertAlmostEqual(series["X"]["ecmwf_ifs025"][1][1], 1.2)

    def test_negative_values_in_report_never_negative(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fake_cfg(tmp)
            start = datetime(2026, 12, 21, 0, 0)
            om = {"series": {"A": _series(start, 24 * 16, lambda t: -0.1 + (2 if t.hour >= 8 else 0)),
                             "B": _series(start, 24 * 16, lambda t: -0.1)},
                  "fetched_at": "x", "models": ["ecmwf_ifs025"]}
            gw = fake_grid()
            gw["series"]["XN-01"] = _series(datetime(2026, 12, 18, 0, 0), 24 * 19, lambda t: -0.1)
            qw = {"daily": {"A": {"2026-12-22": -0.5}, "B": {"2026-12-22": -1.0}},
                  "warnings": [], "errors": []}
            report = compute.build_report(cfg, NOW, om, qw, None, gw)
            json.dumps(report, ensure_ascii=False)  # 可序列化
            self.assertGreaterEqual(report["districts"]["花都"]["daily"][0]["mm"], 0)
            self.assertGreaterEqual(report["grid"]["西南涌"]["daily"]["2026-12-21"], 0)
            self.assertGreaterEqual(report["grid"]["西南涌"]["rolling"][24], 0)
            self.assertGreaterEqual(report["forecast_ext"]["2026-12-21"]["花都"], 0)


class TestInterfaceV3(unittest.TestCase):
    def _write_archive(self, cfg):
        hist = cfg.data_dir / "history"
        hist.mkdir(parents=True, exist_ok=True)
        rec_old = {
            "run_time": "2026-12-19T09:00",
            "districts": {
                "花都": {"daily": [{"date": "2026-12-19", "mm": 2.5, "qweather_mm": 1.0}]},
                "白云": {"daily": [{"date": "2026-12-19", "mm": 3.0, "qweather_mm": 1.2}]},
            },
        }
        rec_new = {
            "run_time": "2026-12-20T18:00", "primary": "qweather", "primary_label": "和风天气",
            "districts": {
                "花都": {"daily": [{"date": "2026-12-20", "mm": 1.1, "peer_mm": 4.5}]},
                "白云": {"daily": [{"date": "2026-12-20", "mm": 1.2, "peer_mm": 5.5}]},
            },
        }
        with (hist / "2026-12.jsonl").open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(rec_old, ensure_ascii=False) + "\n")
            fh.write(json.dumps(rec_new, ensure_ascii=False) + "\n")

    def test_files_structure_and_consistency(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fake_cfg(tmp)
            self._write_archive(cfg)
            report = build_report(cfg)
            result = interface.write_rain_interface(cfg, report)
            self.assertFalse(result.get("skipped"))
            out = Path(cfg.docs_dir) / "data"
            latest = json.loads((out / "rain_latest.json").read_text(encoding="utf-8"))
            manifest = json.loads((out / "rain_manifest.json").read_text(encoding="utf-8"))
            month = json.loads((out / "rain_2026-12.json").read_text(encoding="utf-8"))
            # 结构
            self.assertEqual(latest["schema"], "yagang-rain-v3")
            self.assertEqual(latest["districts"], ["花都", "白云", "西南涌"])
            self.assertEqual(latest["units"], "mm")
            self.assertEqual(latest["run_time"], report["run_time"])
            self.assertIn("generated_at", latest)
            self.assertEqual(latest["series"]["西南涌"]["source"], "Open-Meteo 格点 23.24N, 113.15E")
            self.assertEqual(latest["series"]["西南涌"]["day_definition"], "00:00-24:00")
            self.assertEqual(latest["series"]["花都"]["day_definition"], "08:00-次日08:00")
            # 15 天、数值与 report 一致
            self.assertEqual(len(latest["days"]), 15)
            self.assertEqual(latest["coverage"], {"start": "2026-12-21", "end": "2027-01-04"})
            self.assertAlmostEqual(latest["days"]["2026-12-21"]["花都"], 24.0, places=1)
            self.assertAlmostEqual(latest["days"]["2026-12-21"]["西南涌"], 12.0, places=1)
            # 历史：只含今天之前；花都/白云用 OM 值（新记录取 peer_mm）；西南涌来自格点
            self.assertEqual(sorted(month["days"]), ["2026-12-19", "2026-12-20"])
            self.assertAlmostEqual(month["days"]["2026-12-19"]["花都"], 2.5, places=1)
            self.assertAlmostEqual(month["days"]["2026-12-20"]["花都"], 4.5, places=1)
            self.assertAlmostEqual(month["days"]["2026-12-19"]["西南涌"], 12.0, places=1)
            # manifest 与内容一致、只列实际存在文件
            self.assertEqual(manifest["run_time"], latest["run_time"])
            self.assertEqual(manifest["generated_at"], latest["generated_at"])
            self.assertEqual(manifest["latest"], "data/rain_latest.json")
            self.assertEqual(manifest["months"], {"2026-12": "data/rain_2026-12.json"})
            self.assertEqual(manifest["history_coverage"], {"start": "2026-12-19", "end": "2026-12-20"})
            self.assertEqual(manifest["forecast_coverage"], latest["coverage"])
            for rel in manifest["months"].values():
                self.assertTrue((Path(cfg.docs_dir) / rel).exists())
            # 负值不存在
            for d, row in latest["days"].items():
                for s, v in row.items():
                    if v is not None:
                        self.assertGreaterEqual(v, 0, (d, s, v))
            # 文件大小合理
            self.assertLess((out / "rain_latest.json").stat().st_size, 100_000)

    def test_history_stability_and_failure_preserve(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fake_cfg(tmp)
            self._write_archive(cfg)
            report = build_report(cfg)
            interface.write_rain_interface(cfg, report)
            out = Path(cfg.docs_dir) / "data"
            month_path = out / "rain_2026-12.json"
            month = json.loads(month_path.read_text(encoding="utf-8"))
            # 模拟历史月份已冻结的旧值（不应被覆盖）
            month["days"]["2026-12-19"]["花都"] = 9.9
            month_path.write_text(json.dumps(month, ensure_ascii=False), encoding="utf-8")
            interface.write_rain_interface(cfg, report)
            again = json.loads(month_path.read_text(encoding="utf-8"))
            self.assertAlmostEqual(again["days"]["2026-12-19"]["花都"], 9.9, places=1)

            # 抓取失败（无格点数据）→ 接口跳过，旧 JSON 原样保留
            before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in out.glob("*.json")}
            bad = copy.deepcopy(report)
            bad["grid"] = {}
            result = interface.write_rain_interface(cfg, bad)
            self.assertTrue(result.get("skipped"))
            after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in out.glob("*.json")}
            self.assertEqual(before, after)


class TestHourlyInterface(unittest.TestCase):
    def _prepare(self, tmp):
        cfg = fake_cfg(tmp)
        TestInterfaceV3()._write_archive(cfg)
        return cfg, build_report(cfg)

    def test_hourly_latest_and_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, report = self._prepare(tmp)
            interface.write_rain_interface(cfg, report)
            out = Path(cfg.docs_dir) / "data"
            latest = json.loads((out / "rain_hourly_latest.json").read_text(encoding="utf-8"))
            month = json.loads((out / "rain_hourly_2026-12.json").read_text(encoding="utf-8"))
            manifest = json.loads((out / "rain_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(latest["schema"], "yagang-rain-v3-hourly")
            self.assertEqual(latest["districts"], ["花都", "白云", "西南涌"])
            self.assertEqual(latest["run_time"], report["run_time"])
            self.assertEqual(latest["coverage"], {"start": "2026-12-21 00:00", "end": "2027-01-05 23:00"})
            self.assertEqual(latest["series"]["花都"]["hour_definition"], "HH:00-HH+1:00")
            self.assertEqual(latest["series"]["西南涌"]["source"], "Open-Meteo 格点 23.24N, 113.15E")
            self.assertEqual(len(latest["hours"]), 384)
            day = {k: v for k, v in latest["hours"].items() if k.startswith("2026-12-22 ")}
            self.assertEqual(len(day), 24)
            for k, row in day.items():
                self.assertEqual(list(row), ["花都", "白云", "西南涌"])
                self.assertTrue(all(v >= 0 for v in row.values()))
            self.assertAlmostEqual(day["2026-12-22 03:00"]["花都"], 1.0, places=1)
            self.assertAlmostEqual(day["2026-12-22 03:00"]["西南涌"], 0.5, places=1)
            self.assertNotIn("从化", day["2026-12-22 03:00"])
            # 历史只含今天之前，12-19..12-20 共 48 小时
            self.assertEqual(month["schema"], "yagang-rain-v3-hourly")
            self.assertEqual(month["districts"], ["花都", "白云", "西南涌"])
            self.assertTrue(all(k[:10] < "2026-12-21" for k in month["hours"]))
            self.assertEqual(len(month["hours"]), 48)
            self.assertEqual(sum(1 for k in month["hours"] if k.startswith("2026-12-20 ")), 24)
            h = manifest["hourly"]
            self.assertEqual(h["latest"], "data/rain_hourly_latest.json")
            self.assertEqual(h["months"], {"2026-12": "data/rain_hourly_2026-12.json"})
            self.assertEqual(h["history_coverage"], {"start": "2026-12-19 00:00", "end": "2026-12-20 23:00"})
            self.assertEqual(h["forecast_coverage"], {"start": "2026-12-21 00:00", "end": "2027-01-05 23:00"})
            self.assertLess((out / "rain_hourly_latest.json").stat().st_size, 200_000)
            self.assertLess((out / "rain_hourly_2026-12.json").stat().st_size, 10_000_000)
            # 原日雨量接口字段保持兼容
            self.assertEqual(manifest["months"], {"2026-12": "data/rain_2026-12.json"})
            self.assertEqual(manifest["forecast_coverage"], {"start": "2026-12-21", "end": "2027-01-04"})

    def test_hourly_missing_and_negative(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, report = self._prepare(tmp)
            h = report["hourly"]
            del h["西南涌"]["2026-12-22 10:00"]      # 仅缺一个区
            for s in ("花都", "白云", "西南涌"):
                del h[s]["2026-12-22 11:00"]           # 三区全缺 → 该小时省略
            h["花都"]["2026-12-22 12:00"] = -0.1       # 负值 → 0
            interface.write_rain_interface(cfg, report)
            latest = json.loads((Path(cfg.docs_dir) / "data" / "rain_hourly_latest.json").read_text(encoding="utf-8"))
            row10 = latest["hours"]["2026-12-22 10:00"]
            self.assertNotIn("西南涌", row10)
            self.assertEqual(set(row10), {"花都", "白云"})
            self.assertNotIn("2026-12-22 11:00", latest["hours"])
            self.assertEqual(latest["hours"]["2026-12-22 12:00"]["花都"], 0.0)

    def test_hourly_history_stable_and_preserved_when_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, report = self._prepare(tmp)
            interface.write_rain_interface(cfg, report)
            out = Path(cfg.docs_dir) / "data"
            mp = out / "rain_hourly_2026-12.json"
            m = json.loads(mp.read_text(encoding="utf-8"))
            m["hours"]["2026-12-19 00:00"]["花都"] = 9.9
            mp.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
            interface.write_rain_interface(cfg, report)
            m2 = json.loads(mp.read_text(encoding="utf-8"))
            self.assertAlmostEqual(m2["hours"]["2026-12-19 00:00"]["花都"], 9.9, places=1)
            before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in out.glob("rain_hourly_*.json")}
            rep2 = copy.deepcopy(report)
            rep2.pop("hourly", None)
            interface.write_rain_interface(cfg, rep2)
            after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in out.glob("rain_hourly_*.json")}
            self.assertEqual(before, after)
            man = json.loads((out / "rain_manifest.json").read_text(encoding="utf-8"))
            self.assertIn("hourly", man)
            self.assertEqual(man["hourly"]["latest"], "data/rain_hourly_latest.json")


class TestRenderGrid(unittest.TestCase):
    def test_dashboard_and_csv_include_xinanchong(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = fake_cfg(tmp)
            report = build_report(cfg)
            html = render.render_dashboard(report, [], cfg)
            self.assertIn("西南涌", html)
            self.assertIn("气象日 00:00–24:00", html)
            self.assertIn("格点", html)
            self.assertIn("仅格点", html)
            self.assertIn("<th>西南涌", html)
            rows = render._forecast_rows(report, cfg)
            kinds = {r[1] for r in rows}
            self.assertIn("grid_daily", kinds)
            self.assertIn("grid_rolling", kinds)
            grid_days = [r for r in rows if r[1] == "grid_daily"]
            self.assertTrue(all(r[6] >= 0 for r in grid_days if r[6] is not None))
            # 西南涌未混入区级 districts
            self.assertFalse(any(r[1] == "daily" and r[3] == "西南涌" for r in rows))


if __name__ == "__main__":
    unittest.main()
