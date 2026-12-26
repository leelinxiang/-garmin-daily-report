#!/usr/bin/env python3
"""Fetch Garmin Connect Personal API (global .com) data, render PNG/HTML/JSON, and upload to Google Drive.

Fixes schema mismatches for Garmin Personal API (flat sleep response without dailySleepDTO wrapper,
fallback to dailySleepSummariesByDate, and non-silent debug_schema.json logging to Drive).
"""

from __future__ import annotations

import datetime as dt
import html
import json
import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

BASE_URL = os.getenv("GARMIN_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
TOKEN_URL = f"{BASE_URL}/personalapitoken-service/personal-api/personal-api-key/token"
API_KEY = os.getenv("GARMIN_PERSONAL_API_KEY", "").strip()
REPORT_TZ = ZoneInfo(os.getenv("REPORT_TIMEZONE", "Asia/Shanghai"))
PROFILE_TAG = os.getenv("PROFILE_TAG", "健身 · 网球 · 日常健康")
OUT_DIR = Path("output")
OUT_DIR.mkdir(parents=True, exist_ok=True)


def get_bearer_token(api_key: str) -> str:
    if not api_key:
        raise RuntimeError("缺少环境变量 GARMIN_PERSONAL_API_KEY")
    resp = requests.post(
        TOKEN_URL,
        headers={"Authorization": f"ApiKey {api_key}"},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    token = data.get("access_token") or data.get("accessToken") or data.get("token")
    if not token:
        raise RuntimeError(f"无法从响应中解析 access token: {list(data.keys())}")
    return token


def _summarize_shape(obj: Any) -> Any:
    """Return keys/structure only (safe to inspect without dumping raw arrays)."""
    if isinstance(obj, dict):
        return {k: (type(v).__name__ if not isinstance(v, (dict, list)) else _summarize_shape(v)) for k, v in list(obj.items())[:40]}
    if isinstance(obj, list):
        return {"_type": "list", "len": len(obj), "sample": _summarize_shape(obj[0]) if obj else None}
    return type(obj).__name__


def safe_get(
    session: requests.Session,
    path: str,
    params: dict[str, Any] | None,
    debug_log: dict[str, Any],
    label: str,
) -> Any:
    url = f"{BASE_URL}{path}"
    try:
        resp = session.get(url, params=params, timeout=30)
        entry: dict[str, Any] = {"status": resp.status_code, "path": path, "params": params}
        if resp.status_code >= 400:
            entry["error"] = resp.text[:300]
            debug_log[label] = entry
            print(f"[WARN] {label} ({path}) -> HTTP {resp.status_code}: {resp.text[:160]}")
            return None
        data = resp.json()
        entry["shape"] = _summarize_shape(data)
        debug_log[label] = entry
        return data
    except Exception as exc:
        debug_log[label] = {"path": path, "params": params, "exception": str(exc)}
        print(f"[WARN] {label} ({path}) exception: {exc}")
        return None


def fmt_hm(seconds: float | int | None) -> str:
    if not seconds or seconds <= 0:
        return "—"
    total_min = int(round(seconds / 60))
    h, m = divmod(total_min, 60)
    if h == 0:
        return f"{m}分钟"
    return f"{h}小时{m:02d}分"


def fmt_clock(epoch_ms: int | float | None, tz: ZoneInfo) -> str:
    if not epoch_ms:
        return "—"
    return dt.datetime.fromtimestamp(epoch_ms / 1000, tz=tz).strftime("%H:%M")


def extract_sleep_record(sleep_today: Any, sleep_list: list[dict[str, Any]]) -> dict[str, Any]:
    """Support BOTH flat Personal API objects and legacy dailySleepDTO-wrapped responses."""
    candidates: list[dict[str, Any]] = []
    if isinstance(sleep_today, dict):
        if isinstance(sleep_today.get("dailySleepDTO"), dict):
            candidates.append(sleep_today["dailySleepDTO"])
        candidates.append(sleep_today)
    if sleep_list:
        for row in reversed(sleep_list):
            if isinstance(row, dict):
                if isinstance(row.get("dailySleepDTO"), dict):
                    candidates.append(row["dailySleepDTO"])
                candidates.append(row)

    for rec in candidates:
        sec = rec.get("sleepTimeSeconds") or rec.get("durationInSeconds") or 0
        if sec and sec > 0:
            return rec
    return candidates[0] if candidates else {}


def extract_sleep_score(rec: dict[str, Any], wrapper: Any = None) -> int | float | None:
    for src in (rec, wrapper if isinstance(wrapper, dict) else {}):
        if not isinstance(src, dict):
            continue
        scores = src.get("sleepScores")
        if isinstance(scores, dict):
            overall = scores.get("overall")
            if isinstance(overall, dict) and overall.get("value") is not None:
                return overall["value"]
            if isinstance(overall, (int, float)):
                return overall
        for k in ("sleepScore", "overallScore", "sleepQualityScore"):
            if isinstance(src.get(k), (int, float)):
                return src[k]
    return None


def pick_first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def svg_sleep_bars(items: list[dict[str, Any]]) -> str:
    if not items:
        return "<div class='muted'>暂无近期睡眠汇总数据</div>"
    w, h, pad_l, pad_r, pad_t, pad_b = 460, 145, 28, 12, 16, 26
    plot_w, plot_h = w - pad_l - pad_r, h - pad_t - pad_b
    max_h = 9.0
    n = len(items)
    step = plot_w / max(n, 1)
    bar_w = max(6.0, step * 0.62)
    y_7 = pad_t + plot_h * (1 - 7.0 / max_h)

    lines = [
        f"<svg viewBox='0 0 {w} {h}' width='100%' height='145' role='img' aria-label='最近20天睡眠时长'>",
        f"<line x1='{pad_l}' y1='{pad_t}' x2='{w-pad_r}' y2='{pad_t}' stroke='#edf1f5'/>",
        f"<line x1='{pad_l}' y1='{pad_t+plot_h/3:.1f}' x2='{w-pad_r}' y2='{pad_t+plot_h/3:.1f}' stroke='#edf1f5'/>",
        f"<line x1='{pad_l}' y1='{pad_t+2*plot_h/3:.1f}' x2='{w-pad_r}' y2='{pad_t+2*plot_h/3:.1f}' stroke='#edf1f5'/>",
        f"<line x1='{pad_l}' y1='{pad_t+plot_h}' x2='{w-pad_r}' y2='{pad_t+plot_h}' stroke='#cbd5e1'/>",
        f"<line x1='{pad_l}' y1='{y_7:.1f}' x2='{w-pad_r}' y2='{y_7:.1f}' stroke='#0f766e' stroke-dasharray='4 3' stroke-width='1.2'/>",
        f"<text x='{w-pad_r}' y='{y_7-4:.1f}' text-anchor='end' font-size='9' fill='#0f766e' font-weight='600'>7小时</text>",
        f"<text x='22' y='{pad_t+4}' text-anchor='end' font-size='9' fill='#64748b'>9h</text>",
        f"<text x='22' y='{pad_t+plot_h/3+4:.1f}' text-anchor='end' font-size='9' fill='#64748b'>6h</text>",
        f"<text x='22' y='{pad_t+2*plot_h/3+4:.1f}' text-anchor='end' font-size='9' fill='#64748b'>3h</text>",
        f"<text x='22' y='{pad_t+plot_h+3}' text-anchor='end' font-size='9' fill='#64748b'>0h</text>",
    ]
    for i, it in enumerate(items):
        hrs = min(max_h, max(0.0, it["hours"]))
        bh = plot_h * (hrs / max_h)
        x = pad_l + i * step + (step - bar_w) / 2
        y = pad_t + plot_h - bh
        color = "#10b981" if hrs >= 7 else ("#f59e0b" if hrs >= 6 else "#ef4444")
        lines.append(f"<rect x='{x:.1f}' y='{y:.1f}' width='{bar_w:.1f}' height='{bh:.1f}' rx='2.5' fill='{color}'/>")
        if i in (0, n // 2, n - 1) or i % 5 == 0:
            lbl = html.escape(it["label"])
            lines.append(f"<text x='{x+bar_w/2:.1f}' y='{h-8}' text-anchor='middle' font-size='8.5' fill='#64748b'>{lbl}</text>")
    lines.append("</svg>")
    return "".join(lines)


def svg_line_area(points: list[tuple[str, float]], color: str = "#10b981", y_min: float = 0, y_max: float = 100, h: int = 128) -> str:
    if len(points) < 2:
        return "<div class='muted'>暂无足够曲线数据</div>"
    w, pad_l, pad_r, pad_t, pad_b = 340, 28, 12, 16, 22
    pw, ph = w - pad_l - pad_r, h - pad_t - pad_b
    span = max(1.0, y_max - y_min)
    coords = []
    for i, (_, val) in enumerate(points):
        x = pad_l + pw * i / max(len(points) - 1, 1)
        y = pad_t + ph * (1 - (max(y_min, min(y_max, val)) - y_min) / span)
        coords.append((x, y, val))
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in coords)
    area = f"{pad_l},{pad_t+ph} " + poly + f" {coords[-1][0]:.1f},{pad_t+ph}"
    last_x, last_y, last_v = coords[-1]
    return (
        f"<svg viewBox='0 0 {w} {h}' width='100%' height='{h}'>"
        f"<defs><linearGradient id='g_{color[1:]}' x1='0' y1='0' x2='0' y2='1'>"
        f"<stop offset='0%' stop-color='{color}' stop-opacity='0.35'/>"
        f"<stop offset='100%' stop-color='{color}' stop-opacity='0.02'/></linearGradient></defs>"
        f"<line x1='{pad_l}' y1='{pad_t}' x2='{w-pad_r}' y2='{pad_t}' stroke='#edf1f5'/>"
        f"<line x1='{pad_l}' y1='{pad_t+ph/2:.1f}' x2='{w-pad_r}' y2='{pad_t+ph/2:.1f}' stroke='#edf1f5'/>"
        f"<line x1='{pad_l}' y1='{pad_t+ph}' x2='{w-pad_r}' y2='{pad_t+ph}' stroke='#cbd5e1'/>"
        f"<polygon points='{area}' fill='url(#g_{color[1:]})'/>"
        f"<polyline points='{poly}' fill='none' stroke='{color}' stroke-width='2.2'/>"
        f"<circle cx='{last_x:.1f}' cy='{last_y:.1f}' r='3.5' fill='{color}'/>"
        f"<text x='{last_x:.1f}' y='{max(12, last_y-7):.1f}' text-anchor='middle' font-size='9.5' font-weight='700' fill='#0f766e'>{last_v:.0f}</text>"
        f"<text x='{pad_l}' y='{h-6}' font-size='8.5' fill='#64748b'>{html.escape(points[0][0])}</text>"
        f"<text x='{w-pad_r}' y='{h-6}' text-anchor='end' font-size='8.5' fill='#64748b'>{html.escape(points[-1][0])}</text>"
        f"<text x='22' y='{pad_t+4}' text-anchor='end' font-size='8.5' fill='#64748b'>{y_max:.0f}</text>"
        f"<text x='22' y='{pad_t+ph+3}' text-anchor='end' font-size='8.5' fill='#64748b'>{y_min:.0f}</text>"
        "</svg>"
    )


def build_report_data() -> tuple[dict[str, Any], dict[str, Any]]:
    now = dt.datetime.now(REPORT_TZ)
    today = now.date()
    today_s = today.isoformat()
    start_20 = (today - dt.timedelta(days=19)).isoformat()
    start_7 = (today - dt.timedelta(days=6)).isoformat()
    start_30 = (today - dt.timedelta(days=29)).isoformat()
    debug_log: dict[str, Any] = {"generated_at": now.isoformat(), "timezone": str(REPORT_TZ)}

    token = get_bearer_token(API_KEY)
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})

    sleep_today = safe_get(session, "/sleep-service/sleep/dailySleep", {"date": today_s}, debug_log, "sleep_today")
    sleep_20 = safe_get(
        session,
        "/sleep-service/sleep/dailySleepSummariesByDate",
        {"startDate": start_20, "endDate": today_s},
        debug_log,
        "sleep_20",
    )
    hrv_today = safe_get(session, f"/hrv-service/hrv/{today_s}", None, debug_log, "hrv_today") or {}
    hr_today = safe_get(session, "/wellness-service/wellness/dailyHeartRate", {"date": today_s}, debug_log, "hr_today") or {}
    stress_today = safe_get(session, f"/usersummary-service/stats/stress/daily/{start_7}/{today_s}", None, debug_log, "stress_7")
    battery_today = safe_get(
        session,
        "/wellness-service/wellness/bodyBattery/reports/daily",
        {"startDate": today_s, "endDate": today_s},
        debug_log,
        "battery_today",
    )
    summaries_7 = safe_get(
        session,
        "/usersummary-service/v2/dailysummaries",
        {"startDate": start_7, "endDate": today_s},
        debug_log,
        "summaries_7",
    )
    weights = safe_get(session, f"/weight-service/weight/range/{start_30}/{today_s}", {"includeAll": "true"}, debug_log, "weights")
    fitness_age = safe_get(session, f"/fitnessage-service/fitnessage/v2/{today_s}", None, debug_log, "fitness_age") or {}
    activities = safe_get(
        session,
        "/activitylist-service/activities/search/activities",
        {"start": 0, "limit": 5},
        debug_log,
        "activities",
    )

    # Sleep parsing (flat OR wrapped, with fallback to sleep_20 latest valid night)
    raw_sleep_list = sleep_20 if isinstance(sleep_20, list) else (sleep_20 or {}).get("dailySleepSummaries", [])
    sleep_rec = extract_sleep_record(sleep_today, raw_sleep_list or [])
    sleep_sec = pick_first(sleep_rec, "sleepTimeSeconds", "durationInSeconds") or 0
    deep_sec = pick_first(sleep_rec, "deepSleepSeconds") or 0
    light_sec = pick_first(sleep_rec, "lightSleepSeconds") or 0
    rem_sec = pick_first(sleep_rec, "remSleepSeconds") or 0
    awake_sec = pick_first(sleep_rec, "awakeSleepSeconds") or 0
    sleep_score = extract_sleep_score(sleep_rec, sleep_today)
    sleep_hr = pick_first(sleep_rec, "averageHeartRate", "avgSleepHeartRate") or (
        sleep_today.get("avgSleepHeartRate") if isinstance(sleep_today, dict) else None
    )
    bed_time = fmt_clock(pick_first(sleep_rec, "sleepStartTimestampLocal", "sleepStartTimestampGMT"), REPORT_TZ)
    wake_time = fmt_clock(pick_first(sleep_rec, "sleepEndTimestampLocal", "sleepEndTimestampGMT"), REPORT_TZ)

    sleep_bars: list[dict[str, Any]] = []
    for row in raw_sleep_list or []:
        if not isinstance(row, dict):
            continue
        inner = row.get("dailySleepDTO") if isinstance(row.get("dailySleepDTO"), dict) else row
        sec = pick_first(inner, "sleepTimeSeconds", "durationInSeconds") or 0
        cdate = pick_first(inner, "calendarDate") or row.get("calendarDate") or ""
        if cdate and sec > 0:
            sleep_bars.append({"label": cdate[5:].replace("-", "/"), "hours": sec / 3600.0})

    under_7 = sum(1 for x in sleep_bars if x["hours"] < 7)
    under_5 = sum(1 for x in sleep_bars if x["hours"] < 5)
    avg_sleep_h = (sum(x["hours"] for x in sleep_bars) / len(sleep_bars)) if sleep_bars else 0

    # HRV
    hrv_summary = (hrv_today.get("hrvSummary") if isinstance(hrv_today, dict) else None) or (
        hrv_today if isinstance(hrv_today, dict) else {}
    )
    hrv_val = hrv_summary.get("lastNightAvg")
    hrv_status = hrv_summary.get("status") or "—"
    hrv_7_avg = hrv_summary.get("weeklyAvg")
    baseline = hrv_summary.get("baseline") or {}

    # Daily summaries (tolerate list vs dict wrapper and alternate field names)
    if isinstance(summaries_7, list):
        sum_list = summaries_7
    elif isinstance(summaries_7, dict):
        sum_list = summaries_7.get("dailySummaries") or summaries_7.get("summaries") or [summaries_7]
    else:
        sum_list = []

    today_sum: dict[str, Any] = {}
    for row in sum_list:
        if isinstance(row, dict) and row.get("calendarDate") == today_s:
            today_sum = row
            break
    if not today_sum and sum_list:
        today_sum = sum_list[-1] if isinstance(sum_list[-1], dict) else {}

    rhr = pick_first(today_sum, "restingHeartRate") or hr_today.get("restingHeartRate")
    min_hr = pick_first(today_sum, "minHeartRate") or hr_today.get("minHeartRate")
    max_hr = pick_first(today_sum, "maxHeartRate") or hr_today.get("maxHeartRate")
    avg_stress = pick_first(today_sum, "averageStressLevel", "avgStressLevel")
    max_stress = pick_first(today_sum, "maxStressLevel")
    steps = pick_first(today_sum, "totalSteps", "steps")
    dist_m = pick_first(today_sum, "totalDistanceMeters", "distanceInMeters") or 0
    active_kcal = pick_first(today_sum, "activeKilocalories", "activeCalories")
    total_kcal = pick_first(today_sum, "totalKilocalories", "totalCalories")
    sedentary_sec = pick_first(today_sum, "sedentarySeconds") or 0
    resp_avg = pick_first(today_sum, "averageWakingRespirationValue", "averageRespirationValue", "avgWakingRespirationValue")

    if isinstance(stress_today, list) and stress_today:
        s_row = stress_today[-1] if isinstance(stress_today[-1], dict) else {}
        if avg_stress is None:
            avg_stress = pick_first(s_row, "overallStressLevel", "averageStressLevel")
        if max_stress is None:
            max_stress = pick_first(s_row, "maxStressLevel")

    rhr_vals = [r.get("restingHeartRate") for r in sum_list if isinstance(r, dict) and r.get("restingHeartRate")]
    rhr_7_avg = round(sum(rhr_vals) / len(rhr_vals), 1) if rhr_vals else None

    # Body Battery
    bb_row = battery_today[0] if isinstance(battery_today, list) and battery_today else (battery_today or {})
    bb_charged = bb_row.get("charged") if isinstance(bb_row, dict) else None
    bb_drained = bb_row.get("drained") if isinstance(bb_row, dict) else None
    bb_points: list[tuple[str, float]] = []
    if isinstance(bb_row, dict):
        for pt in bb_row.get("bodyBatteryValuesArray") or []:
            if isinstance(pt, list) and len(pt) >= 2 and pt[1] is not None:
                bb_points.append((fmt_clock(pt[0], REPORT_TZ), float(pt[1])))
    bb_current = bb_points[-1][1] if bb_points else pick_first(today_sum, "bodyBatteryMostRecentValue")
    bb_max = max((p[1] for p in bb_points), default=pick_first(today_sum, "bodyBatteryHighestValue"))

    # Weight
    weight_kg = None
    body_fat = None
    weight_date = "—"
    w_list = (weights or {}).get("dateWeightList", []) if isinstance(weights, dict) else (weights or [])
    for wrow in reversed(w_list or []):
        if isinstance(wrow, dict) and wrow.get("weight"):
            weight_kg = round(wrow["weight"] / 1000.0, 1)
            body_fat = wrow.get("bodyFat")
            weight_date = wrow.get("calendarDate") or "—"
            break

    f_age = fitness_age.get("fitnessAge") if isinstance(fitness_age, dict) else None
    c_age = fitness_age.get("chronologicalAge") if isinstance(fitness_age, dict) else None
    latest_act = activities[0] if isinstance(activities, list) and activities else None

    report = {
        "generated_at": now.strftime("%H:%M"),
        "generated_full": now.strftime("%Y-%m-%d %H:%M"),
        "date_label": now.strftime("%m月%d日"),
        "date_iso": today_s,
        "timezone": "北京时间" if str(REPORT_TZ) == "Asia/Shanghai" else str(REPORT_TZ),
        "profile_tag": PROFILE_TAG,
        "sleep": {
            "score": sleep_score,
            "total_sec": sleep_sec,
            "deep_sec": deep_sec,
            "light_sec": light_sec,
            "rem_sec": rem_sec,
            "awake_sec": awake_sec,
            "avg_hr": sleep_hr,
            "bed_time": bed_time,
            "wake_time": wake_time,
            "bars": sleep_bars,
            "under_7": under_7,
            "under_5": under_5,
            "avg_h": round(avg_sleep_h, 2),
        },
        "hrv": {
            "value": hrv_val,
            "status": hrv_status,
            "weekly_avg": hrv_7_avg,
            "baseline_low": baseline.get("balancedLow"),
            "baseline_high": baseline.get("balancedUpper"),
        },
        "heart_rate": {"resting": rhr, "rhr_7_avg": rhr_7_avg, "min": min_hr, "max": max_hr},
        "stress": {"avg": avg_stress, "max": max_stress},
        "body_battery": {"current": bb_current, "max": bb_max, "charged": bb_charged, "drained": bb_drained, "points": bb_points},
        "vo2": {"value": None, "note": "Garmin Personal API 暂不返回 VO₂ Max，请在手表或 App 查看"},
        "body": {"weight_kg": weight_kg, "body_fat": body_fat, "date": weight_date, "fitness_age": f_age, "age": c_age},
        "daily": {
            "steps": steps,
            "dist_km": round(dist_m / 1000.0, 2),
            "active_kcal": active_kcal,
            "total_kcal": total_kcal,
            "sedentary_sec": sedentary_sec,
            "resp_avg": resp_avg,
        },
        "latest_activity": {
            "name": latest_act.get("activityName"),
            "date": (latest_act.get("startTimeLocal") or "")[:10],
            "distance_km": round((latest_act.get("distance") or 0) / 1000.0, 2),
            "duration": fmt_hm(latest_act.get("duration")),
            "avg_hr": latest_act.get("averageHR"),
            "max_hr": latest_act.get("maxHR"),
            "aerobic_te": latest_act.get("aerobicTrainingEffect"),
            "anaerobic_te": latest_act.get("anaerobicTrainingEffect"),
        }
        if latest_act
        else None,
    }
    return report, debug_log


