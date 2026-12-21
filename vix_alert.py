"""
VIX 恐慌指數 LINE 提醒
=====================
跟 MACD、撿煙頭、錯殺股完全獨立，只用自己的一張表 vix_kv (借用 net_net.QuarterCache 的資料庫連線)。

VIX 是美國 S&P 500 選擇權算出來的「市場預期未來 30 天波動」，大家害怕時會飆高，台股通常也跟著跌。
區間 (2026-12 使用者指定)：
    < 20      平靜：不推播
    20 ～ 30  注意：進入這個區間時推一次 (從 30 以上降回來也推一次)
    ≥ 30      緊急：一突破就推，之後只要還在 30 以上，每天推一次 (≥ 40 標「極度恐慌」)
    降回 20 以下：推一次「恢復平靜」
為了不在 20、30 附近來回跳、一直推播：往上馬上算進新區間，往下要低於門檻再 1 點 (19、29) 才算離開。

資料：Yahoo Finance ^VIX (不用 FinMind 額度)。美股盤中是即時價，收盤後是收盤價。
cron：/vix-check 建議每天台灣時間 08:00 打一次 (美股已收盤)；想抓盤中急漲也可以每小時打，
      同一區間不會重複推，緊急區一天最多推一次。?dry=1 試跑不推播，?force=1 不管今天推過沒有再判斷一次
LINE：輸入「VIX」或「恐慌指數」看現在的數字
"""

import json
import datetime

import net_net as nn

WARN, URGENT, EXTREME = 20.0, 30.0, 40.0
HYST = 1.0        # 往下要比門檻再低 1 點才算離開這個區間
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX"
ZONE_NAME = {0: "平靜", 1: "注意", 2: "緊急", 3: "極度恐慌"}


def tw_now():
    return datetime.datetime.utcnow() + datetime.timedelta(hours=8)


def fetch_vix():
    """→ {"price": 現在價 (盤中即時／收盤), "prev": 前一天收盤, "time": 台灣時間字串}"""
    j = nn.get_json(YAHOO_URL, params={"range": "5d", "interval": "1d"})["chart"]["result"][0]
    meta = j["meta"]
    closes = [c for c in (j["indicators"]["quote"][0].get("close") or []) if c]
    price = meta.get("regularMarketPrice") or (closes[-1] if closes else None)
    if not price:
        raise RuntimeError("Yahoo 沒有回傳 VIX 價格")
    prev = meta.get("chartPreviousClose") if len(closes) < 2 else closes[-2]
    t = meta.get("regularMarketTime")
    when = (datetime.datetime.utcfromtimestamp(t) + datetime.timedelta(hours=8)).strftime("%m/%d %H:%M") if t else ""
    return {"price": float(price), "prev": float(prev) if prev else None, "time": when}


def raw_zone(v):
    return 3 if v >= EXTREME else 2 if v >= URGENT else 1 if v >= WARN else 0


def next_zone(old, v):
    """往上馬上換區；往下要跌破 (門檻 − 1) 才降一區，可能一次降好幾區"""
    z = raw_zone(v)
    if old is None or z >= old:
        return z
    lows = {1: WARN - HYST, 2: URGENT - HYST, 3: EXTREME - HYST}
    while old > z and v < lows[old]:
        old -= 1
    return old


def fmt_value(q):
    s = f"VIX {q['price']:.2f}"
    if q.get("prev"):
        s += f"（前一天 {q['prev']:.2f}，{(q['price'] / q['prev'] - 1) * 100:+.1f}%）"
    if q.get("time"):
        s += f"\n資料時間：台灣 {q['time']}"
    return s


MEANING = {
    0: "市場平靜。",
    1: "市場開始緊張，美股、台股波動會變大。",
    2: "市場恐慌，美股、台股常常大跌。",
    3: "極度恐慌（過去 2008 金融海嘯、2020 疫情、2024/8、2025/4 關稅大跌時才到過）。",
}
TAIL = "（只是恐慌程度提醒：0050 定期定額照常，不用因此急著買賣；台股真的跌超過 20% 錯殺股提醒會另外推名單）"


def build_message(old, new, q, repeat=False):
    if new > old:
        head = {1: "⚠️ VIX 恐慌指數進入 20～30 注意區", 2: "🚨🚨 緊急：VIX 恐慌指數突破 30！",
                3: "🚨🚨🚨 緊急：VIX 恐慌指數突破 40，極度恐慌！"}[new]
    elif repeat:
        head = f"🚨 VIX 還在{ZONE_NAME[new]}區（30 以上，每天提醒一次）"
    elif new == 0:
        head = "✅ VIX 降回 20 以下，市場恢復平靜，之後沒事不推播"
    else:
        head = f"🟡 VIX 從 30 以上降回{'30～40' if new == 2 else '20～30'}，恐慌稍微緩和"
    return f"{head}\n{fmt_value(q)}\n{MEANING[new]}\n{TAIL}"


