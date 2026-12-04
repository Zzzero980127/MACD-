"""跑錯殺股回測的所有組合，結果寫到 results/ (CSV + 文字摘要)。
用法：python run_experiments.py
"""
import os, sys, time, pickle, itertools
import pandas as pd
from dataclasses import replace, asdict
import dip_backtest as db

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "results")
os.makedirs(OUT, exist_ok=True)
START, MID = "2009-01-05", "2018-01-01"
lines = []


def say(s=""):
    print(s, flush=True)
    lines.append(str(s))


def load():
    pk = os.path.join(HERE, "cache_data.pkl")
    if os.path.exists(pk) and os.path.getmtime(pk) > max(os.path.getmtime(os.path.join(db.CACHE, f)) for f in os.listdir(db.CACHE)):
        return pickle.load(open(pk, "rb"))
    d = db.Data()
    pickle.dump(d, open(pk, "wb"))
    return d


def row(name, p, cv, tr, start, end=None):
    s = db.stats(cv, tr, db.bench_series(data, start, end))
    return {"組合": name, **{k: v for k, v in asdict(p).items() if k not in ("capital", "min_fee", "int_shares", "min_turnover")},
            "期間": f"{start[:4]}-{(end or '2026')[:4]}", **{k: round(v, 2) for k, v in s.items()}}


t0 = time.time()
data = load()
say(f"股票 {len(data.codes)} 檔 (Yahoo 有資料的)，修正沒還原的公司行動 {data.n_fixed} 處，載入 {time.time() - t0:.0f} 秒")

# ---- 1. 預設規則 ----
base = db.Params()
res = []
for idle in ("cash", "0050"):
    p = replace(base, idle=idle)
    cv, tr, pos = db.run(data, p, START)
    res.append(row(f"預設_{idle}", p, cv, tr, START))
    cv.to_csv(os.path.join(OUT, f"curve_default_{idle}.csv"), encoding="utf-8-sig")
    tr.to_csv(os.path.join(OUT, f"trades_default_{idle}.csv"), index=False, encoding="utf-8-sig")
    if idle == "cash":
        trades_default = tr
say("\n=== 1. 預設規則 (2009-2026) ===")
say(pd.DataFrame(res).T.to_string())

say("\n=== 預設規則每一波大跌的交易 ===")
tr = trades_default.copy()
tr["名稱"] = tr["code"]
tr["波段"] = pd.to_datetime(tr["buy"]).dt.year
g = tr.groupby("波段").agg(筆數=("ret_pct", "size"), 平均報酬=("ret_pct", "mean"), 最好=("ret_pct", "max"),
                         最差=("ret_pct", "min"), 漲回賣=("why", lambda s: (s == "漲回").sum()), 平均天數=("days", "mean"))
say(g.round(1).to_string())
say(tr[["code", "buy", "sell", "days", "ret_pct", "why", "buy_dd", "mkt_dd", "yield"]].round(3).to_string(index=False))

# ---- 2. 一次改一個參數 ----
say("\n=== 2. 一次只改一個參數 (其他維持預設，放現金) ===")
one = []
for k, vals in {"mkt_drop": [0.10, 0.15, 0.25, 0.30], "stock_drop": [0.20, 0.25, 0.35, 0.40],
                "min_yield": [0.0, 0.03, 0.04, 0.06, 0.07], "target": [0.8, 0.85, 0.95, 1.0],
                "hold_days": [180, 730, 1095], "slots": [3, 10], "max_new_per_day": [5], "div_years": [3, 8]}.items():
    for v in vals:
        p = replace(base, **{k: v})
        cv, tr, _ = db.run(data, p, START)
        one.append(row(f"{k}={v}", p, cv, tr, START))
one = pd.DataFrame(one)
one.to_csv(os.path.join(OUT, "one_at_a_time.csv"), index=False, encoding="utf-8-sig")
cols = ["組合", "年化%", "最大回檔%", "交易次數", "勝率%", "每筆平均%", "資金使用率%"]
say(one[cols].to_string(index=False))

