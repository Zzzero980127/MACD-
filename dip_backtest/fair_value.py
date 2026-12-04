"""用 EPS 算「合理價」當停利點 (類似撿煙頭的 NCAV 到價就賣)，跟「漲回一年高點 9 成」比。

合理價 (每天都用當時已公布的財報，不偷看未來)：
    本益比法：近 4 季 EPS × 這檔自己過去 5 年本益比的中位數
    殖利率法：前 3 年股利中位數 ÷ 這檔自己過去 5 年殖利率的中位數
財報公布日一律用法定期限 (Q1 5/15、Q2 8/14、Q3 11/14、年報隔年 3/31) 的隔天。EPS 從 2013 年 (102Q1) 起才有，
本益比法要先累積幾年本益比，所以比較從 2015 年開始 (含 2015、2020、2022、2025、2026 五波)。
"""
import os, json, pickle, warnings
import numpy as np, pandas as pd
from dataclasses import replace
import dip_backtest as db
warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
CF = os.path.join(HERE, "cache_fund")
data = pickle.load(open(os.path.join(HERE, "cache_data.pkl"), "rb"))
cal, codes = data.cal, data.codes

# ---- 近 4 季 EPS (當時已公布的) ----
AVAIL = {1: (5, 16), 2: (8, 15), 3: (11, 15), 4: (4, 1)}
cum = {}
for f in sorted(os.listdir(CF)):
    if f.startswith("eps_") and f.endswith(".json"):
        ry, s = f[4:-5].split("Q")
        cum[(int(ry), int(s))] = json.load(open(os.path.join(CF, f), encoding="utf-8"))
quarter = {}
for (ry, s), m in cum.items():
    prev = cum.get((ry, s - 1)) if s > 1 else None
    if s > 1 and prev is None:
        continue
    quarter[(ry, s)] = {c: (v - (prev.get(c) if prev else 0) if v is not None and (s == 1 or prev.get(c) is not None) else None)
                        for c, v in m.items()}
seasons = sorted(quarter)
snap = {}
for i, (ry, s) in enumerate(seasons):
    last4 = seasons[max(0, i - 3):i + 1]
    if len(last4) < 4 or last4[0] != ((ry - 1, s) if s == 4 else (ry - 1, s + 1)):
        continue
    vals = {}
    for c in codes:
        q = [quarter[k].get(c) for k in last4]
        if all(x is not None for x in q):
            vals[c] = sum(q)
    y = ry + 1911 + (1 if s == 4 else 0)
    day = pd.Timestamp(y, *AVAIL[s])
    pos = cal.searchsorted(day)
    if pos < len(cal):
        snap[cal[pos]] = pd.Series(vals, dtype=float)
ttm = pd.DataFrame(snap).T.reindex(columns=codes).reindex(cal).ffill()
print(f"EPS 季數 {len(seasons)}：{seasons[0]}～{seasons[-1]}")

close = data.close
pe = (close / ttm).where(ttm > 0)
pe = pe.where(pe < 100)
med_pe = pe.rolling(1250, min_periods=500).median().shift(1)
fair_pe = med_pe * ttm
yld = data.div_med / close
med_y = yld.where(yld > 0).rolling(1250, min_periods=500).median().shift(1)
fair_y = data.div_med / med_y
fair_mix = np.fmin(fair_pe, fair_y)

# ---- 大跌波段 + 試單 2 檔、大盤 MACD 金叉後補到 5 檔 (和 exit_sizing.py 一樣) ----
tw = data.twii
dif = tw.ewm(span=12, adjust=False).mean() - tw.ewm(span=26, adjust=False).mean()
dea = dif.ewm(span=9, adjust=False).mean()
golden = (dif > dea) & (dif.shift(1) <= dea.shift(1))
episode, cap = pd.Series(False, index=cal), pd.Series(0, index=cal)
on, s0 = False, None
eps = []
for d, v in data.mkt_dd.items():
    if not on and v <= -0.20:
        on, s0 = True, d
    elif on and v > -0.10:
        eps.append((s0, d)); on = False
