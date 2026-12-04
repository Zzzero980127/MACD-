"""
重新選股回測：用證交所每日全市場行情 (MI_INDEX) 與三大法人日報 (T86) 逐日重跑 cron_job 的選股流程
(成交量前 200 → 第一階段初篩 → stock_score 評分 → 模擬倉進場過濾 → 各策略前 5 名)，
再交給 backtest.simulate 套用現行模擬倉買賣規則，比較不同評分規則的勝率與報酬。

backtest.py 是重播資料庫裡存好的報告，分數已固定，改評分規則測不出差別，所以另外寫這支。
限制：主力資料 (TaiwanStockMarketShareholding) 在 FinMind 不存在，實盤一直是 0，這裡也以 0 計算。

不需要 FinMind 額度與資料庫，證交所資料會快取在 .backtest_cache/twse/
    python rescore_backtest.py
    python rescore_backtest.py --start 2026-06-01 --end 2026-10-23
"""
import argparse
import datetime
import os
import time

import pandas as pd
import requests

import backtest as bt
import sim_portfolio as sp
import stock_score as ss

TWSE_CACHE = os.path.join(bt.CACHE_DIR, "twse")
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
TOP_N_VOLUME = 200       # 同 cron_job：成交量前 200 大
LOOKBACK_DAYS = 90       # 同 cron_job：抓 90 天日 K 算指標
CHIP_LOOKBACK_DAYS = 15  # 同 cron_job：法人資料回溯 15 天找前一日外資

# 每組 = 對 stock_score 扣分參數的覆寫；「原評分」= 2026-10 調整前
OLD = dict(FOREIGN_SELL_RATIO_PENALTY=None, LONG_BLACK_BODY_RATIO=None, VOLUME_NEEDS_RED=False,
           GREEN_MIN_IMPROVE=None)
CONFIGS = [
    ("原評分 (無扣分)", OLD, False),
    ("舊版扣分 (外資賣超×0.1 + 收跌-20)", OLD, True),
    ("+ 外資賣超佔量扣分", dict(OLD, FOREIGN_SELL_RATIO_PENALTY=ss.FOREIGN_SELL_RATIO_PENALTY), False),
    ("+ 長黑殺盤扣分", dict(OLD, LONG_BLACK_BODY_RATIO=ss.LONG_BLACK_BODY_RATIO), False),
    ("+ 帶量只算收紅", dict(OLD, VOLUME_NEEDS_RED=True), False),
    ("+ 綠柱止跌門檻", dict(OLD, GREEN_MIN_IMPROVE=ss.GREEN_MIN_IMPROVE), False),
    ("★ 新版 (四項全開)", {}, False),
]


