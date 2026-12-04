"""網路上常見的停損方法一次比較 (2005 起含 2008；2015 起另算)。
固定：試單 2 檔、大盤 MACD 金叉後補到 5 檔；停利 = 漲回一年高點 9 成，最多抱 2 年。"""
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
V = [("不停損", {}),
     ("固定 −10%", dict(stop_loss=0.10)), ("固定 −15%", dict(stop_loss=0.15)),
     ("固定 −20%", dict(stop_loss=0.20)), ("固定 −30%", dict(stop_loss=0.30)),
     ("ATR 2 倍", dict(stop_mode="atr", stop_k=2)), ("ATR 3 倍", dict(stop_mode="atr", stop_k=3)),
     ("ATR 5 倍", dict(stop_mode="atr", stop_k=5)),
     ("吊燈 (最高點 − 3 倍 ATR)", dict(stop_mode="chandelier", stop_k=3)),
     ("吊燈 (最高點 − 5 倍 ATR)", dict(stop_mode="chandelier", stop_k=5)),
     ("移動停損 (最高點回落 20%)", dict(stop_mode="trail", stop_k=0.20)),
     ("移動停損 (最高點回落 30%)", dict(stop_mode="trail", stop_k=0.30)),
     ("站上月線後又跌破", dict(stop_mode="ma", stop_n=20)),
     ("站上季線後又跌破", dict(stop_mode="ma", stop_n=60)),
     ("跌破買進前 20 天低點", dict(stop_mode="prior_low", stop_n=20)),
     ("跌破買進前 60 天低點", dict(stop_mode="prior_low", stop_n=60)),
     ("時間停損 (90 天還虧)", dict(stop_mode="time", stop_n=90)),
     ("時間停損 (180 天還虧)", dict(stop_mode="time", stop_n=180)),
     ("大盤跌破近 60 天低點", dict(stop_mode="mkt_low", stop_k=0.0)),
     ("大盤跌破近 60 天低點 5%", dict(stop_mode="mkt_low", stop_k=0.05))]
rows = []
for start in ("2005-01-03", "2015-01-05"):
    for name, kw in V:
        cv, tr, _ = db.run(data, replace(base, **kw), start, gate=episode, cap_series=cap)
        r = summ(name, cv, tr)
        r["起點"] = start[:4]
        rows.append(r)
        print(start[:4], name, round(r["閒錢變幾倍"], 2), flush=True)
df = pd.DataFrame(rows).round(2)
df.to_csv(os.path.join(HERE, "results", "stop_methods.csv"), index=False, encoding="utf-8-sig")
pd.set_option("display.width", 250)
for y in ("2005", "2015"):
    print(f"\n=== {y} 起 ===")
    print(df[df["起點"] == y].drop(columns="起點").to_string(index=False))
