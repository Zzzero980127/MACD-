"""什麼時候從「試單」加碼到滿：網路上常見的轉多訊號一次比較。
大跌波段 (加權離一年高點跌 20% 開始、回到 10% 以內結束) 一開始先試單 probe 檔，波段內訊號第一次出現後補到 5 檔。
停利：漲回一年高點 9 成、最多抱 2 年；停損：大盤跌破買進時近 60 天低點再 5% (stop_methods.py 選出來的)。"""
import os, pickle, warnings
import numpy as np, pandas as pd
from dataclasses import replace
import dip_backtest as db
from common import episode_and_cap, summ
warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
data = pickle.load(open(os.path.join(HERE, "cache_data.pkl"), "rb"))
cal, tw = data.cal, data.twii
episode, _, eps = episode_and_cap(data)

# ---- 訊號 ----
ema = lambda s, n: s.ewm(span=n, adjust=False).mean()
dif = ema(tw, 12) - ema(tw, 26)
dea = ema(dif, 9)
cross_up = lambda a, b: (a > b) & (a.shift(1) <= b.shift(1))
ma20, ma60 = tw.rolling(20).mean(), tw.rolling(60).mean()
lo9, hi9 = tw.rolling(9).min(), tw.rolling(9).max()        # 只有收盤價，KD 用收盤近似
rsv = (tw - lo9) / (hi9 - lo9) * 100
k = rsv.ewm(alpha=1 / 3, adjust=False).mean()
dd_ = k.ewm(alpha=1 / 3, adjust=False).mean()
wk = tw.resample("W-FRI").last().dropna()
wd = wk.diff()
w_rsi = 100 - 100 / (1 + wd.clip(lower=0).ewm(alpha=1 / 12).mean() / (-wd.clip(upper=0)).ewm(alpha=1 / 12).mean())
w_rsi = w_rsi.reindex(cal, method="ffill")
wlo, whi = wk.rolling(9).min(), wk.rolling(9).max()
wk_k = ((wk - wlo) / (whi - wlo) * 100).ewm(alpha=1 / 3, adjust=False).mean()
wk_d = wk_k.ewm(alpha=1 / 3, adjust=False).mean()
wkd_cross = (cross_up(wk_k, wk_d) & (wk_k.shift(1) < 30)).reindex(cal).fillna(False)
liquid = data.turnover >= 1e7
ret = data.adj.pct_change(fill_method=None)
adv, dec = ((ret > 0) & liquid).sum(axis=1), ((ret < 0) & liquid).sum(axis=1)
ratio = ema(adv / (adv + dec).replace(0, np.nan), 10)
zbt = (ratio > 0.615) & (ratio.rolling(10).min() < 0.40)
above20 = ((data.adj > data.adj.rolling(20).mean()) & liquid).sum(axis=1) / liquid.sum(axis=1)
r1 = tw.pct_change()

sig = {
    "MACD 金叉": cross_up(dif, dea),
    "MACD 回到零軸以上": dif > 0,
    "KD 低檔金叉 (日)": cross_up(k, dd_) & (k.shift(1) < 20),
    "KD 低檔金叉 (週)": wkd_cross,
    "站上月線": tw > ma20,
    "站上季線": tw > ma60,
    "季線翻揚": ma60 > ma60.shift(5),
    "12 週 RSI 站上 50": w_rsi > 50,
    "多數股票站上月線 (>60%)": above20 > 0.6,
    "Zweig 廣度衝刺": zbt,
    "從低點反彈 10%": None,       # 波段內才算
    "追價日 (低點後第 4 天起單日漲 ≥1.5%)": None,
}

episode_low_days = {}


def cap_for(signal_name, probe):
    c = pd.Series(0, index=cal)
    first = []
    for a, b in eps:
        c[a:b] = probe
        seg = tw[a:b]
        if signal_name == "從低點反彈 10%":
            s = seg >= seg.cummin() * 1.10
        elif signal_name.startswith("追價日"):
            low_day = seg.cummin()
            new_low = seg <= low_day
            days_since = (~new_low).groupby(new_low.cumsum()).cumsum()
            s = (days_since >= 4) & (r1[a:b] >= 0.015)
        elif signal_name == "不加碼":
            s = pd.Series(False, index=seg.index)
        elif signal_name == "一開始就買滿":
            s = pd.Series(True, index=seg.index)
        else:
            s = sig[signal_name][a:b].fillna(False).astype(bool)
        if s.any():
            f = s.idxmax()
            c[f:b] = 5
            first.append(f"{a:%Y/%m}:{f:%m/%d}({data.mkt_dd[f] * 100:.0f}%)")
        else:
            first.append(f"{a:%Y/%m}:沒有")
    return c, first


base = db.Params(hold_days=730, stop_mode="mkt_low", stop_k=0.05, stop_n=60)
names = ["一開始就買滿", "不加碼"] + list(sig)
rows, when = [], {}
for name in names:
    for probe in ((2,) if name in ("一開始就買滿",) else (1, 2, 3)):
        if name == "不加碼" and probe != 2:
            continue
        c, first = cap_for(name, probe)
        r = {"加碼訊號": name, "試單幾檔": probe}
        for tag, s, e in (("2005起", "2005-01-03", None), ("前段05-14", "2005-01-03", "2014-12-31"), ("後段15-26", "2015-01-05", None)):
            cv, tr, _ = db.run(data, base, s, e, gate=episode, cap_series=c)
            x = summ(name, cv, tr)
            r[f"{tag}倍數"] = round(x["閒錢變幾倍"], 2)
            r[f"{tag}勝率%"] = round(x["勝率%"], 0)
            if tag == "2005起":
                r["最大回檔%"] = round(x["最大回檔%"], 1)
                r["每筆平均%"] = round(x["每筆平均%"], 1)
        rows.append(r)
        if probe == 2:
            when[name] = first
        print(name, probe, r["2005起倍數"], flush=True)
df = pd.DataFrame(rows)
pd.set_option("display.width", 300)
print(df.to_string(index=False))
df.to_csv(os.path.join(HERE, "results", "add_signals.csv"), index=False, encoding="utf-8-sig")
w = pd.DataFrame(when).T
w.columns = [f"{a:%Y/%m}" for a, b in eps]
print(w.to_string())
w.to_csv(os.path.join(HERE, "results", "add_signals_dates.csv"), encoding="utf-8-sig")
