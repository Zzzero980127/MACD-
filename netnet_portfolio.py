"""
撿煙頭持股追蹤與每日 LINE 提醒 (待辦第 3 項)
=============================================
跟 MACD 的 sim_portfolio.py 完全獨立，只用自己的兩張表：netnet_positions、netnet_kv。

兩份持股 (book)：
    sim  = 模擬倉：程式照規則自動「紙上」買賣，算績效對照 0050
    real = 使用者實際買的：用 LINE 登記「煙頭買 4432 15.8」「煙頭賣 4432」，程式只提醒、不會自己賣

每天收盤後 (cron-job.org 打 /netnet-check，建議台灣時間 17:00 以後) 做的事：
    1. 逐檔檢查持股，該賣的列出來 (規則見 net_net.py 開頭的賣出參數)
         到價：股價 ≥ 每股 NCAV (原本的、未打折)       → 模擬倉當天收盤賣
         時間停損：持有滿 2 年                           → 模擬倉當天收盤賣
         基本面停損：全額交割、財報逾期、每股 NCAV 比買進時縮水 > 20%、
                     董監質押 ≥ 30%、現金流近 3 年 2 年為負 → 模擬倉隔天收盤賣
    2. 快到價預告：P/NCAV ≥ 0.9 (每檔只預告一次)
    3. 交易狀態異常：處置股、暫停交易、全額交割
    4. 換股日 (財報期限後第一個交易日)：推可撿名單，模擬倉買進還沒有的 (每檔總資金 1/30)
    5. 週五：週報 (模擬倉對照 0050、實際持股報酬)
    每個交易日都推一則 (沒事也推)；休市日不推

已知簡化：模擬倉與 0050 對照都只算股價、沒算股息；買賣都用當天收盤價、不算手續費與稅
"""

import json
import re
import datetime

import net_net as nn
import backtest_netnet as bt

SIM_CAPITAL = 1_000_000          # 模擬倉起始虛擬資金
NEAR_SELL_P_NCAV = 0.90          # 快到價預告門檻
BENCHMARK = "0050"
LINE_MAX_CHARS = 4800            # LINE 單則上限 5000 字


def tw_today():
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).date()


# =============================================================================
# 資料庫
# =============================================================================
class Store:
    """沿用 net_net.QuarterCache 的連線 (Postgres；測試用 SQLite)"""

    def __init__(self, qc):
        self.qc = qc
        qc._exec("""CREATE TABLE IF NOT EXISTS netnet_positions (
                        book TEXT NOT NULL, code TEXT NOT NULL, buy_date TEXT NOT NULL,
                        name TEXT, buy_price DOUBLE PRECISION, shares DOUBLE PRECISION, ncav_at_buy DOUBLE PRECISION,
                        status TEXT NOT NULL, sell_date TEXT, sell_price DOUBLE PRECISION, sell_reason TEXT,
                        pending_reason TEXT, warned_near INTEGER NOT NULL,
                        PRIMARY KEY (book, code, buy_date))""")
        qc._exec("CREATE TABLE IF NOT EXISTS netnet_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL)")

    COLS = ["book", "code", "buy_date", "name", "buy_price", "shares", "ncav_at_buy",
            "status", "sell_date", "sell_price", "sell_reason", "pending_reason", "warned_near"]

    def positions(self, book=None, status="open"):
        sql = f"SELECT {', '.join(self.COLS)} FROM netnet_positions WHERE status = %s"
        args = [status]
        if book:
            sql += " AND book = %s"
            args.append(book)
        rows = self.qc._exec(sql + " ORDER BY book, buy_date, code", tuple(args), fetch=True)
        return [dict(zip(self.COLS, r)) for r in rows]

    def add(self, book, code, name, buy_date, buy_price, shares=None, ncav_at_buy=None):
        self.qc._exec("""INSERT INTO netnet_positions (book, code, buy_date, name, buy_price, shares, ncav_at_buy,
                                                       status, warned_near)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, 'open', 0)""",
                      (book, code, str(buy_date), name, buy_price, shares, ncav_at_buy))

    def update(self, p, **fields):
        sets = ", ".join(f"{k} = %s" for k in fields)
        self.qc._exec(f"UPDATE netnet_positions SET {sets} WHERE book = %s AND code = %s AND buy_date = %s",
                      tuple(fields.values()) + (p["book"], p["code"], p["buy_date"]))
        p.update(fields)

    def close(self, p, day, price, reason):
        self.update(p, status="closed", sell_date=str(day), sell_price=price, sell_reason=reason, pending_reason=None)

    def kv_get(self, k, default=None):
        rows = self.qc._exec("SELECT v FROM netnet_kv WHERE k = %s", (k,), fetch=True)
        return json.loads(rows[0][0]) if rows else default

    def kv_set(self, k, v):
        self.qc._exec("""INSERT INTO netnet_kv (k, v) VALUES (%s, %s)
                         ON CONFLICT (k) DO UPDATE SET v = excluded.v""", (k, json.dumps(v, ensure_ascii=False)))


