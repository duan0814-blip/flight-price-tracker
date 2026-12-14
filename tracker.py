"""台北 ↔ 首爾 機票價格追蹤器

每次執行：
1. 依 config.json 到 Google Flights 查每天、每條航線最便宜的單程票
2. 把結果寫進 data/latest.json（網頁顯示用）和 data/history.json（價格走勢）
3. 價格低於門檻、或比上次大跌時，發 Telegram 通知
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
DATA = ROOT / "data"
TZ = timezone(timedelta(hours=8))  # 台北時間

DIRECTION_NAME = {"out": "去程 台北→首爾", "ret": "回程 首爾→台北"}


# ---------- 小工具 ----------

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def money(n):
    return f"NT${n:,}"


def weekday_zh(d):
    return "一二三四五六日"[date.fromisoformat(d).weekday()]


def fmt_date(d):
    dd = date.fromisoformat(d)
    return f"{dd.month}/{dd.day}({weekday_zh(d)})"


def send_telegram(text):
    token = os.environ.get("TG_BOT_TOKEN")
    chat_id = os.environ.get("TG_CHAT_ID")
    if not token or not chat_id:
        print("[TG] 沒設定 TG_BOT_TOKEN / TG_CHAT_ID，以下訊息只印出不發送：\n" + text)
        return
    body = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=20)
    except Exception as e:  # 通知失敗不要讓整個流程掛掉
        print(f"[TG] 發送失敗：{e}")


# ---------- 抓價格 ----------

def search_cheapest(day, origin, dest, cfg):
    """回傳這天這條航線最便宜的一筆，查不到回傳 None。"""
    from fast_flights import FlightQuery, Passengers, create_query, get_flights

    q = create_query(
        flights=[FlightQuery(date=day, from_airport=origin, to_airport=dest)],
        trip="one-way",
        passengers=Passengers(adults=cfg.get("adults", 1)),
        currency=cfg.get("currency", "TWD"),
        language="zh-TW",
        max_stops=cfg.get("max_stops"),
    )
    last_err = None
    for attempt in range(2):
        try:
            results = get_flights(q)
            break
        except Exception as e:
            last_err = e
            time.sleep(5)
    else:
        raise last_err

    options = [f for f in results if f.price and f.price > 0 and f.flights]
    if not options:
        return None
    best = min(options, key=lambda f: f.price)
    first, last = best.flights[0], best.flights[-1]
    return {
        "price": int(best.price),
        "airline": "、".join(dict.fromkeys(best.airlines)),
        "dep": "%02d:%02d" % first.departure.time,
        "arr": "%02d:%02d" % last.arrival.time,
        "stops": len(best.flights) - 1,
        "route": f"{first.from_airport.code}→{last.to_airport.code}",
        "url": q.url(),
    }


def all_dates(cfg, today):
    d = max(date.fromisoformat(cfg["date_from"]), today)
    end = date.fromisoformat(cfg["date_to"])
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


def collect(cfg, today, search=search_cheapest):
    """查所有日期 × 航線，每個方向每天只留最便宜的一筆。"""
    out = {"out": {}, "ret": {}}
    total = failed = 0
    for direction, routes in (("out", cfg["outbound_routes"]), ("ret", cfg["return_routes"])):
        for day in all_dates(cfg, today):
            for origin, dest in routes:
                total += 1
                try:
                    r = search(day, origin, dest, cfg)
                except Exception as e:
                    failed += 1
                    print(f"[錯誤] {day} {origin}→{dest}: {e}")
                    r = None
                if r and (day not in out[direction] or r["price"] < out[direction][day]["price"]):
                    out[direction][day] = r
                time.sleep(cfg.get("request_delay_seconds", 2))
            got = out[direction].get(day)
            print(f"{direction} {day}: {money(got['price']) + ' ' + got['airline'] if got else '查無'}")
    return out, total, failed


def best_roundtrips(prices, cfg, top=5):
    combos = []
    lo, hi = cfg.get("roundtrip_min_nights", 3), cfg.get("roundtrip_max_nights", 7)
    for d_out, o in prices["out"].items():
        for d_ret, r in prices["ret"].items():
            nights = (date.fromisoformat(d_ret) - date.fromisoformat(d_out)).days
            if lo <= nights <= hi:
                combos.append({"out_date": d_out, "ret_date": d_ret, "nights": nights,
                               "total": o["price"] + r["price"],
                               "out": o, "ret": r})
    combos.sort(key=lambda c: c["total"])
    return combos[:top]


# ---------- 判斷要不要通知 ----------

def find_alerts(prices, prev_latest, state, cfg):
    alerts = []
    drop_pct = cfg.get("alert_drop_percent", 10)
    for direction in ("out", "ret"):
        threshold = cfg.get("alert_below_outbound" if direction == "out" else "alert_below_return")
        prev_dir = prev_latest.get(direction, {})
        for day, info in prices[direction].items():
            key = f"{direction}|{day}"
            price = info["price"]
            prev = prev_dir.get(day, {}).get("price")
            last_alerted = state.get(key)

            reason = None
            if threshold and price < threshold and (last_alerted is None or price < last_alerted):
                reason = f"低於門檻 {money(threshold)}"
            elif prev and price <= prev * (1 - drop_pct / 100):
                reason = f"比上次 {money(prev)} 降了 {round((1 - price / prev) * 100)}%"

            if reason:
                alerts.append((direction, day, info, reason))
                state[key] = price
            elif threshold and price >= threshold and key in state:
                del state[key]  # 價格回升，之後再跌破門檻會再通知一次
    return alerts


def format_flight(day, info):
    stops = "直飛" if info["stops"] == 0 else f"轉機{info['stops']}次"
    return (f"{fmt_date(day)} <b>{money(info['price'])}</b>\n"
            f"   {info['airline']} {info['route']} {info['dep']}→{info['arr']} {stops}\n"
            f"   <a href=\"{info['url']}\">到 Google Flights 看</a>")


def format_summary(prices, roundtrips, title):
    lines = [f"✈️ <b>{title}</b>"]
    for direction in ("out", "ret"):
        top = sorted(prices[direction].items(), key=lambda kv: kv[1]["price"])[:3]
        lines.append(f"\n<b>{DIRECTION_NAME[direction]}</b> 最便宜 3 天：")
        lines += [format_flight(d, i) for d, i in top] or ["   （目前查無資料）"]
    if roundtrips:
        lines.append("\n<b>最便宜來回組合</b>")
        for c in roundtrips[:3]:
            lines.append(f"{fmt_date(c['out_date'])} 去 → {fmt_date(c['ret_date'])} 回"
                         f"（{c['nights']}晚）<b>{money(c['total'])}</b>")
    page = os.environ.get("PAGE_URL")
    if page:
        lines.append(f"\n📈 <a href=\"{page}\">看完整價格表</a>")
    return "\n".join(lines)


# ---------- 主流程 ----------

def main(search=search_cheapest, now=None):
    cfg = load_json(ROOT / "config.json", {})
    now = now or datetime.now(TZ)
    today = now.date()
    DATA.mkdir(exist_ok=True)

    prev_latest = load_json(DATA / "latest.json", {})
    history = load_json(DATA / "history.json", {})
    state = load_json(DATA / "state.json", {})
    first_run = not prev_latest.get("out") and not prev_latest.get("ret")

    if today > date.fromisoformat(cfg["date_to"]):
        print("追蹤期間已結束，不再查詢。")
        return

    prices, total, failed = collect(cfg, today, search)
    stamp = now.isoformat(timespec="minutes")

    # 全部失敗：可能被 Google 擋了，保留舊資料、通知一次
    if total and failed == total:
        if not state.get("_blocked_notified"):
            send_telegram("⚠️ 機票追蹤器這次完全查不到價格（可能被 Google 暫時擋下），會在下次排程自動重試。")
            state["_blocked_notified"] = True
            save_json(DATA / "state.json", state)
        sys.exit(1)
    state.pop("_blocked_notified", None)

    # 價格走勢：價格有變才記一筆
    for direction in ("out", "ret"):
        for day, info in prices[direction].items():
            series = history.setdefault(f"{direction}|{day}", [])
            if not series or series[-1][1] != info["price"]:
                series.append([stamp, info["price"]])

    roundtrips = best_roundtrips(prices, cfg)

    if first_run:
        find_alerts(prices, {}, state, cfg)  # 記住目前狀態，第一次不連發一堆通知
        send_telegram(format_summary(prices, roundtrips, "機票追蹤開始！目前價格"))
        state["_last_summary"] = today.isoformat()
    else:
        alerts = find_alerts(prices, prev_latest, state, cfg)
        if alerts:
            msg = ["🔔 <b>機票降價通知</b>"]
            for direction in ("out", "ret"):
                items = sorted([a for a in alerts if a[0] == direction], key=lambda a: a[2]["price"])
                if not items:
                    continue
                msg.append(f"\n<b>{DIRECTION_NAME[direction]}</b>")
                for _, day, info, reason in items[:8]:
                    msg.append(f"• {fmt_date(day)} <a href=\"{info['url']}\"><b>{money(info['price'])}</b></a> "
                               f"{info['airline']} {info['route']} {info['dep']}（{reason}）")
                if len(items) > 8:
                    msg.append(f"…還有 {len(items) - 8} 筆")
            if os.environ.get("PAGE_URL"):
                msg.append(f"\n📈 <a href=\"{os.environ['PAGE_URL']}\">看完整價格表</a>")
            send_telegram("\n".join(msg))
        if now.hour >= cfg.get("daily_summary_hour", 9) and state.get("_last_summary") != today.isoformat():
            send_telegram(format_summary(prices, roundtrips, f"{today.month}/{today.day} 每日機票摘要"))
            state["_last_summary"] = today.isoformat()

    save_json(DATA / "latest.json", {
        "updated": stamp,
        "currency": cfg.get("currency", "TWD"),
        "thresholds": {"out": cfg.get("alert_below_outbound"), "ret": cfg.get("alert_below_return")},
        "date_from": cfg["date_from"], "date_to": cfg["date_to"],
        "out": prices["out"], "ret": prices["ret"],
        "roundtrips": roundtrips,
        "checked": total, "failed": failed,
    })
    save_json(DATA / "history.json", history)
    save_json(DATA / "state.json", state)
    print(f"完成：查詢 {total} 次，失敗 {failed} 次。")


if __name__ == "__main__":
    main()
