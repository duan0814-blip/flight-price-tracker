"""機票價格追蹤器（台北出發，韓日泰）

設定檔 config.json 裡有多張「追蹤卡」：
- 🎤 場次卡（type=event）：為某一場活動追蹤，只查場次前後幾天，可加時間條件（當天到要提早落地、散場當晚回）
- 📅 日期區間卡（type=range）：一段日期內每天都查，找最便宜的日子

每次執行：
1. 把所有卡片需要的「日期 × 航線」整理成不重複的查詢清單，到 Google Flights 各查一次
2. 每張卡依自己的時間條件，挑出每天最便宜的航班，寫進 data/latest.json（網頁用）和 data/history.json（走勢）
3. 價格低於該卡門檻、或比上次大跌時，發 Telegram 通知；每天一則摘要
"""

import html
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

ORIGIN_NAME = "台北"
# 城市 → 從台北出發的直飛航線（只列真的有直飛的組合，避免浪費查詢）。網頁 index.html 裡有同一份清單。
CITIES = {
    "SEL": {"name": "首爾", "routes": [["TPE", "ICN"], ["TSA", "GMP"]]},
    "PUS": {"name": "釜山", "routes": [["TPE", "PUS"]]},
    "TYO": {"name": "東京", "routes": [["TPE", "NRT"], ["TPE", "HND"], ["TSA", "HND"]]},
    "OSA": {"name": "大阪", "routes": [["TPE", "KIX"]]},
    "NGO": {"name": "名古屋", "routes": [["TPE", "NGO"]]},
    "FUK": {"name": "福岡", "routes": [["TPE", "FUK"]]},
    "SPK": {"name": "札幌", "routes": [["TPE", "CTS"]]},
    "BKK": {"name": "曼谷", "routes": [["TPE", "BKK"], ["TPE", "DMK"]]},
}

LAND_BEFORE_HOURS = 4      # 場次當天才到：開演前幾小時要落地
SHOW_LENGTH_HOURS = 3      # 散場當晚回：估計演出長度
AIRPORT_BUFFER_HOURS = 2   # 散場當晚回：散場到起飛至少要留的時間
MAX_FLIGHTS_PER_DAY = 12   # 每天存幾班給網頁挑（由便宜到貴）


# ---------- 小工具 ----------

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")


def money(n):
    return f"NT${n:,}"


def esc(s):
    return html.escape(str(s), quote=False)


def weekday_zh(d):
    return "一二三四五六日"[date.fromisoformat(d).weekday()]


def fmt_date(d):
    dd = date.fromisoformat(d)
    return f"{dd.month}/{dd.day}({weekday_zh(d)})"


def minutes(hm):
    h, m = (hm or "00:00").split(":")
    return int(h) * 60 + int(m)


def hm(mins):
    return "%02d:%02d" % divmod(mins, 60)


def city_name(code):
    return CITIES.get(code, {}).get("name", code)


def ret_city(card):
    """回程城市：沒設定就跟去程同一個（例如東京進、大阪出時是 OSA）"""
    return card.get("ret_city") or card.get("city")


def cities_label(card):
    a, b = city_name(card.get("city")), city_name(ret_city(card))
    return a if a == b else f"{a}進・{b}出"


def dir_name(card, direction):
    if direction == "out":
        return f"去程 {ORIGIN_NAME}→{city_name(card.get('city'))}"
    return f"回程 {city_name(ret_city(card))}→{ORIGIN_NAME}"


def routes_for(card, direction):
    city = card.get("city") if direction == "out" else ret_city(card)
    routes = CITIES.get(city, {}).get("routes", [])
    return [tuple(r) if direction == "out" else (r[1], r[0]) for r in routes]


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


# ---------- 舊格式轉換 ----------

GLOBAL_KEYS = ("currency", "adults", "max_stops", "alert_drop_percent", "daily_summary_hour",
               "request_delay_seconds", "region", "local_interval_hours")