# =============================================================================
# 證交所資料
# =============================================================================
def _num(s):
    s = str(s).replace(",", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def fetch_twse(kind, d):
    """kind='quote' 全市場日行情 / 'chip' 三大法人買賣超。休市日回傳空 DataFrame"""
    os.makedirs(TWSE_CACHE, exist_ok=True)
    path = os.path.join(TWSE_CACHE, f"{kind}_{d:%Y%m%d}.pkl")
    if os.path.exists(path):
        return pd.read_pickle(path)
    if kind == "quote":
        url, params = "https://www.twse.com.tw/exchangeReport/MI_INDEX", {"type": "ALLBUT0999"}
    else:
        url, params = "https://www.twse.com.tw/fund/T86", {"selectType": "ALLBUT0999"}
    params.update(response="json", date=f"{d:%Y%m%d}")

    for attempt in range(4):
        try:
            j = requests.get(url, params=params, headers=HEADERS, timeout=30).json()
            break
        except Exception as e:
            print(f"⚠️ {kind} {d} 抓取失敗 ({e})，重試中...", flush=True)
            time.sleep(10 * (attempt + 1))
    else:
        raise SystemExit(f"❌ 證交所 {kind} {d} 連續抓取失敗，已下載的資料都有快取，稍後重跑即可接續")
    time.sleep(3)  # 證交所約 5 秒 3 次以上會被暫時封鎖

    rows = []
    if j.get("stat") == "OK":
        if kind == "quote":
            table = next((t for t in j.get("tables", []) if "證券代號" in (t.get("fields") or [])), None)
            for r in (table or {}).get("data", []):
                code = r[0].strip()
                o, h, l, c, v = _num(r[5]), _num(r[6]), _num(r[7]), _num(r[8]), _num(r[2])
                if len(code) == 4 and code.isdigit() and None not in (o, h, l, c, v) and c > 0:
                    rows.append(dict(code=code, name=r[1].strip(), open=o, max=h, min=l, close=c, volume=v))
        else:
            f = j["fields"]
            idx = {k: f.index(k) for k in ("外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                                           "投信買賣超股數", "三大法人買賣超股數")}
            for r in j.get("data", []):
                code = r[0].strip()
                if len(code) == 4 and code.isdigit():
                    g = lambda k: (_num(r[idx[k]]) or 0.0) / 1000
                    # 外資 = 外陸資 + 外資自營商 (同 FinMind Foreign_Investor + Foreign_Dealer_Self)
                    rows.append(dict(code=code, foreign=g("外陸資買賣超股數(不含外資自營商)") + g("外資自營商買賣超股數"),
                                     trust=g("投信買賣超股數"), total=g("三大法人買賣超股數")))
    df = pd.DataFrame(rows)
    df.to_pickle(path)
    return df


def load_market(start, end, chip_start):
    """回傳 (quotes {date: df}, chips {date: df})，只保留有資料的交易日"""
    quotes, chips = {}, {}
    d, total = start, (end - start).days + 1
    while d <= end:
        if d.weekday() < 5:
            q = fetch_twse("quote", d)
            if not q.empty:
                quotes[d] = q
                if d >= chip_start:
                    chips[d] = fetch_twse("chip", d)
            done = (d - start).days + 1
            if done % 20 == 0:
                print(f"  📥 {d} ({done}/{total} 天)", flush=True)
        d += datetime.timedelta(days=1)
    return quotes, chips


# =============================================================================
# 逐日重跑選股
# =============================================================================
def build_candidates(quotes, chips, signal_days):
    """每個訊號日：成交量前 200 → 第一階段初篩 → 計算籌碼與進場過濾。評分留給各設定重算"""
    long = pd.concat([q.assign(date=d) for d, q in quotes.items()], ignore_index=True)
    by_code = {c: g.sort_values("date").reset_index(drop=True) for c, g in long.groupby("code")}
    chip_long = pd.concat([c.assign(date=d) for d, c in chips.items() if not c.empty], ignore_index=True)
    chip_by_code = {c: g.sort_values("date").set_index("date") for c, g in chip_long.groupby("code")}

    out = {}
    for n, day in enumerate(signal_days, 1):
        top = quotes[day].sort_values(["volume", "code"], ascending=[False, True]).head(TOP_N_VOLUME)
        passed = []
        for code, name in zip(top["code"], top["name"]):
            g = by_code[code]
            g = g[(g["date"] >= day - datetime.timedelta(days=LOOKBACK_DAYS)) & (g["date"] <= day)]
            if len(g) < 35 or g["date"].iloc[-1] != day:
                continue
            df = ss.add_indicators(g.rename(columns={"open": "Open", "max": "High", "min": "Low",
                                                     "close": "Close", "volume": "Volume"}).reset_index(drop=True))
            if ss.technical_reject_reason(df):
                continue

            chip = dict(today_total=0.0, today_foreign=0.0, prev_foreign=0.0, today_trust=0.0)
            cg = chip_by_code.get(code)
            if cg is not None:
                cg = cg[(cg.index >= day - datetime.timedelta(days=CHIP_LOOKBACK_DAYS)) & (cg.index <= day)]
                if len(cg) >= 2 and cg.index[-1] == day:  # 同 cron_job：今天沒有法人資料就全部以 0 計算
                    chip = dict(today_total=cg["total"].iloc[-1], today_foreign=cg["foreign"].iloc[-1],
                                prev_foreign=cg["foreign"].iloc[-2], today_trust=cg["trust"].iloc[-1])

            df_sp = df.rename(columns={"Close": "close", "High": "max", "Low": "min", "Open": "open"})
            passed.append(dict(code=code, name=name, df=df, chip=chip, pct=ss.day_pct(df),
                               blocked=bool(sp.buy_block_reasons(df_sp)[0])))
        out[day] = passed
        if n % 20 == 0:
            print(f"  🔍 初篩 {day} ({n}/{len(signal_days)})", flush=True)
    return out


def make_reports(candidates, old_penalty):
    """依目前的 stock_score 參數評分，產生與 cron_job 相同格式的報告 {date: text}"""
    reports = {}
    for day, items in candidates.items():
        scored = []
        for it in items:
            score, tags, wash = ss.score_stock(it["df"], **it["chip"])
            if old_penalty:  # 2026-08-24 (861ba68) 以前的扣分寫法
                if it["chip"]["today_foreign"] < 0:
                    score -= abs(it["chip"]["today_foreign"]) * 0.1
                if it["pct"] < 0:
                    score -= 20
            scored.append(dict(it, score=int(round(score)), tags=tags, wash=wash))
        buyable = [s for s in scored if not s["blocked"]]
        st2 = sorted([s for s in buyable if s["wash"]], key=lambda x: x["score"], reverse=True)[:5]
        st1 = sorted([s for s in buyable if not s["wash"]], key=lambda x: x["score"], reverse=True)[:5]
        lines = []
        for title, items_ in (("🌱 【策略一】", st1), ("🔥 【策略二】", st2)):
            lines.append(title)
            for s in items_:
                close = float(s["df"]["Close"].iloc[-1])
                lines.append(f"🔹 {s['code']} {s['name']} | 收: {close:.2f} ({s['pct']:+.2f}%)\n"
                             f"    👉 得分:{s['score']}分 | {' '.join(s['tags'])}")
        reports[day] = "\n".join(lines)
    return reports


def main():
    ap = argparse.ArgumentParser(description="重新選股回測 (比較評分規則)")
    ap.add_argument("--start", type=lambda s: datetime.date.fromisoformat(s), default=datetime.date(2026, 6, 1),
                    help="第一個訊號日 YYYY-MM-DD")
    ap.add_argument("--end", type=lambda s: datetime.date.fromisoformat(s), help="最後一個訊號日 (預設最近的交易日)")
    ap.add_argument("--csv", default="rescore_trades.csv", help="逐筆交易輸出檔")
    args = ap.parse_args()

    today = sp.now_tw().date()
    end = args.end or today - datetime.timedelta(days=1)
    data_end = min(end + datetime.timedelta(days=14), today - datetime.timedelta(days=1))  # 出場要用到之後的 K 棒
    data_start = args.start - datetime.timedelta(days=max(LOOKBACK_DAYS, sp.PRICE_LOOKBACK_DAYS))
    print(f"📥 下載證交所資料 {data_start} ~ {data_end} (有快取的會跳過)", flush=True)
    quotes, chips = load_market(data_start, data_end, args.start - datetime.timedelta(days=CHIP_LOOKBACK_DAYS))

    signal_days = [d for d in sorted(quotes) if args.start <= d <= end]
    print(f"🔍 逐日重跑選股：{len(signal_days)} 個交易日 ({signal_days[0]} ~ {signal_days[-1]})", flush=True)
    candidates = build_candidates(quotes, chips, signal_days)

    long = pd.concat([q.assign(date=d) for d, q in quotes.items()], ignore_index=True)
    prices = {c: g[["date", "open", "max", "min", "close"]].sort_values("date").reset_index(drop=True)
              for c, g in long.groupby("code")}
    market = prices.get(bt.MARKET_CODE)

    split = signal_days[len(signal_days) // 2]
    results, all_rows = [], []
    for label, overrides, old_penalty in CONFIGS:
        saved = {k: getattr(ss, k) for k in overrides}
        try:
            for k, v in overrides.items():
                setattr(ss, k, v)
            reports = make_reports(candidates, old_penalty)
        finally:
            for k, v in saved.items():
                setattr(ss, k, v)
        trades, _ = bt.simulate(reports, prices, entry="next_open", market=market)
        results.append((label, bt.summarize(trades, split), trades))
        all_rows += [dict(設定=label, **t) for t in trades]

    pd.set_option("display.unicode.east_asian_width", True)
    pd.set_option("display.width", 220)
    print("\n" + "=" * 80)
    print(f"📊 重新選股回測 (隔日開盤價進場，現行模擬倉買賣規則，每筆 {bt.TRADE_AMOUNT:,} 元)")
    print("=" * 80)
    print(pd.DataFrame({label: s for label, s, _ in results}).T.to_string())
    print(f"(前半/後半以 {split} 切分)")
    if market is not None:
        b = market[(market["date"] >= signal_days[0]) & (market["date"] <= signal_days[-1])]
        print(f"\n🏦 0050 同期 (買進持有): {(b['close'].iloc[-1] / b['close'].iloc[0] - 1) * 100:+.2f}%")
    for label, _, trades in results:
        print(f"\n▶ {label}")
        print("   依策略:", bt.breakdown(trades, lambda t: t['strategy']))
        print("   依出場:", bt.breakdown(trades, lambda t: bt.exit_category(t['reason'])))

    pd.DataFrame(all_rows).to_csv(args.csv, index=False, encoding="utf-8-sig")
    print(f"\n💾 逐筆交易已輸出: {args.csv}")


if __name__ == "__main__":
    main()
