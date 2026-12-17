"""사이트에서 보낸 요청(GitHub 이슈 제목)대로 watchlist.json의 관심 종목을 더하거나 뺀다.

GitHub Actions(.github/workflows/watchlist.yml)가 저장소 주인이 연 이슈마다 실행한다.
이슈 제목 형식:
    [보드] 추가 005930 삼성전자      (이름은 없어도 된다)
    [보드] 삭제 005930.KS

    ISSUE_TITLE="[보드] 추가 AAPL" python scripts/edit_watchlist.py
결과는 GITHUB_OUTPUT의 changed(true/false), message(이슈에 남길 말)로 돌려준다.
"""
import json
import os
import pathlib
import re
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
WATCH = ROOT / "watchlist.json"
TITLE_RE = re.compile(r"^\s*\[보드\]\s*(추가|삭제)\s+(\S+)(?:\s+(.*\S))?\s*$")
SYM_RE = re.compile(r"^[A-Za-z0-9.^=\-]{1,24}$")


def output(changed, message):
    print(message)
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        mark = uuid.uuid4().hex
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"changed={'true' if changed else 'false'}\n")
            f.write(f"message<<{mark}\n{message}\n{mark}\n")


def dump(watch):
    """한 종목·알림이 한 줄이 되게 써서 GitHub에서 고치기 쉽게 한다."""
    def block(key):
        items = watch.get(key, [])
        if not items:
            return f'  "{key}": []'
        return f'  "{key}": [\n' + ",\n".join("    " + json.dumps(x, ensure_ascii=False) for x in items) + "\n  ]"
    return "{\n" + block("stocks") + ",\n" + block("alerts") + "\n}\n"


def resolve(code):
    """종목 코드를 Yahoo 심볼로 바꾸고 이름을 찾는다. 6자리 숫자는 코스피(.KS), 코스닥(.KQ) 순으로 찾는다."""
    import time

    import yfinance as yf

    code = code.strip().upper()
    cands = [code + ".KS", code + ".KQ"] if re.fullmatch(r"\d{6}", code) else [code]
    for sym in cands:
        try:
            t = yf.Ticker(sym)
            if t.history(period="5d", interval="1d").empty:  # 없거나 상장폐지된 코드
                continue
            md = t.history_metadata or {}
            # Yahoo에는 다른 시장의 옛 기록(유형 MUTUALFUND, 마지막 시세가 몇 년 전)이 남아 있을 때가 있어 건너뛴다
            last = md.get("regularMarketTime")
            last = last.timestamp() if hasattr(last, "timestamp") else float(last or 0)
            if md.get("instrumentType") == "MUTUALFUND" or time.time() - last > 30 * 86400:
                continue
            return sym, md.get("shortName") or md.get("longName")
        except Exception:
            continue
    return None, None


def base(sym):
    return re.sub(r"\.(KS|KQ)$", "", sym.upper())


def main():
    m = TITLE_RE.match(os.environ.get("ISSUE_TITLE", ""))
    if not m:
        output(False, "제목이 `[보드] 추가 005930` 또는 `[보드] 삭제 005930.KS` 형식이 아니어서 아무것도 바꾸지 않았어요.")
        return
    act, code, name = m.group(1), m.group(2), (m.group(3) or "").strip()[:30]
    if not SYM_RE.match(code):
        output(False, f"`{code[:30]}`는 종목 코드 형식이 아니에요. 영문·숫자 코드로 다시 요청해 주세요.")
        return
    watch = json.loads(WATCH.read_text(encoding="utf-8-sig"))
    stocks = watch.setdefault("stocks", [])
    watch.setdefault("alerts", [])
    found = [s for s in stocks if s.get("sym", "").upper() == code.upper() or base(s.get("sym", "")) == base(code)]

    if act == "추가":
        if found:
            output(False, f"{found[0].get('name') or found[0]['sym']}({found[0]['sym']})는 이미 관심 종목에 있어요.")
            return
        sym, yname = resolve(code)
        if not sym:
            output(False, f"`{code}`로 종목을 찾지 못했어요. 코드를 확인해 주세요. (코스피·코스닥은 6자리 숫자, 미국은 티커)")
            return
        if any(s.get("sym") == sym for s in stocks):
            output(False, f"{sym}는 이미 관심 종목에 있어요.")
            return
        stocks.append({"sym": sym, "name": name or yname or sym})
        WATCH.write_text(dump(watch), encoding="utf-8")
        output(True, f"{name or yname or sym}({sym})를 관심 종목에 넣었어요. 시세는 1~2분 뒤 사이트에 보여요.")
    else:
        if not found:
            output(False, f"`{code}`는 관심 종목에 없어요.")
            return
        syms = {s["sym"] for s in found}
        watch["stocks"] = [s for s in stocks if s.get("sym") not in syms]
        before = len(watch["alerts"])
        watch["alerts"] = [a for a in watch["alerts"] if a.get("sym") not in syms]
        WATCH.write_text(dump(watch), encoding="utf-8")
        gone = before - len(watch["alerts"])
        names = ", ".join(f"{s.get('name') or s['sym']}({s['sym']})" for s in found)
        output(True, f"{names}를 관심 종목에서 뺐어요." + (f" 목표가 알림 {gone}개도 함께 지웠어요." if gone else ""))


if __name__ == "__main__":
    main()
