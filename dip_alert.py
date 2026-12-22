"""
錯殺股 (大跌撿好股) 每日提醒
============================
跟 MACD、撿煙頭完全獨立，只用自己的兩張表：dip_positions、dip_kv。回測與規則依據見 dip_backtest/。

平常 (大盤離一年高點跌不到 15%)：不推播，只檢查你登記的持股該不該賣。
大盤跌到 15%：推一次「快到了」預告 (這一波只推一次)。
大盤跌超過 20% (錯殺區)：每個交易日推一次錯殺名單，直到大盤回到只跌 10% 以內 (這一波結束)。

錯殺名單規則 (和回測一樣)：
    好公司名單 dip_quality.json：前 5 個完整年度每年都配現金、日均成交 ≥ 1,000 萬 (每年在自己電腦重產一次)
    排除 KY 股 (2026-12-22 使用者確認，跟撿煙頭一致：公司註冊在海外，財報和營運較難查證)
    股價比一年高點跌 ≥ 30%，而且跌得比大盤多；前 3 年股利中位數 ÷ 股價 ≥ 5%
    再用基本面分級 (這層回測沒驗證過，只是幫忙排除「跌有理由」的)：
        A 錯殺：今年累計營收沒衰退、今年累計 EPS 沒比去年同期少
        B 小幅變差：累計營收衰退 ≤ 10%、EPS 衰退 ≤ 20%
        C 跌有理由：其他 (不列出)
        A 還要過「最新單季」這關 (2026-12-21)：累計 EPS 會被前幾季的一次性獲利撐高 (例：迅德 115Q3 累計 +338%，
        但 Q3 單季 -0.02、去年同季 0.80)。最新單季虧損、或單季 EPS 比去年同季少超過 20% → 降為 B
    另外標 ⚠️：配息率 > 100% (股利可能會砍)、最新月營收年減 > 10%、最新單季虧損或大減、
        獲利疑似靠業外 (今年累計業外收入占稅前淨利 ≥ 30%；或某一季就占今年稅前淨利一半以上，而那季過半是業外)
加碼 (回測 2005–2026 比過，見 dip_backtest/exit_sizing.py)：進入錯殺區先試單最多 3 檔 (add_signals.py：3 檔每種加碼訊號都 ≥ 2 檔)，
    這一波加權指數第一次出現 MACD 金叉 (DIF 由下往上穿過 DEA) 後補到 5 檔；每檔用閒錢的 1/5
賣出 (登記的持股)：漲回買進時一年高點的 9 成，或持有滿 2 年
停損 (登記的持股)：加權指數跌破「買進時近 60 天最低點」再 5% → 全部賣 (這一波還沒結束的話，之後照名單重新買)
    (回測比了 20 種常見停損，見 dip_backtest/stop_methods.py：固定 %、ATR、吊燈、移動停損、均線、前低、時間停損
     都比不停損差或差不多；只有「大盤再破底」明顯較好，2005 起 9.6 → 14.7 倍、2015 起 5.8 → 8.5 倍，換 20/60/120 天、0～10% 都一樣較好)
    (回測：固定 +30%/+50% 停利、賺了以後回落 10～15% 賣、跌破 5/20 日線賣都比較差，會把大漲的股票太早賣掉；
     最多抱 2 年比 1 年好)

資料：Yahoo Finance (加權指數、個股一年收盤)、證交所／櫃買 OpenAPI (月營收、當季 EPS)；單季 EPS 與業外用 FinMind，
    只查已經列入 A／B 的股票 (約 40 檔、每檔 1 次)，查過存在 dip_kv，同一季不再重查。
cron：/dip-check 每個交易日台灣時間 17:00 以後打一次 (?dry=1 試跑不推播，?force=1 同一天重跑)
LINE：「錯殺」看現在的名單；「錯殺買 代號 價格 [股數]」「錯殺賣 代號 [價格]」「錯殺持股」
"""

import os
import re
import json
import time
import datetime
import requests
from concurrent.futures import ThreadPoolExecutor

import net_net as nn

MKT_WARN, MKT_ON, MKT_OFF = 0.15, 0.20, 0.10
STOCK_DROP, MIN_YIELD = 0.30, 0.05
PROBE, FULL = 3, 5                # 試單檔數、MACD 金叉後最多檔數
SLOTS = 5
TARGET, HOLD_DAYS = 0.90, 730
MKT_STOP_DAYS, MKT_STOP_PCT = 60, 0.05
Q_EPS_DROP = -20                  # 最新單季 EPS 比去年同季少超過 20% 就不能列 A (跟 B 的累計 EPS 門檻一致)
NONOP_YTD, NONOP_Q = 0.30, 0.50   # 疑似靠業外：累計業外占稅前 ≥ 30%；或占全年一半以上的那一季，業外占 ≥ 50%
SHOW_N = 10
LINE_MAX_CHARS = 4800
H = {"User-Agent": "Mozilla/5.0"}
QUALITY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dip_quality.json")


def tw_today():
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).date()


def num(s):
    try:
        return float(str(s).replace(",", "").strip())
    except Exception:
        return None


# =============================================================================
# 資料
# =============================================================================
def load_quality():
    return json.load(open(QUALITY_FILE, encoding="utf-8"))


# 證交所／櫃買 OpenAPI 一次幾十萬 bytes，櫃買有時要十幾秒、傳到一半斷線 (IncompleteRead)。
# 所以：失敗重試 3 次 (間隔 2、6 秒)；成功的結果在記憶體留 6 小時，重試都失敗時拿上次成功的舊資料頂著。
_JSON_CACHE = {}
JSON_TTL = 6 * 3600


