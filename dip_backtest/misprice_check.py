"""把規則選出的錯殺股候選，再用營收與 EPS 分成：真錯殺 / 大致持平 / 跌有理由。
用法：python misprice_check.py  (先跑 now_screen.py 產生 results/now_candidates.csv)"""
import pandas as pd
import fundamentals as fu

c = pd.read_csv("results/now_candidates.csv", index_col=0, dtype={0: str})
c.index = c.index.astype(str)
rev = fu.revenue()
e_now, e_last = fu.eps(115, 3), fu.eps(114, 3)
rows = []
for code, r in c.iterrows():
    rv = rev.get(code, {})
    en, el = e_now.get(code), e_last.get(code)
    eps_yoy = (en / el - 1) * 100 if en is not None and el and el > 0 else None
    pe = r["收盤"] / (en * 4 / 3) if en and en > 0 else None
    div = r["殖利率%"] / 100 * r["收盤"]
    payout = div / (en * 4 / 3) * 100 if en and en > 0 else None
    ry = rv.get("累計YoY%")
    if en is None or ry is None:
        tier = "資料不全"
    elif en > 0 and ry >= 0 and (eps_yoy is None or eps_yoy >= 0):
        tier = "A 錯殺 (營收、獲利都沒變差)"
    elif en > 0 and ry >= -10 and (eps_yoy is None or eps_yoy >= -20):
        tier = "B 小幅變差"
    else:
        tier = "C 跌有理由 (獲利明顯變差)"
    rows.append({"代號": code, "名稱": r["名稱"], "收盤": r["收盤"], "離一年高點%": r["離一年高點%"],
                 "殖利率%": r["殖利率%"], "營收月份": rv.get("月份"), "當月營收YoY%": rv.get("月營收YoY%"),
                 "累計營收YoY%": ry, "前三季EPS": en, "去年前三季EPS": el, "EPS年增%": eps_yoy,
                 "本益比(估)": pe, "配息率%(估)": payout, "判斷": tier})
df = pd.DataFrame(rows).round(1).sort_values(["判斷", "離一年高點%"])
df.to_csv("results/now_misprice.csv", index=False, encoding="utf-8-sig")
print(df["判斷"].value_counts().to_string())
pd.set_option("display.width", 250)
print(df.to_string(index=False))
