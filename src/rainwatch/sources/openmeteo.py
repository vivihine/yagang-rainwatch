"""Open-Meteo 多模式降水预报（主数据源）。

免费、无需注册、无反爬；一次请求可同时取多个模式、多个坐标。
文档：https://open-meteo.com/en/docs
许可：非商业免费，要求注明来源（CC BY 4.0）。

另含独立格点系列（西南涌等，非行政区）：fetch_grid 取 past_days + 16 天逐小时，
用于数据看板、历史存储与 rain_*.json 接口（日定义 00:00–24:00）。
"""

from __future__ import annotations

import logging
import urllib.parse
from datetime import datetime

from ..config import Config
from ..util import FetchError, fetch_json, iso_minute

LOG = logging.getLogger("rainwatch.openmeteo")

BASE_URL = "https://api.open-meteo.com/v1/forecast"
# 网站逐日展示 5 天 + 滚动 120h；rain_latest 接口需 15 天（水文日需次日 08:00 数据，
# 故逐小时取到 day+15 23:00，即 forecast_days=16 为 Open-Meteo 上限）
FORECAST_DAYS = 16
# 西南涌格点历史回填窗口（past_days 上限 92；首次运行回填到 2026-11-01 附近）
GRID_PAST_DAYS = 60


def _build_url(cfg: Config) -> str:
    points = cfg.points
    lats = ",".join(f"{p['lat']:.5f}" for p in points)
    lons = ",".join(f"{p['lon']:.5f}" for p in points)
    params = urllib.parse.urlencode({
        "hourly": "precipitation",
        "models": ",".join(cfg.om["models"]),
        "timezone": cfg.general["timezone"],
        "forecast_days": FORECAST_DAYS,
        # 同时取过去 60 天逐小时（供 V3 小时雨量接口回填历史；不影响现有逐日/滚动计算）
        "past_days": GRID_PAST_DAYS,
    })
    # 逗号不转义，避免部分网关对 %2C 处理不一致
    return f"{BASE_URL}?latitude={lats}&longitude={lons}&{params}"


def _parse_series(locations: list, ids: list[str], models: list[str], label: str) -> dict:
    """解析 hourly 序列；负降水量按 0 处理并汇总日志（上游偶发 -0.1 等）。"""
    series: dict[str, dict[str, list]] = {}
    neg_total = 0
    for pid, loc in zip(ids, locations):
        hourly = (loc or {}).get("hourly") or {}
        times = [datetime.fromisoformat(t) for t in hourly.get("time", [])]
        if not times:
            LOG.warning("%s %s 没有逐小时数据", label, pid)
            continue
        model_series: dict[str, list] = {}
        for model in models:
            key = f"precipitation_{model}"
            values = hourly.get(key)
            if values is None and len(models) == 1:
                values = hourly.get("precipitation")
            if values is None:
                LOG.warning("%s %s 缺少模式 %s 数据（该模式可能不可用）", label, pid, model)
                continue
            pairs = []
            neg = 0
            for t, v in zip(times, values):
                if v is None:
                    pairs.append((t, None))
                    continue
                fv = float(v)
                if fv < 0:  # 降雨物理上不可能为负；上游偶发 -0.1，统一按 0
                    fv = 0.0
                    neg += 1
                pairs.append((t, fv))
            if neg:
                neg_total += neg
                LOG.warning("Open-Meteo %s %s/%s 检测到负降水量 %d 个，已按 0 处理", label, pid, model, neg)
            model_series[model] = pairs
        if not model_series:
            raise FetchError(f"{label} {pid} 没有任何可用模式数据")
        series[pid] = model_series
    if neg_total:
        LOG.warning("Open-Meteo %s 共检测到负降水量 %d 个，已全部按 0 处理", label, neg_total)
    return series


def fetch(cfg: Config, now: datetime, retries: int = 4) -> dict:
    """抓取所有区级点位的逐小时降水，返回按点位/模式组织的序列。

    返回结构：
      {"source": "openmeteo", "fetched_at": iso,
       "models": [...],
       "series": {point_id: {model: [(datetime_local, mm|None), ...]}}}
    """
    if not cfg.om.get("enabled", True):
        raise FetchError("Open-Meteo 数据源被配置禁用")

    url = _build_url(cfg)
    LOG.info("Open-Meteo 请求：%d 个点位 × %d 个模式", len(cfg.points), len(cfg.om["models"]))
    payload = fetch_json(url, timeout=45, retries=retries)

    locations = payload if isinstance(payload, list) else [payload]
    if len(locations) != len(cfg.points):
        raise FetchError(f"Open-Meteo 返回点位数量({len(locations)})与配置({len(cfg.points)})不一致")

    series = _parse_series(locations, [p["id"] for p in cfg.points], cfg.om["models"], "区级")

    return {
        "source": "openmeteo",
        "fetched_at": iso_minute(now),
        "models": list(cfg.om["models"]),
        "series": series,
    }


def fetch_grid(cfg: Config, now: datetime, retries: int = 4) -> dict:
    """抓取独立格点（西南涌等）的逐小时降水（past_days + 16 天）。

    返回结构与 fetch 相同，series 的 key 为格点 id（而非区级点位 id）。
    """
    grids = getattr(cfg, "grid_points", []) or []
    if not grids:
        return {"source": "openmeteo_grid", "fetched_at": iso_minute(now),
                "models": list(cfg.om["models"]), "series": {}, "past_days": GRID_PAST_DAYS}
    if not cfg.om.get("enabled", True):
        raise FetchError("Open-Meteo 数据源被配置禁用")

    lats = ",".join(f"{g['lat']:.5f}" for g in grids)
    lons = ",".join(f"{g['lon']:.5f}" for g in grids)
    params = urllib.parse.urlencode({
        "hourly": "precipitation",
        "models": ",".join(cfg.om["models"]),
        "timezone": cfg.general["timezone"],
        "forecast_days": FORECAST_DAYS,
        "past_days": GRID_PAST_DAYS,
    })
    url = f"{BASE_URL}?latitude={lats}&longitude={lons}&{params}"
    LOG.info("Open-Meteo 格点请求：%d 个格点 × %d 个模式（past_days=%d）",
             len(grids), len(cfg.om["models"]), GRID_PAST_DAYS)
    payload = fetch_json(url, timeout=45, retries=retries)
    locations = payload if isinstance(payload, list) else [payload]
    if len(locations) != len(grids):
        raise FetchError(f"Open-Meteo 格点返回数量({len(locations)})与配置({len(grids)})不一致")

    series = _parse_series(locations, [g["id"] for g in grids], cfg.om["models"], "格点")
    return {
        "source": "openmeteo_grid",
        "fetched_at": iso_minute(now),
        "models": list(cfg.om["models"]),
        "series": series,
        "past_days": GRID_PAST_DAYS,
    }
