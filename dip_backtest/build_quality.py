"""產生線上 LINE 提醒用的「好公司名單」dip_quality.json (放在 repo 根目錄，Render 讀它)。
在自己電腦跑 (要用 fetch_yahoo.py 的 cache 和觀測站)：python build_quality.py
每年 7 月除息季後、或隔年 1 月換年時重跑一次 (配息年數、股利中位數、去年 EPS 都會變)。

名單條件 (和回測一樣)：前 5 個完整年度每年都配現金、不是 ETF、近 60 天日均成交 ≥ 1,000 萬
每檔存：Yahoo 代號、名稱、前 3 年股利中位數、去年各季累計 EPS (線上拿來跟今年同一季比)"""
import os, sys, json, pickle, datetime, warnings
import pandas as pd
import dip_backtest as db
import fundamentals as fu
warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))

data = pickle.load(open(os.path.join(HERE, "cache_data.pkl"), "rb"))
year = datetime.date.today().year
d = data.cal[-1]
paid = (data.div_year.loc[year - 5:year - 1] > 0).all()
med = data.div_year.loc[year - 3:year - 1].median()
liquid = data.turnover.loc[d] >= 1e7
codes = [c for c in data.codes if paid.get(c) and liquid.get(c) and not c.startswith("0") and med.get(c, 0) > 0]
rev = fu.revenue()
roc = year - 1911
eps_prev = {s: fu.eps(roc - 1, s) for s in (1, 2, 3, 4)}
out = {}
for c in codes:
    js = json.load(open(os.path.join(db.CACHE, f"{c}.json")))
    out[c] = {"sym": js["symbol"], "name": (rev.get(c) or {}).get("名稱") or "", "div_med": round(float(med[c]), 4),
              "eps_prev": {str(s): eps_prev[s].get(c) for s in (1, 2, 3, 4)}}
dst = os.path.join(HERE, "..", "dip_quality.json")
json.dump({"built": d.date().isoformat(), "year": year, "count": len(out), "stocks": out},
          open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
print(f"好公司名單 {len(out)} 檔 → {os.path.abspath(dst)}")