def migrate_config(cfg):
    """舊版設定（只有一組台北⇄首爾日期）→ 一張日期區間卡 c1。"""
    if "cards" in cfg:
        return cfg
    card = {
        "id": "c1", "type": "range", "name": "台北⇄首爾", "city": "SEL",
        "date_from": cfg.get("date_from"), "date_to": cfg.get("date_to"),
        "nights_min": cfg.get("roundtrip_min_nights", 3), "nights_max": cfg.get("roundtrip_max_nights", 7),
        "alert_out": cfg.get("alert_below_outbound"), "alert_ret": cfg.get("alert_below_return"),
    }
    return {**{k: cfg[k] for k in GLOBAL_KEYS if k in cfg}, "cards": [card] if card["date_from"] else []}


def migrate_data(prev_latest, history, state):
    """舊版資料（latest 只有 out/ret）→ 歸到卡片 c1，走勢與通知紀錄一起搬過去。"""
    if prev_latest and "cards" not in prev_latest and ("out" in prev_latest or "ret" in prev_latest):
        prev_latest = {**prev_latest, "cards": [
            {"id": "c1", "out": prev_latest.get("out", {}), "ret": prev_latest.get("ret", {})}]}
        history = {(k if k.count("|") >= 2 else "c1|" + k): v for k, v in history.items()}
        state = {("c1|" + k if k.startswith(("out|", "ret|")) else k): v for k, v in state.items()}
    return prev_latest, history, state


# ---------- 抓價格 ----------

class PageError(Exception):
    """Google 回傳的頁面裡沒有航班資料（被擋、驗證頁或暫時錯誤），值得重試。"""


def _hm(value):
    """Google 的時間格式會省略 0：[8] = 08:00、[None, 31] = 00:31"""
    h, m = ([*(value or []), None, None])[:2]
    return "%02d:%02d" % (h or 0, m or 0)


def parse_options(page):
    """自己解析 Google Flights 頁面，取代 fast_flights 內建的 parser。

    fast_flights 3.1.0 的 parser 有兩個問題：
    1. 只讀 payload[3]（其他航班），漏掉 payload[2]（Google「最佳」清單，廉航常在這裡）→ 價格記得偏高
    2. 只要有一筆航班沒標價格（例如易斯達），整天就丟出 IndexError → 那天整個查不到
    這裡兩組都讀，單筆資料有缺就跳過那一筆，不影響其他航班。
    """
    from selectolax.lexbor import LexborHTMLParser

    script = LexborHTMLParser(page).css_first(r"script.ds\:1")
    if script is None or "data:" not in script.text():
        raise PageError("頁面裡沒有航班資料")
    data = script.text().split("data:", 1)[1].rsplit(",", 1)[0]
    if data.endswith("errorHasStatus: true"):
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
                opt = {
                    "price": int(price),
                    "airline": "、".join(dict.fromkeys(flight[1] or [])),
                    "dep": _hm(first[8]),
                    "arr": _hm(last[10]),
                    "stops": len(legs) - 1,
                    "route": f"{first[3]}→{last[6]}",
                }
                # 班機號碼（例如 MM628，轉機就用 / 連起來）、機型、是否隔天才到；缺了不影響其他欄位
                try:
                    opt["flight"] = "/".join(f"{l[22][0]}{l[22][1]}" for l in legs)
                except (IndexError, TypeError):
                    pass
                try:
                    opt["aircraft"] = first[17] or ""
                    opt["next_day"] = last[21] != first[20]
                except IndexError:
                    pass
                options.append(opt)
            except (IndexError, TypeError, ValueError):
                continue  # 這一筆資料不完整，跳過，其他照常
    if not options:
        raise PageError("頁面有資料但解析不到任何有價格的航班")
    return options


def fetch_html(q, cfg):
    """模擬 Chrome 抓頁面，並指定 gl（地區）=台灣。"""
    from primp import Client

    client = Client(impersonate="chrome_145", impersonate_os="macos", referer=True, cookie_store=True)
    params = {**q.params(), "gl": cfg.get("region", "TW")}
    return client.get("https://www.google.com/travel/flights", params=params).text


def search_options(day, origin, dest, cfg):
    """回傳 (這天這條航線所有符合轉機條件的航班, Google Flights 網址)。查詢失敗會丟出例外。"""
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
    for _ in range(2):  # 失敗重試 1 次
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
    return options, q.url()


