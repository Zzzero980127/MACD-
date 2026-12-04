"""「大盤再破底就停損」換不同參數，看是不是剛好碰對 (2005 起、2015 起、2005–2014、2015–2026)"""
import os, pickle, warnings
import pandas as pd
from dataclasses import replace
import dip_backtest as db
from common import episode_and_cap, summ
warnings.filterwarnings("ignore")
data = pickle.load(open("cache_data.pkl", "rb"))
episode, cap, _ = episode_and_cap(data)
base = db.Params(hold_days=730)
rows = []
for n in (20, 60, 120):
    for k in (0.0, 0.03, 0.05, 0.10):
        r = {"回看天數": n, "再跌幾%": k * 100}
        for tag, s, e in (("2005起", "2005-01-03", None), ("前段05-14", "2005-01-03", "2014-12-31"), ("後段15-26", "2015-01-05", None)):
            cv, tr, _ = db.run(data, replace(base, stop_mode="mkt_low", stop_k=k, stop_n=n), s, e, gate=episode, cap_series=cap)
            x = summ("", cv, tr)
            r[f"{tag}倍數"] = round(x["閒錢變幾倍"], 2)
            r[f"{tag}勝率"] = round(x["勝率%"], 0)
        rows.append(r)
for tag, s, e in (("2005起", "2005-01-03", None), ("前段05-14", "2005-01-03", "2014-12-31"), ("後段15-26", "2015-01-05", None)):
    cv, tr, _ = db.run(data, base, s, e, gate=episode, cap_series=cap)
    x = summ("", cv, tr)
    print(f"不停損 {tag}：{x['閒錢變幾倍']:.2f} 倍，勝率 {x['勝率%']:.0f}%")
df = pd.DataFrame(rows)
print(df.to_string(index=False))
df.to_csv("results/stop_mkt_robust.csv", index=False, encoding="utf-8-sig")