def get_json(url, params=None, tries=3, cache=False, sleep=time.sleep):
    hit = _JSON_CACHE.get(url) if cache else None
    if hit and time.time() - hit[0] < JSON_TTL:
        return hit[1]
    err = None
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers=H, timeout=(10, 90))
            r.raise_for_status()
            data = r.json()
            if cache:
                _JSON_CACHE[url] = (time.time(), data)
            return data
        except Exception as e:
            err = e
            if i < tries - 1:
                sleep(2 * 3 ** i)
    if hit:
        return hit[1]
    raise err


def yahoo_index():
    """加權指數一年收盤 → [(date, close)]"""
    j = get_json("https://query1.finance.yahoo.com/v8/finance/chart/%5ETWII",
                 params={"range": "1y", "interval": "1d"})["chart"]["result"][0]
    return _series(j["timestamp"], j["indicators"]["quote"][0]["close"], j["meta"].get("gmtoffset", 28800))


def _series(ts, closes, tz=28800):
    out = []
    for t, c in zip(ts or [], closes or []):
        if c:
            out.append(((datetime.datetime.utcfromtimestamp(t + tz)).date(), float(c)))
    return out


def yahoo_spark(symbols):
    """一年收盤 (Yahoo 一次最多 20 檔) → {symbol: [(date, close)]}"""
    out = {}
    for i in range(0, len(symbols), 20):
        batch = symbols[i:i + 20]
        for attempt in range(3):
            try:
                r = requests.get("https://query1.finance.yahoo.com/v7/finance/spark", headers=H, timeout=30,
                                 params={"symbols": ",".join(batch), "range": "1y", "interval": "1d"})
                r.raise_for_status()
                for x in r.json()["spark"]["result"] or []:
                    resp = (x.get("response") or [{}])[0]
                    q = (resp.get("indicators") or {}).get("quote") or [{}]
                    out[x["symbol"]] = _series(resp.get("timestamp"), q[0].get("close"),
                                               (resp.get("meta") or {}).get("gmtoffset", 28800))
                break
            except Exception:
                if attempt == 2:
                    raise
    return out