# =============================================================================
# 資料庫
# =============================================================================
class Store:
    def __init__(self, qc):
        self.qc = qc
        qc._exec("CREATE TABLE IF NOT EXISTS vix_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")

    def get(self, k, default=None):
        rows = self.qc._exec("SELECT v FROM vix_kv WHERE k = %s", (k,), fetch=True)
        return json.loads(rows[0][0]) if rows else default

    def set(self, k, v):
        self.qc._exec("""INSERT INTO vix_kv (k, v) VALUES (%s, %s)
                         ON CONFLICT (k) DO UPDATE SET v = excluded.v""", (k, json.dumps(v, ensure_ascii=False)))


def open_store():
    qc = nn.open_cache()
    return Store(qc) if qc else None


# =============================================================================
# 每次檢查 (/vix-check)
# =============================================================================
def run_check(push_fn=None, now=None, force=False, dry=False, fetch_fn=fetch_vix):
    today = str((now or tw_now()).date())
    store = open_store()
    if not store:
        msg = "📈 VIX 檢查失敗：資料庫連不上"
        if push_fn and not dry:
            push_fn(msg)
        return msg
    if dry:
        store.qc.dry, push_fn = True, None
    try:
        q = fetch_fn()
        old = store.get("zone")
        first = old is None
        new = next_zone(old, q["price"])
        msg = None
        if first:
            if new >= 1:            # 第一次執行就已經不平靜：直接告訴你現在在哪一區
                msg = build_message(0, new, q)
        elif new != old:
            msg = build_message(old, new, q)
        elif new >= 2 and (force or store.get("urgent_day") != today):
            msg = build_message(old, new, q, repeat=True)
        if dry and not msg:
            msg = f"現在沒有變化，正式執行不會推播。\n{fmt_value(q)}\n{ZONE_NAME[new]}區：{MEANING[new]}"
        store.set("zone", new)
        if msg and new >= 2:
            store.set("urgent_day", today)
        store.set("last", {"price": q["price"], "at": tw_now().strftime("%Y-%m-%d %H:%M")})
        if not msg:
            return f"VIX {q['price']:.2f}，{ZONE_NAME[new]}區，沒有變化，不推播"
        msg = "📈 VIX 恐慌指數提醒\n" + msg
        if push_fn:
            push_fn(msg)
        return ("【試跑，沒有推播、資料庫沒有變動】\n" if dry else "") + msg
    finally:
        if dry:
            store.qc.conn.rollback()
        store.qc.conn.close()


def now_report(fetch_fn=fetch_vix):
    """LINE「VIX」：現在的數字與區間"""
    q = fetch_fn()
    z = raw_zone(q["price"])
    return (f"📈 VIX 恐慌指數：{ZONE_NAME[z]}\n{fmt_value(q)}\n{MEANING[z]}\n"
            "區間：< 20 平靜；20～30 注意（推一次）；30 以上緊急（每天推）")


# =============================================================================
# 離線自我測試：python vix_alert.py --selftest
# =============================================================================
def selftest():
    import sqlite3
    from dip_alert import _NoClose
    conn = sqlite3.connect(":memory:")
    globals()["open_store"] = lambda: Store(nn.QuarterCache(_NoClose(conn), placeholder="?"))
    T = datetime.datetime

    assert [raw_zone(v) for v in (12, 20, 29.9, 30, 39, 40)] == [0, 1, 1, 2, 2, 3]
    assert next_zone(1, 19.5) == 1 and next_zone(1, 18.9) == 0
    assert next_zone(2, 29.5) == 2 and next_zone(2, 28.5) == 1 and next_zone(3, 15) == 0
    assert next_zone(0, 31) == 2

    pushed = []
    def step(v, day=1, hour=8, **kw):
        out = run_check(push_fn=pushed.append, now=T(2026, 12, day, hour),
                        fetch_fn=lambda: {"price": v, "prev": 15.0, "time": "12/01 05:00"}, **kw)
        return out

    assert "不會推播" in step(15, dry=True) and not pushed                       # 試跑不推、不留紀錄
    assert "沒有變化" in step(15) and not pushed                              # 第一次、平靜：不推
    step(22); assert len(pushed) == 1 and "20～30" in pushed[-1]
    step(25, hour=9); step(19.5, hour=10); step(21, hour=11); assert len(pushed) == 1   # 同區、19.5 沒跌破 19
    step(31, hour=12); assert len(pushed) == 2 and "突破 30" in pushed[-1]
    step(33, hour=13); assert len(pushed) == 2                                # 緊急區同一天不重複
    step(33, day=2); assert len(pushed) == 3 and "還在緊急區" in pushed[-1]    # 隔天再推一次
    step(42, day=2, hour=9); assert len(pushed) == 4 and "突破 40" in pushed[-1]
    step(39.5, day=2, hour=10); assert len(pushed) == 4                       # 39.5 沒跌破 39
    step(36, day=2, hour=11); assert len(pushed) == 5 and "降回30～40" in pushed[-1]
    step(25, day=3); assert len(pushed) == 6 and "降回20～30" in pushed[-1]
    step(18, day=3, hour=9); assert len(pushed) == 7 and "恢復平靜" in pushed[-1]
    step(18, day=4); assert len(pushed) == 7
    assert "試跑" in step(35, day=5, dry=True) and len(pushed) == 7
    step(18, day=5, hour=9); assert len(pushed) == 7                          # 試跑沒有改到區間
    print("✅ vix_alert selftest 通過")


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        selftest()
    else:
        print(now_report())
