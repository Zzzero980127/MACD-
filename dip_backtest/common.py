"""大跌波段與「試單 2 檔、大盤 MACD 金叉後補到 5 檔」(exit_sizing.py 選出來的加碼方式)"""
import pandas as pd


def episode_and_cap(data, on_dd=0.20, off_dd=0.10, probe=2, full=5):
    cal, tw = data.cal, data.twii
    dif = tw.ewm(span=12, adjust=False).mean() - tw.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    golden = (dif > dea) & (dif.shift(1) <= dea.shift(1))
    episode, cap = pd.Series(False, index=cal), pd.Series(0, index=cal)
    on, s0, eps = False, None, []
    for d, v in data.mkt_dd.items():
        if not on and v <= -on_dd:
            on, s0 = True, d
        elif on and v > -off_dd:
            eps.append((s0, d)); on = False
    if on:
        eps.append((s0, cal[-1]))
    for a, b in eps:
        episode[a:b] = True
        cap[a:b] = probe
        g = golden[a:b]
        if g.any():
            cap[g.idxmax():b] = full
    return episode, cap, eps


def summ(name, cv, tr):
    mult = cv["equity"].iloc[-1] / cv["equity"].iloc[0]
    why = tr["why"].value_counts().to_dict() if len(tr) else {}
    return {"方式": name, "交易": len(tr), "每筆平均%": tr["ret_pct"].mean(), "勝率%": (tr["ret_pct"] > 0).mean() * 100,
            "最差一筆%": tr["ret_pct"].min(), "平均持有天": tr["days"].mean(), "閒錢變幾倍": mult,
            "最大回檔%": (cv["equity"] / cv["equity"].cummax() - 1).min() * 100,
            "停損次數": why.get("停損", 0) + why.get("基本面停損", 0)}