if on:
    eps.append((s0, cal[-1]))
for a, b in eps:
    episode[a:b] = True
    cap[a:b] = 2
    g = golden[a:b]
    if g.any():
        cap[g.idxmax():b] = 5

START = "2015-01-05"
base = db.Params(hold_days=730)


def summ(name, cv, tr):
    mult = cv["equity"].iloc[-1] / cv["equity"].iloc[0]
    why = tr["why"].value_counts().to_dict() if len(tr) else {}
    return {"停利方式": name, "交易": len(tr), "每筆平均%": tr["ret_pct"].mean(), "勝率%": (tr["ret_pct"] > 0).mean() * 100,
            "最差一筆%": tr["ret_pct"].min(), "平均持有天": tr["days"].mean(), "閒錢變幾倍": mult,
            "最大回檔%": (cv["equity"] / cv["equity"].cummax() - 1).min() * 100,
            "到價賣": why.get("到合理價", why.get("漲回", 0)), "時間到": why.get("時間到", 0)}


rows = []
variants = [("漲回一年高點 9 成 (現在的)", dict()),
            ("本益比法合理價", dict(fair=fair_pe)), ("本益比法 × 0.9", dict(fair=fair_pe, fair_k=0.9)),
            ("本益比法 × 1.1", dict(fair=fair_pe, fair_k=1.1)),
            ("殖利率法合理價", dict(fair=fair_y)), ("殖利率法 × 0.9", dict(fair=fair_y, fair_k=0.9)),
            ("兩種取低的", dict(fair=fair_mix))]
for name, kw in variants:
    cv, tr, _ = db.run(data, base, START, gate=episode, cap_series=cap, **kw)
    rows.append(summ(name, cv, tr))
# 撿煙頭式：買進時合理價要比股價高 30% 以上才買
for name, fv in (("本益比法", fair_pe), ("殖利率法", fair_y)):
    ok = (fv >= close * 1.3)
    cv, tr, _ = db.run(data, base, START, gate=episode, cap_series=cap, fair=fv, entry_ok=ok)
    rows.append(summ(f"{name}合理價，而且買進時離合理價還有 30% 以上", cv, tr))
df = pd.DataFrame(rows).round(2)
pd.set_option("display.width", 250)
print(f"\n{START[:4]} 起，試單 2 檔、MACD 金叉後補到 5 檔，最多抱 2 年")
print(df.to_string(index=False))
df.to_csv(os.path.join(HERE, "results", "fair_value.csv"), index=False, encoding="utf-8-sig")

# 現在名單的合理價
d = cal[-1]
now = pd.read_csv(os.path.join(HERE, "results", "now_candidates.csv"), index_col=0, dtype={0: str})
now.index = now.index.astype(str)
out = pd.DataFrame({"名稱": now["名稱"], "收盤": close.loc[d, now.index].round(2),
                    "近4季EPS": ttm.loc[d, now.index].round(2), "5年本益比中位數": med_pe.loc[d, now.index].round(1),
                    "本益比合理價": fair_pe.loc[d, now.index].round(1), "5年殖利率中位數%": (med_y.loc[d, now.index] * 100).round(1),
                    "殖利率合理價": fair_y.loc[d, now.index].round(1)})
out["本益比法還有%"] = ((out["本益比合理價"] / out["收盤"] - 1) * 100).round(0)
out["殖利率法還有%"] = ((out["殖利率合理價"] / out["收盤"] - 1) * 100).round(0)
out.to_csv(os.path.join(HERE, "results", "now_fair_value.csv"), encoding="utf-8-sig")
ttm.to_pickle(os.path.join(HERE, "ttm_eps.pkl"))
print("\n現在名單的合理價已存 results/now_fair_value.csv")