def render_html(d: dict[str, Any]) -> str:
    sl = d["sleep"]
    tot = max(1, sl["total_sec"])
    dp_pct, lt_pct, rm_pct = sl["deep_sec"] * 100 / tot, sl["light_sec"] * 100 / tot, sl["rem_sec"] * 100 / tot
    act = d.get("latest_activity") or {}
    bb_svg = svg_line_area(d["body_battery"]["points"], "#10b981", 0, 100, 128)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>个人健康日报 | {html.escape(d["date_label"])}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 20px; background: #eef3f7; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; color: #0f172a; }}
  .page {{ max-width: 980px; margin: 0 auto; background: #f8fafc; border-radius: 18px; padding: 22px; box-shadow: 0 8px 30px rgba(15,23,42,.08); }}
  .head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; border-bottom: 1px solid #e2e8f0; padding-bottom: 12px; margin-bottom: 14px; }}
  .title {{ font-size: 26px; font-weight: 800; }}
  .sub {{ font-size: 12px; color: #64748b; margin-top: 4px; }}
  .pill {{ background: #e2e8f0; color: #334155; font-size: 12px; font-weight: 600; padding: 6px 12px; border-radius: 999px; }}
  .kpis {{ display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px; margin-bottom: 14px; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 13px; }}
  .kpi-label {{ font-size: 12px; color: #475569; font-weight: 600; }}
  .kpi-val {{ font-size: 26px; font-weight: 800; margin: 6px 0 3px; color: #059669; }}
  .kpi-val.dark {{ color: #0f172a; }}
  .kpi-unit {{ font-size: 12px; font-weight: 500; color: #64748b; margin-left: 2px; }}
  .kpi-note {{ font-size: 10.5px; color: #64748b; }}
  .grid-2 {{ display: grid; grid-template-columns: 1.05fr 1.25fr; gap: 12px; margin-bottom: 12px; }}
  .grid-3 {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 12px; }}
  .sec-title {{ font-size: 14px; font-weight: 700; margin: 0 0 10px; }}
  .big-val {{ font-size: 24px; font-weight: 800; margin: 4px 0 10px; }}
  .stage-bar {{ display: flex; height: 18px; border-radius: 6px; overflow: hidden; margin-bottom: 10px; background: #e2e8f0; }}
  .row {{ display: flex; justify-content: space-between; font-size: 12px; padding: 4px 0; border-bottom: 1px dashed #eef2f6; }}
  .row:last-child {{ border-bottom: none; }}
  .muted {{ color: #64748b; font-size: 11.5px; }}
  .mini-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 8px; }}
  .mini {{ background: #f1f5f9; border-radius: 8px; padding: 7px; text-align: center; }}
  .mini-k {{ font-size: 10.5px; color: #64748b; }}
  .mini-v {{ font-size: 14px; font-weight: 800; margin-top: 2px; }}
  .stack {{ display: flex; flex-direction: column; gap: 12px; }}
  .check {{ font-size: 12px; padding: 4px 0; color: #334155; }}
</style>
</head>
<body>
<div class="page">
  <div class="head">
    <div>
      <div class="title">个人健康日报 | {html.escape(d["date_label"])}</div>
      <div class="sub">数据来源：Garmin Personal API（国际区），汇总截至 {html.escape(d["generated_full"])}（{html.escape(d["timezone"])}）</div>
    </div>
    <div class="pill">{html.escape(d["profile_tag"])}</div>
  </div>
  <div class="kpis">
    <div class="card"><div class="kpi-label">睡眠评分</div><div class="kpi-val">{sl["score"] if sl["score"] is not None else "—"}<span class="kpi-unit">/100</span></div><div class="kpi-note">昨晚时长 {fmt_hm(sl["total_sec"])}</div></div>
    <div class="card"><div class="kpi-label">夜间 HRV</div><div class="kpi-val dark">{d["hrv"]["value"] or "—"}<span class="kpi-unit">ms</span></div><div class="kpi-note">7日均值 {d["hrv"]["weekly_avg"] or "—"} ms</div></div>
    <div class="card"><div class="kpi-label">静息心率</div><div class="kpi-val dark">{d["heart_rate"]["resting"] or "—"}<span class="kpi-unit">bpm</span></div><div class="kpi-note">7日均值 {d["heart_rate"]["rhr_7_avg"] or "—"} bpm</div></div>
    <div class="card"><div class="kpi-label">平均压力</div><div class="kpi-val">{d["stress"]["avg"] if d["stress"]["avg"] is not None else "—"}<span class="kpi-unit">/100</span></div><div class="kpi-note">峰值 {d["stress"]["max"] if d["stress"]["max"] is not None else "—"}</div></div>
    <div class="card"><div class="kpi-label">身体电量</div><div class="kpi-val">{int(d["body_battery"]["current"]) if d["body_battery"]["current"] is not None else "—"}<span class="kpi-unit">/100</span></div><div class="kpi-note">恢复 +{d["body_battery"]["charged"] or 0} / 消耗 -{d["body_battery"]["drained"] or 0}</div></div>
    <div class="card"><div class="kpi-label">体能年龄</div><div class="kpi-val">{d["body"]["fitness_age"] or "—"}<span class="kpi-unit">岁</span></div><div class="kpi-note">实际年龄 {d["body"]["age"] or "—"} 岁</div></div>
  </div>
  <div class="grid-2">
    <div class="card">
      <div class="sec-title">睡眠分析（最高优先级）</div>
      <div class="big-val">{fmt_hm(sl["total_sec"])}</div>
      <div class="stage-bar">
        <div style="width:{dp_pct:.1f}%;background:#4338ca"></div>
        <div style="width:{lt_pct:.1f}%;background:#60a5fa"></div>
        <div style="width:{rm_pct:.1f}%;background:#a78bfa"></div>
      </div>
      <div class="row"><span>● 深度睡眠</span><span>{fmt_hm(sl["deep_sec"])} ({dp_pct:.1f}%)</span></div>
      <div class="row"><span>● 浅度睡眠</span><span>{fmt_hm(sl["light_sec"])} ({lt_pct:.1f}%)</span></div>
      <div class="row"><span>● REM 睡眠</span><span>{fmt_hm(sl["rem_sec"])} ({rm_pct:.1f}%)</span></div>
      <div class="row"><span>入睡 / 起床时间</span><span>{sl["bed_time"]} — {sl["wake_time"]}</span></div>
      <div class="row"><span>夜间清醒 / 均心率</span><span>{fmt_hm(sl["awake_sec"])} / {sl["avg_hr"] or "—"} bpm</span></div>
      <div style="margin-top:12px" class="sec-title">最近20天实际睡眠时长</div>
      {svg_sleep_bars(sl["bars"])}
      <div class="mini-grid">
        <div class="mini"><div class="mini-k">日均睡眠</div><div class="mini-v">{sl["avg_h"]:.1f}h</div></div>
        <div class="mini"><div class="mini-k">不足7小时</div><div class="mini-v" style="color:#d97706">{sl["under_7"]} 天</div></div>
        <div class="mini"><div class="mini-k">不足5小时</div><div class="mini-v" style="color:#dc2626">{sl["under_5"]} 天</div></div>
      </div>
    </div>
    <div class="stack">
      <div class="card">
        <div class="sec-title">自主神经与恢复状态</div>
        <div class="row"><span>夜间 HRV（{html.escape(str(d["hrv"]["status"]))}）</span><strong>{d["hrv"]["value"] or "—"} ms</strong></div>
        <div class="row"><span>个人基准区间</span><span>{d["hrv"]["baseline_low"] or "—"} – {d["hrv"]["baseline_high"] or "—"} ms</span></div>
        <div class="row"><span>今日最低 / 最高心率</span><span>{d["heart_rate"]["min"] or "—"} / {d["heart_rate"]["max"] or "—"} bpm</span></div>
      </div>
      <div class="card">
        <div class="sec-title">身体电量曲线（Body Battery）</div>
        {bb_svg}
        <div class="mini-grid">
          <div class="mini"><div class="mini-k">睡眠恢复</div><div class="mini-v" style="color:#059669">+{d["body_battery"]["charged"] or 0}</div></div>
          <div class="mini"><div class="mini-k">今日消耗</div><div class="mini-v">-{d["body_battery"]["drained"] or 0}</div></div>
          <div class="mini"><div class="mini-k">峰值电量</div><div class="mini-v">{int(d["body_battery"]["max"]) if d["body_battery"]["max"] is not None else "—"}</div></div>
        </div>
      </div>
      <div class="card">
        <div class="sec-title">近期重点训练</div>
        <div class="row"><span>最近活动</span><strong>{html.escape(str(act.get("name") or "暂无"))}</strong></div>
        <div class="row"><span>日期 / 距离 / 时长</span><span>{html.escape(str(act.get("date") or "—"))} · {act.get("distance_km") or 0} km · {html.escape(str(act.get("duration") or "—"))}</span></div>
        <div class="row"><span>有氧 / 无氧 TE</span><span>{act.get("aerobic_te") or "—"} / {act.get("anaerobic_te") or "—"}</span></div>
      </div>
    </div>
  </div>
  <div class="grid-3">
    <div class="card">
      <div class="sec-title">体重与身体成分</div>
      <div class="row"><span>体重</span><strong>{d["body"]["weight_kg"] or "—"} kg</strong></div>
      <div class="row"><span>体脂率</span><strong>{d["body"]["body_fat"] or "—"} %</strong></div>
      <div class="muted" style="margin-top:6px">测量日期：{html.escape(str(d["body"]["date"]))}</div>
    </div>
    <div class="card">
      <div class="sec-title">日常活动与久坐</div>
      <div class="row"><span>步数</span><strong>{d["daily"]["steps"] if d["daily"]["steps"] is not None else "—"} 步</strong></div>
      <div class="row"><span>活动距离</span><strong>{d["daily"]["dist_km"]} km</strong></div>
      <div class="row"><span>久坐时间</span><strong>{fmt_hm(d["daily"]["sedentary_sec"])}</strong></div>
      <div class="row"><span>活动 / 总消耗</span><span>{d["daily"]["active_kcal"] if d["daily"]["active_kcal"] is not None else "—"} / {d["daily"]["total_kcal"] if d["daily"]["total_kcal"] is not None else "—"} kcal</span></div>
      <div class="row"><span>平均呼吸频率</span><strong>{d["daily"]["resp_avg"] if d["daily"]["resp_avg"] is not None else "—"} 次/分</strong></div>
    </div>
    <div class="card">
      <div class="sec-title">今晚恢复建议</div>
      <div class="check">☐ 22:30 结束工作与高强度屏幕</div>
      <div class="check">☐ 23:00 停止刷手机与短视频</div>
      <div class="check">☐ 23:15 洗漱拉伸，手机放床外</div>
      <div class="check">☐ 23:30 熄灯上床，守住 7h+ 睡眠</div>
    </div>
  </div>
</div>
</body>
</html>"""


def render_png(html_path: Path, png_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1060, "height": 900}, device_scale_factor=2)
        page.goto(html_path.resolve().as_uri(), wait_until="networkidle")
        page.locator(".page").screenshot(path=str(png_path))
        browser.close()


def _upsert_drive_file(service: Any, folder_id: str, local_path: Path, remote_name: str, mime_type: str) -> str:
    from googleapiclient.http import MediaFileUpload

    query = f"name = '{remote_name}' and '{folder_id}' in parents and trashed = false"
    existing = service.files().list(q=query, fields="files(id, name)", pageSize=1).execute().get("files", [])
    media = MediaFileUpload(str(local_path), mimetype=mime_type, resumable=False)
    if existing:
        file_id = existing[0]["id"]
        service.files().update(fileId=file_id, media_body=media).execute()
        return file_id
    meta = {"name": remote_name, "parents": [folder_id]}
    created = service.files().create(body=meta, media_body=media, fields="id").execute()
    return created["id"]


def upload_to_drive(d: dict[str, Any], png_path: Path, json_path: Path, html_path: Path, debug_path: Path) -> None:
    sa_raw = os.getenv("GDRIVE_SERVICE_ACCOUNT_JSON", "").strip()
    folder_id = os.getenv("GDRIVE_FOLDER_ID", "").strip()
    if not (sa_raw and folder_id):
        print("[INFO] 未配置 Google Drive Secrets，跳过上传。")
        return

    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    sa_info = json.loads(sa_raw)
    creds = service_account.Credentials.from_service_account_info(
        sa_info,
        scopes=["https://www.googleapis.com/auth/drive.file", "https://www.googleapis.com/auth/drive"],
    )
    service = build("drive", "v3", credentials=creds, cache_discovery=False)

    date_iso = d["date_iso"]
    _upsert_drive_file(service, folder_id, json_path, f"garmin_report_{date_iso}.json", "application/json")
    _upsert_drive_file(service, folder_id, png_path, f"garmin_report_{date_iso}.png", "image/png")
    _upsert_drive_file(service, folder_id, json_path, "latest_garmin_report.json", "application/json")
    _upsert_drive_file(service, folder_id, png_path, "latest.png", "image/png")
    _upsert_drive_file(service, folder_id, html_path, "latest_garmin_report.html", "text/html")
    _upsert_drive_file(service, folder_id, debug_path, "debug_schema.json", "application/json")
    print(f"[OK] 已同步至 Google Drive 文件夹 {folder_id}")


def main() -> None:
    data, debug_log = build_report_data()
    json_path = OUT_DIR / "daily_report.json"
    html_path = OUT_DIR / "daily_report.html"
    png_path = OUT_DIR / "daily_report.png"
    debug_path = OUT_DIR / "debug_schema.json"

    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    debug_path.write_text(json.dumps(debug_log, ensure_ascii=False, indent=2), encoding="utf-8")
    html_path.write_text(render_html(data), encoding="utf-8")
    render_png(html_path, png_path)
    upload_to_drive(data, png_path, json_path, html_path, debug_path)
    print(f"[OK] 生成完成：{png_path}")


if __name__ == "__main__":
    main()