# ---------- 每張卡要查哪些日子 ----------

def card_ended(card, today):
    if card.get("type") == "event":
        shows = card.get("shows") or []
        return not shows or max(s["date"] for s in shows) < today.isoformat()
    return not card.get("date_to") or card["date_to"] < today.isoformat()


def card_windows(card, today):
    """回傳 {"out": {日期: 時間條件}, "ret": {...}}。時間條件 None = 不限時間。"""
    t = today.isoformat()
    if card.get("type") == "event":
        shows = sorted(card["shows"], key=lambda s: s["date"])
        first, last = shows[0], shows[-1]
        d1, dl = date.fromisoformat(first["date"]), date.fromisoformat(last["date"])
        out, ret = {}, {}
        for k in range(int(card.get("arrive_days", 2)), 0, -1):
            out[(d1 - timedelta(days=k)).isoformat()] = None
        if card.get("same_day") and first.get("time"):
            arrive_by = minutes(first["time"]) - LAND_BEFORE_HOURS * 60
            if arrive_by > 0:
                out[d1.isoformat()] = {"arrive_by": hm(arrive_by)}
        if card.get("same_night") and last.get("time"):
            depart_after = minutes(last["time"]) + (SHOW_LENGTH_HOURS + AIRPORT_BUFFER_HOURS) * 60
            if depart_after < 24 * 60:
                ret[dl.isoformat()] = {"depart_after": hm(depart_after)}
        for k in range(1, int(card.get("return_days", 2)) + 1):
            ret[(dl + timedelta(days=k)).isoformat()] = None
    else:
        out = {}
        d, end = max(date.fromisoformat(card["date_from"]), today), date.fromisoformat(card["date_to"])
        while d <= end:
            out[d.isoformat()] = None
            d += timedelta(days=1)
        ret = dict(out)
    return {"out": {k: v for k, v in sorted(out.items()) if k >= t},
            "ret": {k: v for k, v in sorted(ret.items()) if k >= t}}


def passes(option, rule):
    if not rule:
        return True
    dep, arr = minutes(option["dep"]), minutes(option["arr"])
    if "arrive_by" in rule:
        overnight = option["next_day"] if "next_day" in option else arr < dep  # 隔天才到的不算
        return not overnight and arr <= minutes(rule["arrive_by"])
    if "depart_after" in rule:
        return dep >= minutes(rule["depart_after"])
    return True


# ---------- 查價 ----------

def watch_key(w):
    o, d = w["route"].split("→")
    return (w["day"], o, d)


def run_queries(plan, cfg, search, today):
    """plan: [(card, windows)]。同一天同一條航線只查一次，多張卡共用結果。"""
    keys = []
    for card, win in plan:
        for direction in ("out", "ret"):
            for day in win[direction]:
                for o, d in routes_for(card, direction):
                    if (day, o, d) not in keys:
                        keys.append((day, o, d))
        for w in card.get("watch", []):  # 關注的班機：就算日子不在目前的範圍內也要查
            if w.get("day", "") >= today.isoformat() and "→" in w.get("route", "") and watch_key(w) not in keys:
                keys.append(watch_key(w))
    keys.sort()
    results, failed = {}, set()
    for day, o, d in keys:
        try:
            opts, url = search(day, o, d, cfg)
            results[(day, o, d)] = (opts, url)
            cheapest = min(opts, key=lambda x: x["price"]) if opts else None
            print(f"{day} {o}→{d}: " + (f"{money(cheapest['price'])} {cheapest['airline']}" if cheapest else "沒有直飛"))
        except Exception as e:
            failed.add((day, o, d))
            print(f"[錯誤] {day} {o}→{d}: {e}")
        time.sleep(cfg.get("request_delay_seconds", 2))
    return results, failed, len(keys)


