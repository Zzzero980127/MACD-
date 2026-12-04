"""大跌時「什麼時候進場」比較：閒錢只在大跌時用，平常放著 (不計利息)。
同一套選股 (錯殺股前 5 名) 與賣法 (漲回一年高點 9 成或滿 1 年)，只換進場時機；也比「同時機改買 0050」。
用法：python entry_timing.py   (要先跑過 run_experiments.py 產生 cache_data.pkl)
"""
import os, pickle, warnings
warnings.filterwarnings("ignore")
import numpy as np
import pandas as pd
from dataclasses import replace
import dip_backtest as db

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "results")
START = "2005-01-03"
data = pickle.load(open(os.path.join(HERE, "cache_data.pkl"), "rb"))

# 0050 (2009 前用加權指數 + 3.5% 股利估算) 當成一檔可以買的股票
b = data.b0050
data.adj["0050X"] = b
data.close["0050X"] = b
data.traded["0050X"] = True
data.listed["0050X"] = True
data.hi["0050X"] = b.rolling(250, min_periods=200).max()
data.dd["0050X"] = b / data.hi["0050X"] - 1

tw = data.twii
ma20, ma60 = tw.rolling(20).mean(), tw.rolling(60).mean()
delta = tw.diff()
up, dn = delta.clip(lower=0).ewm(alpha=1 / 14).mean(), (-delta.clip(upper=0)).ewm(alpha=1 / 14).mean()
rsi = 100 - 100 / (1 + up / dn)
liquid = data.turnover >= 1e7
above = (data.adj > data.adj.rolling(20).mean()) & liquid
breadth = above.sum(axis=1) / liquid.sum(axis=1).replace(0, np.nan)


def episodes(arm):
    """大跌波段：加權指數比一年高點跌超過 arm 開始，回到只跌 10% 以內結束"""
    out, on, s = [], False, None
    for d, v in data.mkt_dd.items():
        if not on and v <= -arm:
            on, s = True, d
        elif on and v > -0.10:
            out.append((s, d))
            on = False
    if on:
        out.append((s, data.cal[-1]))
    return out


def higher_low(seg):
    """底部墊高：低點 L1 → 反彈 ≥5% → 回檔 ≥3% 但低點 L2 沒破 L1 → 從 L2 再漲 3% 那天"""
    L1 = H = L2 = None
    for d, v in seg.items():
        if L1 is None or v < L1:
            L1, H, L2 = v, None, None              # 破底就重來
            continue
        if H is None:
            if v >= L1 * 1.05:
                H = v
            continue
        if L2 is None:
            H = max(H, v)
            if v <= H * 0.97:
                L2 = v
            continue
        L2 = min(L2, v)
        if v >= L2 * 1.03:
            return d
    return None


def gates(arm):
    rules = {}
    names = ["立刻 (跌到門檻)", "等跌到 30%", "站回 20 日線", "站回 60 日線", "從低點反彈 10%",
             "底部墊高 (沒破前低)", "RSI 超賣後回到 50", "20 日線＋多數股票轉強", "底部墊高＋站回 20 日線"]
    for n in names:
        rules[n] = pd.Series(False, index=data.cal)
    fired = {n: [] for n in names}
    for s, e in episodes(arm):
        seg = tw[s:e]
        low = seg.cummin()
        hl = higher_low(seg)
        rsi_low = (rsi[s:e] < 30).cummax()
        cond = {
            names[0]: pd.Series(True, index=seg.index),
            names[1]: data.mkt_dd[s:e] <= -0.30,
            names[2]: seg > ma20[s:e],
            names[3]: seg > ma60[s:e],
            names[4]: seg >= low * 1.10,
            names[5]: pd.Series(seg.index >= hl, index=seg.index) if hl is not None else pd.Series(False, index=seg.index),
            names[6]: rsi_low & (rsi[s:e] > 50),
            names[7]: (seg > ma20[s:e]) & (breadth[s:e] > 0.6),
        }
        cond[names[8]] = cond[names[5]] & (seg > ma20[s:e])
        for n, c in cond.items():
            if c.any():
                first = c.idxmax()
                rules[n][first:e] = True          # 一旦觸發，這一波都可以買 (每天最多 1 檔)
                fired[n].append((s, first, e))
            else:
                fired[n].append((s, None, e))
    return rules, fired


