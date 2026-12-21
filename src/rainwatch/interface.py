"""雨量数据接口（V3）：为外部鸦岗数据看板生成轻量静态 JSON（GitHub Pages）。

固定接口（实际写到 docs/data/，即 Pages 根下的 data/）：
  GET .../yagang-rainwatch/data/rain_manifest.json
  GET .../yagang-rainwatch/data/rain_latest.json
  GET .../yagang-rainwatch/data/rain_YYYY-MM.json

设计要点（对应《雨量数据接口改造提示词 V3》）：
- districts 固定顺序：["花都", "白云", "西南涌"]；西南涌为 Open-Meteo 格点 23.24N, 113.15E
  （气象日 00:00–24:00），与区级面雨量（08:00–次日 08:00 水文日）**独立计算、不混用**；
- rain_latest.json：今天..今天+14（15 天）；花都/白云取 Open-Meteo 三模式中位数区级面雨量，
  西南涌取格点气象日；两者来自同一 run / 同一份计算结果（report）；
- rain_YYYY-MM.json：只含当天之前的已过去日期，一经写入不再改动（历史稳定）；
  花都/白云取 rainwatch 历史存档中每个日期的最后一次预报值（Open-Meteo 口径）；
  西南涌取 Open-Meteo 格点 past_days 的气象日值（仅回填缺失日期）；
- 抓取失败/缺格点数据：直接跳过写接口（保留上一版 JSON，不清空、不写半成品）；
- 负雨量统一按 0 处理；写入用临时文件 + 原子替换；
- rain_manifest.json 只列实际存在的文件，coverage 与文件内容一致。
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import Config

LOG = logging.getLogger("rainwatch.interface")

SCHEMA = "yagang-rain-v3"
DISTRICTS = ["花都", "白云", "西南涌"]
LATEST_DAYS = 15  # today .. today+14

_MONTH_FILE_RE = re.compile(r"^rain_(\d{4}-\d{2})\.json$")
HOURLY_SCHEMA = "yagang-rain-v3-hourly"
_HOURLY_MONTH_RE = re.compile(r"^rain_hourly_(\d{4}-\d{2})\.json$")


def _read_hourly_month_files(out_dir: Path) -> dict[str, dict]:
    months: dict[str, dict] = {}
    if not out_dir.exists():
        return months
    for path in sorted(out_dir.glob("rain_hourly_????-??.json")):
        m = _HOURLY_MONTH_RE.match(path.name)
        if not m:
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                months[m.group(1)] = obj
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("读取旧小时月文件失败（忽略）%s：%s", path, exc)
    return months


def _hourly_meta(cfg: Config) -> dict:
    lat, lon = 23.24, 113.15
    for g in (getattr(cfg, "grid_points", []) or []):
        if g.get("name") == "西南涌":
            lat, lon = float(g.get("lat", lat)), float(g.get("lon", lon))
            break
    return {
        "花都": {"source": "rainwatch 区级面雨量（小时）", "hour_definition": "HH:00-HH+1:00",
                 "day_definition": "08:00-次日08:00（与日雨量一致；小时→日的聚合日界）"},
        "白云": {"source": "rainwatch 区级面雨量（小时）", "hour_definition": "HH:00-HH+1:00",
                 "day_definition": "08:00-次日08:00（与日雨量一致；小时→日的聚合日界）"},
        "西南涌": {"source": f"Open-Meteo 格点 {lat:.2f}N, {lon:.2f}E",
                   "hour_definition": "HH:00-HH+1:00",
                   "day_definition": "00:00-24:00（与日雨量一致；小时→日的聚合日界）"},
    }


def _nonneg(value) -> float | None:
    if value is None:
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return None
    return round(max(fv, 0.0), 1)


def _series_meta(cfg: Config) -> dict:
    lat, lon = 23.24, 113.15
    for g in (getattr(cfg, "grid_points", []) or []):
        if g.get("name") == "西南涌":
            lat, lon = float(g.get("lat", lat)), float(g.get("lon", lon))
            break
    return {
        "花都": {"source": "rainwatch 区级面雨量", "day_definition": "08:00-次日08:00"},
        "白云": {"source": "rainwatch 区级面雨量", "day_definition": "08:00-次日08:00"},
        "西南涌": {"source": f"Open-Meteo 格点 {lat:.2f}N, {lon:.2f}E", "day_definition": "00:00-24:00"},
    }


def _write_json_atomic(path: Path, obj: dict) -> None:
    """先写临时文件并校验 JSON，再原子替换；失败不会破坏旧文件。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    tmp.write_text(text, encoding="utf-8")
    try:
        json.loads(tmp.read_text(encoding="utf-8"))
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)


