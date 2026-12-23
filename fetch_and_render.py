#!/usr/bin/env python3
"""Fetch Garmin Connect Personal API (global .com) data and render a daily health report."""

from __future__ import annotations

import datetime as dt
import html
import json
import os
import smtplib
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

BASE_URL = os.getenv("GARMIN_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
TOKEN_URL = f"{BASE_URL}/personalapitoken-service/personal-api/personal-api-key/token"
API_KEY = os.getenv("GARMIN_PERSONAL_API_KEY", "").strip()
REPORT_TZ = ZoneInfo(os.getenv("REPORT_TIMEZONE", "Asia/Shanghai"))
PROFILE_TAG = os.getenv("PROFILE_TAG", "骑行 · 网球 · 高校")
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


def api_get(session: requests.Session, path: str, params: dict[str, Any] | None = None) -> Any:
    url = f"{BASE_URL}{path}"
    resp = session.get(url, params=params, timeout=30)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


def safe_get(session: requests.Session, path: str, params: dict[str, Any] | None = None) -> Any:
    try:
        return api_get(session, path, params=params)
    except Exception as exc:
        print(f"[WARN] GET {path} failed: {exc}")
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


def build_report_data() -> dict[str, Any]:
    now = dt.datetime.now(REPORT_TZ)
    today = now.date()
    today_s = today.isoformat()
    start_20 = (today - dt.timedelta(days=19)).isoformat()
    start_7 = (today - dt.timedelta(days=6)).isoformat()
    start_30 = (today - dt.timedelta(days=29)).isoformat()

    token = get_bearer_token(API_KEY)
    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})

    sleep_today = safe_get(session, "/sleep-service/sleep/dailySleep", {"date": today_s}) or {}
    sleep_20 = safe_get(
        session,
        "/sleep-service/sleep/dailySleepSummariesByDate",
        {"startDate": start_20, "endDate": today_s},
    )
    hrv_today = safe_get(session, f"/hrv-service/hrv/{today_s}") or {}
    hrv_7 = safe_get(session, f"/hrv-service/hrv/daily/{start_7}/{today_s}")
    hr_today = safe_get(session, "/wellness-service/wellness/dailyHeartRate", {"date": today_s}) or {}
    stress_7 = safe_get(session, f"/usersummary-service/stats/stress/daily/{start_7}/{today_s}")
    battery_today = safe_get(
        session,
        "/wellness-service/wellness/bodyBattery/reports/daily",
        {"startDate": today_s, "endDate": today_s},
    )
    summaries_7 = safe_get(
        session,
        "/usersummary-service/v2/dailysummaries",
        {"startDate": start_7, "endDate": today_s},
    )
    vo2_30 = safe_get(session, f"/metrics-service/metrics/maxmet/daily/{start_30}/{today_s}")
    weights = safe_get(session, f"/weight-service/weight/range/{start_30}/{today_s}", {"includeAll": "true"})
    fitness_age = safe_get(session, f"/fitnessage-service/fitnessage/v2/{today_s}") or {}
    activities = safe_get(
        session,
        "/activitylist-service/activities/search/activities",
        {"start": 0, "limit": 5},
    )

    # Parse sleep
    dto = sleep_today.get("dailySleepDTO") if isinstance(sleep_today, dict) else {}
    dto = dto or {}
    sleep_sec = dto.get("sleepTimeSeconds") or 0
    deep_sec = dto.get("deepSleepSeconds") or 0
    light_sec = dto.get("lightSleepSeconds") or 0
    rem_sec = dto.get("remSleepSeconds") or 0
    awake_sec = dto.get("awakeSleepSeconds") or 0
    sleep_score = (dto.get("sleepScores") or {}).get("overall", {}).get("value")
    sleep_hr = dto.get("averageHeartRate") or sleep_today.get("avgSleepHeartRate")
    bed_time = fmt_clock(dto.get("sleepStartTimestampLocal"), REPORT_TZ)
    wake_time = fmt_clock(dto.get("sleepEndTimestampLocal"), REPORT_TZ)

    sleep_bars: list[dict[str, Any]] = []
    raw_sleep_list = sleep_20 if isinstance(sleep_20, list) else (sleep_20 or {}).get("dailySleepSummaries", [])
    for row in raw_sleep_list or []:
        if not isinstance(row, dict):
            continue
        sec = row.get("sleepTimeSeconds") or (row.get("dailySleepDTO") or {}).get("sleepTimeSeconds") or 0
        cdate = row.get("calendarDate") or (row.get("dailySleepDTO") or {}).get("calendarDate") or ""
        if cdate and sec > 0:
            sleep_bars.append({"label": cdate[5:].replace("-", "/"), "hours": sec / 3600.0})

    under_7 = sum(1 for x in sleep_bars if x["hours"] < 7)
    under_5 = sum(1 for x in sleep_bars if x["hours"] < 5)
    avg_sleep_h = (sum(x["hours"] for x in sleep_bars) / len(sleep_bars)) if sleep_bars else 0

    # Parse HRV
    hrv_summary = hrv_today.get("hrvSummary") if isinstance(hrv_today, dict) else {}
    hrv_summary = hrv_summary or {}
    hrv_val = hrv_summary.get("lastNightAvg")
    hrv_status = hrv_summary.get("status") or "—"
    hrv_7_avg = hrv_summary.get("weeklyAvg")
    baseline = hrv_summary.get("baseline") or {}

    # Parse daily summary
    sum_list = summaries_7 if isinstance(summaries_7, list) else (summaries_7 or {}).get("dailySummaries", [])
    today_sum = {}
    for row in sum_list or []:
        if isinstance(row, dict) and row.get("calendarDate") == today_s:
            today_sum = row
            break
    if not today_sum and sum_list:
        today_sum = sum_list[-1] if isinstance(sum_list[-1], dict) else {}

    rhr = today_sum.get("restingHeartRate") or hr_today.get("restingHeartRate")
    min_hr = today_sum.get("minHeartRate") or hr_today.get("minHeartRate")
    max_hr = today_sum.get("maxHeartRate") or hr_today.get("maxHeartRate")
    avg_stress = today_sum.get("averageStressLevel")
    max_stress = today_sum.get("maxStressLevel")
    steps = today_sum.get("totalSteps")
    dist_km = (today_sum.get("totalDistanceMeters") or 0) / 1000.0
    active_kcal = today_sum.get("activeKilocalories")
    total_kcal = today_sum.get("totalKilocalories")
    sedentary_sec = today_sum.get("sedentarySeconds") or 0
    resp_avg = today_sum.get("averageWakingRespirationValue") or today_sum.get("averageRespirationValue")

    rhr_vals = [r.get("restingHeartRate") for r in (sum_list or []) if isinstance(r, dict) and r.get("restingHeartRate")]
    rhr_7_avg = round(sum(rhr_vals) / len(rhr_vals), 1) if rhr_vals else None

    # Parse Body Battery
    bb_row = battery_today[0] if isinstance(battery_today, list) and battery_today else (battery_today or {})
    bb_charged = bb_row.get("charged") if isinstance(bb_row, dict) else None
    bb_drained = bb_row.get("drained") if isinstance(bb_row, dict) else None
    bb_points: list[tuple[str, float]] = []
    if isinstance(bb_row, dict):
        for pt in bb_row.get("bodyBatteryValuesArray") or []:
            if isinstance(pt, list) and len(pt) >= 2 and pt[1] is not None:
                bb_points.append((fmt_clock(pt[0], REPORT_TZ), float(pt[1])))
    bb_current = bb_points[-1][1] if bb_points else None
    bb_max = max((p[1] for p in bb_points), default=None)

    # Parse VO2 Max
    vo2_points: list[tuple[str, float]] = []
    vo2_val = None
    vo2_date = "—"
    if isinstance(vo2_30, list):
        for row in vo2_30:
            if not isinstance(row, dict):
                continue
            gen = row.get("generic") or {}
            cyc = row.get("cycling") or {}
            v = cyc.get("vo2MaxPreciseValue") or cyc.get("vo2MaxValue") or gen.get("vo2MaxPreciseValue") or gen.get("vo2MaxValue")
            d = cyc.get("calendarDate") or gen.get("calendarDate")
            if v and d:
                vo2_points.append((d[5:].replace("-", "/"), float(v)))
                vo2_val, vo2_date = float(v), d

    # Parse Weight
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

    # Parse Fitness Age
    f_age = fitness_age.get("fitnessAge") if isinstance(fitness_age, dict) else None
    c_age = fitness_age.get("chronologicalAge") if isinstance(fitness_age, dict) else None

    # Parse latest activity
    latest_act = activities[0] if isinstance(activities, list) and activities else None

    return {
        "generated_at": now.strftime("%Y-%m-%d %H:%M"),
        "date_label": now.strftime("%m月%d日"),
        "date_iso": today_s,
        "timezone": str(REPORT_TZ),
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
        "vo2": {"value": vo2_val, "date": vo2_date, "points": vo2_points},
        "body": {"weight_kg": weight_kg, "body_fat": body_fat, "date": weight_date, "fitness_age": f_age, "age": c_age},
        "daily": {
            "steps": steps,
            "dist_km": round(dist_km, 2),
            "active_kcal": active_kcal,
            "total_kcal": total_kcal,
            "sedentary_sec": sedentary_sec,
            "resp_avg": resp_avg,
        },
        "latest_activity": {
            "name": latest_act.get("activityName") if latest_act else None,
            "date": (latest_act.get("startTimeLocal") or "")[:10] if latest_act else None,
            "distance_km": round((latest_act.get("distance") or 0) / 1000.0, 2) if latest_act else None,
            "duration": fmt_hm(latest_act.get("duration")) if latest_act else None,
            "avg_hr": latest_act.get("averageHR") if latest_act else None,
            "max_hr": latest_act.get("maxHR") if latest_act else None,
            "aerobic_te": latest_act.get("aerobicTrainingEffect") if latest_act else None,
            "anaerobic_te": latest_act.get("anaerobicTrainingEffect") if latest_act else None,
        }
        if latest_act
        else None,
    }


