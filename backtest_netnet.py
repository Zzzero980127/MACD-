"""
撿煙頭 (net-net) 回測 — 單一季
===============================
跟 MACD 的 backtest.py 完全獨立；篩選規則直接沿用 net_net.screen()，規則改了回測也跟著改。

做法：
    用某一季的財報 (例如 115Q2)，在「法定公布期限後第一個交易日」收盤買進可撿名單 (等權重)，
    在「下一季財報公布期限前最後一個交易日」收盤賣出。報酬含持有期間的除權息，對照同期 0050。
    公布期限：Q1 5/15、Q2 8/14、Q3 11/14、Q4 隔年 3/31

資料來源 (都是當時的資料，避免偷看未來)：
    財報：公開資訊觀測站 (舊版 mopsov) 全市場資產負債表
    股價：證交所 MI_INDEX / 櫃買 dailyQuotes 當天全市場收盤
    現金流、應收、存貨：FinMind，只用買進當下已公布的年報
    除權息：FinMind TaiwanStockDividendResult
    董監質押：證交所 t187ap09 彙總表 (只有最新一期；出表日期離買進日超過 31 天就不排質押並提醒)
    產業別：用目前的 (公司很少換產業)

已知限制：
    - 只有一季 (約 3 個月) 的結果，運氣成分很大，不能拿來證明策略好壞
    - 少數晚交財報的公司，資料是事後抓的，可能比實際能用的時間晚；觀測站看不出誰逾期，
      所以網頁的「逾期未交就排除」規則在回測裡無法套用 (結果可能略為樂觀)
    - 只用一般業的表 (跟網頁一致)，異業格式的控股公司 (新纖、中纖、和泰車、三商等) 不納入

用法：
    python backtest_netnet.py              # 預設 115Q2
    python backtest_netnet.py 115 1        # 指定年度、季別
"""

import sys
import datetime
from html.parser import HTMLParser
import requests
import pandas as pd

import net_net as nn

H = {"User-Agent": "Mozilla/5.0"}
DEADLINES = {1: (5, 15), 2: (8, 14), 3: (11, 14), 4: (3, 31)}   # 季別 → 公布期限 (月, 日)；Q4 在隔年
BENCHMARK = "0050"


# =============================================================================
# 日期
# =============================================================================
def deadline(roc_year, season):
    y = roc_year + 1911 + (1 if season == 4 else 0)
    m, d = DEADLINES[season]
    return datetime.date(y, m, d)


def next_season(roc_year, season):
    return (roc_year, season + 1) if season < 4 else (roc_year + 1, 1)


_PRICE_CACHE = {}


def twse_prices(day):
    """證交所當天全市場收盤；不是交易日回傳 None"""
    if day in _PRICE_CACHE:
        return _PRICE_CACHE[day]
    j = requests.get("https://www.twse.com.tw/exchangeReport/MI_INDEX", headers=H, timeout=60,
                     params={"response": "json", "date": day.strftime("%Y%m%d"), "type": "ALLBUT0999"}).json()
    tables = [t for t in j.get("tables", []) if "證券代號" in (t.get("fields") or []) and len(t.get("data", [])) > 500]
    out = None
    if j.get("stat") == "OK" and tables:
        f = tables[0]["fields"]
        out = [{"Code": r[f.index("證券代號")], "ClosingPrice": r[f.index("收盤價")], "TradeVolume": r[f.index("成交股數")]}
               for r in tables[0]["data"]]
    if out or day < _tw_today():   # 今天還沒收盤的空結果不記住，不然網站常駐時同一天稍晚再查也拿不到
        _PRICE_CACHE[day] = out
    return out


def _tw_today():
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).date()


def tpex_prices(day):
    key = ("O", day)
    if key in _PRICE_CACHE:
        return _PRICE_CACHE[key]
    out = _tpex_prices(day)
    if out or day < _tw_today():
        _PRICE_CACHE[key] = out
    return out


def last_close(code, day, max_back=10):
    """賣出日沒成交 (煙頭股常見) 就往前找最近一次成交價；回傳 (價格, 實際日期)"""
    d = day
    for _ in range(max_back * 2):
        rows = twse_prices(d)
        if rows:   # 是交易日
            for r in rows + tpex_prices(d):
                if r["Code"] == code:
                    p = nn.to_num(r["ClosingPrice"])
                    if p:
                        return p, d
                    break
        d -= datetime.timedelta(days=1)
    return None, None