def _read_month_files(out_dir: Path) -> dict[str, dict]:
    months: dict[str, dict] = {}
    if not out_dir.exists():
        return months
    for path in sorted(out_dir.glob("rain_????-??.json")):
        m = _MONTH_FILE_RE.match(path.name)
        if not m:
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                months[m.group(1)] = obj
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("读取旧月份接口文件失败（忽略）%s：%s", path, exc)
    return months


def _archive_history(cfg: Config, today_iso: str) -> dict[str, dict[str, float]]:
    """花都/白云：历史存档里每个已过去日期的最后一次 Open-Meteo 区级面雨量。

    - 旧记录（无 primary 字段）：mm 即 Open-Meteo 值；
    - 新记录（有 primary 字段）：primary=openmeteo 时 mm 为 OM，primary=qweather 时 peer_mm 为 OM。
    """
    latest: dict[tuple[str, str], tuple[str, float]] = {}
    history_dir = cfg.data_dir / "history"
    for path in sorted(history_dir.glob("*.jsonl")):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            rt = str(rec.get("run_time") or "")
            new_schema = "primary" in rec
            primary = str(rec.get("primary") or "openmeteo")
            for district in ("花都", "白云"):
                dd = (rec.get("districts") or {}).get(district) or {}
                for day in dd.get("daily") or []:
                    d = day.get("date")
                    if not d or d >= today_iso:
                        continue
                    if new_schema:
                        mm = day.get("peer_mm") if primary == "qweather" else day.get("mm")
                    else:
                        mm = day.get("mm")
                    if mm is None:
                        continue
                    prev = latest.get((district, d))
                    if prev is None or rt > prev[0]:
                        latest[(district, d)] = (rt, float(mm))
    out: dict[str, dict[str, float]] = {"花都": {}, "白云": {}}
    for (district, d), (_rt, mm) in latest.items():
        out[district][d] = _nonneg(mm) or 0.0
    return out


