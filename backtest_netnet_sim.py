"""
撿煙頭 完整規則回測 (模擬倉逐日跑)
=================================
跟 backtest_netnet.py (單季、期限前全部賣) 不同，這支照實盤規則一天一天跑：

    買：每季財報公布期限隔天 (換股日) 收盤，買進當季「可撿」中還沒持有的，每檔 = 當下總資產 1/30，最多 30 檔
    賣 (當天收盤)：股價 ≥ 每股 NCAV (原本的，未打折)；持有滿 2 年
    賣 (隔天收盤)：換股日拿到新財報時，每股 NCAV 比買進時縮水超過 20%、沒交新財報、踩到地雷 (質押、現金流)
    每天用最新一季財報的 NCAV 判斷到價；除權息當天把股數乘上還原倍數 (等於股利再投入同一檔)
    手續費 0.1425% (買賣都收)、證交稅 0.3% (賣出)；沒買到的錢留現金，不計利息
    對照：第一個換股日收盤全部買 0050 抱到最後 (含除權息、手續費)

篩選直接呼叫 net_net.screen()，規則改了回測也跟著改。

已知限制 (結果會略為樂觀或不準的地方)：
    - 全額交割股名單沒有歷史資料，回測不會因此賣出
    - 觀測站的財報是現在抓的，看不出誰當時逾期 (晚交的公司在回測裡算有交)
    - 董監質押只有最近一期：換股日離今天 45 天內才排質押，更早的不排
    - 煙頭股成交量小，回測假設收盤價買得到、賣得掉；當天沒成交就不買，賣出則延到有成交那天

資料都存在 backtest_cache/ (不進 git)：FinMind 額度用完中斷時，一小時後重跑會接著抓，已抓的不會重抓。

用法：
    python backtest_netnet_sim.py 2026               # 從 2026 年第一個換股日 (4/1，用 114 年年報) 跑到今天
    python backtest_netnet_sim.py 2026 2026-09-30    # 指定結束日
    python backtest_netnet_sim.py 2019 --watch       # 對照組：「觀察」也買 (P/NCAV ≤ 1 全買)，其他規則一樣，檔名多 _watch
"""

import os
import sys
import json
import math
import time
import datetime
import threading
import pandas as pd

import net_net as nn
import backtest_netnet as bt

CAPITAL = 1_000_000
BUY_FEE = 0.001425
SELL_COST = 0.001425 + 0.003      # 手續費 + 證交稅
PLEDGE_RECENT_DAYS = 45
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "backtest_cache")


# =============================================================================
# 存檔快取 + 放慢速度 (證交所太頻繁會封鎖幾分鐘)
# =============================================================================
_lock = threading.Lock()
_last = {}


def _throttle(key, gap):
    with _lock:
        wait = gap - (time.time() - _last.get(key, 0))
        if wait > 0:
            time.sleep(wait)
        _last[key] = time.time()


def _retry(fn, *args):
    err = None
    for wait in (0, 10, 30, 90):
        if wait:
            print(f"   … 連線失敗 ({str(err)[:60]})，{wait} 秒後重試", flush=True)
            time.sleep(wait)
        try:
            return fn(*args)
        except Exception as e:
            if "402" in str(e):   # FinMind 額度用完，重試也沒用
                raise
            err = e
    raise err


