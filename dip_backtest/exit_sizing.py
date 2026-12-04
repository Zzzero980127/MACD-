"""停利方式、加碼方式 (先試單、等大盤 MACD 金叉等多頭訊號再補) 比較。閒錢只在大跌時用。
大跌波段：加權指數離一年高點跌超過 20% 開始，回到只跌 10% 以內結束；波段內每天最多買 1 檔。"""
import os, pickle, warnings
import numpy as np, pandas as pd
from dataclasses import replace
import dip_backtest as db
warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
data = pickle.load(open(os.path.join(HERE, "cache_data.pkl"), "rb"))
START = "2005-01-03"
tw = data.twii
dif = tw.ewm(span=12, adjust=False).mean() - tw.ewm(span=26, adjust=False).mean()
dea = dif.ewm(span=9, adjust=False).mean()
golden = (dif > dea) & (dif.shift(1) <= dea.shift(1))
ma20 = tw.rolling(20).mean()

episode = pd.Series(False, index=data.cal)
eps, on, s = [], False, None
for d, v in data.mkt_dd.items():
    if not on and v <= -0.20:
        on, s = True, d
    elif on and v > -0.10:
        eps.append((s, d)); on = False
if on:
    eps.append((s, data.cal[-1]))
for s, e in eps:
    episode[s:e] = True


def caps(before, after, signal):
    """波段開始先最多持有 before 檔；signal 出現 (波段內第一次) 後最多 after 檔"""
    c = pd.Series(0, index=data.cal)
    log = []
    for s, e in eps:
        c[s:e] = before
        sig = signal[s:e]
        if sig.any():
            f = sig.idxmax()
            c[f:e] = after
            log.append(f"{s:%Y/%m}→{f:%m/%d}")
        else:
            log.append(f"{s:%Y/%m}→沒出現")
    return c, log


def ladder_cap():
    c = pd.Series(0, index=data.cal)
    dd = data.mkt_dd
    c[episode & (dd <= -0.20)] = 3
    c[episode & (dd <= -0.25)] = 4
    c[episode & (dd <= -0.30)] = 5
    return c


def ladder_plus(signal):
    c = ladder_cap()
    for s, e in eps:
        sig = signal[s:e]
        if sig.any():
            f = sig.idxmax()
            c[f:e] = 5
    return c


def summarize(name, cv, tr):
    mult = cv["equity"].iloc[-1] / cv["equity"].iloc[0]
    return {"方式": name, "交易": len(tr), "每筆平均%": tr["ret_pct"].mean(), "勝率%": (tr["ret_pct"] > 0).mean() * 100,
            "最差一筆%": tr["ret_pct"].min(), "平均持有天": tr["days"].mean(), "閒錢變幾倍": mult,
            "最大回檔%": (cv["equity"] / cv["equity"].cummax() - 1).min() * 100}


lines = []
say = lambda x="": (print(x, flush=True), lines.append(str(x)))
base = db.Params()

say("=== 加碼方式 (停利用預設：漲回一年高點 9 成或滿 1 年) ===")
c_mg, log_mg = caps(2, 5, golden)
c_mg1, _ = caps(1, 5, golden)
c_mg0, _ = caps(0, 5, golden)
c_ma, log_ma = caps(2, 5, tw > ma20)
say("MACD 金叉出現日：" + "、".join(log_mg))
say("站回 20 日線日：" + "、".join(log_ma))
sizing = {"一次買滿 5 檔": (lambda: pd.Series(np.where(episode, 5, 0), index=data.cal))(),
          "跌幅分批 20%→3、25%→4、30%→5": ladder_cap(),
          "試單 2 檔，MACD 金叉後補到 5": c_mg,
          "試單 1 檔，MACD 金叉後補到 5": c_mg1,
          "不試單，等 MACD 金叉才買": c_mg0,
          "試單 2 檔，站回 20 日線補到 5": c_ma,
          "跌幅分批＋MACD 金叉就補滿": ladder_plus(golden)}
rows = []
for n, c in sizing.items():
    cv, tr, _ = db.run(data, base, START, gate=episode, cap_series=c)
    rows.append(summarize(n, cv, tr))
df1 = pd.DataFrame(rows).round(2)
say(df1.to_string(index=False))

say("\n=== 停利方式 (加碼用「試單 2 檔，MACD 金叉後補到 5」；都另外有滿 1 年賣) ===")
exits = {"漲回一年高點 9 成 (預設)": dict(),
         "固定 +30% 停利": dict(exit_mode="fixed", tp=0.30),
         "固定 +50% 停利": dict(exit_mode="fixed", tp=0.50),
         "賺 20% 後從高點回落 10% 賣": dict(exit_mode="trail", trail_trigger=0.20, trail_pct=0.10),
         "賺 30% 後從高點回落 15% 賣": dict(exit_mode="trail", trail_trigger=0.30, trail_pct=0.15),
         "賺 20% 後跌破 20 日線賣": dict(exit_mode="ma", trail_trigger=0.20, ma_n=20),
         "賺 10% 後跌破 5 日線賣 (像 MACD 策略)": dict(exit_mode="ma", trail_trigger=0.10, ma_n=5),
         "9 成高點 或 賺 20% 後回落 10%": dict(exit_mode="target+trail", trail_trigger=0.20, trail_pct=0.10),
         "賺 20% 後回落 10%，最多抱 2 年": dict(exit_mode="trail", trail_trigger=0.20, trail_pct=0.10, hold_days=730),
         "9 成高點，最多抱 2 年": dict(hold_days=730)}
rows = []
for n, kw in exits.items():
    for szn, c in (("試單2+金叉", c_mg), ("一次買滿", sizing["一次買滿 5 檔"])):
        cv, tr, _ = db.run(data, replace(base, **kw), START, gate=episode, cap_series=c)
        r = summarize(n, cv, tr)
        r["加碼"] = szn
        rows.append(r)
df2 = pd.DataFrame(rows).round(2)
say(df2.to_string(index=False))
os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
df1.to_csv(os.path.join(HERE, "results", "sizing.csv"), index=False, encoding="utf-8-sig")
df2.to_csv(os.path.join(HERE, "results", "exits.csv"), index=False, encoding="utf-8-sig")
open(os.path.join(HERE, "results", "exit_sizing.txt"), "w", encoding="utf-8").write("\n".join(lines))