def _tpex_prices(day):
    j = requests.get("https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes", headers=H, timeout=60,
                     params={"date": day.strftime("%Y/%m/%d"), "response": "json"}).json()
    t = (j.get("tables") or [{}])[0]
    f = t.get("fields") or []
    if not t.get("data") or "代號" not in f:
        return []
    return [{"Code": r[f.index("代號")], "ClosingPrice": r[f.index("收盤")], "TradeVolume": r[f.index("成交股數")]}
            for r in t["data"]]


def trading_day(start, step):
    """從 start 開始往 step (+1 / -1) 方向找第一個交易日"""
    d = start
    for _ in range(15):
        if twse_prices(d):
            return d
        d += datetime.timedelta(days=step)
    raise RuntimeError(f"{start} 附近找不到交易日")


# =============================================================================
# 財報 (公開資訊觀測站)
# =============================================================================
class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables, self.row, self.cell, self.in_cell = [], None, "", False

    def handle_starttag(self, tag, a):
        if tag == "table":
            self.tables.append([])
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th"):
            self.in_cell, self.cell = True, ""

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.row is not None:
            self.row.append(self.cell.strip())
            self.in_cell = False
        elif tag == "tr" and self.row is not None and self.tables:
            self.tables[-1].append(self.row)
            self.row = None

    def handle_data(self, d):
        if self.in_cell:
            self.cell += d


def mops_balance_sheets(roc_year, season, typek):
    """typek: sii = 上市、otc = 上櫃。回傳跟證交所 OpenAPI 同欄位的 dict list (一般業那張表)"""
    res = requests.post("https://mopsov.twse.com.tw/mops/web/ajax_t163sb05", headers=H, timeout=120,
                        data={"encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "isQuery": "Y",
                              "TYPEK": typek, "year": roc_year, "season": f"{season:02d}"})
    res.raise_for_status()
    p = _Tables()
    p.feed(res.text)
    rows = []
    # 「流動資產」欄的表有三張：一般業 (1000 多家)、證券業、異業 (控股公司旗下有金融業務)。
    # 網頁用的證交所 API 只有一般業，所以這裡也只取最大的那張，回測和網頁的公司範圍才會一致
    cands = [t for t in p.tables if t and "流動資產" in t[0] and "公司代號" in t[0]]
    for t in sorted(cands, key=len)[-1:]:
        head = t[0]
        for r in t[1:]:
            if len(r) == len(head) and r[0] != "公司代號":
                d = dict(zip(head, r))
                d.update({"年度": str(roc_year), "季別": str(season)})
                rows.append(d)
    if not rows:
        raise RuntimeError(f"公開資訊觀測站 {typek} {roc_year}Q{season} 抓不到資料")
    return rows


# =============================================================================
# 董監質押 (舊格式彙總表)
# =============================================================================
def pledge_near(day):
    """t187ap09 只有最新一期；出表日期離 day 31 天內才用。回傳 ({代號: %}, 說明)"""
    import re
    line = re.compile(r"^\s*([0-9A-Z]{4,6})\s+.*?\s([\d.]+)\s*$")
    m, issued = {}, None
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap09_L", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap09_O"):
        for r in nn.fetch_json(url):
            issued = issued or (r.get("出表日期") or r.get("Date"))
            for v in r.values():
                for ln in str(v).splitlines():
                    hit = line.match(ln)
                    if hit:
                        m[hit.group(1)] = float(hit.group(2))
    y, md = int(issued[:3]) + 1911, issued[3:]
    issued_day = datetime.date(y, int(md[:2]), int(md[2:]))
    gap = (issued_day - day).days
    if abs(gap) > 31:
        return {}, f"⚠️ 質押彙總表出表日 {issued_day} 離買進日太遠，這次不排除高質押"
    note = f"質押用 {issued_day} 出表的彙總表" + (f" (比買進日晚 {gap} 天出表，內容是前一個月的資料)" if gap > 0 else "")
    return m, note


# =============================================================================
# 報酬
# =============================================================================
def dividend_factor(code, buy_day, sell_day):
    """持有期間 (買進日之後～賣出日) 除權息的還原倍數；回傳 (倍數, 說明)"""
    rows = nn._finmind("TaiwanStockDividendResult", code, buy_day.isoformat())
    f, notes = 1.0, []
    for r in rows:
        d = datetime.date.fromisoformat(r["date"])
        if buy_day < d <= sell_day and r.get("after_price"):
            f *= r["before_price"] / r["after_price"]
            notes.append(f"{r['date'][5:]} {r.get('stock_or_cache_dividend', '')}{r.get('stock_and_cache_dividend', '')}")
    return f, " ".join(notes)