def pick_best(card, direction, day, rule, results):
    """回傳 (符合時間條件最便宜的一班或 None, 這天是否有航線查詢失敗, 符合條件的所有航班由便宜到貴)"""
    cands, any_failed = [], False
    for key in ((day, o, d) for o, d in routes_for(card, direction)):
        if key not in results:
            any_failed = True
            continue
        opts, url = results[key]
        cands += [{**op, "url": url} for op in opts if passes(op, rule)]
    cands.sort(key=lambda x: (x["price"], x["dep"]))
    # 同一班可能同時出現在 Google 的「最佳」和「其他」清單，只留一筆
    seen, uniq = set(), []
    for c in cands:
        k = (c.get("flight") or c["airline"] + c["dep"], c["route"])
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    best = dict(uniq[0]) if uniq else None
    if best and rule:
        best["rule"] = rule
    return best, any_failed, uniq


def roundtrips(card, prices, top=5):
    combos = []
    if card.get("type") == "event":
        lo, hi = 0, 99
    else:
        lo, hi = card.get("nights_min", 3), card.get("nights_max", 7)
    for d_out, o in prices["out"].items():
        for d_ret, r in prices["ret"].items():
            nights = (date.fromisoformat(d_ret) - date.fromisoformat(d_out)).days
            if lo <= nights <= hi and nights >= 0:
                combos.append({"out_date": d_out, "ret_date": d_ret, "nights": nights,
                               "total": o["price"] + r["price"], "out": o, "ret": r})
    combos.sort(key=lambda c: c["total"])
    return combos[:top]


# ---------- 判斷要不要通知 ----------

def find_alerts(card, prices, prev_prices, state, cfg):
    alerts = []
    drop_pct = cfg.get("alert_drop_percent", 10)
    for direction in ("out", "ret"):
        threshold = card.get("alert_out" if direction == "out" else "alert_ret")
        prev_dir = prev_prices.get(direction, {})
        for day, info in prices[direction].items():
            if info.get("stale"):
                continue
            key = f"{card['id']}|{direction}|{day}"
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


def card_title(card):
    icon = "🎤" if card.get("type") == "event" else "📅"
    if card.get("type") == "event":
        shows = "、".join(f"{fmt_date(s['date'])} {s.get('time', '')}".strip() for s in card["shows"])
        when = f"{cities_label(card)}｜{shows}"
    else:
        when = f"{cities_label(card)}｜{fmt_date(card['date_from'])}～{fmt_date(card['date_to'])}"
    return f"{icon} <b>{esc(card.get('name') or city_name(card.get('city')))}</b>\n<i>{esc(when)}</i>"


def flight_line(day, info):
    tag = ""
    if info.get("rule", {}).get("arrive_by"):
        tag = "｜當天到"
    elif info.get("rule", {}).get("depart_after"):
        tag = "｜散場當晚"
    return (f"{fmt_date(day)} <a href=\"{info['url']}\"><b>{money(info['price'])}</b></a> "
            f"{esc(info['airline'])} {info['route']} {info['dep']}→{info['arr']}{tag}")


def watch_line(w):
    price = f"<a href=\"{w['url']}\"><b>{money(w['price'])}</b></a>" if w.get("price") and w.get("url") else "—"
    return (f"{fmt_date(w['day'])} {esc(w.get('flight', ''))} {esc(w.get('airline', ''))} "
            f"{w.get('route', '')} {w.get('dep', '')} {price}")


def card_summary(card, prices, rts):
    lines = [card_title(card)]
    for w in card.get("watch", []) or []:
        if w.get("status") == "ok":
            lines.append("⭐ " + watch_line(w))
    for direction in ("out", "ret"):
        items = sorted(prices[direction].items(), key=lambda kv: kv[1]["price"])
        label = "去程" if direction == "out" else "回程"
        lines.append(f"{label}最低：" + (flight_line(*items[0]) if items else "目前查無"))
    if rts:
        c = rts[0]
        lines.append(f"來回最低：{fmt_date(c['out_date'])} 去 → {fmt_date(c['ret_date'])} 回"
                     f"（{c['nights']}晚）<b>{money(c['total'])}</b>")
    return "\n".join(lines)


def page_link():
    page = os.environ.get("PAGE_URL")
    return f"\n📈 <a href=\"{page}\">看完整價格表</a>" if page else ""


# ---------- 主流程 ----------

