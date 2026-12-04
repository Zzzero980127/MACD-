"""停損比較 (2005 起，含 2008)。試單 2 檔、MACD 金叉後補到 5 檔；停利 = 漲回一年高點 9 成，最多抱 2 年。"""
import os, pickle, warnings
import pandas as pd
from dataclasses import replace
import dip_backtest as db
from common import episode_and_cap, summ
warnings.filterwarnings("ignore")
HERE = os.path.dirname(os.path.abspath(__file__))
data = pickle.load(open(os.path.join(HERE, "cache_data.pkl"), "rb"))
episode, cap, _ = episode_and_cap(data)
base = db.Params(hold_days=730)
rows = []
for start in ("2005-01-03", "2015-01-05"):
    for sl in (0, 0.15, 0.20, 0.25, 0.30, 0.40):
        cv, tr, _ = db.run(data, replace(base, stop_loss=sl), start, gate=episode, cap_series=cap)
        r = summ("不停損" if not sl else f"跌 {sl:.0%} 停損", cv, tr)
        r["起點"] = start[:4]
        rows.append(r)
        if start.startswith("2005") and sl == 0.25:
            tr.to_csv(os.path.join(HERE, "results", "trades_stop25.csv"), index=False, encoding="utf-8-sig")
df = pd.DataFrame(rows).round(2)
pd.set_option("display.width", 250)
print(df.to_string(index=False))
df.to_csv(os.path.join(HERE, "results", "stop_loss.csv"), index=False, encoding="utf-8-sig")
