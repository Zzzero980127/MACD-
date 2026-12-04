"""分批買：大盤跌越深才開放越多檔 (不猜底，用價格分批)。和 entry_timing.py 同樣的閒錢算法。"""
import pickle, warnings
import pandas as pd
from dataclasses import replace
import dip_backtest as db
warnings.filterwarnings("ignore")
data = pickle.load(open("cache_data.pkl", "rb"))
START = "2005-01-03"
rows = []
for name, lad in (("一次 5 檔 (跌 20%)", None), ("分批 20%→2、30%→4、40%→5", [(0.2, 2), (0.3, 4), (0.4, 5)]),
                  ("分批 20%→3、25%→4、30%→5", [(0.2, 3), (0.25, 4), (0.3, 5)]),
                  ("分批 20%→1、25%→2、30%→3、35%→4、40%→5", [(0.2, 1), (0.25, 2), (0.3, 3), (0.35, 4), (0.4, 5)])):
    cv, tr, _ = db.run(data, db.Params(), START, ladder=lad)
    inv = (cv["n"] > 0).sum()
    mult = cv["equity"].iloc[-1] / cv["equity"].iloc[0]
    rows.append({"買法": name, "交易": len(tr), "每筆平均%": tr["ret_pct"].mean(), "勝率%": (tr["ret_pct"] > 0).mean() * 100,
                 "最差一筆%": tr["ret_pct"].min(), "閒錢變幾倍": mult, "最大回檔%": (cv["equity"] / cv["equity"].cummax() - 1).min() * 100,
                 "平均用掉閒錢%": (cv["stock"] / cv["equity"])[cv["n"] > 0].mean() * 100})
df = pd.DataFrame(rows).round(2)
print(df.to_string(index=False))
df.to_csv("results/ladder.csv", index=False, encoding="utf-8-sig")