def run(roc_year=115, season=2):
    period = f"{roc_year}Q{season}"
    buy_day = trading_day(deadline(roc_year, season) + datetime.timedelta(days=1), +1)
    sell_day = trading_day(deadline(*next_season(roc_year, season)) - datetime.timedelta(days=1), -1)
    print(f"📅 {period} 財報｜買進 {buy_day} 收盤 → 賣出 {sell_day} 收盤 ({(sell_day - buy_day).days} 天)", flush=True)

    raw = {"bs_L": mops_balance_sheets(roc_year, season, "sii"),
           "bs_O": mops_balance_sheets(roc_year, season, "otc"),
           "px_L": twse_prices(buy_day), "px_O": tpex_prices(buy_day)}
    raw.update(nn.fetch_all(["info_L", "info_O"]))
    print(f"✅ 財報 上市 {len(raw['bs_L'])}、上櫃 {len(raw['bs_O'])} 家；買進日股價 {len(raw['px_L']) + len(raw['px_O'])} 筆", flush=True)

    pledge, pledge_note = pledge_near(buy_day)
    print("ℹ️", pledge_note, flush=True)

    # 只用買進當下已公布的年報：3/31 之後才看得到前一年的年報
    ocf_before = buy_day.year if buy_day >= datetime.date(buy_day.year, 3, 31) else buy_day.year - 1

    bs, px, ind = nn.load_balance_sheets(raw), nn.load_prices(raw), nn.load_industry(raw)
    out, excluded = nn.screen(bs, px, ind, pledge, lambda cp: nn.fetch_finmind_many(cp, ocf_before), today=buy_day)
    for w in nn.SCREEN_WARNINGS + nn.finmind_warnings():
        print("⚠️", w)

    def trade_return(code, buy_price):
        sp, sd = last_close(code, sell_day)
        if not sp:
            return None, None, "", "賣出前 10 個交易日都沒成交 (停牌或下市)"
        f, divs = dividend_factor(code, buy_day, sd)
        note = "" if sd == sell_day else f"賣出日沒成交，用 {sd:%m-%d} 成交價"
        return round((sp * f / buy_price - 1) * 100, 2), sp, divs, note

    rows = []
    for _, r in out.iterrows():
        ret, sp, divs, note = trade_return(r["code"], r["close"])
        rows.append({**r.to_dict(), "sell": sp, "div": divs, "ret_pct": ret,
                     "note": "；".join(x for x in (r["note"], note) if x)})
    res = pd.DataFrame(rows)

    bench_buy = next(nn.to_num(x["ClosingPrice"]) for x in twse_prices(buy_day) if x["Code"] == BENCHMARK)
    bench, _, bdiv, _ = trade_return(BENCHMARK, bench_buy)

    show = ["code", "name", "market", "close", "sell", "p_ncav", "adj_p_ncav", "pledge_pct", "div", "ret_pct", "note"]
    landmines = [e for e in excluded if e[2].startswith(nn.LANDMINE_PREFIXES)]
    print(f"\n📊 回測結果 {period}  ({buy_day} → {sell_day})")
    for tier in ("可撿", "觀察"):
        t = res[res["tier"] == tier] if len(res) else res
        if t.empty:
            print(f"\n{tier}：0 檔")
            continue
        valid = t["ret_pct"].dropna()
        print(f"\n{'🚬' if tier == '可撿' else '👀'} {tier} {len(t)} 檔｜等權重平均報酬 {valid.mean():+.2f}%"
              f"｜賺 {int((valid > 0).sum())} 檔、賠 {int((valid < 0).sum())} 檔"
              + (f"｜{len(t) - len(valid)} 檔賣出日沒有股價 (停牌或下市)，未計入" if len(valid) < len(t) else ""))
        print(t[show].to_string(index=False))
    if landmines:
        print("\n💣 被地雷排除：" + "、".join(f"{c} {n} ({w})" for c, n, w in landmines))
        for c, n, w in landmines:
            b = px.set_index("code")["close"].get(c)
            ret, _, _, note = trade_return(c, b) if b else (None, None, "", "")
            print(f"   {c} {n}：如果沒排除，報酬 " + (f"{ret:+.2f}%" if ret is not None else "算不出來") + (f" ({note})" if note else ""))
    print(f"\n📈 同期 {BENCHMARK}：{bench:+.2f}%" + (f" (含 {bdiv})" if bdiv else ""))
    csv = f"backtest_netnet_{period}.csv"
    res.to_csv(csv, index=False, encoding="utf-8-sig")
    print(f"💾 明細已輸出 {csv}")
    print("⚠️ 只有一季的結果，運氣成分很大，不能拿來證明策略好壞")
    return res, bench


if __name__ == "__main__":
    args = [int(a) for a in sys.argv[1:3]]
    run(*args) if args else run()
