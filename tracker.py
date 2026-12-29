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

class PageError(Exception):
    """Google 回傳的頁面裡沒有航班資料（被擋、驗證頁或暫時錯誤），值得重試。"""


def _hm(value):
    """Google 的時間格式會省略 0：[8] = 08:00、[None, 31] = 00:31"""
    h, m = ([*(value or []), None, None])[:2]
    return "%02d:%02d" % (h or 0, m or 0)


def parse_options(html):
    """自己解析 Google Flights 頁面，取代 fast_flights 內建的 parser。

    fast_flights 3.1.0 的 parser 有兩個問題：
    1. 只讀 payload[3]（其他航班），漏掉 payload[2]（Google「最佳」清單，廉航常在這裡）→ 價格記得偏高
    2. 只要有一筆航班沒標價格（例如易斯達），整天就丟出 IndexError → 那天整個查不到
    這裡兩組都讀，單筆資料有缺就跳過那一筆，不影響其他航班。
    """
    from selectolax.lexbor import LexborHTMLParser

    script = LexborHTMLParser(html).css_first(r"script.ds\:1")
    if script is None or "data:" not in script.text():
        raise PageError("頁面裡沒有航班資料")
    data = script.text().split("data:", 1)[1].rsplit(",", 1)[0]
    if data.endswith("errorHasStatus: true"):
        # 追蹤的航線每天都有班機，Google 回這個通常是不給資料（例如機房 IP），當作失敗以保留舊價格
        raise PageError("Google 回覆沒有航班（errorHasStatus）")
    payload = json.loads(data)

    options = []
    for idx in (2, 3):
        try:
            block = payload[idx][0] or []
        except (IndexError, TypeError):
            continue
        for item in block:
            try:
                flight = item[0]
                price = item[1][0][1]
                legs = flight[2]
                if not price or price <= 0 or not legs:
                    continue
                first, last = legs[0], legs[-1]
                options.append({
                    "price": int(price),
                    "airline": "、".join(dict.fromkeys(flight[1] or [])),
                    "dep": _hm(first[8]),
                    "arr": _hm(last[10]),
                    "stops": len(legs) - 1,
                    "route": f"{first[3]}→{last[6]}",
                })
            except (IndexError, TypeError, ValueError):
                continue  # 這一筆資料不完整，跳過，其他照常
    if not options:
        raise PageError("頁面有資料但解析不到任何有價格的航班")
    return options


def fetch_html(q, cfg):
    """跟 fast_flights 一樣模擬 Chrome 抓頁面，但多帶 gl（地區）。
    GitHub Actions 的機器在美國，Google 會依 IP 判斷地區；實測地區＝美國時頁面不含航班資料，
    明確指定 gl=TW 讓 Google 用台灣地區回應。"""
    from primp import Client

    client = Client(impersonate="chrome_145", impersonate_os="macos", referer=True, cookie_store=True)
    params = {**q.params(), "gl": cfg.get("region", "TW")}
    return client.get("https://www.google.com/travel/flights", params=params).text


def search_cheapest(day, origin, dest, cfg):
    """回傳這天這條航線最便宜的一筆，查不到回傳 None。"""
    from fast_flights import FlightQuery, Passengers, create_query

    q = create_query(
        flights=[FlightQuery(date=day, from_airport=origin, to_airport=dest)],
        trip="one-way",
        passengers=Passengers(adults=cfg.get("adults", 1)),
        currency=cfg.get("currency", "TWD"),
        language="zh-TW",
        max_stops=cfg.get("max_stops"),
    )
    last_err = None
    for attempt in range(2):  # 每次失敗最多重試 1 次，避免整體跑超過 workflow 的 30 分鐘上限
        try:
            options = parse_options(fetch_html(q, cfg))
            break
        except Exception as e:
            last_err = e
            time.sleep(4)
    else:
        raise last_err

    max_stops = cfg.get("max_stops")
    if max_stops is not None:
        options = [o for o in options if o["stops"] <= max_stops]
    if not options:
        return None
    best = min(options, key=lambda o: o["price"])
    best["url"] = q.url()
    return best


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

    # 這次沒查到的日子，沿用上次的價格並標記 stale，避免一次查詢失敗就把網頁資料清空
    stale = 0
    for direction in ("out", "ret"):
        for day, info in prev_latest.get(direction, {}).items():
            if day not in prices[direction] and day >= today.isoformat() \
                    and cfg["date_from"] <= day <= cfg["date_to"]:
                prices[direction][day] = {**info, "stale": True}
                stale += 1
    if stale:
        print(f"沿用上次價格：{stale} 天")

    # 價格走勢：價格有變才記一筆（沿用的舊價格不記）
    for direction in ("out", "ret"):
        for day, info in prices[direction].items():
            if info.get("stale"):
                continue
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
    # 在 Windows 本機測試時，終端機編碼印不出 emoji 會當掉；GitHub（Linux）本來就沒問題
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