def open_store():
    qc = nn.open_cache()
    return Store(qc) if qc else None


# =============================================================================
# 市場資料 (當天)
# =============================================================================
class Market:
    """一天的市場資料；測試時直接塞假資料"""

    def __init__(self, today):
        self.today = today
        self.prices = {}        # 代號 → 今天收盤 (沒成交不在裡面)
        self.ncav = {}          # 代號 → {"ncav_ps", "period", "name"}
        self.need = (0, 0)      # 到今天一定要交的財報季
        self.latest = (0, 0)    # 全市場最新財報季
        self.pledge = {}
        self.fin = {}           # 代號 → FinMind 明細 (ocf)
        self.full = set()       # 全額交割
        self.disposal = {}      # 代號 → 處置期間
        self.suspended = set()  # 暫停交易
        self.picks = []         # 今天的可撿 [{code, name, close, ncav_ps, adj_p_ncav}]
        self.rebalance = None   # 換股日就是財報季字串 (例如 '115Q3')，不是就 None
        self.warnings = []

    def last_price(self, code):
        """今天沒成交就往前找；回傳 (價格, 日期)"""
        if code in self.prices:
            return self.prices[code], self.today
        return bt.last_close(code, self.today)


def _status_lists(m):
    H = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}

    def get(url):
        try:
            return nn.requests.get(url, headers=H, timeout=30).json()
        except Exception as e:
            m.warnings.append(f"交易狀態資料抓不到：{url.rsplit('/', 1)[-1]} ({str(e)[:40]})")
            return []

    for r in get("https://openapi.twse.com.tw/v1/exchangeReport/TWT85U"):
        m.full.add(str(r.get("Code", "")).strip())
    for r in get("https://www.tpex.org.tw/openapi/v1/tpex_cmode"):
        c = str(r.get("SecuritiesCompanyCode", "")).strip()
        if "Y" in str(r.get("AlteredTrading", "")).replace("Ｙ", "Y"):
            m.full.add(c)
        if "Y" in str(r.get("SuspensionOfTrading", "")).replace("Ｙ", "Y"):
            m.suspended.add(c)
    for r in get("https://openapi.twse.com.tw/v1/exchangeReport/TWTAWU"):
        resume = str(r.get("TradingResumptionDate", "")).strip()
        if not resume or _roc_date(resume) is None or _roc_date(resume) > m.today:
            m.suspended.add(str(r.get("Code", "")).strip())
    for r in get("https://openapi.twse.com.tw/v1/announcement/punish"):
        m.disposal[str(r.get("Code", "")).strip()] = str(r.get("DispositionPeriod", "")).strip()
    for r in get("https://www.tpex.org.tw/openapi/v1/tpex_disposal_information"):
        m.disposal[str(r.get("SecuritiesCompanyCode", "")).strip()] = str(r.get("DispositionPeriod", "")).strip()


def _roc_date(s):
    try:
        s = re.sub(r"\D", "", s)
        return datetime.date(int(s[:-4]) + 1911, int(s[-4:-2]), int(s[-2:]))
    except Exception:
        return None


def rebalance_period(today):
    """today 是某季財報期限後第一個交易日就回傳那季 (例如 '115Q3')"""
    y = today.year - 1911
    for ry, q in ((y, 1), (y, 2), (y, 3), (y - 1, 4)):
        dl = nn.report_deadline(ry, q)
        if dl < today <= dl + datetime.timedelta(days=10) and bt.trading_day(dl + datetime.timedelta(days=1), +1) == today:
            return f"{ry}Q{q}"
    return None