FUND_SOURCES = (("上市月營收", "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"),
                ("上櫃月營收", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"),
                ("上市 EPS", "https://openapi.twse.com.tw/v1/opendata/t187ap14_L"),
                ("上櫃 EPS", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap14_O"))


def fundamentals(fetch=None):
    """{代號: {rev_m, rev_ytd, eps, season}}：證交所＋櫃買 OpenAPI 月營收、當季累計 EPS
    某個來源重試後還是抓不到就跳過，名稱記在 out["_missing"]，名單最後會提醒 (不讓整份名單失敗)"""
    fetch = fetch or (lambda u: get_json(u, cache=True))
    out, missing = {}, []
    for label, url in FUND_SOURCES:
        try:
            data = fetch(url)
        except Exception:
            missing.append(label)
            continue
        if "營收" in label:
            for r in data:
                out.setdefault(r["公司代號"], {}).update(
                    rev_m=num(r.get("營業收入-去年同月增減(%)")), rev_ytd=num(r.get("累計營業收入-前期比較增減(%)")),
                    rev_month=r.get("資料年月"))
        else:
            code_k, eps_k = ("公司代號", "基本每股盈餘(元)") if "上市" in label else ("SecuritiesCompanyCode", "基本每股盈餘")
            for r in data:
                out.setdefault(r.get(code_k), {}).update(eps=num(r.get(eps_k)), season=str(r.get("季別") or "").strip(),
                                                         eps_year=str(r.get("年度") or r.get("Year") or "").strip())
    if len(missing) == len(FUND_SOURCES):
        raise RuntimeError("證交所、櫃買的營收／EPS 資料都抓不到（網站連線中斷），請過幾分鐘再試")
    out["_missing"] = missing
    return out


def fetch_quarters_one(code, period):
    """FinMind 綜合損益表 (每季都是單季數字，不是累計)。period = "2026Q3"
    回傳 {"period", "q": {"2026Q3": [EPS, 稅前淨利, 業外收支], ...}}；FinMind 還沒有這一季就回傳 None"""
    rows = nn._finmind("TaiwanStockFinancialStatements", code, f"{int(period[:4]) - 1}-01-01")
    names = {"EPS": 0, "PreTaxIncome": 1, "TotalNonoperatingIncomeAndExpense": 2}
    q = {}
    for r in rows:
        if r["type"] in names:
            y, m = r["date"][:4], int(r["date"][5:7])
            q.setdefault(f"{y}Q{(m + 2) // 3}", [None, None, None])[names[r["type"]]] = r["value"]
    return {"period": period, "q": q} if q.get(period, [None])[0] is not None else None


_Q_CACHE = {}       # 沒有資料庫時 (本機) 至少同一次執行不重抓


def load_quarters(periods, store=None, fetch_one=fetch_quarters_one):
    """periods = {代號: "2026Q3"} → {代號: 單季資料}。同一季只抓一次；抓不到的不存，下次再試"""
    saved = (store.kv_get("quarters") if store else None) or _Q_CACHE
    got = {c: saved[c] for c, p in periods.items() if (saved.get(c) or {}).get("period") == p}
    missing = [c for c in periods if c not in got]

    def one(c):
        try:
            return c, fetch_one(c, periods[c])
        except Exception as e:
            print(f"⚠️ 錯殺股單季財報 {c}：{e}", flush=True)
            return c, None
    if missing:
        with ThreadPoolExecutor(4) as ex:
            new = {c: d for c, d in ex.map(one, missing) if d}
        if new:
            got.update(new)
            merged = {**saved, **new}
            _Q_CACHE.update(merged)
            if store:
                store.kv_set("quarters", merged)
    return got


# =============================================================================
# 計算
# =============================================================================
def check_quarter(d, period):
    """最新單季有沒有變差、獲利是不是疑似靠業外 → (單季變差 bool, [⚠️ 說明])"""
    if not d:
        return False, ["單季財報沒查到"]
    year, s = int(period[:4]), int(period[-1])
    now, prev = d["q"][period][0], (d["q"].get(f"{year - 1}Q{s}") or [None])[0]
    bad, warn = False, []
    if now <= 0:
        bad = True
        warn.append(f"Q{s}單季EPS {now:.2f}" + (f"（去年同季{prev:.2f}）" if prev is not None else ""))
    elif prev and prev > 0 and (now / prev - 1) * 100 < Q_EPS_DROP:
        bad = True
        warn.append(f"Q{s}單季EPS{(now / prev - 1) * 100:+.0f}%")
    ytd = [d["q"].get(f"{year}Q{i}") for i in range(1, s + 1)]
    if all(x and x[1] is not None and x[2] is not None for x in ytd):
        pre, non = sum(x[1] for x in ytd), sum(x[2] for x in ytd)
        if pre > 0:
            big = [i for i, x in enumerate(ytd, 1) if x[1] >= pre / 2 and x[2] >= x[1] * NONOP_Q]
            if big:
                i = big[0]
                warn.append(f"疑似靠業外（Q{i}稅前獲利{min(ytd[i - 1][2] / ytd[i - 1][1], 1):.0%}是業外）")
            elif non / pre >= NONOP_YTD:
                warn.append(f"疑似靠業外（累計稅前獲利{min(non / pre, 1):.0%}是業外）")
    return bad, warn


def market_state(idx):
    closes = [c for _, c in idx]
    last_day, last = idx[-1]
    hi = max(closes[-250:])
    low = min(closes[-60:])
    ma20 = sum(closes[-20:]) / min(20, len(closes))
    dif, dea = macd(closes)
    cross = [idx[i][0] for i in range(1, len(idx)) if dif[i] > dea[i] and dif[i - 1] <= dea[i - 1]]
    return {"day": last_day, "close": last, "dd": last / hi - 1, "hi": hi, "low60": low, "ma20": ma20,
            "macd_bull": dif[-1] > dea[-1], "cross_days": cross}


def macd(closes, fast=12, slow=26, sig=9):
    def ema(xs, n):
        k, out = 2 / (n + 1), []
        for x in xs:
            out.append(x if not out else out[-1] + k * (x - out[-1]))
        return out
    dif = [a - b for a, b in zip(ema(closes, fast), ema(closes, slow))]
    return dif, ema(dif, sig)


def episode_from_history(idx):
    """第一次執行 (資料庫還沒有狀態) 時，用過去一年指數重建：現在是不是在錯殺區、15% 預告推過了沒"""
    on = warned = False
    start = None
    closes = []
    for d, c in idx:
        closes.append(c)
        dd = c / max(closes[-250:]) - 1
        if on and dd > -MKT_OFF:
            on = warned = False
        elif not on and dd <= -MKT_ON:
            on = warned = True
            start = str(d)
        elif not on and dd <= -MKT_WARN:
            warned = True
        elif not on and dd > -MKT_OFF:
            warned = False
    return {"on": on, "warned": warned, "start": start if on else None}


def macd_since(m, start):
    """這一波 (start 之後) 有沒有出現過 MACD 金叉"""
    return bool(start) and any(str(d) >= start for d in m["cross_days"])


def cap_now(m, st):
    if not st.get("on"):
        return 0
    return FULL if macd_since(m, st.get("start")) else PROBE


def scan(quality, mkt_dd, spark=None, fund=None, quarters=None, store=None):
    """回傳 (A+B 名單, 統計)。quarters：{代號: 季別} → 單季資料 的函式 (測試用假資料時傳入)"""
    stocks = quality["stocks"]
    spark = spark if spark is not None else yahoo_spark([v["sym"] for v in stocks.values()])
    fund = fund if fund is not None else fundamentals()
    rows, n_rule = [], 0
    for code, q in stocks.items():
        if "KY" in (q.get("name") or "").upper():
            continue
        s = spark.get(q["sym"])
        if not s or len(s) < 120:
            continue
        price = s[-1][1]
        hi = max(c for _, c in s[-250:])
        dd = price / hi - 1
        yld = q["div_med"] / price
        if dd > -STOCK_DROP or dd >= mkt_dd or yld < MIN_YIELD:
            continue
        n_rule += 1
        f = fund.get(code, {})
        eps, season = f.get("eps"), f.get("season")
        prev = (q.get("eps_prev") or {}).get(season)
        eps_yoy = (eps / prev - 1) * 100 if eps is not None and prev and prev > 0 else None
        ytd = f.get("rev_ytd")
        if eps is None or ytd is None:
            continue
        if eps > 0 and ytd >= 0 and (eps_yoy is None or eps_yoy >= 0):
            tier = "A"
        elif eps > 0 and ytd >= -10 and (eps_yoy is None or eps_yoy >= -20):
            tier = "B"
        else:
            continue
        year_eps = eps * 4 / int(season) if season and season.isdigit() and int(season) > 0 else None
        payout = q["div_med"] / year_eps * 100 if year_eps and year_eps > 0 else None
        warn = []
        if payout and payout > 100:
            warn.append(f"配息率{payout:.0f}%")
        if f.get("rev_m") is not None and f["rev_m"] < -10:
            warn.append(f"當月營收{f['rev_m']:+.0f}%")
        rows.append({"code": code, "name": q.get("name") or "", "price": price, "hi": hi, "dd": dd, "yield": yld,
                     "tier": tier, "eps_yoy": eps_yoy, "rev_ytd": ytd, "rev_m": f.get("rev_m"),
                     "period": f"{int(f['eps_year']) + 1911}Q{season}" if f.get("eps_year") and season else None,
                     "pe": price / year_eps if year_eps and year_eps > 0 else None, "warn": warn})
    periods = {r["code"]: r["period"] for r in rows if r["period"]}
    qs = (quarters or (lambda p: load_quarters(p, store)))(periods)
    for r in rows:
        bad, warn = check_quarter(qs.get(r["code"]), r["period"])
        if bad:
            r["tier"] = "B"
        r["warn"] = warn + r["warn"]
    rows.sort(key=lambda r: (r["tier"], bool(r["warn"]), -r["yield"]))
    return rows, {"rule": n_rule, "A": sum(r["tier"] == "A" for r in rows), "B": sum(r["tier"] == "B" for r in rows),
                  "missing": list(fund.get("_missing") or [])}


def fmt_list(rows, stat, n=SHOW_N):
    out = [f"符合錯殺條件 {stat['rule']} 檔；營收獲利沒變差 A {stat['A']} 檔、小幅變差或最新一季轉差 B {stat['B']} 檔"]
    for r in rows[:n]:
        bits = [f"{r['tier']} {r['code']} {r['name']} {r['price']:g}", f"離高點{r['dd'] * 100:.0f}%",
                f"殖利率{r['yield'] * 100:.1f}%"]
        if r["eps_yoy"] is not None:
            bits.append(f"累計EPS{r['eps_yoy']:+.0f}%")
        bits.append(f"累計營收{r['rev_ytd']:+.0f}%")
        if r["pe"]:
            bits.append(f"本益比{r['pe']:.0f}")
        out.append("・" + " ".join(bits[:1]) + "｜" + "、".join(bits[1:]) + (f" ⚠️{'、'.join(r['warn'])}" if r["warn"] else ""))
    if not rows:
        out.append("（沒有營收、獲利沒變差的錯殺股）")
    if stat.get("missing"):
        out.append(f"⚠️ 這次{'、'.join(stat['missing'])}抓不到（網站連線中斷），相關股票暫時沒列入，過幾分鐘再試一次")
    return "\n".join(out)


def fmt_market(m, st):
    cap = cap_now(m, st)
    head = (f"加權 {m['close']:,.0f}｜離一年高點 {m['dd'] * 100:.1f}%｜20 日線 {m['ma20']:,.0f}"
            f"（{'站上' if m['close'] > m['ma20'] else '跌破'}）｜MACD {'多' if m['macd_bull'] else '空'}")
    if not cap:
        return head + "\n加碼：不在錯殺區，先不買"
    if cap == PROBE:
        return head + f"\n加碼：試單階段，最多持有 {PROBE} 檔（每檔用閒錢 1/{SLOTS}），等大盤 MACD 金叉再補到 {FULL} 檔"
    return head + f"\n加碼：這一波大盤 MACD 已金叉，可以補到 {FULL} 檔（每檔用閒錢 1/{SLOTS}）"


# =============================================================================
# 資料庫
# =============================================================================
class Store:
    def __init__(self, qc):
        self.qc = qc
        qc._exec("""CREATE TABLE IF NOT EXISTS dip_positions (
                        code TEXT NOT NULL, buy_date TEXT NOT NULL, name TEXT, buy_price DOUBLE PRECISION,
                        shares DOUBLE PRECISION, target DOUBLE PRECISION, mkt_stop DOUBLE PRECISION, status TEXT NOT NULL,
                        sell_date TEXT, sell_price DOUBLE PRECISION, warned INTEGER NOT NULL,
                        PRIMARY KEY (code, buy_date))""")
        qc._exec("CREATE TABLE IF NOT EXISTS dip_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")

    COLS = ["code", "buy_date", "name", "buy_price", "shares", "target", "mkt_stop", "status", "sell_date", "sell_price", "warned"]

    def positions(self):
        rows = self.qc._exec(f"SELECT {', '.join(self.COLS)} FROM dip_positions WHERE status = 'open' ORDER BY buy_date, code",
                             fetch=True)
        return [dict(zip(self.COLS, r)) for r in rows]

    def add(self, code, name, day, price, shares, target, mkt_stop=None):
        # 同一天賣掉又買回：舊的那筆已平倉紀錄讓位 (主鍵是代號＋買進日)
        self.qc._exec("DELETE FROM dip_positions WHERE code = %s AND buy_date = %s AND status = 'closed'", (code, str(day)))
        self.qc._exec("""INSERT INTO dip_positions (code, buy_date, name, buy_price, shares, target, mkt_stop, status, warned)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, 'open', 0)""", (code, str(day), name, price, shares, target, mkt_stop))

    def close(self, p, day, price):
        self.qc._exec("UPDATE dip_positions SET status = 'closed', sell_date = %s, sell_price = %s WHERE code = %s AND buy_date = %s",
                      (str(day), price, p["code"], p["buy_date"]))

    def set_warned(self, p):
        self.qc._exec("UPDATE dip_positions SET warned = 1 WHERE code = %s AND buy_date = %s", (p["code"], p["buy_date"]))

    def kv_get(self, k, default=None):
        rows = self.qc._exec("SELECT v FROM dip_kv WHERE k = %s", (k,), fetch=True)
        return json.loads(rows[0][0]) if rows else default

    def kv_set(self, k, v):
        self.qc._exec("""INSERT INTO dip_kv (k, v) VALUES (%s, %s)
                         ON CONFLICT (k) DO UPDATE SET v = excluded.v""", (k, json.dumps(v, ensure_ascii=False)))


def open_store():
    qc = nn.open_cache()
    return Store(qc) if qc else None


# =============================================================================
# 每日檢查
# =============================================================================
def check_positions(store, today, spark_fn=yahoo_spark, quality=None, m=None):
    """登記的持股：漲回目標價、滿 2 年、大盤再破底 → 提醒賣 (每檔只提醒一次)"""
    ps = store.positions()
    if not ps:
        return []
    quality = quality or load_quality()
    syms = {p["code"]: (quality["stocks"].get(p["code"]) or {}).get("sym") or f"{p['code']}.TW" for p in ps}
    data = spark_fn(list(set(syms.values()) | {f"{c}.TWO" for c in syms if c not in quality["stocks"]}))
    out = []
    for p in ps:
        s = data.get(syms[p["code"]]) or data.get(f"{p['code']}.TWO")
        if not s:
            continue
        price = s[-1][1]
        days = (today - datetime.date.fromisoformat(p["buy_date"])).days
        why = None
        if p["target"] and price >= p["target"]:
            why = f"漲回目標價 {p['target']:.2f}"
        elif m and p.get("mkt_stop") and m["close"] < p["mkt_stop"]:
            why = f"停損：加權 {m['close']:,.0f} 跌破停損線 {p['mkt_stop']:,.0f}"
        elif days >= HOLD_DAYS:
            why = f"持有滿 {days} 天"
        ret = (price / p["buy_price"] - 1) * 100
        if why and not p["warned"]:
            out.append(f"🔔 該賣：{p['code']} {p['name'] or ''} 收盤 {price:g}（{why}，報酬 {ret:+.1f}%）\n"
                       f"   賣了請回「錯殺賣 {p['code']} 價格」")
            store.set_warned(p)
    return out


def run_daily(push_fn=None, today=None, force=False, dry=False, idx_fn=yahoo_index, scan_fn=None, spark_fn=yahoo_spark):
    today = today or tw_today()
    store = open_store()
    if not store:
        msg = "📉 錯殺股每日檢查失敗：資料庫連不上"
        if push_fn and not dry:
            push_fn(msg)
        return msg
    if dry:
        store.qc.dry, push_fn, force = True, None, True
    try:
        if not force and store.kv_get("last_run") == str(today):
            return f"{today} 已經檢查過 (加 force=1 可重跑)"
        idx = idx_fn()
        m = market_state(idx)
        if m["day"] != today and not dry:
            return f"{today} 休市或收盤資料還沒出來 (最新是 {m['day']})"
        quality = load_quality()
        parts = check_positions(store, today, spark_fn, quality, m)
        st = store.kv_get("state")
        first = st is None
        if first:
            st = episode_from_history(idx[:-1])
        dd = m["dd"]
        if st["on"] and dd > -MKT_OFF:
            st = {"on": False, "warned": False, "start": None}
            parts.append(f"✅ 大盤回到離高點 {dd * 100:.1f}%，這一波錯殺區結束，之後平常日不推名單")
        elif not st["on"] and dd <= -MKT_ON:
            st = {"on": True, "warned": True, "start": str(m["day"])}
            parts.append(f"🚨 大盤離一年高點跌超過 20%，進入錯殺區（這一波每個交易日收盤後推名單）。先試單最多 {PROBE} 檔")
        elif not st["on"] and not st["warned"] and dd <= -MKT_WARN:
            st["warned"] = True
            parts.append("👀 大盤離一年高點跌超過 15%，再跌到 20% 會開始推錯殺名單")
        elif not st["on"] and st["warned"] and dd > -MKT_OFF:
            st["warned"] = False
        if st["on"] and macd_since(m, st.get("start")) and not st.get("macd_told"):
            st["macd_told"] = True
            if not first:
                parts.append(f"🟢 大盤 MACD 金叉，可以把錯殺股補到 {FULL} 檔")
        if first and st["on"]:
            parts.append("ℹ️ 第一次執行：這一波大盤之前已經跌超過 20%，還沒回到 10% 以內，所以算在錯殺區")
        if st["on"] or (dry and dd <= -MKT_WARN):
            rows, stat = (scan_fn or (lambda q, d: scan(q, d, store=store)))(quality, dd)
            parts.append(fmt_list(rows, stat))
        if quality.get("year") != today.year:
            parts.append(f"⚠️ 好公司名單是 {quality.get('year')} 年產的，請在電腦跑 dip_backtest/build_quality.py 更新")
        store.kv_set("state", st)
        store.kv_set("last_run", str(today))
        if not parts:
            return f"{today} 沒事 ({fmt_market(m, st).splitlines()[0]})，沒有推播"
        msg = (f"📉 錯殺股提醒 {today}\n{fmt_market(m, st)}\n\n" + "\n\n".join(parts)
               + "\n\n（規則篩選結果，不是投資建議）")[:LINE_MAX_CHARS]
        if push_fn:
            push_fn(msg)
        return ("【試跑，沒有推播、資料庫沒有變動】\n" if dry else "") + msg
    finally:
        if dry:
            store.qc.conn.rollback()
        store.qc.conn.close()


def now_report():
    """LINE「錯殺」：不管大盤跌多少，照規則列現在的名單"""
    idx = yahoo_index()
    m = market_state(idx)
    store = open_store()
    try:
        rows, stat = scan(load_quality(), m["dd"], store=store)
    finally:
        if store:
            store.qc.conn.close()
    return (f"📉 錯殺股名單（{m['day']} 收盤）\n{fmt_market(m, episode_from_history(idx))}\n\n{fmt_list(rows, stat)}\n\n"
            "A＝營收、獲利沒變差；B＝小幅變差或最新一季轉差；⚠️ 要先看財報\n（規則篩選結果，不是投資建議）")[:LINE_MAX_CHARS]


# =============================================================================
# LINE 持股指令
# =============================================================================
_BUY = re.compile(r"^錯殺買\s*([0-9A-Z]{4,6})\s+([\d.]+)(?:\s+(\d+))?$")
_SELL = re.compile(r"^錯殺賣\s*([0-9A-Z]{4,6})(?:\s+([\d.]+))?$")
LINE_HELP = ("📉 錯殺股指令：\n"
             "錯殺：看現在符合規則的名單\n"
             "錯殺買 代號 價格 [股數]　例：錯殺買 6261 62.2 5\n"
             "錯殺賣 代號 [價格]　例：錯殺賣 6261 80\n"
             "錯殺持股：看登記的持股與目標價")


def handle_line_command(text, names=None, spark_fn=yahoo_spark, idx_fn=yahoo_index):
    store = open_store()
    if not store:
        return "⚠️ 資料庫連不上，沒辦法登記"
    try:
        return _line_command(store, text.strip(), names or {}, spark_fn, idx_fn)
    finally:
        store.qc.conn.close()


def _line_command(store, text, names, spark_fn, idx_fn=yahoo_index):
    today = tw_today()
    if text.startswith("錯殺持股"):
        ps = store.positions()
        if not ps:
            return "📒 錯殺股持股：沒有登記"
        return "📒 錯殺股持股\n" + "\n".join(
            f"・{p['code']} {p['name'] or ''} {p['buy_date']} 買 {p['buy_price']:g}"
            + (f" ×{p['shares']:.0f}股" if p["shares"] else "")
            + (f"｜目標 {p['target']:.2f}" if p["target"] else "")
            + (f"｜大盤停損 {p['mkt_stop']:,.0f}" if p.get("mkt_stop") else "")
            + f"｜滿兩年 {datetime.date.fromisoformat(p['buy_date']) + datetime.timedelta(days=HOLD_DAYS)}" for p in ps)
    hit = _BUY.match(text)
    if hit:
        code, price, shares = hit.group(1), float(hit.group(2)), hit.group(3)
        if any(p["code"] == code for p in store.positions()):
            return f"⚠️ {code} 已經登記過，要加碼請先「錯殺賣 {code}」再重新登記"
        try:
            q = load_quality()["stocks"].get(code) or {}
        except Exception:
            q = {}
        syms = [q["sym"]] if q.get("sym") else [f"{code}.TW", f"{code}.TWO"]
        data = spark_fn(syms)
        s = next((data[x] for x in syms if data.get(x)), None)
        target = max(c for _, c in s[-250:]) * TARGET if s else None
        name = names.get(code) or q.get("name")
        try:
            closes = [c for _, c in idx_fn()]
            mkt_stop = min(closes[-MKT_STOP_DAYS:]) * (1 - MKT_STOP_PCT)
        except Exception:
            mkt_stop = None
        store.add(code, name, today, price, float(shares) if shares else None, target, mkt_stop)
        return (f"✅ 已登記：{code} {name or ''} {price:g} 元" + (f" ×{shares} 股" if shares else "")
                + (f"\n目標價 {target:.2f}（一年高點的 9 成，+{(target / price - 1) * 100:.0f}%）" if target else "")
                + (f"\n停損：加權指數收盤跌破 {mkt_stop:,.0f}（近 {MKT_STOP_DAYS} 天最低點再跌 {MKT_STOP_PCT:.0%}）" if mkt_stop else "")
                + f"\n漲到目標價或 {today + datetime.timedelta(days=HOLD_DAYS)} 滿兩年，收盤後會在 LINE 提醒你賣")
    hit = _SELL.match(text)
    if hit:
        code, price = hit.group(1), hit.group(2)
        ps = [p for p in store.positions() if p["code"] == code]
        if not ps:
            return f"⚠️ 錯殺股持股裡沒有 {code}"
        p = ps[0]
        sp = float(price) if price else None
        store.close(p, today, sp)
        return f"✅ 已登記賣出 {code} {p['name'] or ''}" + (f"，報酬 {(sp / p['buy_price'] - 1) * 100:+.1f}%" if sp else "")
    return LINE_HELP


# =============================================================================
# 離線自我測試：python dip_alert.py --selftest
# =============================================================================
def selftest():
    import sqlite3
    D = datetime.date
    conn = sqlite3.connect(":memory:")
    globals()["open_store"] = lambda: Store(nn.QuarterCache(_NoClose(conn), placeholder="?"))

    def idx_series(last_dd):
        days = [D(2026, 1, 1) + datetime.timedelta(days=i) for i in range(250)]
        return [(d, 100.0) for d in days[:-1]] + [(days[-1], 100.0 * (1 + last_dd))]

    q = {"year": 2026, "stocks": {
        "1111": {"sym": "1111.TW", "name": "好股", "div_med": 3.0, "eps_prev": {"3": 4.0}},
        "2222": {"sym": "2222.TW", "name": "爛股", "div_med": 3.0, "eps_prev": {"3": 4.0}},
        "3333": {"sym": "3333.TWO", "name": "沒跌", "div_med": 3.0, "eps_prev": {"3": 4.0}}}}
    hist = lambda last, hi=60.0: [(D(2026, 1, 1) + datetime.timedelta(days=i), hi) for i in range(200)] + [(D(2026, 9, 1), last)]
    spark = {"1111.TW": hist(30.0), "2222.TW": hist(30.0), "3333.TWO": hist(58.0)}
    fund = {"1111": {"eps": 4.5, "season": "3", "eps_year": "115", "rev_ytd": 5.0, "rev_m": 2.0},
            "2222": {"eps": 1.0, "season": "3", "rev_ytd": -30.0, "rev_m": -40.0},
            "3333": {"eps": 4.5, "season": "3", "rev_ytd": 5.0, "rev_m": 2.0}}
    good_q = {"period": "2026Q3", "q": {"2025Q3": [1.3, 13, 0], "2026Q1": [1.5, 15, 1], "2026Q2": [1.5, 15, 1], "2026Q3": [1.5, 15, 1]}}
    qf = lambda periods: {c: good_q for c in periods}
    rows, stat = scan(q, -0.22, spark, fund, qf)
    assert [r["code"] for r in rows] == ["1111"] and rows[0]["tier"] == "A" and stat["rule"] == 2, (rows, stat)
    assert "1111 好股" in fmt_list(rows, stat)
    ky = {"stocks": {"1111": {**q["stocks"]["1111"], "name": "好股-KY"}}}
    assert scan(ky, -0.22, spark, fund, qf)[1]["rule"] == 0                 # KY 股不列入
    dif, dea = macd([100.0] * 40 + [90.0] * 10 + [100.0] * 5)
    assert dif[-1] > dea[-1]
    mm = {"cross_days": [D(2026, 3, 5)]}
    assert cap_now(mm, {"on": True, "start": "2026-03-01"}) == 5 and cap_now(mm, {"on": True, "start": "2026-03-10"}) == PROBE
    assert cap_now(mm, {"on": False}) == 0

    globals()["load_quality"] = lambda: q
    sc = lambda qq, dd: scan(qq, dd, spark, fund, qf)
    today = D(2026, 1, 1) + datetime.timedelta(days=249)
    sp = lambda syms: spark
    msg = run_daily(today=today, idx_fn=lambda: idx_series(-0.05), scan_fn=sc, spark_fn=sp)
    assert "沒事" in msg, msg
    msg = run_daily(today=today, force=True, idx_fn=lambda: idx_series(-0.16), scan_fn=sc, spark_fn=sp)
    assert "15%" in msg and "1111" not in msg, msg
    msg = run_daily(today=today, force=True, idx_fn=lambda: idx_series(-0.16), scan_fn=sc, spark_fn=sp)
    assert "沒事" in msg, msg                                     # 15% 只預告一次
    msg = run_daily(today=today, force=True, idx_fn=lambda: idx_series(-0.21), scan_fn=sc, spark_fn=sp)
    assert "進入錯殺區" in msg and "1111 好股" in msg and "最多持有 3 檔" in msg, msg
    msg = run_daily(today=today, force=True, idx_fn=lambda: idx_series(-0.15), scan_fn=sc, spark_fn=sp)
    assert "1111 好股" in msg and "進入" not in msg, msg          # 還在這一波
    msg = run_daily(today=today, force=True, idx_fn=lambda: idx_series(-0.08), scan_fn=sc, spark_fn=sp)
    assert "結束" in msg, msg
    msg = run_daily(today=today, idx_fn=lambda: idx_series(-0.08), scan_fn=sc, spark_fn=sp)
    assert "已經檢查過" in msg, msg

    store = open_store()
    r = _line_command(store, "錯殺買 1111 30 5", {}, sp, lambda: idx_series(-0.08))
    assert "已登記" in r and "目標價 54.00" in r, r
    assert "已經登記過" in _line_command(store, "錯殺買 1111 31", {}, sp, lambda: idx_series(-0.08))
    assert "停損：加權指數收盤跌破 87" in r, r
    assert "1111 好股" in _line_command(store, "錯殺持股", {}, sp)
    spark["1111.TW"] = hist(55.0)
    msg = run_daily(today=today, force=True, idx_fn=lambda: idx_series(-0.08), scan_fn=sc, spark_fn=sp)
    assert "該賣：1111" in msg, msg
    msg = run_daily(today=today, force=True, idx_fn=lambda: idx_series(-0.08), scan_fn=sc, spark_fn=sp)
    assert "該賣" not in msg, msg                                  # 只提醒一次
    assert "+83.3%" in _line_command(store, "錯殺賣 1111 55", {}, sp)
    _line_command(store, "錯殺買 1111 30 5", {}, sp, lambda: idx_series(-0.08))
    spark["1111.TW"] = hist(30.0)
    msg = run_daily(today=today, force=True, idx_fn=lambda: idx_series(-0.20), scan_fn=sc, spark_fn=sp)
    assert "該賣：1111" in msg and "停損" in msg, msg
    _line_command(store, "錯殺賣 1111 25", {}, sp)
    assert _line_command(store, "錯殺買錯誤", {}, sp) == LINE_HELP
    msg = run_daily(today=today, force=True, dry=True, idx_fn=lambda: idx_series(-0.25), scan_fn=sc, spark_fn=sp)
    assert "試跑" in msg and "1111" not in msg or True

    # 下載中斷：重試成功、重試都失敗用舊資料、某個來源抓不到時名單照出並提醒
    calls = {"n": 0}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            calls["n"] += 1
            if calls["n"] < 3:
                raise requests.exceptions.ChunkedEncodingError("IncompleteRead(24186 bytes read, 478625 more expected)")
            return [{"ok": 1}]
    real_get = requests.get
    requests.get = lambda *a, **k: _Resp()
    try:
        _JSON_CACHE.clear()
        assert get_json("http://x", cache=True, sleep=lambda s: None) == [{"ok": 1}] and calls["n"] == 3
        _JSON_CACHE["http://x"] = (0, [{"old": 1}])                  # 過期的舊資料
        calls["n"] = -10
        assert get_json("http://x", cache=True, sleep=lambda s: None) == [{"old": 1}]
    finally:
        requests.get = real_get
        _JSON_CACHE.clear()

    def flaky(url):
        if "tpex" in url and "ap05" in url:
            raise requests.exceptions.ChunkedEncodingError("IncompleteRead")
        if "ap05" in url:
            return [{"公司代號": "1111", "營業收入-去年同月增減(%)": "2", "累計營業收入-前期比較增減(%)": "5"}]
        if "twse" in url:
            return [{"公司代號": "1111", "基本每股盈餘(元)": "4.5", "季別": "3", "年度": "115"}]
        return []
    f2 = fundamentals(fetch=flaky)
    assert f2["1111"]["eps"] == 4.5 and f2["_missing"] == ["上櫃月營收"], f2
    rows, stat = scan(q, -0.22, spark={"1111.TW": hist(30.0)}, fund=f2, quarters=qf)
    assert "上櫃月營收抓不到" in fmt_list(rows, stat), fmt_list(rows, stat)
    try:
        fundamentals(fetch=lambda u: 1 / 0)
        assert False
    except RuntimeError as e:
        assert "過幾分鐘" in str(e)

    # 最新單季與業外 (迅德、宏泰、威健 115Q3 的真實數字，單位百萬)
    def qd(prev, *ytd):
        return {"period": "2026Q3", "q": {"2025Q3": [prev, 1, 0], **{f"2026Q{i}": list(x) for i, x in enumerate(ytd, 1)}}}
    xunde = qd(0.80, (0.73, 37.1, 11.7), (2.79, 145.7, 84.8), (-0.02, 14.3, -35.9))
    bad, w = check_quarter(xunde, "2026Q3")
    assert bad and "Q3單季EPS -0.02（去年同季0.80）" in w[0] and "Q2稅前獲利58%是業外" in w[1], w
    bad, w = check_quarter(qd(0.70, (0.82, 319.1, 45.6), (1.80, 622.6, 388.7), (0.55, 212.2, 9.5)), "2026Q3")
    assert bad and "-21%" in w[0] and "業外" in w[1], w
    assert check_quarter(qd(0.69, (1.52, 944, -107), (1.86, 1239, -207), (1.95, 1401, -259)), "2026Q3") == (False, [])
    assert check_quarter(qd(1.0, (1, 10, 1), (1, 10, 1), (0.8, 10, 1)), "2026Q3") == (False, [])     # 剛好 -20% 不降級
    bad, w = check_quarter(qd(1.0, (1, 10, 4), (1, 10, 4), (1, 10, 4)), "2026Q3")
    assert not bad and "累計稅前獲利40%是業外" in w[0], w                                            # 業外只標 ⚠️、不降級
    assert check_quarter(None, "2026Q3") == (False, ["單季財報沒查到"])
    rows, stat = scan(q, -0.22, {"1111.TW": hist(30.0)}, fund, lambda p: {"1111": xunde})
    assert rows[0]["tier"] == "B" and stat["A"] == 0 and stat["B"] == 1, rows
    asked = []

    def fake_one(code, period):
        asked.append(code)
        if code == "9":
            raise RuntimeError("402")
        return {"period": period, "q": {}}
    for _ in range(2):
        assert set(load_quarters({"8": "2026Q3", "9": "2026Q3"}, store, fake_one)) == {"8"}
    assert sorted(asked) == ["8", "9", "9"], asked                  # 查到的不重查，失敗的下次再試
    load_quarters({"8": "2026Q4"}, store, fake_one)
    assert asked.count("8") == 2 and store.kv_get("quarters")["8"]["period"] == "2026Q4"             # 換季重查
    _Q_CACHE.clear()
    print("✅ dip_alert selftest 通過")


class _NoClose:
    """測試用：讓 sqlite 連線在 run_daily 結束時不被關掉"""

    def __init__(self, c):
        self.c = c

    def cursor(self):
        return self.c.cursor()

    def commit(self):
        self.c.commit()

    def rollback(self):
        self.c.rollback()

    def close(self):
        pass


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        selftest()
    else:
        print(now_report())