def main(search=search_options, now=None):
    cfg = migrate_config(load_json(ROOT / "config.json", {}))
    now = now or datetime.now(TZ)
    today = now.date()
    DATA.mkdir(exist_ok=True)

    prev_latest, history, state = migrate_data(
        load_json(DATA / "latest.json", {}), load_json(DATA / "history.json", {}), load_json(DATA / "state.json", {}))
    prev_cards = {c["id"]: c for c in prev_latest.get("cards", [])}

    cards = [c for c in cfg.get("cards", []) if c.get("city") in CITIES and ret_city(c) in CITIES]
    plan = [(c, card_windows(c, today)) for c in cards if not card_ended(c, today)]
    if not plan:
        print("沒有進行中的追蹤卡，不查詢。")
    results, failed, total = run_queries(plan, cfg, search, today)
    stamp = now.isoformat(timespec="minutes")

    # 全部失敗：可能被 Google 擋了，保留舊資料、通知一次
    if total and len(failed) == total:
        if not state.get("_blocked_notified"):
            send_telegram("⚠️ 機票追蹤器這次完全查不到價格（可能被 Google 暫時擋下），下次排程會自動重試。")
            state["_blocked_notified"] = True
            save_json(DATA / "state.json", state)
        sys.exit(1)
    state.pop("_blocked_notified", None)

    wins = {c["id"]: w for c, w in plan}
    out_cards, alerts_msg, new_msg = [], [], []
    for card in cards:
        cid = card["id"]
        entry = {**card, "status": "ended" if cid not in wins else "active",
                 "out": {}, "ret": {}, "windows": {"out": [], "ret": []}, "roundtrips": []}
        if cid not in wins:
            out_cards.append(entry)
            continue
        win = wins[cid]
        prev = prev_cards.get(cid, {})
        prices, stale = {"out": {}, "ret": {}}, 0
        flights = {"out": {}, "ret": {}}  # 每天所有符合條件的航班（網頁上可以挑一班關注）
        for direction in ("out", "ret"):
            entry["windows"][direction] = [{"day": d, "rule": r} for d, r in win[direction].items()]
            for day, rule in win[direction].items():
                best, any_failed, cands = pick_best(card, direction, day, rule, results)
                if best:
                    prices[direction][day] = best
                    flights[direction][day] = [{k: v for k, v in c.items() if k != "rule"} for c in cands[:MAX_FLIGHTS_PER_DAY]]
                elif any_failed and day in prev.get(direction, {}):
                    # 這天查詢失敗：沿用上次的價格並標記，避免網頁資料被清空
                    prices[direction][day] = {**prev[direction][day], "stale": True}
                    if day in prev.get("flights", {}).get(direction, {}):
                        flights[direction][day] = prev["flights"][direction][day]
                    stale += 1
        entry["flights"] = flights

        # ⭐ 關注的班機
        prev_watch = {(w["day"], w.get("flight")): w for w in prev.get("watch", [])}
        watch_out, watch_alerts = [], []
        for w in card.get("watch", []):
            wk = (w.get("day"), w.get("flight"))
            pw = prev_watch.get(wk, {})
            item = {**w}
            if w.get("day", "") < today.isoformat():
                item["status"] = "departed"
            elif watch_key(w) not in results:
                item.update({k: pw[k] for k in ("price", "url", "dep", "arr") if k in pw})
                item["status"] = pw.get("status", "waiting")
                item["stale"] = True
            else:
                opts, url = results[watch_key(w)]
                m = next((o for o in opts if o.get("flight") == w.get("flight")), None)
                miss_key = f"{cid}|wmiss|{w['day']}|{w.get('flight')}"
                if m:
                    item.update({"price": m["price"], "dep": m["dep"], "arr": m["arr"], "url": url, "status": "ok"})
                    series = history.setdefault(f"{cid}|w|{w['day']}|{w['flight']}", [])
                    if not series or series[-1][1] != m["price"]:
                        series.append([stamp, m["price"]])
                    # 跟上次比；剛關注還沒查過的話，跟關注當下網頁上看到的價格比
                    prev_price = pw.get("price") if pw.get("status") == "ok" else (None if pw else w.get("pin_price"))
                    below = w.get("alert_below")
                    if prev_price and m["price"] < prev_price:
                        watch_alerts.append((item, f"比上次 {money(prev_price)} 降了 {money(prev_price - m['price'])}"))
                    elif below and m["price"] < below and (not prev_price or prev_price >= below):
                        watch_alerts.append((item, f"低於你設的 {money(below)}"))
                    state.pop(miss_key, None)
                else:
                    item.update({"url": url, "status": "missing"})
                    if not state.get(miss_key):
                        state[miss_key] = True
                        watch_alerts.append((item, "這次查不到這班（可能售完、停飛或改了時間）"))
            watch_out.append(item)
        entry["watch"] = watch_out
        if stale:
            print(f"{card.get('name')}：沿用上次價格 {stale} 天")

        # 價格走勢：價格有變才記一筆（沿用的舊價格不記）
        for direction in ("out", "ret"):
            for day, info in prices[direction].items():
                if info.get("stale"):
                    continue
                series = history.setdefault(f"{cid}|{direction}|{day}", [])
                if not series or series[-1][1] != info["price"]:
                    series.append([stamp, info["price"]])

        rts = roundtrips(card, prices)
        entry.update(prices)
        entry["roundtrips"] = rts
        out_cards.append(entry)

        if cid not in prev_cards:
            find_alerts(card, prices, {}, state, cfg)  # 新卡片：記住目前狀態，不連發一堆通知，改發一則開始追蹤
            if prices["out"] or prices["ret"]:
                new_msg.append(card_summary(card, prices, rts))
            continue
        alerts = find_alerts(card, prices, prev, state, cfg)
        if alerts or watch_alerts:
            block = [card_title(card)]
            if watch_alerts:
                block.append("<b>⭐ 關注的班機</b>")
                block += [f"• {watch_line(w)}（{reason}）" for w, reason in watch_alerts]
            for direction in ("out", "ret"):
                items = sorted([a for a in alerts if a[0] == direction], key=lambda a: a[2]["price"])
                if not items:
                    continue
                block.append(f"<b>{dir_name(card, direction)}</b>")
                for _, day, info, reason in items[:6]:
                    block.append(f"• {flight_line(day, info)}（{reason}）")
                if len(items) > 6:
                    block.append(f"…還有 {len(items) - 6} 筆")
            alerts_msg.append("\n".join(block))

    if new_msg:
        send_telegram("🆕 <b>開始追蹤</b>\n\n" + "\n\n".join(new_msg) + page_link())
    if alerts_msg:
        send_telegram("🔔 <b>機票通知</b>\n\n" + "\n\n".join(alerts_msg) + page_link())
    active = [c for c in out_cards if c["status"] == "active" and (c["out"] or c["ret"])]
    if active and now.hour >= cfg.get("daily_summary_hour", 9) and state.get("_last_summary") != today.isoformat():
        if not new_msg or len(active) > len(new_msg):
            send_telegram(f"✈️ <b>{today.month}/{today.day} 每日機票摘要</b>\n\n"
                          + "\n\n".join(card_summary(c, c, c["roundtrips"]) for c in active) + page_link())
        state["_last_summary"] = today.isoformat()

    # 刪掉的卡片，走勢與通知紀錄一起清掉
    ids = {c["id"] for c in cards}
    history = {k: v for k, v in history.items() if k.split("|", 1)[0] in ids}
    state = {k: v for k, v in state.items() if k.startswith("_") or k.split("|", 1)[0] in ids}

    save_json(DATA / "latest.json", {
        "version": 2,
        "updated": stamp,
        "currency": cfg.get("currency", "TWD"),
        "max_stops": cfg.get("max_stops"),
        "cards": out_cards,
        "checked": total, "failed": len(failed),
    })
    save_json(DATA / "history.json", history)
    save_json(DATA / "state.json", state)
    print(f"完成：查詢 {total} 次，失敗 {len(failed)} 次。")


if __name__ == "__main__":
    # 在 Windows 本機執行時，終端機編碼印不出 emoji 會當掉
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