def write_rain_interface(cfg: Config, report: dict) -> dict:
    """生成/更新 rain_latest.json、rain_YYYY-MM.json、rain_manifest.json。

    返回 {"written": [...], "skipped": bool, ...}；任何源数据缺失都会跳过（保留旧文件）。
    """
    run_dt = datetime.fromisoformat(report["run_time"])
    today = run_dt.date()
    today_iso = today.isoformat()
    grid = report.get("grid") or {}
    xinan = grid.get("西南涌") or {}
    forecast_ext = report.get("forecast_ext") or {}

    if not xinan.get("daily"):
        LOG.warning("接口 JSON 未更新：缺少西南涌格点数据（保留上一版）")
        return {"skipped": True, "reason": "no-grid-data"}
    if not any((forecast_ext.get((today + timedelta(days=i)).isoformat()) or {}).get("花都") is not None
               for i in range(LATEST_DAYS)):
        LOG.warning("接口 JSON 未更新：缺少花都/白云扩展逐日数据（保留上一版）")
        return {"skipped": True, "reason": "no-district-ext-data"}

    tz = ZoneInfo(cfg.general.get("timezone", "Asia/Shanghai"))
    generated_at = datetime.now(tz).replace(microsecond=0).isoformat()
    run_time = report["run_time"]
    out_dir = Path(cfg.docs_dir) / "data"
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = _series_meta(cfg)
    old_manifest: dict = {}
    try:
        old_manifest = json.loads((out_dir / "rain_manifest.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        old_manifest = {}

    # ---------- rain_latest.json ----------
    latest_days: dict[str, dict[str, float | None]] = {}
    for i in range(LATEST_DAYS):
        d = (today + timedelta(days=i)).isoformat()
        ext = forecast_ext.get(d) or {}
        row = {
            "花都": _nonneg(ext.get("花都")),
            "白云": _nonneg(ext.get("白云")),
            "西南涌": _nonneg(xinan["daily"].get(d)),
        }
        if any(v is not None for v in row.values()):
            latest_days[d] = row
    if not latest_days:
        LOG.warning("接口 JSON 未更新：rain_latest 无可写日期（保留上一版）")
        return {"skipped": True, "reason": "empty-latest"}
    forecast_start, forecast_end = min(latest_days), max(latest_days)
    latest_obj = {
        "schema": SCHEMA,
        "generated_at": generated_at,
        "run_time": run_time,
        "timezone": cfg.general.get("timezone", "Asia/Shanghai"),
        "units": "mm",
        "districts": DISTRICTS,
        "series": meta,
        "coverage": {"start": forecast_start, "end": forecast_end},
        "days": latest_days,
    }

    # ---------- rain_YYYY-MM.json（历史：当天之前的日期，写入后不再改动） ----------
    existing = _read_month_files(out_dir)
    months_days: dict[str, dict[str, dict[str, float | None]]] = {}
    for month, obj in existing.items():
        days = {}
        for d, vals in (obj.get("days") or {}).items():
            if d >= today_iso or not isinstance(vals, dict):
                continue
            days[d] = {s: _nonneg(vals.get(s)) for s in DISTRICTS}
        months_days[month] = days

    arch = _archive_history(cfg, today_iso)
    arch_dates = sorted(set(arch["花都"]) | set(arch["白云"]))
    archive_start = None
    if not arch_dates:
        LOG.warning("历史存档为空：本月度接口只保留已有文件/空（不编造历史）")
    else:
        archive_start = arch_dates[0]
        # 西南涌：从格点 past_days 回填（只补缺失，且与区级历史覆盖范围对齐）
        for d, mm in (xinan.get("daily") or {}).items():
            if d >= today_iso or d < archive_start or mm is None:
                continue
            month = d[:7]
            days = months_days.setdefault(month, {})
            row = days.setdefault(d, {s: None for s in DISTRICTS})
            if row.get("西南涌") is None:
                row["西南涌"] = _nonneg(mm)
        for district in ("花都", "白云"):
            for d, mm in arch[district].items():
                if d >= today_iso or d < archive_start:
                    continue
                month = d[:7]
                days = months_days.setdefault(month, {})
                row = days.setdefault(d, {s: None for s in DISTRICTS})
                if row.get(district) is None:
                    row[district] = _nonneg(mm)

    current_month = today_iso[:7]
    months_days.setdefault(current_month, {})
    written: list[str] = []
    for month in sorted(months_days):
        days = {d: months_days[month][d] for d in sorted(months_days[month])}
        had_file = month in existing
        old_days = existing.get(month, {}).get("days") if had_file else None
        changed = (not had_file) or (old_days != days)
        if not changed and month != current_month:
            continue  # 历史月份无新增/修正，不动（稳定）
        if not days and month != current_month:
            continue
        obj = {
            "schema": SCHEMA,
            "month": month,
            "updated_at": generated_at,
            "run_time": run_time,
            "timezone": cfg.general.get("timezone", "Asia/Shanghai"),
            "units": "mm",
            "districts": DISTRICTS,
            "series": meta,
            "days": days,
        }
        path = out_dir / f"rain_{month}.json"
        _write_json_atomic(path, obj)
        written.append(path.name)

    # 重新扫描实际存在的月份文件（只列实际存在）
    month_files = sorted(p.name for p in out_dir.glob("rain_????-??.json"))
    months_map = {m.group(1): f"data/rain_{m.group(1)}.json"
                  for m in (_MONTH_FILE_RE.match(n) for n in month_files) if m}
    all_hist_dates: list[str] = []
    for month, obj in _read_month_files(out_dir).items():
        all_hist_dates.extend(d for d in (obj.get("days") or {}) if d < today_iso)
    history_coverage = ({"start": min(all_hist_dates), "end": max(all_hist_dates)}
                        if all_hist_dates else {"start": None, "end": None})

    _write_json_atomic(out_dir / "rain_latest.json", latest_obj)

    # ---------- 小时雨量接口（V3-hourly）：rain_hourly_latest.json / rain_hourly_YYYY-MM.json ----------
    hourly_rep = report.get("hourly") or {}
    hourly_meta = _hourly_meta(cfg)
    hourly_written: list[str] = []
    hourly_section: dict | None = None
    has_hourly = bool(hourly_rep) and any(hourly_rep.get(s) for s in DISTRICTS)
    if has_hourly:
        start_h = datetime.combine(today, time(0, 0))
        end_h = datetime.combine(today + timedelta(days=15), time(23, 0))
        all_keys = sorted({k for s in DISTRICTS for k in (hourly_rep.get(s) or {})
                           if start_h <= datetime.strptime(k, "%Y-%m-%d %H:%M") <= end_h})
        latest_hours: dict[str, dict[str, float]] = {}
        for k in all_keys:
            row = {}
            for s in DISTRICTS:
                v = (hourly_rep.get(s) or {}).get(k)
                if v is not None:
                    row[s] = _nonneg(v)
            if row:
                latest_hours[k] = row
        if latest_hours:
            h_start, h_end = min(latest_hours), max(latest_hours)
            latest_hourly_obj = {
                "schema": HOURLY_SCHEMA,
                "generated_at": generated_at,
                "run_time": run_time,
                "timezone": cfg.general.get("timezone", "Asia/Shanghai"),
                "units": "mm",
                "districts": DISTRICTS,
                "series": hourly_meta,
                "coverage": {"start": h_start, "end": h_end},
                "hours": latest_hours,
            }
            _write_json_atomic(out_dir / "rain_hourly_latest.json", latest_hourly_obj)
            hourly_written.append("rain_hourly_latest.json")

            # 历史：只含“今天之前”的小时；与日雨量历史覆盖起点对齐；写入后不改旧值
            hist_start = archive_start
            if hist_start is None:
                past_dates = sorted({k[:10] for s in DISTRICTS for k in (hourly_rep.get(s) or {})
                                     if k[:10] < today_iso})
                hist_start = past_dates[0] if past_dates else None
            existing_h = _read_hourly_month_files(out_dir)
            months_hours: dict[str, dict[str, dict[str, float]]] = {}
            for month, obj in existing_h.items():
                hrs = {}
                for k, vals in (obj.get("hours") or {}).items():
                    if k[:10] >= today_iso or not isinstance(vals, dict):
                        continue
                    row = {s: _nonneg(vals.get(s)) for s in DISTRICTS if vals.get(s) is not None}
                    if row:
                        hrs[k] = row
                months_hours[month] = hrs
            if hist_start:
                candidates: dict[str, dict[str, float]] = {}
                for s in DISTRICTS:
                    for k, v in (hourly_rep.get(s) or {}).items():
                        d = k[:10]
                        if d >= today_iso or d < hist_start or v is None:
                            continue
                        candidates.setdefault(k, {})[s] = _nonneg(v)
                for k, vals in candidates.items():
                    hrs = months_hours.setdefault(k[:7], {})
                    row = hrs.setdefault(k, {})
                    for s, v in vals.items():
                        if row.get(s) is None:
                            row[s] = v
            current_month_h = today_iso[:7]
            for month in sorted(months_hours):
                hrs = {k: months_hours[month][k] for k in sorted(months_hours[month])}
                if not hrs:
                    continue  # 不创建空的小时月文件（没有数据就不造假文件）
                had = month in existing_h
                old_hrs = existing_h.get(month, {}).get("hours") if had else None
                if had and old_hrs == hrs and month != current_month_h:
                    continue
                obj = {
                    "schema": HOURLY_SCHEMA,
                    "month": month,
                    "updated_at": generated_at,
                    "run_time": run_time,
                    "timezone": cfg.general.get("timezone", "Asia/Shanghai"),
                    "units": "mm",
                    "districts": DISTRICTS,
                    "series": hourly_meta,
                    "hours": hrs,
                }
                _write_json_atomic(out_dir / f"rain_hourly_{month}.json", obj)
                hourly_written.append(f"rain_hourly_{month}.json")

            h_month_files = sorted(p.name for p in out_dir.glob("rain_hourly_????-??.json"))
            h_months_map = {}
            for name in h_month_files:
                m = _HOURLY_MONTH_RE.match(name)
                if m:
                    h_months_map[m.group(1)] = f"data/{name}"
            all_hist_hours: list[str] = []
            for obj in _read_hourly_month_files(out_dir).values():
                all_hist_hours.extend(k for k in (obj.get("hours") or {}) if k[:10] < today_iso)
            hourly_section = {
                "latest": ("data/rain_hourly_latest.json"
                           if (out_dir / "rain_hourly_latest.json").exists() else None),
                "months": h_months_map,
                "history_coverage": ({"start": min(all_hist_hours), "end": max(all_hist_hours)}
                                     if all_hist_hours else {"start": None, "end": None}),
                "forecast_coverage": {"start": h_start, "end": h_end},
            }

    manifest = {
        "schema": SCHEMA,
        "generated_at": generated_at,
        "run_time": run_time,
        "latest": "data/rain_latest.json",
        "months": months_map,
        "history_coverage": history_coverage,
        "forecast_coverage": {"start": forecast_start, "end": forecast_end},
    }
    if hourly_section is not None:
        manifest["hourly"] = hourly_section
    elif isinstance(old_manifest.get("hourly"), dict):
        # 本次无小时数据：保留上一版 manifest 的 hourly 段（对应旧小时文件仍在）
        manifest["hourly"] = old_manifest["hourly"]
    _write_json_atomic(out_dir / "rain_manifest.json", manifest)
    written.extend(hourly_written)
    written.extend(["rain_latest.json", "rain_manifest.json"])
    LOG.info("雨量接口 JSON 已更新：%s（latest %d 天：%s~%s；历史 %d 天；小时文件 %d 个）",
             "、".join(written), len(latest_days), forecast_start, forecast_end,
             len(all_hist_dates), len(hourly_written))
    return {"skipped": False, "written": written, "latest_days": len(latest_days),
            "history_days": len(all_hist_dates), "history_coverage": history_coverage,
            "forecast_coverage": {"start": forecast_start, "end": forecast_end},
            "hourly_written": hourly_written, "hourly": hourly_section,
            "dir": str(out_dir)}
