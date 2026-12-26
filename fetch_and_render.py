#!/usr/bin/env python3
"""Fetch Garmin Connect Personal API data and render a high-resolution daily health report."""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import shutil
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BASE_URL = os.getenv("GARMIN_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
TOKEN_URL = f"{BASE_URL}/personalapitoken-service/personal-api/personal-api-key/token"
API_KEY = os.getenv("GARMIN_PERSONAL_API_KEY", "").strip()
REPORT_TZ = ZoneInfo(os.getenv("REPORT_TIMEZONE", "Asia/Shanghai"))
PROFILE_TAG = os.getenv("PROFILE_TAG", "健身 · 网球 · 日常健康")
OUT_DIR = Path("output")
OUT_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# Formatting & localization helpers
# ---------------------------------------------------------------------------

def fmt_hm(seconds: float | int | None, space: bool = False) -> str:
    if seconds is None or seconds <= 0:
        return "—"
    total_min = int(round(seconds / 60))
    h, m = divmod(total_min, 60)
    if h == 0:
        return f"{m}分钟"
    if space:
        return f"{h} 小时 {m:02d} 分钟"
    return f"{h}小时{m:02d}分"


def fmt_h_short(hours: float | None) -> str:
    if not hours or hours <= 0:
        return "—"
    total_min = int(round(hours * 60))
    h, m = divmod(total_min, 60)
    return f"{h}h {m:02d}m"


def fmt_clock(epoch_ms: int | float | None, tz: ZoneInfo) -> str:
    if not epoch_ms:
        return "—"
    return dt.datetime.fromtimestamp(epoch_ms / 1000, tz=tz).strftime("%H:%M")


def fmt_cn_date(iso_date: str | None) -> str:
    if not iso_date or len(iso_date) < 10:
        return "—"
    try:
        d = dt.date.fromisoformat(iso_date[:10])
        return f"{d.month}月{d.day}日"
    except ValueError:
        return iso_date


def localize_hrv_status(status: str | None) -> tuple[str, str]:
    s = (status or "").upper()
    mapping = {
        "BALANCED": ("平衡", "green"),
        "UNBALANCED": ("失衡", "amber"),
        "LOW": ("偏低", "red"),
        "POOR": ("较差", "red"),
        "HIGH": ("偏高", "green"),
    }
    if s in mapping:
        return mapping[s]
    return (status or "—", "gray")


def stress_label(avg_stress: float | int | None) -> str:
    if avg_stress is None:
        return "暂无数据"
    if avg_stress <= 25:
        return "佳明: 平静"
    if avg_stress <= 50:
        return "佳明: 低压"
    if avg_stress <= 75:
        return "佳明: 中压"
    return "佳明: 高压"


def sleep_quality_note(score: int | float | None) -> str:
    if score is None:
        return "昨晚睡眠总览"
    if score >= 85:
        return "昨晚睡眠质量优秀"
    if score >= 70:
        return "昨晚睡眠质量良好"
    if score >= 55:
        return "昨晚睡眠质量一般"
    return "昨晚睡眠质量偏弱"


def localize_activity_type(type_key: str | None) -> str:
    k = (type_key or "").lower()
    mapping = {
        "strength_training": "力量健身",
        "fitness_equipment": "器械健身",
        "indoor_cardio": "室内有氧",
        "hiit": "HIIT 训练",
        "tennis": "网球",
        "tennis_v2": "网球",
        "pickleball": "匹克球",
        "badminton": "羽毛球",
        "running": "跑步",
        "treadmill_running": "跑步机",
        "cycling": "骑行",
        "road_biking": "公路骑行",
        "indoor_cycling": "室内骑行",
        "swimming": "游泳",
        "lap_swimming": "泳池游泳",
        "walking": "健走",
        "hiking": "徒步",
        "yoga": "瑜伽",
        "pilates": "普拉提",
    }
    return mapping.get(k, type_key or "运动训练")


# ---------------------------------------------------------------------------
# Garmin Personal API Client
# ---------------------------------------------------------------------------

def get_bearer_token(api_key: str) -> str:
    import requests

    if not api_key:
        raise RuntimeError("缺少环境变量 GARMIN_PERSONAL_API_KEY")
    resp = requests.post(
        TOKEN_URL,
        headers={"Authorization": f"ApiKey {api_key}"},
        timeout=30,
    )
    resp.raise_for_status()
    raw_text = resp.text.strip()
    if not raw_text:
        raise RuntimeError("Garmin token 响应为空")
    if raw_text.startswith("{"):
        data = resp.json()
        token = data.get("access_token") or data.get("accessToken") or data.get("token")
        if not token:
            raise RuntimeError(f"无法从 JSON 响应中解析 access token: {list(data.keys())}")
        return str(token).strip()
    return raw_text.strip('"')


def _summarize_shape(obj: Any) -> Any:
    """仅返回字段结构摘要，不导出原始密钥或长数组，便于排查 API schema。"""
    if isinstance(obj, dict):
        return {
            k: (type(v).__name__ if not isinstance(v, (dict, list)) else _summarize_shape(v))
            for k, v in list(obj.items())[:40]
        }
    if isinstance(obj, list):
        return {"_type": "list", "len": len(obj), "sample": _summarize_shape(obj[0]) if obj else None}
    return type(obj).__name__


def pick_first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def extract_sleep_record(sleep_today: Any, sleep_list: list[dict[str, Any]]) -> dict[str, Any]:
    """同时兼容 Garmin Personal API 扁平结构与旧版 dailySleepDTO 包装，并在单日为空时回退至近期汇总最新一条。"""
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


def safe_get(
    session: Any,
    path: str,
    params: dict[str, Any] | None = None,
    debug_log: dict[str, Any] | None = None,
    label: str | None = None,
) -> Any:
    url = f"{BASE_URL}{path}"
    key = label or path
    try:
        resp = session.get(url, params=params, timeout=30)
        entry: dict[str, Any] = {"status": resp.status_code, "path": path, "params": params}
        if resp.status_code >= 400:
            entry["error"] = resp.text[:300]
            if debug_log is not None:
                debug_log[key] = entry
            print(f"[WARN] {key} ({path}) -> HTTP {resp.status_code}: {resp.text[:160]}")
            return None
        data = resp.json()
        entry["shape"] = _summarize_shape(data)
        if debug_log is not None:
            debug_log[key] = entry
        return data
    except Exception as exc:
        if debug_log is not None:
            debug_log[key] = {"path": path, "params": params, "exception": str(exc)}
        print(f"[WARN] GET {key} ({path}) failed: {exc}")
        return None


# ---------------------------------------------------------------------------
# SVG Chart Generators
# ---------------------------------------------------------------------------

def svg_sleep_bars(items: list[dict[str, Any]]) -> str:
    if not items:
        return "<div class='muted' style='padding:24px 0;text-align:center'>暂无近期睡眠汇总数据</div>"
    w, h, pad_l, pad_r, pad_t, pad_b = 360, 146, 26, 10, 14, 24
    plot_w, plot_h = w - pad_l - pad_r, h - pad_t - pad_b
    max_h = 9.0
    n = len(items)
    step = plot_w / max(n, 1)
    bar_w = max(5.5, min(11.0, step * 0.62))
    y_7 = pad_t + plot_h * (1 - 7.0 / max_h)

    lines = [
        f"<svg viewBox='0 0 {w} {h}' width='100%' height='146' role='img' aria-label='最近20天睡眠时长'>",
        f"<line x1='{pad_l}' y1='{pad_t}' x2='{w-pad_r}' y2='{pad_t}' stroke='#eef2f6'/>",
        f"<line x1='{pad_l}' y1='{pad_t+plot_h/3:.1f}' x2='{w-pad_r}' y2='{pad_t+plot_h/3:.1f}' stroke='#eef2f6'/>",
        f"<line x1='{pad_l}' y1='{pad_t+2*plot_h/3:.1f}' x2='{w-pad_r}' y2='{pad_t+2*plot_h/3:.1f}' stroke='#eef2f6'/>",
        f"<line x1='{pad_l}' y1='{pad_t+plot_h}' x2='{w-pad_r}' y2='{pad_t+plot_h}' stroke='#cbd5e1'/>",
        f"<text x='20' y='{pad_t+4}' text-anchor='end' font-size='9' fill='#64748b'>9h</text>",
        f"<text x='20' y='{pad_t+plot_h/3+4:.1f}' text-anchor='end' font-size='9' fill='#64748b'>6h</text>",
        f"<text x='20' y='{pad_t+2*plot_h/3+4:.1f}' text-anchor='end' font-size='9' fill='#64748b'>3h</text>",
        f"<text x='20' y='{pad_t+plot_h+3}' text-anchor='end' font-size='9' fill='#64748b'>0h</text>",
    ]
    for i, it in enumerate(items):
        hrs = min(max_h, max(0.0, it["hours"]))
        bh = plot_h * (hrs / max_h)
        x = pad_l + i * step + (step - bar_w) / 2
        y = pad_t + plot_h - bh
        color = "#43a680" if hrs >= 7 else ("#eab34c" if hrs >= 6 else "#de645c")
        lines.append(f"<rect x='{x:.1f}' y='{y:.1f}' width='{bar_w:.1f}' height='{bh:.1f}' rx='2' fill='{color}'/>")
        if i == 0 or i == n - 1 or (n >= 8 and i % max(1, n // 4) == 0 and n - 1 - i >= 2):
            lbl = html.escape(it["label"])
            lines.append(f"<text x='{x+bar_w/2:.1f}' y='{h-7}' text-anchor='middle' font-size='8.5' fill='#64748b'>{lbl}</text>")
    lines.append(f"<line x1='{pad_l}' y1='{y_7:.1f}' x2='{w-pad_r}' y2='{y_7:.1f}' stroke='#1e6f5c' stroke-dasharray='4 3' stroke-width='1.2'/>")
    lines.append(f"<text x='{w-pad_r}' y='{y_7-4:.1f}' text-anchor='end' font-size='9' fill='#1e6f5c' font-weight='700' stroke='#ffffff' stroke-width='3' paint-order='stroke'>7小时</text>")
    lines.append("</svg>")
    return "".join(lines)


def svg_hrv_gauge(val: float | None, low: float | None, high: float | None, avg7: float | None) -> str:
    if val is None or low is None or high is None or high <= low:
        return "<div class='muted' style='margin-top:10px'>暂无 HRV 个人基准区间数据</div>"
    span = high - low
    vmin = low - span * 0.28
    vmax = high + span * 0.28
    w, h = 290, 56
    bar_x, bar_w, bar_y, bar_h = 8, 274, 18, 12

    def px(v: float) -> float:
        clamped = max(vmin, min(vmax, v))
        return bar_x + bar_w * (clamped - vmin) / max(1.0, vmax - vmin)

    x_low, x_high = px(low), px(high)
    x_val = px(val)
    x_avg = px(avg7) if avg7 is not None else None

    parts = [
        f"<svg viewBox='0 0 {w} {h}' width='100%' height='56'>",
        f"<rect x='{bar_x}' y='{bar_y}' width='{bar_w}' height='{bar_h}' rx='6' fill='#e2e8f0'/>",
        f"<rect x='{x_low:.1f}' y='{bar_y}' width='{max(4, x_high-x_low):.1f}' height='{bar_h}' rx='4' fill='#9ed9be'/>",
    ]
    if x_avg is not None:
        parts.append(f"<line x1='{x_avg:.1f}' y1='{bar_y-2}' x2='{x_avg:.1f}' y2='{bar_y+bar_h+2}' stroke='#64748b' stroke-width='1.5' stroke-dasharray='2 2'/>")
        parts.append(f"<text x='{x_avg:.1f}' y='{bar_y+bar_h+22}' text-anchor='middle' font-size='9.5' fill='#64748b'>7日均值 {int(round(avg7))}</text>")
    parts.append(f"<circle cx='{x_val:.1f}' cy='{bar_y+bar_h/2:.1f}' r='5' fill='#047857' stroke='#ffffff' stroke-width='2'/>")
    parts.append(f"<text x='{x_val:.1f}' y='{bar_y-5}' text-anchor='middle' font-size='10.5' font-weight='700' fill='#047857'>{int(round(val))}</text>")
    parts.append(f"<text x='{x_low:.1f}' y='{bar_y+bar_h+13}' text-anchor='middle' font-size='9.5' fill='#475569'>{int(round(low))}</text>")
    parts.append(f"<text x='{x_high:.1f}' y='{bar_y+bar_h+13}' text-anchor='middle' font-size='9.5' fill='#475569'>{int(round(high))}</text>")
    parts.append("</svg>")
    return "".join(parts)


def svg_body_battery(points: list[tuple[str, float]]) -> str:
    if len(points) < 2:
        return "<div class='muted' style='padding:26px 0;text-align:center'>暂无足够身体电量曲线数据</div>"
    w, h, pad_l, pad_r, pad_t, pad_b = 310, 128, 28, 12, 18, 22
    pw, ph = w - pad_l - pad_r, h - pad_t - pad_b
    coords = []
    for i, (lbl, val) in enumerate(points):
        x = pad_l + pw * i / max(len(points) - 1, 1)
        y = pad_t + ph * (1 - max(0.0, min(100.0, val)) / 100.0)
        coords.append((x, y, val, lbl))
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _ in coords)
    area = f"{pad_l},{pad_t+ph} " + poly + f" {coords[-1][0]:.1f},{pad_t+ph}"
    peak = max(coords, key=lambda c: c[2])
    last = coords[-1]
    mid_idx = len(coords) // 2

    parts = [
        f"<svg viewBox='0 0 {w} {h}' width='100%' height='{h}'>",
        "<defs><linearGradient id='bbGrad' x1='0' y1='0' x2='0' y2='1'>"
        "<stop offset='0%' stop-color='#2e9e75' stop-opacity='0.38'/>"
        "<stop offset='100%' stop-color='#2e9e75' stop-opacity='0.04'/>"
        "</linearGradient></defs>",
    ]
    for tick in (100, 75, 50, 25, 0):
        ty = pad_t + ph * (1 - tick / 100.0)
        stroke = "#cbd5e1" if tick == 0 else "#edf2f7"
        parts.append(f"<line x1='{pad_l}' y1='{ty:.1f}' x2='{w-pad_r}' y2='{ty:.1f}' stroke='{stroke}'/>")
        parts.append(f"<text x='23' y='{ty+3:.1f}' text-anchor='end' font-size='8.5' fill='#64748b'>{tick}</text>")
    parts.append(f"<polygon points='{area}' fill='url(#bbGrad)'/>")
    parts.append(f"<polyline points='{poly}' fill='none' stroke='#268966' stroke-width='2.2'/>")
    # Peak dot & label
    parts.append(f"<circle cx='{peak[0]:.1f}' cy='{peak[1]:.1f}' r='3.5' fill='#15803d' stroke='#fff' stroke-width='1.5'/>")
    parts.append(f"<text x='{peak[0]:.1f}' y='{max(11, peak[1]-6):.1f}' text-anchor='middle' font-size='9.5' font-weight='700' fill='#15803d'>{int(round(peak[2]))}</text>")
    # Last dot & label
    if abs(last[0] - peak[0]) > 18:
        parts.append(f"<circle cx='{last[0]:.1f}' cy='{last[1]:.1f}' r='3.5' fill='#15803d' stroke='#fff' stroke-width='1.5'/>")
        parts.append(f"<text x='{last[0]:.1f}' y='{max(11, last[1]-7):.1f}' text-anchor='end' font-size='9.5' font-weight='700' fill='#15803d'>{int(round(last[2]))}</text>")
    parts.append(f"<text x='{pad_l}' y='{h-5}' font-size='8.5' fill='#64748b'>{html.escape(points[0][0])}</text>")
    parts.append(f"<text x='{coords[mid_idx][0]:.1f}' y='{h-5}' text-anchor='middle' font-size='8.5' fill='#64748b'>{html.escape(points[mid_idx][0])}</text>")
    parts.append(f"<text x='{w-pad_r}' y='{h-5}' text-anchor='end' font-size='8.5' fill='#64748b'>{html.escape(points[-1][0])}</text>")
    parts.append("</svg>")
    return "".join(parts)


def svg_vo2_trend(points: list[tuple[str, float]]) -> str:
    if len(points) < 2:
        return "<div class='muted' style='padding:18px 0'>暂无近期 VO₂ Max 趋势数据</div>"
    w, h, pad_l, pad_r, pad_t, pad_b = 290, 96, 26, 12, 12, 20
    pw, ph = w - pad_l - pad_r, h - pad_t - pad_b
    vals = [p[1] for p in points]
    y_min = max(20.0, float(int(min(vals)) - 2))
    y_max = float(int(max(vals)) + 3)
    span = max(2.0, y_max - y_min)
    coords = []
    for i, (lbl, val) in enumerate(points):
        x = pad_l + pw * i / max(len(points) - 1, 1)
        y = pad_t + ph * (1 - (val - y_min) / span)
        coords.append((x, y, val, lbl))
    poly = " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _ in coords)
    parts = [f"<svg viewBox='0 0 {w} {h}' width='100%' height='{h}'>"]
    for frac in (0.0, 0.5, 1.0):
        ty = pad_t + ph * frac
        tv = y_max - span * frac
        parts.append(f"<line x1='{pad_l}' y1='{ty:.1f}' x2='{w-pad_r}' y2='{ty:.1f}' stroke='#edf2f7'/>")
        parts.append(f"<text x='21' y='{ty+3:.1f}' text-anchor='end' font-size='8.5' fill='#64748b'>{tv:.0f}</text>")
    parts.append(f"<polyline points='{poly}' fill='none' stroke='#16835c' stroke-width='2'/>")
    for i, (x, y, _, lbl) in enumerate(coords):
        parts.append(f"<circle cx='{x:.1f}' cy='{y:.1f}' r='2.8' fill='#16835c'/>")
        if i == 0 or i == len(coords) - 1 or (len(coords) >= 5 and i == len(coords) // 2):
            anchor = "start" if i == 0 else ("end" if i == len(coords) - 1 else "middle")
            parts.append(f"<text x='{x:.1f}' y='{h-5}' text-anchor='{anchor}' font-size='8.5' fill='#64748b'>{html.escape(lbl)}</text>")
    parts.append("</svg>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Rule-based Intelligent Insights
# ---------------------------------------------------------------------------

def generate_insights(d: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    sl = d["sleep"]
    hrv = d["hrv"]
    hr = d["heart_rate"]
    st = d["stress"]
    vo2 = d["vo2"]
    act = d.get("latest_activity")
    body = d["body"]
    daily = d["daily"]

    bullets: list[tuple[str, str]] = []

    # 1. Sleep
    sl_h = (sl["total_sec"] or 0) / 3600.0
    if sl["bars"]:
        bullets.append((
            "睡眠",
            f"昨晚睡眠 {fmt_hm(sl['total_sec'])}（评分 {sl['score'] or '—'}），近 {len(sl['bars'])} 天中有 {sl['under_7']} 天不足 7 小时、{sl['under_5']} 天不足 5 小时，日均 {fmt_h_short(sl['avg_h'])}。"
        ))
    else:
        bullets.append(("睡眠", f"昨晚睡眠 {fmt_hm(sl['total_sec'])}，建议保持稳定入睡节律，目标 7 小时以上。"))

    # 2. Recovery
    hrv_cn, _ = localize_hrv_status(hrv["status"])
    bullets.append((
        "恢复",
        f"夜间 HRV {hrv['value'] or '—'} ms（{hrv_cn}），静息心率 {hr['resting'] or '—'} bpm"
        + (f"（7日均值 {hr['rhr_7_avg']} bpm）" if hr["rhr_7_avg"] else "")
        + "，自主神经恢复状态" + ("良好。" if hrv_cn in ("平衡", "偏高") else "偏疲劳，注意减量休息。")
    ))

    # 3. Stress
    avg_st = st["avg"]
    if avg_st is not None:
        st_desc = "偏低，精力消耗可控。" if avg_st <= 25 else ("处于正常区间，注意午间短暂放松。" if avg_st <= 50 else "偏高，建议减少晚间高压脑力负荷。")
        bullets.append(("压力", f"今日平均压力 {avg_st}（峰值 {st['max'] or '—'}），{st_desc}"))

    # 4. Training / VO2
    if vo2["value"] or act:
        parts = []
        if vo2["value"]:
            parts.append(f"最大摄氧量 {vo2['value']:.1f} ml/kg/min")
        if act:
            load_str = f"（训练负荷 {act['training_load']:.0f}）" if act.get("training_load") else ""
            parts.append(f"近期一次重点训练为 {act['type_cn']}「{act['name']}」{load_str}，时长 {act['duration']}")
        bullets.append(("运动", "，".join(parts) + "，可结合今日恢复状态安排健身或网球强度。"))

    # 5. Body composition
    if body["weight_kg"]:
        stale_note = ""
        try:
            days_ago = (dt.date.fromisoformat(d["date_iso"]) - dt.date.fromisoformat(body["date"][:10])).days
            if days_ago >= 21:
                stale_note = f"，已超过 {days_ago} 天未更新，建议近期再次称重记录。"
            else:
                stale_note = "，数据记录及时。"
        except Exception:
            stale_note = "。"
        bf = f"、体脂率 {body['body_fat']}%" if body["body_fat"] else ""
        bullets.append(("体重", f"最新记录 {body['weight_kg']} kg{bf}{stale_note}"))

    # 6. Sedentary
    if daily["sedentary_sec"]:
        bullets.append(("久坐", f"今日久坐 {fmt_hm(daily['sedentary_sec'])}，建议每 45–60 分钟起身活动 3–5 分钟，拉伸肩颈与髋部。"))

    # Headline conclusion
    if sl["under_7"] >= 8 and hrv_cn in ("平衡", "偏高"):
        conclusion = "结论：今天的生理恢复状态不错，但长期最值得改善的仍然是睡眠规律性，而非盲目拉高训练强度。"
    elif sl_h < 6.5 or hrv_cn in ("偏低", "失衡", "较差"):
        conclusion = "结论：当前恢复储备偏紧，今天建议以低强度有氧、拉伸或技术练习为主，优先把今晚睡眠补足。"
    else:
        conclusion = "结论：整体恢复与精力状态均衡，适合按计划安排力量健身或网球训练，同时继续守住 7 小时睡眠底线。"

    return conclusion, bullets


# ---------------------------------------------------------------------------
# Data Collection from Garmin Personal API
# ---------------------------------------------------------------------------

def build_report_data() -> tuple[dict[str, Any], dict[str, Any]]:
    now = dt.datetime.now(REPORT_TZ)
    today = now.date()
    today_s = today.isoformat()
    start_20 = (today - dt.timedelta(days=19)).isoformat()
    start_7 = (today - dt.timedelta(days=6)).isoformat()
    start_30 = (today - dt.timedelta(days=29)).isoformat()
    start_90 = (today - dt.timedelta(days=89)).isoformat()
    debug_log: dict[str, Any] = {"generated_at": now.isoformat(), "timezone": str(REPORT_TZ)}

    import requests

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
    vo2_30 = safe_get(session, f"/metrics-service/metrics/maxmet/daily/{start_30}/{today_s}", None, debug_log, "vo2_30")
    weights = safe_get(session, f"/weight-service/weight/range/{start_90}/{today_s}", {"includeAll": "true"}, debug_log, "weights")
    fitness_age = safe_get(session, f"/fitnessage-service/fitnessage/v2/{today_s}", None, debug_log, "fitness_age") or {}
    activities = safe_get(
        session,
        "/activitylist-service/activities/search/activities",
        {"start": 0, "limit": 10},
        debug_log,
        "activities",
    )

    # Parse Sleep (兼容扁平结构与 dailySleepDTO 包装，单日为空时回退至 sleep_20 最新有效记录)
    raw_sleep_list = sleep_20 if isinstance(sleep_20, list) else (sleep_20 or {}).get("dailySleepSummaries", [])
    sleep_rec = extract_sleep_record(sleep_today, raw_sleep_list or [])
    sleep_sec = pick_first(sleep_rec, "sleepTimeSeconds", "durationInSeconds") or 0
    deep_sec = pick_first(sleep_rec, "deepSleepSeconds") or 0
    light_sec = pick_first(sleep_rec, "lightSleepSeconds") or 0
    rem_sec = pick_first(sleep_rec, "remSleepSeconds") or 0
    awake_sec = pick_first(sleep_rec, "awakeSleepSeconds") or 0
    sleep_score = extract_sleep_score(sleep_rec, sleep_today)
    sleep_hr = pick_first(sleep_rec, "avgHeartRate", "averageHeartRate", "avgSleepHeartRate") or (
        pick_first(sleep_today, "avgHeartRate", "avgSleepHeartRate") if isinstance(sleep_today, dict) else None
    )
    bed_time = fmt_clock(pick_first(sleep_rec, "sleepStartTimestampGMT", "sleepStartTimestampLocal"), REPORT_TZ)
    wake_time = fmt_clock(pick_first(sleep_rec, "sleepEndTimestampGMT", "sleepEndTimestampLocal"), REPORT_TZ)

    sleep_bars: list[dict[str, Any]] = []
    for row in raw_sleep_list or []:
        if not isinstance(row, dict):
            continue
        inner = row.get("dailySleepDTO") if isinstance(row.get("dailySleepDTO"), dict) else row
        sec = pick_first(inner, "sleepTimeSeconds", "durationInSeconds") or pick_first(row, "sleepTimeSeconds", "durationInSeconds") or 0
        cdate = pick_first(inner, "calendarDate") or pick_first(row, "calendarDate") or ""
        if cdate and sec > 0:
            sleep_bars.append({"label": cdate[5:].lstrip("0").replace("-0", "/").replace("-", "/"), "hours": sec / 3600.0})

    under_7 = sum(1 for x in sleep_bars if x["hours"] < 7)
    under_5 = sum(1 for x in sleep_bars if x["hours"] < 5)
    avg_sleep_h = (sum(x["hours"] for x in sleep_bars) / len(sleep_bars)) if sleep_bars else 0.0

    # Parse HRV
    hrv_summary = hrv_today.get("hrvSummary") if isinstance(hrv_today, dict) else {}
    hrv_summary = hrv_summary or {}
    hrv_val = hrv_summary.get("lastNightAvg")
    hrv_status = hrv_summary.get("status") or "—"
    hrv_7_avg = hrv_summary.get("weeklyAvg")
    baseline = hrv_summary.get("baseline") or {}

    # Parse Daily Summary & Stress Breakdown (兼容 v2 嵌套结构 {"data": [...]} 与旧版扁平结构)
    if isinstance(summaries_7, list):
        sum_list = summaries_7
    elif isinstance(summaries_7, dict):
        sum_list = summaries_7.get("data") or summaries_7.get("dailySummaries") or []
    else:
        sum_list = []

    today_sum: dict[str, Any] = {}
    for row in sum_list or []:
        if isinstance(row, dict) and row.get("calendarDate") == today_s:
            today_sum = row
            break
    if not today_sum and sum_list:
        today_sum = sum_list[-1] if isinstance(sum_list[-1], dict) else {}

    hr_obj = today_sum.get("heartRate") if isinstance(today_sum.get("heartRate"), dict) else {}
    st_obj = today_sum.get("stress") if isinstance(today_sum.get("stress"), dict) else {}
    mv_obj = today_sum.get("movement") if isinstance(today_sum.get("movement"), dict) else {}
    steps_obj = mv_obj.get("steps") if isinstance(mv_obj.get("steps"), dict) else {}
    cal_obj = today_sum.get("calories") if isinstance(today_sum.get("calories"), dict) else {}
    resp_obj = today_sum.get("respiration") if isinstance(today_sum.get("respiration"), dict) else {}
    bb_sum_obj = today_sum.get("bodyBattery") if isinstance(today_sum.get("bodyBattery"), dict) else {}

    rhr = today_sum.get("restingHeartRate") or hr_obj.get("restingValue") or hr_today.get("restingHeartRate")
    min_hr = today_sum.get("minHeartRate") or hr_obj.get("minValue") or hr_today.get("minHeartRate")
    max_hr = today_sum.get("maxHeartRate") or hr_obj.get("maxValue") or hr_today.get("maxHeartRate")

    avg_stress = today_sum.get("averageStressLevel") if today_sum.get("averageStressLevel") is not None else st_obj.get("avgLevel")
    max_stress = today_sum.get("maxStressLevel") if today_sum.get("maxStressLevel") is not None else st_obj.get("maxLevel")
    rest_st = today_sum.get("restStressDuration") or ((st_obj.get("restDurationInMillis") or 0) / 1000.0)
    low_st = today_sum.get("lowStressDuration") or ((st_obj.get("lowStressDurationInMillis") or 0) / 1000.0)
    med_st = today_sum.get("mediumStressDuration") or ((st_obj.get("mediumStressDurationInMillis") or 0) / 1000.0)
    high_st = today_sum.get("highStressDuration") or ((st_obj.get("highStressDurationInMillis") or 0) / 1000.0)
    other_st = (
        (today_sum.get("activityStressDuration") or ((st_obj.get("activityDurationInMillis") or 0) / 1000.0))
        + (today_sum.get("uncategorizedStressDuration") or ((st_obj.get("uncategorizedDurationInMillis") or 0) / 1000.0))
    )

    steps = today_sum.get("totalSteps") if today_sum.get("totalSteps") is not None else steps_obj.get("value")
    dist_m = today_sum.get("totalDistanceMeters") if today_sum.get("totalDistanceMeters") is not None else (steps_obj.get("distanceInMeters") or 0)
    dist_km = dist_m / 1000.0
    active_kcal = today_sum.get("activeKilocalories") if today_sum.get("activeKilocalories") is not None else cal_obj.get("burnedActive")
    total_kcal = today_sum.get("totalKilocalories") if today_sum.get("totalKilocalories") is not None else cal_obj.get("burnedTotal")
    sedentary_sec = today_sum.get("sedentarySeconds") or 0
    resp_avg = (
        today_sum.get("averageWakingRespirationValue")
        or today_sum.get("averageRespirationValue")
        or resp_obj.get("avgValue")
    )

    rhr_vals = []
    for r in sum_list or []:
        if not isinstance(r, dict):
            continue
        rv = r.get("restingHeartRate") or (r.get("heartRate") or {}).get("restingValue")
        if rv:
            rhr_vals.append(rv)
    rhr_7_avg = (
        round(sum(rhr_vals) / len(rhr_vals), 1)
        if rhr_vals
        else hr_today.get("lastSevenDaysAvgRestingHeartRate")
    )

    # Parse Body Battery
    bb_row = battery_today[0] if isinstance(battery_today, list) and battery_today else (battery_today or {})
    bb_charged = (bb_row.get("charged") if isinstance(bb_row, dict) else None)
    if bb_charged is None:
        bb_charged = bb_sum_obj.get("chargedValue")
    bb_drained = (bb_row.get("drained") if isinstance(bb_row, dict) else None)
    if bb_drained is None:
        bb_drained = bb_sum_obj.get("drainedValue")
    bb_points: list[tuple[str, float]] = []
    if isinstance(bb_row, dict):
        for pt in bb_row.get("bodyBatteryValuesArray") or []:
            if isinstance(pt, list) and len(pt) >= 2 and pt[1] is not None:
                bb_points.append((fmt_clock(pt[0], REPORT_TZ), float(pt[1])))
    bb_current = bb_points[-1][1] if bb_points else bb_sum_obj.get("latestValue")
    bb_max = max((p[1] for p in bb_points), default=bb_sum_obj.get("maxValue"))

    # Parse VO2 Max (generic/running + cycling)
    vo2_points: list[tuple[str, float]] = []
    vo2_val = None
    vo2_date = "—"
    vo2_label = "综合 VO₂ Max"
    sec_vo2_val = None
    sec_vo2_date = "—"
    sec_vo2_label = None
    if isinstance(vo2_30, list):
        for row in vo2_30:
            if not isinstance(row, dict):
                continue
            gen = row.get("generic") or {}
            cyc = row.get("cycling") or {}
            gv = gen.get("vo2MaxPreciseValue") or gen.get("vo2MaxValue")
            gd = gen.get("calendarDate")
            cv = cyc.get("vo2MaxPreciseValue") or cyc.get("vo2MaxValue")
            cd = cyc.get("calendarDate")
            if gv and gd:
                vo2_points.append((gd[5:].replace("-", "/"), float(gv)))
                vo2_val, vo2_date, vo2_label = float(gv), gd, "跑步/综合 VO₂ Max"
                if cv and cd:
                    sec_vo2_val, sec_vo2_date, sec_vo2_label = float(cv), cd, "骑行 VO₂ Max"
            elif cv and cd:
                vo2_points.append((cd[5:].replace("-", "/"), float(cv)))
                vo2_val, vo2_date, vo2_label = float(cv), cd, "骑行 VO₂ Max"

    vo2_change_pct = None
    if len(vo2_points) >= 2 and vo2_points[0][1] > 0:
        vo2_change_pct = round((vo2_points[-1][1] - vo2_points[0][1]) * 100.0 / vo2_points[0][1], 1)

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

    # Pick notable recent activity (highest training load or duration among last 10)
    latest_act = None
    if isinstance(activities, list) and activities:
        scored = sorted(
            [a for a in activities if isinstance(a, dict)],
            key=lambda a: (a.get("activityTrainingLoad") or 0, a.get("duration") or 0),
            reverse=True,
        )
        latest_act = scored[0] if scored else activities[0]

    act_data = None
    if latest_act:
        tkey = (latest_act.get("activityType") or {}).get("typeKey")
        act_data = {
            "name": latest_act.get("activityName") or localize_activity_type(tkey),
            "type_cn": localize_activity_type(tkey),
            "date": (latest_act.get("startTimeLocal") or "")[:10],
            "distance_km": round((latest_act.get("distance") or 0) / 1000.0, 2),
            "calories": latest_act.get("calories"),
            "duration": fmt_hm(latest_act.get("duration")),
            "elevation_m": int(round(latest_act.get("elevationGain") or 0)),
            "avg_hr": int(round(latest_act["averageHR"])) if latest_act.get("averageHR") else None,
            "max_hr": int(round(latest_act["maxHR"])) if latest_act.get("maxHR") else None,
            "aerobic_te": round(latest_act["aerobicTrainingEffect"], 1) if latest_act.get("aerobicTrainingEffect") is not None else None,
            "anaerobic_te": round(latest_act["anaerobicTrainingEffect"], 1) if latest_act.get("anaerobicTrainingEffect") is not None else None,
            "training_load": round(latest_act["activityTrainingLoad"], 1) if latest_act.get("activityTrainingLoad") is not None else None,
        }

    return {
        "generated_at": now.strftime("%H:%M"),
        "generated_full": now.strftime("%Y-%m-%d %H:%M"),
        "date_label": f"{today.month}月{today.day}日",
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
        "stress": {
            "avg": avg_stress,
            "max": max_stress,
            "rest_sec": rest_st,
            "low_sec": low_st,
            "med_sec": med_st,
            "high_sec": high_st,
            "other_sec": other_st,
        },
        "body_battery": {
            "current": bb_current,
            "max": bb_max,
            "charged": bb_charged,
            "drained": bb_drained,
            "points": bb_points,
        },
        "vo2": {
            "label": vo2_label,
            "value": vo2_val,
            "date": vo2_date,
            "change_pct": vo2_change_pct,
            "points": vo2_points,
            "secondary_label": sec_vo2_label,
            "secondary_value": sec_vo2_val,
            "secondary_date": sec_vo2_date,
        },
        "body": {
            "weight_kg": weight_kg,
            "body_fat": body_fat,
            "date": weight_date,
            "fitness_age": round(f_age, 1) if isinstance(f_age, (int, float)) else f_age,
            "age": c_age,
        },
        "daily": {
            "steps": steps,
            "dist_km": round(dist_km, 2),
            "active_kcal": active_kcal,
            "total_kcal": total_kcal,
            "sedentary_sec": sedentary_sec,
            "resp_avg": round(resp_avg, 1) if isinstance(resp_avg, (int, float)) else resp_avg,
        },
        "latest_activity": act_data,
    }, debug_log


def build_demo_data() -> dict[str, Any]:
    now = dt.datetime.now(REPORT_TZ)
    today = now.date()
    demo_hours = [5.4, 5.9, 7.6, 5.8, 3.9, 8.1, 5.8, 5.9, 5.7, 7.8, 5.6, 7.7, 6.2, 7.5, 5.7, 6.0, 8.2, 6.2, 5.9, 7.67]
    bars = []
    for idx, hrs in enumerate(demo_hours):
        d = today - dt.timedelta(days=len(demo_hours) - 1 - idx)
        bars.append({"label": f"{d.month}/{d.day}", "hours": hrs})
    return {
        "generated_at": now.strftime("%H:%M"),
        "generated_full": now.strftime("%Y-%m-%d %H:%M"),
        "date_label": f"{today.month}月{today.day}日",
        "date_iso": today.isoformat(),
        "timezone": "北京时间",
        "profile_tag": PROFILE_TAG,
        "sleep": {
            "score": 90,
            "total_sec": 7 * 3600 + 40 * 60,
            "deep_sec": 1 * 3600 + 14 * 60,
            "light_sec": 4 * 3600 + 2 * 60,
            "rem_sec": 2 * 3600 + 24 * 60,
            "awake_sec": 13 * 60,
            "avg_hr": 54,
            "bed_time": "00:57",
            "wake_time": "08:50",
            "bars": bars,
            "under_7": sum(1 for x in bars if x["hours"] < 7),
            "under_5": sum(1 for x in bars if x["hours"] < 5),
            "avg_h": round(sum(x["hours"] for x in bars) / len(bars), 2),
        },
        "hrv": {"value": 71, "status": "BALANCED", "weekly_avg": 59, "baseline_low": 47, "baseline_high": 83},
        "heart_rate": {"resting": 50, "rhr_7_avg": 52, "min": 46, "max": 128},
        "stress": {
            "avg": 19,
            "max": 97,
            "rest_sec": 14 * 3600 + 36 * 60,
            "low_sec": 2 * 3600 + 57 * 60,
            "med_sec": 21 * 60,
            "high_sec": 4 * 60,
            "other_sec": 2 * 3600 + 30 * 60,
        },
        "body_battery": {
            "current": 44,
            "max": 95,
            "charged": 69,
            "drained": 51,
            "points": [("00:00", 42), ("03:00", 62), ("06:00", 83), ("08:30", 95), ("12:00", 78), ("15:00", 64), ("18:00", 51), ("20:30", 44)],
        },
        "vo2": {
            "label": "综合 VO₂ Max",
            "value": 51.8,
            "date": (today - dt.timedelta(days=5)).isoformat(),
            "change_pct": 1.6,
            "points": [("11/28", 51.0), ("12/05", 51.2), ("12/08", 51.4), ("12/10", 51.5), ("12/13", 51.7), ("12/18", 51.8)],
            "secondary_label": "跑步类 VO₂ Max",
            "secondary_value": 53.2,
            "secondary_date": (today - dt.timedelta(days=12)).isoformat(),
        },
        "body": {"weight_kg": 68.5, "body_fat": 17.8, "date": (today - dt.timedelta(days=14)).isoformat(), "fitness_age": 29.4, "age": 33},
        "daily": {"steps": 8420, "dist_km": 6.45, "active_kcal": 486, "total_kcal": 2180, "sedentary_sec": 9 * 3600 + 25 * 60, "resp_avg": 15.5},
        "latest_activity": {
            "name": "网球单打对抗",
            "type_cn": "网球",
            "date": (today - dt.timedelta(days=2)).isoformat(),
            "distance_km": 4.82,
            "calories": 685,
            "duration": "1小时35分",
            "elevation_m": 0,
            "avg_hr": 146,
            "max_hr": 182,
            "aerobic_te": 3.8,
            "anaerobic_te": 2.9,
            "training_load": 148.0,
        },
    }


# ---------------------------------------------------------------------------
# HTML Renderer (High-res Dashboard Card)
# ---------------------------------------------------------------------------

def render_html(d: dict[str, Any]) -> str:
    sl = d["sleep"]
    tot_sl = max(1, sl["total_sec"])
    dp_pct, lt_pct, rm_pct = sl["deep_sec"] * 100 / tot_sl, sl["light_sec"] * 100 / tot_sl, sl["rem_sec"] * 100 / tot_sl

    hrv = d["hrv"]
    hrv_cn, hrv_tone = localize_hrv_status(hrv["status"])
    hrv_delta_note = f"7天均值 {hrv['weekly_avg'] or '—'} ms"
    if hrv["value"] and hrv["weekly_avg"]:
        pct = (hrv["value"] - hrv["weekly_avg"]) * 100.0 / hrv["weekly_avg"]
        hrv_delta_note = f"较7天均值{'高' if pct >= 0 else '低'} {abs(pct):.1f}%"

    hr = d["heart_rate"]
    rhr_badge = ""
    if hr["resting"] and hr["rhr_7_avg"]:
        diff = round(hr["resting"] - hr["rhr_7_avg"], 1)
        if diff <= 0:
            rhr_badge = f"<span class='pill-green'>较7日均值低 {abs(diff):g} bpm</span>"
        else:
            rhr_badge = f"<span class='pill-amber'>较7日均值高 {diff:g} bpm</span>"

    st = d["stress"]
    st_tot = max(1, st["rest_sec"] + st["low_sec"] + st["med_sec"] + st["high_sec"] + st["other_sec"])
    st_items = [
        ("休息状态", "#4998e0", st["rest_sec"]),
        ("低压力", "#7cc2f5", st["low_sec"]),
        ("中压力", "#f0a943", st["med_sec"]),
        ("高压力", "#df5a50", st["high_sec"]),
        ("活动及未分类", "#a8b3c2", st["other_sec"]),
    ]
    st_bar_html = "".join(
        f"<div style='width:{sec*100/st_tot:.1f}%;background:{col}'></div>"
        for _, col, sec in st_items if sec > 0
    ) or "<div style='width:100%;background:#e2e8f0'></div>"
    st_rows_html = "".join(
        f"<div class='s-row'><span><i class='dot' style='background:{col}'></i>{name}</span>"
        f"<span class='s-right'><b>{fmt_hm(sec)}</b><small>{sec*100/st_tot:.1f}%</small></span></div>"
        for name, col, sec in st_items
    )

    bb = d["body_battery"]
    bb_cur = int(round(bb["current"])) if bb["current"] is not None else "—"
    bb_max = int(round(bb["max"])) if bb["max"] is not None else "—"

    vo2 = d["vo2"]
    vo2_chg_html = ""
    if vo2["change_pct"] is not None:
        cls = "chg-pos" if vo2["change_pct"] >= 0 else "chg-neg"
        sign = "+" if vo2["change_pct"] > 0 else ""
        vo2_chg_html = f"<div class='vo2-chg'><div class='muted' style='font-size:10px'>期间变化</div><div class='{cls}'>{sign}{vo2['change_pct']}%</div></div>"

    act = d.get("latest_activity")
    if act:
        act_rows = []
        if act["distance_km"] and act["distance_km"] > 0:
            act_rows.append(("活动距离", f"{act['distance_km']:.2f} km"))
        if act["calories"]:
            act_rows.append(("消耗热量", f"{int(act['calories'])} kcal"))
        act_rows.append(("训练时长", act["duration"]))
        if act["elevation_m"] and act["elevation_m"] > 0:
            act_rows.append(("累计爬升", f"{act['elevation_m']:,} m"))
        if act["avg_hr"]:
            act_rows.append(("平均心率", f"{act['avg_hr']} bpm"))
        if act["max_hr"]:
            act_rows.append(("最大心率", f"{act['max_hr']} bpm"))
        if act["aerobic_te"] is not None:
            act_rows.append(("有氧训练效果", f"{act['aerobic_te']:.1f}"))
        if act["anaerobic_te"] is not None:
            act_rows.append(("无氧训练效果", f"{act['anaerobic_te']:.1f}"))
        if act["training_load"] is not None:
            act_rows.append(("训练负荷", f"{act['training_load']:.1f}"))
        act_html = (
            f"<div class='sub-head'>近期一次重点训练 ({fmt_cn_date(act['date'])}) · {html.escape(act['type_cn'])}</div>"
            f"<div class='act-name'>{html.escape(act['name'])}</div>"
            + "".join(f"<div class='kv-row'><span>{k}</span><b>{html.escape(str(v))}</b></div>" for k, v in act_rows[:7])
        )
    else:
        act_html = "<div class='sub-head'>近期重点训练</div><div class='muted' style='padding:24px 0'>近阶段暂无同步运动记录</div>"

    conclusion, bullets = generate_insights(d)
    bullets_html = "".join(f"<li><b>{html.escape(k)}：</b>{html.escape(v)}</li>" for k, v in bullets)

    body = d["body"]
    daily = d["daily"]
    hrv_pill_cls = {"green": "pill-green", "amber": "pill-amber", "red": "pill-red"}.get(hrv_tone, "pill-gray")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>个人健康日报 | {html.escape(d["date_label"])}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; padding: 18px; background: #e8eef4;
    font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", -apple-system, BlinkMacSystemFont, sans-serif;
    color: #16202a;
    -webkit-font-smoothing: antialiased;
  }}
  .page {{
    width: 1020px; margin: 0 auto; background: #f4f7fa;
    border-radius: 16px; padding: 20px 22px 22px;
    border: 1px solid #dde6ef;
  }}
  .header {{
    display: flex; justify-content: space-between; align-items: flex-start;
    margin-bottom: 14px;
  }}
  .h-title {{ font-size: 27px; font-weight: 800; letter-spacing: -0.4px; color: #0f172a; line-height: 1.2; }}
  .h-sub {{ font-size: 12px; color: #64748b; margin-top: 5px; }}
  .h-pill {{
    background: #e6edf5; color: #334155; font-size: 12.5px; font-weight: 600;
    padding: 7px 14px; border-radius: 10px; border: 1px solid #d5e0ec;
  }}

  /* Top 6 KPI cards */
  .kpis {{ display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px; margin-bottom: 14px; }}
  .kpi {{
    background: #ffffff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 12px 13px;
  }}
  .kpi-k {{ font-size: 12px; color: #475569; font-weight: 600; }}
  .kpi-v {{ font-size: 28px; font-weight: 800; margin: 6px 0 3px; line-height: 1.05; color: #16835c; }}
  .kpi-v.dark {{ color: #0f172a; }}
  .kpi-u {{ font-size: 12.5px; font-weight: 500; color: #64748b; margin-left: 2px; }}
  .kpi-n {{ font-size: 10.5px; color: #64748b; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}

  /* Main 2-column grid */
  .main-grid {{ display: grid; grid-template-columns: 356px 1fr; gap: 12px; align-items: start; }}
  .col {{ display: flex; flex-direction: column; gap: 12px; }}
  .card {{
    background: #ffffff; border: 1px solid #e2e8f0; border-radius: 13px; padding: 14px 15px;
  }}
  .card-title {{
    display: flex; align-items: center; justify-content: space-between;
    font-size: 14.5px; font-weight: 800; color: #0f172a; margin-bottom: 10px;
  }}
  .card-title .ico {{
    display: inline-flex; align-items: center; justify-content: center;
    width: 22px; height: 22px; border-radius: 6px; background: #e8f1fb; color: #2b6cb0;
    margin-right: 7px; font-size: 12px;
  }}
  .card-title-left {{ display: flex; align-items: center; }}

  .muted {{ color: #64748b; font-size: 11.5px; }}
  .big-sleep {{ font-size: 26px; font-weight: 800; color: #0f172a; margin: 3px 0 10px; }}
  .stage-bar {{ display: flex; height: 18px; border-radius: 7px; overflow: hidden; background: #e2e8f0; margin-bottom: 10px; }}
  .s-row {{
    display: flex; justify-content: space-between; align-items: center;
    font-size: 12px; padding: 4px 0; color: #334155;
  }}
  .s-right {{ display: flex; gap: 12px; align-items: baseline; }}
  .s-right small {{ color: #64748b; width: 38px; text-align: right; font-size: 11px; }}
  .dot {{ display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 7px; vertical-align: middle; }}
  .divider {{ border: none; border-top: 1px solid #edf2f7; margin: 9px 0; }}
  .kv-row {{
    display: flex; justify-content: space-between; align-items: center;
    font-size: 12px; padding: 4px 0; color: #475569;
  }}
  .kv-row b {{ color: #0f172a; font-weight: 700; }}

  .legend {{ display: flex; justify-content: center; gap: 14px; font-size: 10.5px; color: #64748b; margin: 2px 0 10px; }}
  .mini-3 {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }}
  .mini-box {{ background: #f4f7fa; border-radius: 9px; padding: 8px 6px; text-align: center; }}
  .mini-k {{ font-size: 10.5px; color: #64748b; }}
  .mini-v {{ font-size: 15px; font-weight: 800; margin-top: 3px; color: #0f172a; }}

  /* Body comp 2x2 */
  .body-2x2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 9px; }}
  .b-tile {{ background: #f6f9fc; border: 1px solid #eaf0f6; border-radius: 10px; padding: 10px 11px; }}
  .b-tile .k {{ font-size: 11.5px; color: #64748b; }}
  .b-tile .v {{ font-size: 23px; font-weight: 800; color: #0f172a; margin-top: 4px; }}
  .b-tile .v.green {{ color: #16835c; }}
  .b-tile .u {{ font-size: 12px; font-weight: 600; color: #475569; margin-left: 2px; }}
  .b-tile .d {{ font-size: 10.5px; color: #64748b; margin-top: 3px; }}

  /* Right column splits */
  .split-2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}
  .split-auto {{ display: grid; grid-template-columns: 1.15fr 0.85fr; gap: 14px; align-items: start; }}
  .pill-green {{ display: inline-block; background: #dcfce7; color: #15803d; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; margin-left: 6px; }}
  .pill-amber {{ display: inline-block; background: #fef3c7; color: #b45309; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; margin-left: 6px; }}
  .pill-red {{ display: inline-block; background: #fee2e2; color: #b91c1c; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; margin-left: 6px; }}
  .pill-gray {{ display: inline-block; background: #e2e8f0; color: #475569; font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; margin-left: 6px; }}

  .num-lg {{ font-size: 24px; font-weight: 800; color: #0f172a; }}
  .num-lg.green {{ color: #16835c; }}
  .num-u {{ font-size: 12px; color: #64748b; font-weight: 500; margin-left: 2px; }}
  .stress-top {{ display: flex; gap: 28px; margin-bottom: 8px; }}
  .sub-head {{ font-size: 12px; font-weight: 700; color: #334155; margin-bottom: 5px; }}
  .act-name {{ font-size: 11.5px; color: #64748b; margin-bottom: 6px; }}
  .vo2-top {{ display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 4px; }}
  .vo2-chg {{ text-align: right; }}
  .chg-pos {{ color: #16835c; font-weight: 800; font-size: 15px; }}
  .chg-neg {{ color: #dc2626; font-weight: 800; font-size: 15px; }}

  /* Insights */
  .concl {{
    display: flex; align-items: center; gap: 9px;
    background: #eef9f2; border: 1px solid #cbead7; border-radius: 10px;
    padding: 9px 12px; font-size: 12.5px; font-weight: 700; color: #14532d;
    margin-bottom: 10px; line-height: 1.45;
  }}
  .concl-dot {{
    flex-shrink: 0; width: 18px; height: 18px; border-radius: 50%;
    background: #16835c; color: #fff; font-size: 11px;
    display: inline-flex; align-items: center; justify-content: center;
  }}
  .bullets {{ margin: 0; padding-left: 16px; font-size: 12px; color: #334155; line-height: 1.62; }}
  .bullets li {{ margin-bottom: 3px; }}
  .bullets b {{ color: #0f172a; }}

  /* Weights & checklist */
  .w-item {{ margin-bottom: 8px; }}
  .w-item:last-child {{ margin-bottom: 0; }}
  .w-top {{ display: flex; justify-content: space-between; font-size: 11.5px; color: #334155; margin-bottom: 4px; }}
  .w-track {{ height: 7px; border-radius: 99px; background: #e8eef5; overflow: hidden; }}
  .w-fill {{ height: 100%; border-radius: 99px; }}
  .chk {{ display: flex; align-items: center; gap: 8px; font-size: 12px; color: #334155; padding: 5.5px 0; }}
  .chk-box {{ width: 14px; height: 14px; border: 1.5px solid #cbd5e1; border-radius: 4px; flex-shrink: 0; background: #fff; }}
</style>
</head>
<body>
<div class="page">
  <!-- Header -->
  <div class="header">
    <div>
      <div class="h-title">个人健康日报 | {html.escape(d["date_label"])}</div>
      <div class="h-sub">数据来源: Garmin Personal API，今日健康汇总截至 {html.escape(d["generated_at"])} ({html.escape(d["timezone"])})</div>
    </div>
    <div class="h-pill">{html.escape(d["profile_tag"])}</div>
  </div>

  <!-- Top 6 KPIs -->
  <div class="kpis">
    <div class="kpi">
      <div class="kpi-k">睡眠评分</div>
      <div class="kpi-v">{sl["score"] if sl["score"] is not None else "—"}<span class="kpi-u">/100</span></div>
      <div class="kpi-n">{sleep_quality_note(sl["score"])}</div>
    </div>
    <div class="kpi">
      <div class="kpi-k">夜间 HRV</div>
      <div class="kpi-v dark">{hrv["value"] if hrv["value"] is not None else "—"}<span class="kpi-u">ms</span></div>
      <div class="kpi-n">{hrv_delta_note}</div>
    </div>
    <div class="kpi">
      <div class="kpi-k">静息心率</div>
      <div class="kpi-v dark">{hr["resting"] if hr["resting"] is not None else "—"}<span class="kpi-u">bpm</span></div>
      <div class="kpi-n">7天均值 {hr["rhr_7_avg"] or "—"} bpm</div>
    </div>
    <div class="kpi">
      <div class="kpi-k">今日平均压力</div>
      <div class="kpi-v">{st["avg"] if st["avg"] is not None else "—"}<span class="kpi-u">/100</span></div>
      <div class="kpi-n">{stress_label(st["avg"])}</div>
    </div>
    <div class="kpi">
      <div class="kpi-k">身体电量</div>
      <div class="kpi-v">{bb_cur}<span class="kpi-u">/100</span></div>
      <div class="kpi-n">峰值 {bb_max}，今日消耗 {bb["drained"] or 0}</div>
    </div>
    <div class="kpi">
      <div class="kpi-k">{html.escape(vo2["label"].replace("跑步/", ""))}</div>
      <div class="kpi-v dark">{f'{vo2["value"]:.1f}' if vo2["value"] else "—"}</div>
      <div class="kpi-n">ml/kg/min · {fmt_cn_date(vo2["date"])}</div>
    </div>
  </div>

  <!-- Main Asymmetric 2-Column Layout -->
  <div class="main-grid">
    <!-- Left Column -->
    <div class="col">
      <!-- Sleep Analysis -->
      <div class="card">
        <div class="card-title"><span class="card-title-left"><span class="ico">☾</span>睡眠分析（最高优先级）</span></div>
        <div class="muted">昨晚睡眠时长</div>
        <div class="big-sleep">{fmt_hm(sl["total_sec"], space=True)}</div>
        <div class="stage-bar">
          <div style="width:{dp_pct:.1f}%;background:#3f46a5"></div>
          <div style="width:{lt_pct:.1f}%;background:#6595e3"></div>
          <div style="width:{rm_pct:.1f}%;background:#9378e6"></div>
        </div>
        <div class="s-row"><span><i class="dot" style="background:#3f46a5"></i>深度睡眠</span><span class="s-right"><b>{fmt_hm(sl["deep_sec"])}</b><small>{dp_pct:.1f}%</small></span></div>
        <div class="s-row"><span><i class="dot" style="background:#6595e3"></i>浅度睡眠</span><span class="s-right"><b>{fmt_hm(sl["light_sec"])}</b><small>{lt_pct:.1f}%</small></span></div>
        <div class="s-row"><span><i class="dot" style="background:#9378e6"></i>REM 睡眠</span><span class="s-right"><b>{fmt_hm(sl["rem_sec"])}</b><small>{rm_pct:.1f}%</small></span></div>
        <hr class="divider"/>
        <div class="kv-row"><span>入睡时间</span><b>{sl["bed_time"]}</b></div>
        <div class="kv-row"><span>起床时间</span><b>{sl["wake_time"]}</b></div>
        <div class="kv-row"><span>夜间清醒</span><b>{fmt_hm(sl["awake_sec"])}</b></div>
        <div class="kv-row"><span>睡眠平均心率</span><b>{sl["avg_hr"] or "—"} bpm</b></div>
        <hr class="divider"/>
        <div style="font-size:13px;font-weight:700;margin-bottom:4px">最近20天实际睡眠时长</div>
        {svg_sleep_bars(sl["bars"])}
        <div class="legend">
          <span><i class="dot" style="background:#de645c"></i>不足6小时</span>
          <span><i class="dot" style="background:#eab34c"></i>6-7小时</span>
          <span><i class="dot" style="background:#43a680"></i>7小时以上</span>
        </div>
        <div class="mini-3">
          <div class="mini-box"><div class="mini-k">日均睡眠</div><div class="mini-v">{fmt_h_short(sl["avg_h"])}</div></div>
          <div class="mini-box"><div class="mini-k">不足7小时</div><div class="mini-v" style="color:#c83e37">{sl["under_7"]} 天</div></div>
          <div class="mini-box"><div class="mini-k">不足5小时</div><div class="mini-v" style="color:#c83e37">{sl["under_5"]} 天</div></div>
        </div>
      </div>

      <!-- Body Composition -->
      <div class="card">
        <div class="card-title"><span class="card-title-left"><span class="ico">⚖</span>体重与身体成分</span></div>
        <div class="body-2x2">
          <div class="b-tile">
            <div class="k">体重</div>
            <div class="v">{body["weight_kg"] or "—"}<span class="u">kg</span></div>
            <div class="d">{fmt_cn_date(body["date"])}测量</div>
          </div>
          <div class="b-tile">
            <div class="k">体脂率</div>
            <div class="v">{body["body_fat"] or "—"}<span class="u">%</span></div>
            <div class="d">{fmt_cn_date(body["date"])}测量</div>
          </div>
          <div class="b-tile">
            <div class="k">实际年龄</div>
            <div class="v">{body["age"] or "—"}<span class="u">岁</span></div>
          </div>
          <div class="b-tile">
            <div class="k">佳明体能年龄</div>
            <div class="v green">{body["fitness_age"] or "—"}<span class="u">岁</span></div>
          </div>
        </div>
      </div>

      <!-- Daily Activity -->
      <div class="card">
        <div class="card-title"><span class="card-title-left"><span class="ico">⚡</span>日常活动与久坐</span></div>
        <div class="kv-row"><span>步数</span><b>{daily["steps"] or 0:,} 步</b></div>
        <div class="kv-row"><span>活动距离</span><b>{daily["dist_km"]:.2f} km</b></div>
        <div class="kv-row"><span>久坐时间</span><b>{fmt_hm(daily["sedentary_sec"])}</b></div>
        <div class="kv-row"><span>活动热量</span><b>{daily["active_kcal"] or 0:,} kcal</b></div>
        <div class="kv-row"><span>总消耗热量</span><b>{daily["total_kcal"] or 0:,} kcal</b></div>
        <div class="kv-row"><span>清醒平均呼吸频率</span><b>{daily["resp_avg"] or "—"} 次/分钟</b></div>
      </div>
    </div>

    <!-- Right Column -->
    <div class="col">
      <!-- Autonomic Nervous System & Recovery -->
      <div class="card">
        <div class="card-title"><span class="card-title-left"><span class="ico">♡</span>自主神经与恢复状态</span></div>
        <div class="split-auto">
          <div>
            <div class="muted">HRV · 个人基准范围</div>
            <div style="margin-top:4px"><span class="num-lg">{hrv["value"] or "—"}</span><span class="num-u">ms</span><span class="{hrv_pill_cls}">{html.escape(hrv_cn)}</span></div>
            {svg_hrv_gauge(hrv["value"], hrv["baseline_low"], hrv["baseline_high"], hrv["weekly_avg"])}
          </div>
          <div style="border-left:1px solid #edf2f7;padding-left:14px">
            <div class="muted">静息心率</div>
            <div style="margin:4px 0 8px"><span class="num-lg">{hr["resting"] or "—"}</span><span class="num-u">bpm</span>{rhr_badge}</div>
            <div class="kv-row"><span>今日最低心率</span><b>{hr["min"] or "—"} bpm</b></div>
            <div class="kv-row"><span>今日最高心率</span><b>{hr["max"] or "—"} bpm</b></div>
          </div>
        </div>
      </div>

      <!-- Stress + Body Battery -->
      <div class="split-2">
        <div class="card">
          <div class="card-title"><span class="card-title-left"><span class="ico">◎</span>压力与精力管理</span></div>
          <div class="stress-top">
            <div><div class="muted">平均压力</div><div class="num-lg green">{st["avg"] if st["avg"] is not None else "—"}</div></div>
            <div><div class="muted">峰值压力</div><div class="num-lg">{st["max"] if st["max"] is not None else "—"}</div></div>
          </div>
          <div class="stage-bar" style="height:13px;margin-bottom:8px">{st_bar_html}</div>
          {st_rows_html}
        </div>

        <div class="card">
          <div class="card-title"><span class="card-title-left"><span class="ico">🔋</span>身体电量 (Body Battery)</span></div>
          {svg_body_battery(bb["points"])}
          <div class="mini-3" style="margin-top:6px">
            <div class="mini-box"><div class="mini-k">睡眠恢复</div><div class="mini-v" style="color:#16835c">+{bb["charged"] or 0}</div></div>
            <div class="mini-box"><div class="mini-k">今日消耗</div><div class="mini-v">-{bb["drained"] or 0}</div></div>
            <div class="mini-box"><div class="mini-k">当前电量</div><div class="mini-v" style="color:#16835c">{bb_cur}</div></div>
          </div>
        </div>
      </div>

      <!-- Cardio & Training Performance -->
      <div class="card">
        <div class="card-title"><span class="card-title-left"><span class="ico">🎾</span>心肺能力与运动表现</span></div>
        <div class="split-2">
          <div>
            <div class="vo2-top">
              <div>
                <div class="sub-head">{html.escape(vo2["label"])}（最大摄氧量）</div>
                <div><span class="num-lg">{f'{vo2["value"]:.1f}' if vo2["value"] else "—"}</span><span class="num-u">ml/kg/min</span></div>
              </div>
              {vo2_chg_html}
            </div>
            {svg_vo2_trend(vo2["points"])}
            {f"<div class='kv-row' style='margin-top:4px;border-top:1px solid #edf2f7;padding-top:6px'><span>{html.escape(vo2['secondary_label'])} ({fmt_cn_date(vo2['secondary_date'])})</span><b>{vo2['secondary_value']:.1f}</b></div>" if vo2["secondary_value"] else ""}
          </div>
          <div style="border-left:1px solid #edf2f7;padding-left:14px">
            {act_html}
          </div>
        </div>
      </div>

      <!-- Comprehensive Insights -->
      <div class="card">
        <div class="card-title"><span class="card-title-left"><span class="ico">📋</span>综合判断与建议</span></div>
        <div class="concl"><span class="concl-dot">✓</span><span>{html.escape(conclusion)}</span></div>
        <ul class="bullets">{bullets_html}</ul>
      </div>

      <!-- Bottom 2 Cards: Health System Weights + Sleep Plan -->
      <div class="split-2">
        <div class="card">
          <div class="card-title"><span class="card-title-left"><span class="ico">🎯</span>我的健康管理体系 (权重)</span></div>
          <div class="w-item"><div class="w-top"><span>睡眠时长与规律性</span><b>40%</b></div><div class="w-track"><div class="w-fill" style="width:82%;background:#4a8fe7"></div></div></div>
          <div class="w-item"><div class="w-top"><span>HRV 与静息心率</span><b>25%</b></div><div class="w-track"><div class="w-fill" style="width:55%;background:#26a67a"></div></div></div>
          <div class="w-item"><div class="w-top"><span>压力与精力恢复</span><b>15%</b></div><div class="w-track"><div class="w-fill" style="width:36%;background:#63b3ed"></div></div></div>
          <div class="w-item"><div class="w-top"><span>健身、网球与心肺能力</span><b>15%</b></div><div class="w-track"><div class="w-fill" style="width:36%;background:#8b78e6"></div></div></div>
          <div class="w-item"><div class="w-top"><span>体重及身体成分</span><b>5%</b></div><div class="w-track"><div class="w-fill" style="width:18%;background:#eab34c"></div></div></div>
        </div>

        <div class="card">
          <div class="card-title">
            <span class="card-title-left"><span class="ico">🌙</span>今晚睡眠改善计划</span>
            <span class="muted" style="font-weight:700">0/5</span>
          </div>
          <div class="chk"><span class="chk-box"></span><span>22:30 结束工作与高强度屏幕使用</span></div>
          <div class="chk"><span class="chk-box"></span><span>23:00 停止刷手机与短视频</span></div>
          <div class="chk"><span class="chk-box"></span><span>23:15 洗漱拉伸，手机放到床外充电</span></div>
          <div class="chk"><span class="chk-box"></span><span>23:30 熄灯上床，守住 7h+ 睡眠底线</span></div>
          <div class="chk"><span class="chk-box"></span><span>明早 8:00 前打开 Garmin Connect 同步</span></div>
        </div>
      </div>
    </div>
  </div>
</div>
</body>
</html>"""


def render_png(html_path: Path, png_path: Path) -> None:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1080, "height": 900}, device_scale_factor=2)
        page.goto(html_path.resolve().as_uri(), wait_until="networkidle")
        page.locator(".page").screenshot(path=str(png_path))
        browser.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Garmin Personal API 每日健康日报生成器")
    parser.add_argument("--demo", action="store_true", help="使用内置示例数据渲染预览图（不请求 Garmin API）")
    parser.add_argument("--html-only", action="store_true", help="仅生成 HTML 和 JSON，跳过 Playwright 截图")
    args = parser.parse_args()

    if args.demo:
        data = build_demo_data()
        debug_log: dict[str, Any] = {"mode": "demo"}
    else:
        data, debug_log = build_report_data()
    date_iso = data["date_iso"]

    json_path = OUT_DIR / f"garmin_report_{date_iso}.json"
    json_latest = OUT_DIR / "latest_garmin_report.json"
    debug_path = OUT_DIR / "debug_schema.json"
    html_path = OUT_DIR / "daily_report.html"
    png_dated = OUT_DIR / f"garmin_report_{date_iso}.png"
    png_latest = OUT_DIR / "latest.png"

    json_text = json.dumps(data, ensure_ascii=False, indent=2)
    json_path.write_text(json_text, encoding="utf-8")
    json_latest.write_text(json_text, encoding="utf-8")
    debug_path.write_text(json.dumps(debug_log, ensure_ascii=False, indent=2), encoding="utf-8")
    html_path.write_text(render_html(data), encoding="utf-8")

    if not args.html_only:
        render_png(html_path, png_dated)
        shutil.copy2(png_dated, png_latest)
        print(f"[OK] 日报图片已生成：{png_dated} & {png_latest}")
    else:
        print(f"[OK] HTML/JSON 已生成：{html_path}")


if __name__ == "__main__":
    main()