def build_market(today, cache, holding_codes):
    """抓當天的資料。今天不是交易日 (或收盤資料還沒出來) 回傳 None"""
    twse = bt.twse_prices(today)
    if not twse:
        return None
    m = Market(today)
    tpex = bt.tpex_prices(today)
    for r in twse + tpex:
        p = nn.to_num(r["ClosingPrice"])
        if p:
            m.prices[r["Code"].strip()] = p

    raw = nn.fetch_all(["bs_L", "bs_O", "info_L", "info_O"])
    raw["px_L"], raw["px_O"] = twse, tpex
    bs, px, ind = nn.load_balance_sheets(raw), nn.load_prices(raw), nn.load_industry(raw)
    for _, r in bs.iterrows():
        if r["capital"] and r["capital"] > 0 and r["current_assets"] is not None and r["total_liab"] is not None:
            m.ncav[r["code"]] = {"ncav_ps": (r["current_assets"] - r["total_liab"] - r["nci"]) / (r["capital"] / nn.PAR_VALUE),
                                 "period": r["period"], "name": r["name"]}
    m.need = nn.required_period(today)
    m.latest = max(bs["period"].map(nn.period_key)) if len(bs) else (0, 0)

    m.pledge, loader = nn.load_quarter_data(bs, cache)
    out, _ = nn.screen(bs, px, ind, m.pledge, loader, today=today)
    m.warnings += nn.SCREEN_WARNINGS + nn.finmind_warnings()
    m.picks = out[out["tier"] == "可撿"].head(nn.MAX_POSITIONS)[["code", "name", "close", "ncav_ps", "adj_p_ncav"]] \
        .to_dict("records")
    hold = {c: nn.period_to_date(m.ncav[c]["period"]) for c in holding_codes if c in m.ncav}
    if hold:
        m.fin, _ = loader(hold)
    _status_lists(m)
    m.rebalance = rebalance_period(today)
    return m


# =============================================================================
# 判斷 (純邏輯，不連網)
# =============================================================================
def check_position(p, m):
    """回傳 {price, price_day, p_ncav, ret, now: [立刻賣的原因], later: [隔天賣的原因], info: [提醒], near: bool}"""
    r = {"now": [], "later": [], "info": [], "near": False}
    price, pday = m.last_price(p["code"])
    r["price"], r["price_day"] = price, pday
    r["ret"] = (price / p["buy_price"] - 1) * 100 if price and p["buy_price"] else None
    n = m.ncav.get(p["code"])
    r["p_ncav"] = price / n["ncav_ps"] if price and n and n["ncav_ps"] > 0 else None

    # 到價、時間停損 → 立刻賣
    if r["p_ncav"] is not None and r["p_ncav"] >= nn.SELL_P_NCAV:
        r["now"].append(f"到價 (P/NCAV {r['p_ncav']:.2f})")
    held_days = (m.today - datetime.date.fromisoformat(p["buy_date"])).days
    if held_days >= nn.HOLD_MAX_YEARS * 365:
        r["now"].append(f"持有滿 {nn.HOLD_MAX_YEARS} 年 (時間停損)")

    # 基本面停損 → 隔天賣
    if p["code"] in m.full:
        r["later"].append("變成全額交割股")
    if not n:
        r["later"].append("找不到最新財報")
    else:
        k = nn.period_key(n["period"])
        if m.latest >= m.need and k < m.need:
            r["later"].append(f"財報逾期 (還停在 {n['period']})")
        if n["ncav_ps"] <= 0:
            r["later"].append("每股 NCAV 已經變負的")
        elif p.get("ncav_at_buy") and n["ncav_ps"] < p["ncav_at_buy"] * (1 - nn.NCAV_DROP_STOP_PCT / 100):
            r["later"].append(f"每股 NCAV 縮水 {(1 - n['ncav_ps'] / p['ncav_at_buy']) * 100:.0f}% "
                              f"({p['ncav_at_buy']:.1f}→{n['ncav_ps']:.1f})")
    pl = m.pledge.get(p["code"])
    if pl is not None and pl >= nn.PLEDGE_MAX_PCT:
        r["later"].append(f"董監質押 {pl:.0f}%")
    f = m.fin.get(p["code"])
    if f and len(f["ocf"]) >= 2 and sum(v < 0 for v in f["ocf"].values()) > nn.OCF_MAX_NEG_YEARS:
        r["later"].append(f"營業現金流近 {nn.OCF_YEARS} 年有 {nn.OCF_MAX_NEG_YEARS + 1} 年以上為負")

    # 交易狀態提醒
    if p["code"] in m.disposal:
        r["info"].append(f"處置股 ({m.disposal[p['code']]})")
    if p["code"] in m.suspended:
        r["info"].append("暫停交易")
    if pday and pday != m.today:
        r["info"].append(f"今天沒成交，價格是 {pday:%m/%d} 的")

    if not r["now"] and r["p_ncav"] is not None and r["p_ncav"] >= NEAR_SELL_P_NCAV and not p.get("warned_near"):
        r["near"] = True
    return r


