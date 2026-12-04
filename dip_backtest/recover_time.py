"""錯殺股買進後多久漲回目標 (一年高點 9 成) / 漲回 100% 高點；大盤每波大跌多久回到前高。"""
import os, pickle, warnings
import numpy as np, pandas as pd
import dip_backtest as db
from common import episode_and_cap
warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
data = pickle.load(open(os.path.join(HERE, "cache_data.pkl"), "rb"))
episode, cap, eps = episode_and_cap(data, probe=3, full=5)
p = db.Params(hold_days=730, stop_mode="mkt_low", stop_k=0.05, stop_n=60)
cv, tr, _ = db.run(data, p, "2005-01-03", gate=episode, cap_series=cap)
cal = data.cal
print("出場原因", tr["why"].value_counts().to_dict())
hit = tr[tr["why"].str.contains("漲回")]
print("漲回目標的：", len(hit), "筆，天數(日曆天) 分位", hit["days"].quantile([.25, .5, .75, .9]).round().to_dict(), "最長", hit["days"].max())
# 不設停損、不限時間，看每筆買進後幾天漲回一年高點 100% / 90%
p2 = db.Params(hold_days=730)
cv2, tr2, _ = db.run(data, p2, "2005-01-03", gate=episode, cap_series=cap)
out = []
for _, t in tr2.iterrows():
    c, b = t["code"], pd.Timestamp(t["buy"])
    s = data.adj[c]
    hi = s[:b].iloc[-250:].max()
    fut = s[b:]
    d90 = fut[fut >= hi * .9]; d100 = fut[fut >= hi]
    out.append({"code": c, "buy": b, "到9成天": (d90.index[0] - b).days if len(d90) else np.nan,
                "到100%天": (d100.index[0] - b).days if len(d100) else np.nan})
o = pd.DataFrame(out)
for col in ("到9成天", "到100%天"):
    v = o[col]
    print(col, "有到的比例", round(v.notna().mean() * 100), "% 中位數", v.median(), "25/75/90%", v.quantile([.25, .75, .9]).round().tolist(),
          "1年內%", round((v <= 365).mean() * 100), "2年內%", round((v <= 730).mean() * 100))
# 大盤
tw = data.twii
print("\n大盤：波段開始(跌20%) → 最低點 → 回到前高")
for a, b in eps:
    hi = tw[:a].iloc[-250:].max()
    after = tw[a:]
    low_d = after[:after[after >= hi].index[0] if (after >= hi).any() else None].idxmin()
    back = after[after >= hi]
    print(f"{a:%Y/%m}  最低 {low_d:%Y/%m/%d} ({(tw[low_d]/hi-1)*100:.0f}%)  回前高 {back.index[0]:%Y/%m/%d} 從跌20%起 {(back.index[0]-a).days} 天、從最低點 {(back.index[0]-low_d).days} 天" if len(back) else f"{a:%Y/%m} 還沒回到前高 (最低 {low_d:%Y/%m/%d})")
