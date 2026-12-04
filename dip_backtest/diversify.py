"""錯殺股要買幾檔：5 / 10 / 20 / 30 檔 (每檔 1/N)，試單 = 3/5、MACD 金叉後補滿，含大盤停損。
另外用 1 萬、5 萬元、零股、最低手續費 1 元 / 20 元試小資金。"""
import os, pickle, warnings
import numpy as np, pandas as pd
import dip_backtest as db
from common import episode_and_cap, summ
warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
data = pickle.load(open(os.path.join(HERE, "cache_data.pkl"), "rb"))
rows = []
for n in (5, 10, 20, 30):
    episode, cap, _ = episode_and_cap(data, probe=round(n * 3 / 5), full=n)
    for cap_amt, fee in ((1_000_000, 0), (50_000, 1), (10_000, 1), (10_000, 20)):
        p = db.Params(hold_days=730, stop_mode="mkt_low", stop_k=0.05, stop_n=60, slots=n,
                      max_new_per_day=max(1, n // 5), capital=cap_amt, min_fee=fee, int_shares=fee > 0)
        r = {"檔數": n, "資金": cap_amt, "最低手續費": fee}
        for tag, s, e in (("2005起", "2005-01-03", None), ("2015起", "2015-01-05", None)):
            cv, tr, _ = db.run(data, p, s, e, gate=episode, cap_series=cap)
            x = summ("", cv, tr)
            r[f"{tag}倍數"] = round(x["閒錢變幾倍"], 2)
            r[f"{tag}回檔%"] = round(x["最大回檔%"], 1)
            if tag == "2005起":
                r.update(交易=x["交易"], 勝率=round(x["勝率%"]), 每筆平均=round(x["每筆平均%"], 1), 最差一筆=round(x["最差一筆%"], 1))
        rows.append(r); print(r, flush=True)
df = pd.DataFrame(rows)
pd.set_option("display.width", 250)
print(df.to_string(index=False))
df.to_csv(os.path.join(HERE, "results", "diversify.csv"), index=False, encoding="utf-8-sig")