def process_day(store, m):
    """跑一天：更新模擬倉、組 LINE 訊息。回傳訊息文字"""
    today = m.today
    lines = [f"🚬 撿煙頭每日檢查 {today:%Y-%m-%d}"]
    sells, near, odd, sim_done = [], [], [], []

    acct = store.kv_get("sim_account")
    first_day = acct is None
    if first_day:
        acct = {"cash": SIM_CAPITAL, "start": str(today), "bench_start": m.prices.get(BENCHMARK)}
        store.kv_set("sim_account", acct)

    for p in store.positions():
        if p["ncav_at_buy"] is None and p["code"] in m.ncav:      # LINE 登記時還沒算的，第一次檢查補上
            store.update(p, ncav_at_buy=m.ncav[p["code"]]["ncav_ps"])
        if not p["name"] and p["code"] in m.ncav:
            store.update(p, name=m.ncav[p["code"]]["name"])
        r = check_position(p, m)
        tag = "模擬" if p["book"] == "sim" else "實際"
        label = f"{p['code']} {p['name'] or ''}".strip()
        price_s = f"{r['price']:.2f}" if r["price"] else "-"
        ret_s = f"{r['ret']:+.1f}%" if r["ret"] is not None else ""

        if p["book"] == "sim":
            reasons = r["now"] + ([p["pending_reason"]] if p["pending_reason"] else [])
            traded = p["code"] in m.prices
            if reasons and traded:
                acct["cash"] += m.prices[p["code"]] * p["shares"]
                store.close(p, today, m.prices[p["code"]], "；".join(reasons))
                sim_done.append(f"賣 {label} @{m.prices[p['code']]:.2f} ({ret_s})：{'；'.join(reasons)}")
            elif r["later"] and not p["pending_reason"]:
                store.update(p, pending_reason="；".join(r["later"]))
                sim_done.append(f"{label} 明天收盤賣：{'；'.join(r['later'])}")
            elif reasons:
                sim_done.append(f"{label} 該賣但今天沒成交，明天再賣")
        else:
            if r["now"] or r["later"]:
                when = "今天" if r["now"] else "明天"
                sells.append(f"[{tag}] {label} {price_s} {ret_s}\n   → 建議{when}賣出：{'；'.join(r['now'] + r['later'])}")
        if r["near"] and p["status"] == "open":
            near.append(f"[{tag}] {label} {price_s}，P/NCAV {r['p_ncav']:.2f} (到 1 就賣，每股 NCAV {r['price'] / r['p_ncav']:.2f})")
            store.update(p, warned_near=1)
        if r["info"] and p["status"] == "open":
            odd.append(f"[{tag}] {label}：{'；'.join(r['info'])}")

    # 換股日或模擬倉第一天：照可撿名單買進
    bought = []
    if m.rebalance or first_day:
        held = {p["code"] for p in store.positions("sim")}
        equity, _ = sim_equity_from(acct, store, m)
        size = equity / nn.MAX_POSITIONS
        for pk in m.picks:
            if pk["code"] in held or pk["code"] not in m.prices:
                continue
            if acct["cash"] < size:
                bought.append(f"{pk['code']} {pk['name']}：現金不夠 1/{nn.MAX_POSITIONS}，沒買")
                continue
            price = m.prices[pk["code"]]
            store.add("sim", pk["code"], pk["name"], today, price, size / price, pk["ncav_ps"])
            acct["cash"] -= size
            bought.append(f"買 {pk['code']} {pk['name']} @{price:.2f} (每股 NCAV {pk['ncav_ps']:.2f})")
    store.kv_set("sim_account", acct)

    # ---- 組訊息 ----
    if sells:
        lines += ["", "🔴 你的持股該賣："] + sells
    if sim_done:
        lines += ["", "🤖 模擬倉："] + sim_done
    if near:
        lines += ["", "🟡 快到價："] + near
    if odd:
        lines += ["", "⚠️ 交易狀態："] + odd
    if m.rebalance or first_day:
        title = f"🛒 換股日 ({m.rebalance} 財報)" if m.rebalance else "🛒 模擬倉開始建倉"
        lines += ["", f"{title}：可撿 {len(m.picks)} 檔，每檔總資金 1/{nn.MAX_POSITIONS}"]
        lines += [f"{pk['code']} {pk['name']} {pk['close']:.2f} (打折後 P/NCAV {pk['adj_p_ncav']:.2f})" for pk in m.picks] \
            or ["沒有符合條件的，全部留現金"]
        if bought:
            lines += ["模擬倉：" + "；".join(bought)]
    if not (sells or sim_done or near or odd or m.rebalance or first_day):
        n_real, n_sim = len(store.positions("real")), len(store.positions("sim"))
        lines += ["", f"✅ 今日無需賣出 (實際持股 {n_real} 檔、模擬倉 {n_sim} 檔都還沒到賣出條件)"]
    if today.weekday() == 4:
        lines += ["", weekly_report(store, m, acct)]
    if m.warnings:
        lines += ["", "ℹ️ " + "\n".join(m.warnings[:3])]
    msg = "\n".join(lines)
    return msg if len(msg) <= LINE_MAX_CHARS else msg[:LINE_MAX_CHARS - 20] + "\n…(太長截斷，請看網頁)"


