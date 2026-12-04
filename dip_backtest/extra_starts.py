"""不同起點比較 (避免剛好從 2009 年谷底開始太好看)。0050 在 2009 前用加權指數 + 3.5% 股利估算。"""
import pickle, pandas as pd
from dataclasses import replace
import dip_backtest as db
data = pickle.load(open("cache_data.pkl", "rb"))
rows = []
for start in ("2005-01-03", "2007-01-02", "2009-01-05", "2010-01-04", "2013-01-02", "2016-01-04", "2019-01-02"):
    b = db.bench_series(data, start)
    for name, p in (("錯殺股_放現金", db.Params()), ("錯殺股_平常抱0050", db.Params(idle="0050")),
                    ("個股跌40%_平常抱0050", db.Params(idle="0050", stock_drop=0.4))):
        cv, tr, _ = db.run(data, p, start)
        s = db.stats(cv, tr, b)
        rows.append({"起點": start[:4], "策略": name, "年化%": s["年化%"], "最大回檔%": s["最大回檔%"],
                     "交易": s["交易次數"], "每筆平均%": s["每筆平均%"], "資金使用率%": s["資金使用率%"],
                     "0050年化%": s["0050年化%"], "0050最大回檔%": s["0050最大回檔%"]})
df = pd.DataFrame(rows).round(2)
print(df.to_string(index=False))
df.to_csv("results/start_years.csv", index=False, encoding="utf-8-sig")
