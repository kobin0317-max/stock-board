"""관심 종목 사이트의 시세 갱신 스크립트.

GitHub Actions가 장중에 몇 분마다 실행한다. watchlist.json에 적힌 종목의 시세와 차트를
Yahoo Finance(yfinance)에서 받아 data/ 폴더에 JSON으로 저장하고, 목표가에 닿은 알림을
기록한다. 텔레그램 봇 설정(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)이 있으면 메시지도 보낸다.

    python scripts/update.py
"""
import json
import os
import pathlib
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import yfinance as yf

ROOT = pathlib.Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
HIST = DATA / "hist"
DAILY_TTL = 60 * 60  # 1개월·3개월·1년 차트용 일봉은 한 시간에 한 번만 새로 받는다
DAY_MS = 86400 * 1000


def num(x):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if x == x and abs(x) != float("inf") else None


def epoch_ms(x):
    if hasattr(x, "timestamp"):
        return int(x.timestamp() * 1000)
    n = num(x)
    return int(n * 1000) if n is not None else None


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))  # 메모장이 붙이는 BOM도 읽는다
    except (FileNotFoundError, ValueError):
        return default


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")), encoding="utf-8")


def file_name(sym):
    """페이지(index.html의 fileOf)와 같은 규칙으로 종목 코드를 파일 이름으로 바꾼다."""
    return "".join(ch if ch.isascii() and (ch.isalnum() or ch in ".-") else "_" for ch in sym) + ".json"


def bars(df):
    """[시각(ms), 시가, 고가, 저가, 종가] 목록. 종가가 없는 줄은 뺀다."""
    out = []
    for ts, r in df.dropna(subset=["Close"]).iterrows():
        o, h, l, c = (num(r[k]) for k in ("Open", "High", "Low", "Close"))
        out.append([int(ts.timestamp() * 1000)] + [round(v, 4) if v is not None else None for v in (o, h, l, c)])
    return out


def fetch(sym, now, old):
    """한 종목의 현재가와 차트(1일·1주·1개월·3개월·1년)를 받는다."""
    t = yf.Ticker(sym)
    day = t.history(period="1d", interval="5m", auto_adjust=False)
    if day.empty:  # 상장폐지됐거나 없는 코드
        return {"symbol": sym, "error": "no_data"}, None
    md = t.history_metadata or {}
    tz = ZoneInfo(md.get("exchangeTimezoneName") or "UTC")
    ranges = {"1d": bars(day), "5d": bars(t.history(period="5d", interval="30m", auto_adjust=False))}

    if old.get("dailyAt", 0) > now - DAILY_TTL and old.get("ranges", {}).get("1y"):
        daily, daily_at = old["ranges"]["1y"], old["dailyAt"]
    else:
        daily, daily_at = bars(t.history(period="1y", interval="1d", auto_adjust=False)), now

    price = num(md.get("regularMarketPrice")) or ranges["1d"][-1][4]
    # 받아 둔 일봉의 마지막 날을 오늘 장중 데이터로 고쳐서, 일봉 차트도 지금 가격까지 보이게 한다
    intraday = [b for b in ranges["1d"] if None not in b]
    if intraday:
        d = datetime.fromtimestamp(intraday[0][0] / 1000, tz).date()
        today = [int(datetime.combine(d, dtime(), tz).timestamp() * 1000), intraday[0][1],
                 max(b[2] for b in intraday), min(b[3] for b in intraday), round(price, 4)]
        last_day = datetime.fromtimestamp(daily[-1][0] / 1000, tz).date() if daily else None
        if last_day == d:
            o = daily[-1][1] if daily[-1][1] is not None else today[1]
            daily = daily[:-1] + [[daily[-1][0], o, max(today[2], daily[-1][2] or today[2]),
                                   min(today[3], daily[-1][3] or today[3]), today[4]]]
        elif last_day is None or last_day < d:
            daily = daily + [today]
    end = daily[-1][0] if daily else 0
    ranges["1y"] = daily
    ranges["3mo"] = [b for b in daily if b[0] >= end - 92 * DAY_MS]
    ranges["1mo"] = [b for b in daily if b[0] >= end - 31 * DAY_MS]

    # 전일 종가는 오늘(마지막 거래일) 바로 앞 일봉의 종가로 잡는다.
    # 5분봉 응답의 chartPreviousClose는 엉뚱한 날 값이 올 때가 있어서 쓰지 않는다.
    prev = None
    if intraday:
        before = [b for b in daily if b[4] is not None and datetime.fromtimestamp(b[0] / 1000, tz).date() < d]
        prev = before[-1][4] if before else None
    if prev is None:
        prev = num(md.get("previousClose") or md.get("chartPreviousClose"))
    quote ={"symbol": sym, "price": price, "prev": prev, "time": epoch_ms(md.get("regularMarketTime")),
             "currency": md.get("currency"), "name": md.get("shortName") or md.get("longName")}
    hist = {"symbol": sym, "currency": quote["currency"], "prev": prev, "dailyAt": daily_at, "ranges": ranges}
    return quote, hist