def sim_equity_from(acct, store, m):
    value = sum((m.last_price(p["code"])[0] or p["buy_price"]) * p["shares"] for p in store.positions("sim"))
    return acct["cash"] + value, value


def weekly_report(store, m, acct):
    equity, value = sim_equity_from(acct, store, m)
    sim_ret = (equity / SIM_CAPITAL - 1) * 100
    b0, b1 = acct.get("bench_start"), m.prices.get(BENCHMARK)
    bench = f"{(b1 / b0 - 1) * 100:+.1f}%" if b0 and b1 else "-"
    out = [f"📊 週報 (模擬倉自 {acct['start']} 起，未含股息)",
           f"模擬倉 {sim_ret:+.1f}% ｜ 同期 {BENCHMARK} {bench}",
           f"持股 {len(store.positions('sim'))} 檔，現金占 {acct['cash'] / equity * 100:.0f}%"]
    real = store.positions("real")
    if real:
        rets = []
        for p in real:
            price = m.last_price(p["code"])[0]
            if price:
                rets.append((price / p["buy_price"] - 1) * 100)
                out.append(f"  實際 {p['code']} {p['name'] or ''} {(price / p['buy_price'] - 1) * 100:+.1f}%")
        if rets:
            out.append(f"實際持股平均 {sum(rets) / len(rets):+.1f}%")
    return "\n".join(out)


# =============================================================================
# 對外：每日檢查、LINE 指令
# =============================================================================
def run_daily(push_fn=None, today=None, force=False, dry=False):
    """cron 呼叫。push_fn = 推播函式 (例如 LINE broadcast)。
    dry=True：試跑，照常算出訊息，但不推播、資料庫的變動最後全部取消 (模擬倉不會真的買賣、不會記成今天已檢查)"""
    today = today or tw_today()
    store = open_store()
    if not store:
        msg = "🚬 撿煙頭每日檢查失敗：資料庫連不上，持股紀錄讀不到"
        if push_fn and not dry:
            push_fn(msg)
        return msg
    if dry:
        store.qc.dry, push_fn, force = True, None, True
    try:
        if not force and store.kv_get("last_run") == str(today):
            return f"{today} 已經檢查過 (加 force=1 可重跑，但會重複推播)"
        m = build_market(today, store.qc, [p["code"] for p in store.positions()])
        if m is None:
            return f"{today} 休市或收盤資料還沒出來，沒有推播"
        msg = process_day(store, m)
        store.kv_set("last_run", str(today))
        if push_fn:
            push_fn(msg)
        return ("【試跑，資料庫沒有變動、沒有推播】\n" if dry else "") + msg
    finally:
        if dry:
            store.qc.conn.rollback()
        store.qc.conn.close()