# ---- 3. 網格 + 前後兩段 (看是不是過度擬合) ----
say("\n=== 3. 27 組網格，分前段 2009-2017、後段 2018-2026 各跑一次 ===")
grid = []
for md, sd, tg in itertools.product([0.15, 0.20, 0.25], [0.20, 0.30, 0.40], [0.8, 0.9, 1.0]):
    p = replace(base, mkt_drop=md, stock_drop=sd, target=tg)
    r = {"大盤跌": md, "個股跌": sd, "漲回": tg}
    for tag, s, e in (("全", START, None), ("前", START, MID), ("後", MID, None)):
        cv, tr, _ = db.run(data, p, s, e)
        st = db.stats(cv, tr)
        r[f"{tag}_每筆平均%"] = round(st["每筆平均%"], 2)
        r[f"{tag}_勝率%"] = round(st["勝率%"], 1)
        r[f"{tag}_年化%"] = round(st["年化%"], 2)
        r[f"{tag}_筆數"] = st["交易次數"]
    grid.append(r)
grid = pd.DataFrame(grid)
grid.to_csv(os.path.join(OUT, "grid.csv"), index=False, encoding="utf-8-sig")
say(grid.to_string(index=False))
say(f"\n前段排名和後段排名的相關 (每筆平均報酬)：{grid['前_每筆平均%'].rank().corr(grid['後_每筆平均%'].rank()):.2f}")
say(f"27 組裡後段每筆平均 > 0 的有 {(grid['後_每筆平均%'] > 0).sum()} 組；前段最好那組在後段排第 "
    f"{int(grid['後_每筆平均%'].rank(ascending=False)[grid['前_每筆平均%'].idxmax()])} 名")

# ---- 4. 0050 搭配：平常抱 0050，大跌才換 ----
say("\n=== 4. 平常抱 0050、大跌換錯殺股 (一次改一個參數) ===")
mix = []
for k, vals in {"slots": [3, 5, 10], "mkt_drop": [0.15, 0.25], "hold_days": [180, 730]}.items():
    for v in vals:
        p = replace(base, idle="0050", **{k: v})
        cv, tr, _ = db.run(data, p, START)
        mix.append(row(f"0050+{k}={v}", p, cv, tr, START))
mix = pd.DataFrame(mix)
mix.to_csv(os.path.join(OUT, "mix_0050.csv"), index=False, encoding="utf-8-sig")
say(mix[cols + ["0050年化%", "0050最大回檔%"]].to_string(index=False))

# ---- 5. 2005 起 (含 2008 金融海嘯；0050 在 Yahoo 2009 才有資料，只能放現金、和加權指數比) ----
say("\n=== 5. 從 2005 開始 (含 2008 金融海嘯) ===")
cv, tr, _ = db.run(data, base, "2005-01-03")
st = db.stats(cv, tr)
tw = data.twii[data.twii.index >= "2005-01-03"]
yrs = (tw.index[-1] - tw.index[0]).days / 365.25
say({k: round(v, 2) for k, v in st.items()})
say(f"加權指數 (不含股利，實際含息約再多 3～4%/年) 年化 {((tw.iloc[-1] / tw.iloc[0]) ** (1 / yrs) - 1) * 100:.2f}%，"
    f"最大回檔 {(tw / tw.cummax() - 1).min() * 100:.2f}%")
t8 = tr[pd.to_datetime(tr["buy"]).dt.year <= 2009]
say(t8[["code", "buy", "sell", "days", "ret_pct", "why", "buy_dd", "mkt_dd"]].round(3).to_string(index=False))

# ---- 6. 小額實測：1,500 元、零股整數股、最低手續費 1 元 ----
say("\n=== 6. 本金 1,500 元 (零股、整數股、最低手續費 1 元；放現金) ===")
for slots in (1, 2, 3, 5):
    for mf in (1.0, 20.0):
        p = replace(base, capital=1500, int_shares=True, min_fee=mf, slots=slots)
        cv, tr, _ = db.run(data, p, START)
        st = db.stats(cv, tr)
        say(f"slots={slots} 最低手續費 {mf:.0f} 元：1,500 → {cv['equity'].iloc[-1]:,.0f}，年化 {st['年化%']:.2f}%，"
            f"交易 {st['交易次數']} 筆，每筆平均 {st['每筆平均%']:.2f}%")
b = db.bench_series(data, START)
say(f"同期 1,500 元全買 0050：→ {1500 * b.iloc[-1]:,.0f}")

open(os.path.join(OUT, "summary.txt"), "w", encoding="utf-8").write("\n".join(lines))
say(f"\n完成，{time.time() - t0:.0f} 秒")
