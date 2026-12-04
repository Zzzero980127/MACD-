"""看現在這一波：大盤狀態、各進場訊號、照規則今天符合的錯殺股 (只是規則輸出，不是建議)。"""
import pickle, warnings, json, glob, os
import numpy as np, pandas as pd
import dip_backtest as db
warnings.filterwarnings("ignore")
data = pickle.load(open("cache_data.pkl", "rb"))
names = {}
for f in sorted(glob.glob("../../netnet-bt/backtest_cache/mops/*.json")):
    for r in json.load(open(f, encoding="utf-8")) or []:
        names[r.get("公司代號")] = r.get("公司名稱")
tw = data.twii
d = tw.index[-1]
seg = tw["2026-07-01":]
print("最後一天", d.date(), "加權", round(tw[d]), "離一年高點", f"{data.mkt_dd[d]*100:.1f}%")
hi_day = tw[:d].tail(250).idxmax()
print("一年高點", hi_day.date(), round(tw[hi_day]))
low_day = tw["2026-11-01":].idxmin()
print("這波最低", low_day.date(), round(tw[low_day]), f"{data.mkt_dd[low_day]*100:.1f}%", "反彈", f"{(tw[d]/tw[low_day]-1)*100:.1f}%")
print("20日線", round(tw.rolling(20).mean()[d]), "60日線", round(tw.rolling(60).mean()[d]))
print(tw["2026-10-20":].round(0).to_string())
p = db.Params()
paid = data.paid_years_ok(p.div_years)
yl = data.div_med.loc[d] / data.close.loc[d]
dd = data.dd.loc[d]
ok = (dd <= -p.stock_drop) & (dd < data.mkt_dd[d]) & (yl >= p.min_yield) & (data.turnover.loc[d] >= p.min_turnover)
ok &= paid.loc[d.year].reindex(ok.index).fillna(False).astype(bool) & ~ok.index.str.startswith("0")
c = ok[ok].index
df = pd.DataFrame({"名稱": [names.get(x, "") for x in c], "收盤": data.close.loc[d, c].round(2),
                   "離一年高點%": (dd[c]*100).round(1), "殖利率%": (yl[c]*100).round(1),
                   "日均成交(百萬)": (data.turnover.loc[d, c]/1e6).round(0)}, index=c).sort_values("殖利率%", ascending=False)
print(f"\n符合 {len(df)} 檔"); print(df.head(20).to_string())
df.to_csv("results/now_candidates.csv", encoding="utf-8-sig")
