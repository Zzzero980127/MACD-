"""抓 102Q1 (2013) 到最新一季的全市場累計 EPS (觀測站)，存 cache_fund/。中斷重跑會接著抓。"""
import time, datetime
import fundamentals as fu
today = datetime.date.today()
for ry in range(102, today.year - 1911 + 1):
    for s in (1, 2, 3, 4):
        if datetime.date(ry + 1911 + (s == 4), *{1: (5, 16), 2: (8, 15), 3: (11, 15), 4: (4, 1)}[s]) > today:
            continue
        for attempt in range(4):
            try:
                n = len(fu.eps(ry, s))
                print(ry, s, n, flush=True)
                break
            except Exception as e:
                print(ry, s, "retry", e, flush=True)
                time.sleep(30 * (attempt + 1))
        time.sleep(3)
print("DONE")
