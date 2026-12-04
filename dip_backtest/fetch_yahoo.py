"""抓錯殺股回測要用的日線 (Yahoo Finance，不用 FinMind 額度、不打證交所)。

存到 dip_backtest/cache/{代號}.json：日期、收盤、還原收盤 (含股利與分割)、成交量、現金股利。
股票清單 = 撿煙頭回測已存的全市場股價檔裡出現過的 4 碼普通股 (含後來下市的，盡量減少倖存者偏差) + 大盤指數 + 0050。
用法：python fetch_yahoo.py           (已抓過的會跳過，中斷重跑會接著抓)
"""
import os, sys, json, time, glob, datetime
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
PX = os.path.join(HERE, "..", "..", "netnet-bt", "backtest_cache", "px")
os.makedirs(CACHE, exist_ok=True)
S = requests.Session()
S.headers["User-Agent"] = "Mozilla/5.0"


def universe():
    codes = {}
    files = sorted(glob.glob(os.path.join(PX, "*.json")))
    # 每個月取一天就夠 (同一個月上下市的很少)
    seen_month = set()
    for f in files:
        name = os.path.basename(f)[:-5]          # L_20200302
        mkt, day = name.split("_")
        key = (mkt, day[:6])
        if key in seen_month:
            continue
        seen_month.add(key)
        try:
            rows = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        for r in rows or []:
            c = r.get("Code", "")
            if len(c) == 4 and c.isdigit() and c[0] != "0":
                codes.setdefault(c, mkt)
    return codes


def fetch(sym):
    r = S.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}",
              params={"period1": 0, "period2": int(time.time()) + 86400, "interval": "1d", "events": "div,split"},
              timeout=30)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    res = r.json()["chart"]["result"]
    if not res:
        return None
    j = res[0]
    ts = j.get("timestamp") or []
    if not ts:
        return None
    q = j["indicators"]["quote"][0]
    adj = j["indicators"].get("adjclose", [{}])[0].get("adjclose") or q["close"]
    tz = j["meta"].get("gmtoffset", 28800)
    day = lambda t: (datetime.datetime.utcfromtimestamp(t + tz)).date().isoformat()
    ev = j.get("events", {})
    return {
        "symbol": sym,
        "date": [day(t) for t in ts], "close": q["close"], "adj": adj, "volume": q["volume"],
        "div": {day(int(v["date"])): v["amount"] for v in ev.get("dividends", {}).values()},
        "split": {day(int(v["date"])): [v["numerator"], v["denominator"]] for v in ev.get("splits", {}).values()},
    }


def get(code, sym_list):
    path = os.path.join(CACHE, f"{code}.json")
    if os.path.exists(path):
        return "skip"
    for sym in sym_list:
        for wait in (0, 5, 20, 60):
            if wait:
                time.sleep(wait)
            try:
                d = fetch(sym)
                break
            except Exception as e:
                d, err = "ERR", e
        if d == "ERR":
            return f"error {err}"
        if d:
            json.dump(d, open(path, "w", encoding="utf-8"))
            return sym
        time.sleep(0.3)
    json.dump({"symbol": None}, open(path, "w", encoding="utf-8"))
    return "none"


if __name__ == "__main__":
    get("TWII", ["^TWII"])
    get("0050", ["0050.TW"])
    get("0056", ["0056.TW"])
    u = universe()
    print(f"股票 {len(u)} 檔", flush=True)
    for i, (c, m) in enumerate(sorted(u.items(), reverse="--reverse" in sys.argv)):
        syms = [f"{c}.TW", f"{c}.TWO"] if m == "L" else [f"{c}.TWO", f"{c}.TW"]
        res = get(c, syms)
        if res != "skip":
            time.sleep(0.4)
        if i % 100 == 0:
            print(i, c, res, flush=True)
    print("DONE", flush=True)