def render_html(d: dict[str, Any]) -> str:
    sl = d["sleep"]
    tot = max(1, sl["total_sec"])
    dp_pct, lt_pct, rm_pct = sl["deep_sec"] * 100 / tot, sl["light_sec"] * 100 / tot, sl["rem_sec"] * 100 / tot
    act = d.get("latest_activity") or {}
    bb_svg = svg_line_area(d["body_battery"]["points"], "#10b981", 0, 100, 128)
    vo2_pts = d["vo2"]["points"]
    if vo2_pts:
        vals = [p[1] for p in vo2_pts]
        vo2_svg = svg_line_area(vo2_pts, "#0f766e", max(20, min(vals) - 2), max(vals) + 2, 112)
    else:
        vo2_svg = "<div class='muted'>暂无近期 VO₂ Max 数据</div>"

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>个人健康日报 | {html.escape(d["date_label"])}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 20px; background: #eef3f7;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
    color: #0f172a;
  }}
  .page {{ max-width: 980px; margin: 0 auto; background: #f8fafc; border-radius: 18px; padding: 22px; box-shadow: 0 8px 30px rgba(15,23,42,.08); }}
  .head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; border-bottom: 1px solid #e2e8f0; padding-bottom: 12px; margin-bottom: 14px; }}
  .title {{ font-size: 26px; font-weight: 800; letter-spacing: -.5px; }}
  .sub {{ font-size: 12px; color: #64748b; margin-top: 4px; }}
  .pill {{ background: #e2e8f0; color: #334155; font-size: 12px; font-weight: 600; padding: 6px 12px; border-radius: 999px; white-space: nowrap; }}
  .kpis {{ display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px; margin-bottom: 14px; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 13px; }}
  .kpi-label {{ font-size: 12px; color: #475569; font-weight: 600; }}
  .kpi-val {{ font-size: 26px; font-weight: 800; margin: 6px 0 3px; color: #059669; }}
  .kpi-val.dark {{ color: #0f172a; }}
  .kpi-unit {{ font-size: 12px; font-weight: 500; color: #64748b; margin-left: 2px; }}
  .kpi-note {{ font-size: 10.5px; color: #64748b; }}
  .grid-2 {{ display: grid; grid-template-columns: 1.05fr 1.25fr; gap: 12px; margin-bottom: 12px; }}
  .grid-3 {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 12px; }}
  .sec-title {{ font-size: 14px; font-weight: 700; margin: 0 0 10px; color: #0f172a; }}
  .big-val {{ font-size: 24px; font-weight: 800; margin: 4px 0 10px; }}
  .stage-bar {{ display: flex; height: 18px; border-radius: 6px; overflow: hidden; margin-bottom: 10px; background: #e2e8f0; }}
  .row {{ display: flex; justify-content: space-between; font-size: 12px; padding: 4px 0; border-bottom: 1px dashed #eef2f6; }}
  .row:last-child {{ border-bottom: none; }}
  .muted {{ color: #64748b; font-size: 12px; }}
  .mini-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-top: 8px; }}
  .mini {{ background: #f1f5f9; border-radius: 8px; padding: 7px; text-align: center; }}
  .mini-k {{ font-size: 10.5px; color: #64748b; }}
  .mini-v {{ font-size: 14px; font-weight: 800; margin-top: 2px; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; background: #d1fae5; color: #047857; margin-left: 6px; }}
  .stack {{ display: flex; flex-direction: column; gap: 12px; }}
  .check {{ font-size: 12px; padding: 5px 0; color: #334155; }}
</style>
</head>
<body>
<div class="page">
  <div class="head">
    <div>
      <div class="title">个人健康日报 | {html.escape(d["date_label"])}</div>
      <div class="sub">数据来源：Garmin Personal API（国际区），汇总截至 {html.escape(d["generated_at"])}（{html.escape(d["timezone"])}）</div>
    </div>
    <div class="pill">{html.escape(d["profile_tag"])}</div>
  </div>

  <div class="kpis">
    <div class="card"><div class="kpi-label">睡眠评分</div><div class="kpi-val">{sl["score"] or "—"}<span class="kpi-unit">/100</span></div><div class="kpi-note">昨晚睡眠总览</div></div>
    <div class="card"><div class="kpi-label">夜间 HRV</div><div class="kpi-val dark">{d["hrv"]["value"] or "—"}<span class="kpi-unit">ms</span></div><div class="kpi-note">7日均值 {d["hrv"]["weekly_avg"] or "—"} ms</div></div>
    <div class="card"><div class="kpi-label">静息心率</div><div class="kpi-val dark">{d["heart_rate"]["resting"] or "—"}<span class="kpi-unit">bpm</span></div><div class="kpi-note">7日均值 {d["heart_rate"]["rhr_7_avg"] or "—"} bpm</div></div>
    <div class="card"><div class="kpi-label">平均压力</div><div class="kpi-val">{d["stress"]["avg"] or "—"}<span class="kpi-unit">/100</span></div><div class="kpi-note">峰值 {d["stress"]["max"] or "—"}</div></div>
    <div class="card"><div class="kpi-label">身体电量</div><div class="kpi-val">{int(d["body_battery"]["current"]) if d["body_battery"]["current"] is not None else "—"}<span class="kpi-unit">/100</span></div><div class="kpi-note">恢复 +{d["body_battery"]["charged"] or 0} / 消耗 -{d["body_battery"]["drained"] or 0}</div></div>
    <div class="card"><div class="kpi-label">VO₂ Max</div><div class="kpi-val dark">{f'{d["vo2"]["value"]:.1f}' if d["vo2"]["value"] else "—"}</div><div class="kpi-note">更新 {html.escape(str(d["vo2"]["date"]))}</div></div>
  </div>

  <div class="grid-2">
    <div class="card">
      <div class="sec-title">睡眠分析（最高优先级）</div>
      <div class="muted">昨晚睡眠时长</div>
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
        <div class="row"><span>夜间 HRV<span class="badge">{html.escape(str(d["hrv"]["status"]))}</span></span><strong>{d["hrv"]["value"] or "—"} ms</strong></div>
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
        <div class="sec-title">心肺能力与近期训练</div>
        {vo2_svg}
        <div class="row"><span>最近活动</span><strong>{html.escape(str(act.get("name") or "暂无"))}</strong></div>
        <div class="row"><span>日期 / 距离 / 时长</span><span>{html.escape(str(act.get("date") or "—"))} · {act.get("distance_km") or 0} km · {html.escape(str(act.get("duration") or "—"))}</span></div>
        <div class="row"><span>有氧 / 无氧训练效果</span><span>{act.get("aerobic_te") or "—"} / {act.get("anaerobic_te") or "—"}</span></div>
      </div>
    </div>
  </div>

  <div class="grid-3">
    <div class="card">
      <div class="sec-title">体重与身体成分</div>
      <div class="row"><span>体重</span><strong>{d["body"]["weight_kg"] or "—"} kg</strong></div>
      <div class="row"><span>体脂率</span><strong>{d["body"]["body_fat"] or "—"} %</strong></div>
      <div class="row"><span>佳明体能年龄</span><strong>{d["body"]["fitness_age"] or "—"} 岁</strong></div>
      <div class="muted" style="margin-top:6px">测量日期：{html.escape(str(d["body"]["date"]))}</div>
    </div>

    <div class="card">
      <div class="sec-title">日常活动与久坐</div>
      <div class="row"><span>步数</span><strong>{d["daily"]["steps"] or 0:,} 步</strong></div>
      <div class="row"><span>活动距离</span><strong>{d["daily"]["dist_km"]} km</strong></div>
      <div class="row"><span>久坐时间</span><strong>{fmt_hm(d["daily"]["sedentary_sec"])}</strong></div>
      <div class="row"><span>活动 / 总消耗</span><strong>{d["daily"]["active_kcal"] or 0} / {d["daily"]["total_kcal"] or 0} kcal</strong></div>
      <div class="row"><span>平均呼吸频率</span><strong>{d["daily"]["resp_avg"] or "—"} 次/分</strong></div>
    </div>

    <div class="card">
      <div class="sec-title">今晚恢复建议</div>
      <div class="check">☐ 22:30 结束高强度脑力与屏幕工作</div>
      <div class="check">☐ 23:00 停止刷短视频与社交媒体</div>
      <div class="check">☐ 23:15 洗漱，手机放到卧室之外充电</div>
      <div class="check">☐ 23:30 熄灯上床，优先补足 7h+ 睡眠</div>
      <div class="check">☐ 明天醒来先打开 Garmin Connect 同步</div>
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


def send_email(d: dict[str, Any], png_path: Path, json_path: Path) -> None:
    user = os.getenv("GMAIL_USER", "").strip()
    pwd = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    to_addr = os.getenv("MAIL_TO", user).strip()
    if not (user and pwd and to_addr):
        print("[INFO] 未配置 GMAIL_USER/GMAIL_APP_PASSWORD，跳过发信。")
        return

    msg = EmailMessage()
    msg["Subject"] = f"[GarminDaily] 个人健康日报 {d['date_iso']}"
    msg["From"] = user
    msg["To"] = to_addr
    msg.set_content(
        f"Garmin 个人健康日报已生成（{d['generated_at']} {d['timezone']}）。\n"
        f"睡眠评分: {d['sleep']['score']} | 时长: {fmt_hm(d['sleep']['total_sec'])}\n"
        f"夜间 HRV: {d['hrv']['value']} ms ({d['hrv']['status']}) | 静息心率: {d['heart_rate']['resting']} bpm\n"
        f"身体电量: {d['body_battery']['current']} | 步数: {d['daily']['steps']}\n"
        "详细结构化数据与高清卡片见附件。\n"
    )
    msg.add_attachment(png_path.read_bytes(), maintype="image", subtype="png", filename=f"garmin_report_{d['date_iso']}.png")
    msg.add_attachment(json_path.read_bytes(), maintype="application", subtype="json", filename=f"garmin_report_{d['date_iso']}.json")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(user, pwd)
        smtp.send_message(msg)
    print(f"[OK] 已发送邮件至 {to_addr}")


def main() -> None:
    data = build_report_data()
    json_path = OUT_DIR / "daily_report.json"
    html_path = OUT_DIR / "daily_report.html"
    png_path = OUT_DIR / "daily_report.png"

    json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    html_path.write_text(render_html(data), encoding="utf-8")
    render_png(html_path, png_path)
    send_email(data, png_path, json_path)
    print(f"[OK] 生成完成：{png_path}")


if __name__ == "__main__":
    main()