_BUY = re.compile(r"^煙頭買\s*([0-9A-Z]{4,6})\s+([\d.]+)(?:\s+(\d+))?$")
_SELL = re.compile(r"^煙頭賣\s*([0-9A-Z]{4,6})(?:\s+([\d.]+))?$")
LINE_HELP = ("🚬 撿煙頭持股指令：\n"
             "煙頭買 代號 價格 [股數]　例：煙頭買 4432 15.8 2000\n"
             "煙頭賣 代號 [價格]　例：煙頭賣 4432 26.9\n"
             "煙頭持股：看實際持股與模擬倉")


def handle_line_command(text, names=None):
    """LINE 訊息是撿煙頭持股指令就回傳回覆文字，不是就回傳 None"""
    text = text.strip()
    if not text.startswith(("煙頭買", "煙頭賣", "煙頭持股")):
        return None
    store = open_store()
    if not store:
        return "⚠️ 資料庫連不上，沒辦法登記"
    try:
        return _line_command(store, text, names or {})
    finally:
        store.qc.conn.close()


def _line_command(store, text, names):
    today = tw_today()
    if text.startswith("煙頭持股"):
        out = []
        for book, title in (("real", "📒 實際持股"), ("sim", "🤖 模擬倉")):
            ps = store.positions(book)
            out.append(f"{title} {len(ps)} 檔")
            out += [f"  {p['code']} {p['name'] or ''} {p['buy_date']} 買 {p['buy_price']:.2f}"
                    + (f" ×{p['shares']:.0f}股" if book == "real" and p["shares"] else "")
                    + (f"｜待賣：{p['pending_reason']}" if p["pending_reason"] else "") for p in ps]
        return "\n".join(out)
    hit = _BUY.match(text)
    if hit:
        code, price, shares = hit.group(1), float(hit.group(2)), hit.group(3)
        if any(p["code"] == code for p in store.positions("real")):
            return f"⚠️ {code} 已經在實際持股裡，要加碼請先「煙頭賣 {code}」再重新登記"
        store.add("real", code, names.get(code), today, price, float(shares) if shares else None)
        return (f"✅ 已登記實際持股：{code} {names.get(code, '')} {price} 元" + (f" ×{shares} 股" if shares else "")
                + "\n今天收盤後的每日檢查會補上買進時的每股 NCAV，之後到賣出條件會在 LINE 提醒你")
    hit = _SELL.match(text)
    if hit:
        code, price = hit.group(1), hit.group(2)
        ps = [p for p in store.positions("real") if p["code"] == code]
        if not ps:
            return f"⚠️ 實際持股裡沒有 {code}"
        p = ps[0]
        sp = float(price) if price else None
        store.close(p, today, sp, "使用者登記賣出")
        ret = f"，報酬 {(sp / p['buy_price'] - 1) * 100:+.1f}%" if sp else ""
        return f"✅ 已登記賣出 {code} {p['name'] or ''}{ret}"
    return LINE_HELP