def _cached(sub, name, fetch, keep=lambda v: True):
    path = os.path.join(CACHE_DIR, sub, name + ".json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    val = fetch()
    if keep(val):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(val, f, ensure_ascii=False)
    return val


_orig_twse, _orig_tpex, _orig_finmind = bt.twse_prices, bt._tpex_prices, nn._finmind


def twse_prices(day):
    if day.weekday() >= 5:
        return None

    def get():
        _throttle("twse", 3)
        return _retry(_orig_twse, day)
    return _cached("px", f"L_{day:%Y%m%d}", get, keep=lambda v: bool(v) or day < bt._tw_today())


def tpex_prices(day):
    def get():
        _throttle("tpex", 2)
        return _retry(bt._tpex_prices, day)
    return _cached("px", f"O_{day:%Y%m%d}", get, keep=lambda v: bool(v) or day < bt._tw_today())


def finmind(dataset, code, start):
    def get():
        _throttle("finmind", 0.3)
        return _retry(_orig_finmind, dataset, code, start)
    return _cached("finmind", f"{dataset}_{code}_{start}", get)


def mops(roc_year, season, typek):
    return _cached("mops", f"{roc_year}Q{season}_{typek}", lambda: _retry(bt.mops_balance_sheets, roc_year, season, typek))


# 讓 backtest_netnet / net_net 裡面呼叫的也走快取
bt.twse_prices, bt.tpex_prices, nn._finmind = twse_prices, tpex_prices, finmind


# =============================================================================
# 換股日與篩選
# =============================================================================
def rebalance_days(start_year, end):
    """start_year 年內 (含) 到 end 為止的換股日 → {日期: (民國年, 季)}"""
    out = {}
    ry, s = start_year - 1912, 4          # 第一個：前一年 Q4 (年報)，期限 start_year 3/31
    while True:
        dl = bt.deadline(ry, s)
        if dl >= end:
            break
        day = bt.trading_day(dl + datetime.timedelta(days=1), +1)
        if day <= end:
            out[day] = (ry, s)
        ry, s = bt.next_season(ry, s)
    return out


_INDUSTRY = {}


def screen_quarter(ry, s, day, px_l, px_o):
    if not _INDUSTRY:
        _INDUSTRY.update(nn.load_industry(nn.fetch_all(["info_L", "info_O"])))
    raw = {"bs_L": mops(ry, s, "sii"), "bs_O": mops(ry, s, "otc"), "px_L": px_l, "px_O": px_o}
    bs, px = nn.load_balance_sheets(raw), nn.load_prices(raw)

    if (bt._tw_today() - day).days <= PLEDGE_RECENT_DAYS:
        pledge, pnote = nn.load_pledge(nn.fetch_all(["pledge_L", "pledge_O"])), "質押用目前的每月董監持股明細"
    else:
        pledge, pnote = {}, "質押：太久以前，歷史資料抓不到，這季不排除高質押"
    ocf_before = day.year if day >= datetime.date(day.year, 3, 31) else day.year - 1
    out, excluded = nn.screen(bs, px, _INDUSTRY, pledge, lambda cp: nn.fetch_finmind_many(cp, ocf_before), today=day)

    bad = {c: e for c, e in nn.FIN_ERRORS.items() if not e.startswith(nn.NODATA_PREFIX)}
    if bad:
        c, e = next(iter(bad.items()))
        sys.exit(f"\n❌ FinMind 有 {len(bad)} 檔沒抓到 (例如 {c}：{e})。結果會不準，先停在這裡。\n"
                 f"   已抓的資料都存在 backtest_cache/，額度恢復後 (約一小時) 再跑同一個指令會接著抓。")

    ok = bs.dropna(subset=["current_assets", "total_liab", "capital"])
    ok = ok[ok["capital"] > 0]
    ncav = dict(zip(ok["code"], (ok["current_assets"] - ok["total_liab"] - ok["nci"]) / (ok["capital"] / nn.PAR_VALUE)))
    return out, excluded, ncav, pnote


# =============================================================================
# 除權息
# =============================================================================
_DIV = {}


def div_factor(code, day, since):
    """day 這天除權息的還原倍數 (沒有就是 1)"""
    if code not in _DIV:
        rows = nn._finmind("TaiwanStockDividendResult", code, since.isoformat())
        _DIV[code] = {r["date"]: (r["before_price"] / r["after_price"], r.get("stock_and_cache_dividend"))
                      for r in rows if r.get("after_price")}
        # 股票分割 (例如 0050 2025-06-18 一拆四) 與減資：恢復交易那天股數乘上 前價/後價 (減資退的現金等於再投入同一檔)
        for r in nn._finmind("TaiwanStockSplitPrice", code, since.isoformat()):
            if r.get("before_price") and r.get("after_price"):
                f0, w0 = _DIV[code].get(r["date"], (1.0, None))
                _DIV[code][r["date"]] = (f0 * r["before_price"] / r["after_price"], f"{w0 or ''}分割")
        for r in nn._finmind("TaiwanStockCapitalReductionReferencePrice", code, since.isoformat()):
            b, a = r.get("ClosingPriceonTheLastTradingDay"), r.get("PostReductionReferencePrice")
            if b and a and b > 0 and a > 0:
                f0, w0 = _DIV[code].get(r["date"], (1.0, None))
                _DIV[code][r["date"]] = (f0 * b / a, f"{w0 or ''}減資({r.get('ReasonforCapitalReduction', '')})")
    return _DIV[code].get(day.isoformat(), (1.0, None))


# =============================================================================
# 主程式
# =============================================================================
def max_drawdown(values):
    peak, mdd = -math.inf, 0.0
    for v in values:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    return mdd * 100


def run(start_year=2026, end=None, buy_watch=False):
    end = end or bt._tw_today()
    reb = rebalance_days(start_year, end)
    if not reb:
        sys.exit(f"{start_year} 年到 {end} 之間沒有換股日")
    first = min(reb)
    print(f"📅 撿煙頭完整規則回測{'（對照組：可撿＋觀察都買）' if buy_watch else ''}｜{first} → {end}｜換股日：" +
          "、".join(f"{d:%m/%d} ({ry}Q{s})" for d, (ry, s) in sorted(reb.items())), flush=True)
    print("   (第一次跑要抓每天的全市場股價，約 15～25 分鐘；之後重跑用存檔，很快)\n", flush=True)

    cash, pos, trades, curve, log = float(CAPITAL), {}, [], [], []
    bench = None

    def sell(code, price, day, reason):
        nonlocal cash
        p = pos.pop(code)
        got = p["shares"] * price * (1 - SELL_COST)
        cash += got
        trades.append({"code": code, "name": p["name"], "buy_day": p["buy_day"], "buy_price": p["buy_price"],
                       "sell_day": day, "sell_price": price, "days": (day - p["buy_day"]).days,
                       "ncav_buy": round(p["ncav_buy"], 2), "ret_pct": round((got / p["cost"] - 1) * 100, 2),
                       "reason": reason, "div": p["div"]})

    d = first
    while d <= end:
        px_l = twse_prices(d)
        if not px_l:
            d += datetime.timedelta(days=1)
            continue
        px_o = tpex_prices(d) or []
        px = {}
        for r in px_l + px_o:
            v = nn.to_num(r["ClosingPrice"])
            if v:
                px[r["Code"]] = v

        # 除權息：股數乘上還原倍數 (股利再投入)
        for code, p in pos.items():
            f, what = div_factor(code, d, first)
            if f != 1.0:
                p["shares"] *= f
                p["div"] = (p["div"] + " " if p["div"] else "") + f"{d:%m/%d}除權息{what or ''}"
        if bench:
            f, _ = div_factor(bt.BENCHMARK, d, first)
            bench["shares"] *= f
            if px.get(bt.BENCHMARK):
                bench["last"] = px[bt.BENCHMARK]
        for code, p in pos.items():
            if px.get(code):
                p["last"] = px[code]

        # 賣出：前一天記下的基本面停損、到價、滿 2 年 (當天要有成交才賣得掉)
        for code, p in list(pos.items()):
            price = px.get(code)
            if not price:
                continue
            reason = p["pending"]
            if not reason and price >= p["ncav_now"] * nn.SELL_P_NCAV:
                reason = f"到價 (股價 {price} ≥ NCAV {p['ncav_now']:.2f})"
            if not reason and (d - p["buy_day"]).days >= 365 * nn.HOLD_MAX_YEARS:
                reason = f"持有滿 {nn.HOLD_MAX_YEARS} 年"
            if reason:
                sell(code, price, d, reason)

        if d in reb:
            ry, s = reb[d]
            print(f"🔄 {d} 換股日 ({ry}Q{s} 財報)…", flush=True)
            out, excluded, ncav, pnote = screen_quarter(ry, s, d, px_l, px_o)
            landmine = {c: w for c, n, w in excluded if w.startswith(nn.LANDMINE_PREFIXES)}
            # 新財報出來：檢查持股的基本面，成立就隔天賣
            for code, p in pos.items():
                new = ncav.get(code)
                if new is None:
                    p["pending"] = f"沒交 {ry}Q{s} 財報"
                    continue
                p["ncav_now"] = new
                if new < p["ncav_buy"] * (1 - nn.NCAV_DROP_STOP_PCT / 100):
                    p["pending"] = f"NCAV 縮水 {(1 - new / p['ncav_buy']) * 100:.0f}% ({p['ncav_buy']:.2f}→{new:.2f})"
                elif code in landmine:
                    p["pending"] = f"踩地雷：{landmine[code]}"
            # 買進
            if bench is None:
                bp = px[bt.BENCHMARK]
                bench = {"shares": CAPITAL / (bp * (1 + BUY_FEE)), "last": bp}
            equity = cash + sum(p["shares"] * p["last"] for p in pos.values())
            size = equity / nn.MAX_POSITIONS
            picks = out[out["tier"].isin(["可撿", "觀察"] if buy_watch else ["可撿"])]
            bought, skipped = [], []
            for _, r in picks.iterrows():
                if r["code"] in pos:
                    continue
                if len(pos) >= nn.MAX_POSITIONS:
                    skipped.append(f"{r['code']} {r['name']} (已滿 {nn.MAX_POSITIONS} 檔)")
                    continue
                shares = math.floor(size / (r["close"] * (1 + BUY_FEE)))
                cost = shares * r["close"] * (1 + BUY_FEE)
                if shares <= 0 or cost > cash:
                    skipped.append(f"{r['code']} {r['name']} (現金不夠)")
                    continue
                cash -= cost
                pos[r["code"]] = {"name": r["name"], "shares": shares, "buy_day": d, "buy_price": r["close"],
                                  "cost": cost, "ncav_buy": r["ncav_ps"], "ncav_now": r["ncav_ps"],
                                  "pending": None, "last": r["close"], "div": ""}
                bought.append(f"{r['code']} {r['name']} {r['close']} ({r['tier']}，P/NCAV {r['p_ncav']}、打折後 {r['adj_p_ncav']})")
            lm = [f"{c} {n}" for c, n, w in excluded if w.startswith(nn.LANDMINE_PREFIXES)]
            line = (f"   可撿 {(out['tier'] == '可撿').sum()} 檔、觀察 {(out['tier'] == '觀察').sum()} 檔｜{pnote}\n"
                    f"   買進：{'、'.join(bought) or '無'}"
                    + (f"\n   沒買：{'、'.join(skipped)}" if skipped else "")
                    + (f"\n   地雷排除：{'、'.join(lm)}" if lm else "")
                    + (f"\n   持股下次要賣：" + "、".join(f"{c} {p['name']} ({p['pending']})" for c, p in pos.items() if p["pending"])
                       if any(p["pending"] for p in pos.values()) else ""))
            print(line, flush=True)
            log.append(f"{d} ({ry}Q{s})\n{line}")

        hold = sum(p["shares"] * p["last"] for p in pos.values())
        curve.append({"date": d, "equity": cash + hold, "invested_pct": hold / (cash + hold) * 100,
                      "n_pos": len(pos), "bench": bench["shares"] * bench["last"] if bench else CAPITAL})
        d += datetime.timedelta(days=1)

    # ---- 結果 ----
    cv = pd.DataFrame(curve)
    last_day = cv["date"].iloc[-1]
    eq, bv = cv["equity"].iloc[-1], cv["bench"].iloc[-1]
    tr = pd.DataFrame(trades)
    print(f"\n📊 結果 ({first} → {last_day}，{(last_day - first).days} 天)")
    print(f"   撿煙頭：{CAPITAL:,.0f} → {eq:,.0f}，報酬 {(eq / CAPITAL - 1) * 100:+.2f}%，最大回檔 {max_drawdown(cv['equity']):.2f}%")
    print(f"   0050 ：{CAPITAL:,.0f} → {bv:,.0f}，報酬 {(bv / CAPITAL - 1) * 100:+.2f}%，最大回檔 {max_drawdown(cv['bench']):.2f}%")
    print(f"   平均持股比例 {cv['invested_pct'].mean():.1f}%（其餘是現金），最多同時持有 {cv['n_pos'].max()} 檔")
    if len(tr):
        print(f"\n💰 已賣出 {len(tr)} 筆｜賺 {(tr['ret_pct'] > 0).sum()} 筆、賠 {(tr['ret_pct'] <= 0).sum()} 筆｜"
              f"平均每筆 {tr['ret_pct'].mean():+.2f}%（含手續費、稅、股利）")
        print(tr[["code", "name", "buy_day", "buy_price", "sell_day", "sell_price", "days", "ret_pct", "reason"]].to_string(index=False))
    if pos:
        print(f"\n📦 期末還持有 {len(pos)} 檔（用 {last_day} 收盤估值，未扣賣出成本）")
        rows = [{"code": c, "name": p["name"], "buy_day": p["buy_day"], "buy_price": p["buy_price"], "now": p["last"],
                 "ncav_now": round(p["ncav_now"], 2), "p_ncav": round(p["last"] / p["ncav_now"], 3),
                 "ret_pct": round((p["shares"] * p["last"] / p["cost"] - 1) * 100, 2), "div": p["div"]}
                for c, p in pos.items()]
        print(pd.DataFrame(rows).to_string(index=False))
    tag = f"{start_year}" + ("_watch" if buy_watch else "")
    tr.to_csv(f"backtest_netnet_sim_{tag}_trades.csv", index=False, encoding="utf-8-sig")
    cv.to_csv(f"backtest_netnet_sim_{tag}_curve.csv", index=False, encoding="utf-8-sig")
    print(f"\n💾 明細：backtest_netnet_sim_{tag}_trades.csv、backtest_netnet_sim_{tag}_curve.csv")
    print("⚠️ 限制：沒有全額交割歷史、看不出當時誰逾期、舊季不排質押、假設收盤價買得到賣得掉")
    return cv, tr, pos, log


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--watch"]
    y = int(args[0]) if args else 2026
    e = datetime.date.fromisoformat(args[1]) if len(args) > 1 else None
    run(y, e, buy_watch="--watch" in sys.argv)