def safe_fetch(sym, now):
    old = read_json(HIST / file_name(sym), {})
    try:
        return fetch(sym, now, old)
    except Exception as e:  # 한 종목이 실패해도 나머지는 계속한다
        return {"symbol": sym, "error": f"{type(e).__name__}: {e}"[:200]}, None


def money(sym, cur, v):
    if sym.startswith("^"):
        return f"{v:,.2f}"
    if cur == "KRW":
        return f"{v:,.2f}원" if sym.endswith("=X") else f"{v:,.0f}원"
    if cur == "USD":
        return f"${v:,.2f}"
    return f"{v:,.2f} {cur or ''}".strip()


def send_telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False
    body = urllib.parse.urlencode({"chat_id": chat, "text": "[관심 종목 알림] " + text}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=15) as r:
            return r.status == 200
    except Exception as e:  # 주소에 봇 키가 들어 있으니 오류 종류만 남긴다
        print("텔레그램 전송 실패:", type(e).__name__, getattr(e, "code", ""), file=sys.stderr)
        return False


def same(a, b):
    return a.get("sym") == b.get("sym") and a.get("dir") == b.get("dir") and num(a.get("price")) == num(b.get("price"))


def check_alerts(alerts, stocks, quotes, state):
    names = {s["sym"]: s.get("name") or s["sym"] for s in stocks}
    alerts = [a for a in alerts if isinstance(a, dict) and a.get("dir") in ("above", "below") and num(a.get("price"))]
    # watchlist.json에서 지운 알림은 기록에서도 빼서, 같은 알림을 다시 넣으면 다시 울리게 한다
    state["fired"] = [f for f in state.get("fired", []) if any(same(f, a) for a in alerts)]
    fired = 0
    for a in alerts:
        if any(same(f, a) for f in state["fired"]):
            continue
        q = quotes.get(a.get("sym")) or {}
        p, target = num(q.get("price")), num(a["price"])
        if p is None or q.get("stale"):
            continue
        if (p >= target) if a["dir"] == "above" else (p <= target):
            at = int(time.time() * 1000)
            sym, cur = a["sym"], q.get("currency")
            text = (f"{names.get(sym, sym)} {money(sym, cur, p)} · 목표 {money(sym, cur, target)} "
                    f"{'이상' if a['dir'] == 'above' else '이하'} 도달")
            state["fired"].append({"sym": sym, "dir": a["dir"], "price": target, "at": at, "hit": p})
            state.setdefault("log", []).insert(0, {"at": at, "text": text})
            sent = send_telegram(text)
            print("알림:", text, "(텔레그램 보냄)" if sent else "")
            fired += 1
    state["log"] = state.get("log", [])[:50]
    return fired


def main():
    watch = read_json(ROOT / "watchlist.json", None)
    if not isinstance(watch, dict):
        sys.exit("watchlist.json을 읽지 못했어요. JSON 형식(쉼표, 따옴표)을 확인해 주세요.")
    stocks = [s for s in watch.get("stocks", []) if isinstance(s, dict) and s.get("sym")]
    now = int(time.time())
    old_quotes = read_json(DATA / "quotes.json", {}).get("quotes", {})

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda s: safe_fetch(s["sym"], now), stocks))

    quotes = {}
    for s, (q, hist) in zip(stocks, results):
        sym = s["sym"]
        if "error" in q and old_quotes.get(sym, {}).get("price") is not None:
            q = {**old_quotes[sym], "stale": True, "error": q["error"]}  # 이번에 못 받으면 지난 시세를 지연 표시
        quotes[sym] = q
        if hist:
            write_json(HIST / file_name(sym), hist)
    keep = {file_name(s["sym"]) for s in stocks}
    for f in HIST.glob("*.json"):  # 목록에서 뺀 종목의 차트 파일은 지운다
        if f.name not in keep:
            f.unlink()

    state = read_json(DATA / "state.json", {})
    fired = check_alerts(watch.get("alerts", []), stocks, quotes, state)
    telegram = bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"))
    write_json(DATA / "quotes.json", {"updated": int(time.time() * 1000), "telegram": telegram, "quotes": quotes})
    write_json(DATA / "state.json", state)

    bad = [q["symbol"] for q in quotes.values() if "error" in q]
    print(f"종목 {len(quotes)}개 갱신, 실패 {len(bad)}개 {bad if bad else ''}, 새 알림 {fired}개")
    if stocks and len(bad) == len(stocks):
        sys.exit("모든 종목의 시세를 받지 못했어요.")


if __name__ == "__main__":
    main()