def mae(tr):
    """買了之後 (賣出前) 最多再跌多少"""
    out = []
    for _, t in tr.iterrows():
        s = data.adj.loc[pd.Timestamp(t["buy"]):pd.Timestamp(t["sell"]), t["code"]]
        out.append((s.min() / s.iloc[0] - 1) * 100)
    return pd.Series(out, index=tr.index)


lines = []


def say(x=""):
    print(x, flush=True)
    lines.append(str(x))


for arm in (0.20, 0.15):
    rules, fired = gates(arm)
    eps = episodes(arm)
    say(f"\n################ 大跌門檻：加權指數比一年高點跌 {arm:.0%}（2005 年起共 {len(eps)} 波） ################")
    say("波段：" + "、".join(f"{s:%Y/%m}" for s, e in eps))
    say("\n各規則在每一波的進場日（括號 = 進場時大盤離一年高點幾 %／之後 1 年內大盤最多再跌幾 %）")
    tab = {}
    for n, lst in fired.items():
        cells = []
        for s, f, e in lst:
            if f is None:
                cells.append("沒觸發")
            else:
                after = tw[f:f + pd.Timedelta(days=365)]
                cells.append(f"{f:%Y/%m/%d} ({data.mkt_dd[f] * 100:.0f}%／{(after.min() / tw[f] - 1) * 100:.0f}%)")
        tab[n] = cells
    say(pd.DataFrame(tab, index=[f"{s:%Y/%m}" for s, e in eps]).T.to_string())

    rows = []
    for n, g in rules.items():
        for what, only, slots, tg in (("錯殺股 5 檔", None, 5, 0.9), ("0050 (漲回前高才賣)", "0050X", 1, 1.0)):
            p = replace(db.Params(), slots=slots, target=tg)
            cv, tr, _ = db.run(data, p, START, gate=g, only=only)
            if len(tr):
                m = mae(tr)
            invested_days = (cv["n"] > 0).sum()
            mult = cv["equity"].iloc[-1] / cv["equity"].iloc[0]
            rows.append({"進場規則": n, "買什麼": what, "交易": len(tr),
                         "每筆平均%": tr["ret_pct"].mean() if len(tr) else np.nan,
                         "勝率%": (tr["ret_pct"] > 0).mean() * 100 if len(tr) else np.nan,
                         "最差一筆%": tr["ret_pct"].min() if len(tr) else np.nan,
                         "買後平均再跌%": m.mean() if len(tr) else np.nan,
                         "買後最多再跌%": m.min() if len(tr) else np.nan,
                         "平均持有天": tr["days"].mean() if len(tr) else np.nan,
                         "閒錢總共變幾倍": mult,
                         "有用到錢的年數": invested_days / 250,
                         "用錢期間年化%": (mult ** (250 / max(invested_days, 1)) - 1) * 100})
            if what == "錯殺股 5 檔":
                tr.to_csv(os.path.join(OUT, f"timing_{int(arm * 100)}_{n.split(' ')[0]}.csv"), index=False, encoding="utf-8-sig")
    df = pd.DataFrame(rows).round(2)
    df.to_csv(os.path.join(OUT, f"entry_timing_{int(arm * 100)}.csv"), index=False, encoding="utf-8-sig")
    say("\n結果（同一筆閒錢，只在大跌時用；用錢期間年化 = 只算有持股的那些天）")
    say(df.to_string(index=False))

open(os.path.join(OUT, "entry_timing.txt"), "w", encoding="utf-8").write("\n".join(lines))