# =============================================================================
# 離線自我測試
# =============================================================================
def selftest():
    import sqlite3
    D = datetime.date
    store = Store(nn.QuarterCache(sqlite3.connect(":memory:"), placeholder="?"))

    def market(day, prices, ncav, **kw):
        m = Market(day)
        m.prices, m.need, m.latest = prices, (115, 3), (115, 3)
        m.ncav = {c: {"ncav_ps": v, "period": "115Q3", "name": f"股{c}"} for c, v in ncav.items()}
        m.last_price = lambda c: (m.prices[c], day) if c in m.prices else (None, None)
        for k, v in kw.items():
            setattr(m, k, v)
        return m

    pick = lambda c, close, nc: {"code": c, "name": f"股{c}", "close": close, "ncav_ps": nc, "adj_p_ncav": close / nc}
    # 第一天：模擬倉建倉，買 A、B
    m = market(D(2026, 12, 3), {"1111": 10.0, "2222": 20.0, BENCHMARK: 100.0}, {"1111": 20.0, "2222": 40.0},
               picks=[pick("1111", 10.0, 20.0), pick("2222", 20.0, 40.0)])
    msg = process_day(store, m)
    assert "模擬倉開始建倉" in msg and len(store.positions("sim")) == 2, msg
    assert abs(store.positions("sim")[0]["shares"] * 10.0 - SIM_CAPITAL / 30) < 1e-6
    # 使用者登記實際買 A
    assert "已登記" in _line_command(store, "煙頭買 1111 10.5 1000", {"1111": "股1111"})
    assert "已經在實際持股" in _line_command(store, "煙頭買 1111 11", {})
    # 第二天：沒事也要推
    m = market(D(2026, 12, 4), {"1111": 11.0, "2222": 21.0, BENCHMARK: 101.0}, {"1111": 20.0, "2222": 40.0})
    msg = process_day(store, m)
    assert "今日無需賣出" in msg and "週報" in msg, msg          # 12/4 是週五
    # 第三天：A 漲到 18.5 (P/NCAV 0.925) → 快到價；B 質押 40% → 模擬倉明天賣、實際沒持有
    m = market(D(2026, 12, 7), {"1111": 18.5, "2222": 21.0, BENCHMARK: 99.0}, {"1111": 20.0, "2222": 40.0},
               pledge={"2222": 40.0}, disposal={"1111": "115/12/08～115/12/14"})
    msg = process_day(store, m)
    assert "快到價" in msg and msg.count("1111 股1111") >= 2 and "2222 股2222 明天收盤賣" in msg and "處置股" in msg, msg
    # 第四天：A 到價 20.5 → 實際提醒今天賣、模擬倉賣；B 執行隔天賣；快到價不重複
    m = market(D(2026, 12, 8), {"1111": 20.5, "2222": 22.0, BENCHMARK: 99.0}, {"1111": 20.0, "2222": 40.0}, pledge={"2222": 40.0})
    msg = process_day(store, m)
    assert "建議今天賣出：到價" in msg and "賣 1111 股1111 @20.50" in msg and "賣 2222 股2222 @22.00" in msg, msg
    assert "快到價" not in msg and not store.positions("sim"), msg
    acct = store.kv_get("sim_account")
    assert abs(acct["cash"] - (SIM_CAPITAL / 30 * (2.05 + 1.1) + SIM_CAPITAL * 28 / 30)) < 1e-3, acct
    # NCAV 縮水 25% → 基本面停損；財報逾期
    store.add("sim", "3333", "股3333", "2026-12-08", 10.0, 100.0, 40.0)
    m = market(D(2026, 12, 9), {"3333": 10.0}, {"3333": 30.0})
    assert "縮水 25%" in process_day(store, m)
    m = market(D(2026, 12, 10), {"3333": 10.0}, {"3333": 40.0}, need=(115, 4), latest=(115, 4))
    r = check_position(store.positions("sim")[0], m)
    assert any("財報逾期" in x for x in r["later"]), r
    # 持有滿 2 年
    r = check_position(store.positions("sim")[0], market(D(2028, 12, 8), {"3333": 10.0}, {"3333": 40.0}))
    assert any("2 年" in x for x in r["now"]), r
    # 實際賣出登記
    assert "報酬 +95.2%" in _line_command(store, "煙頭賣 1111 20.5", {})
    assert "實際持股 0 檔" in _line_command(store, "煙頭持股", {})
    assert _line_command(store, "煙頭買錯誤格式", {}) == LINE_HELP
    assert handle_line_command("你好") is None
    # 換股日判斷
    assert rebalance_period(D(2026, 11, 16)) == "115Q3"     # 11/14 是週六 → 11/16 週一
    assert rebalance_period(D(2026, 11, 17)) is None
    print("✅ netnet_portfolio selftest 通過")


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        selftest()
    else:
        print(run_daily(push_fn=None, force="--force" in sys.argv))
