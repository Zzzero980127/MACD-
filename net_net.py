"""
撿煙頭 (Graham net-net) 選股 — 初版
=====================================
跟 MACD 策略完全獨立，只做「全市場篩選 → 輸出名單」，不下單、不寫資料庫。

邏輯：
    淨流動資產 (NCAV) = 流動資產 − 負債總額 (全部負債，不只流動負債)
    每股 NCAV       = NCAV ÷ 股數
    P/NCAV          = 股價 ÷ 每股 NCAV
    打折後 P/NCAV ≤ 0.67 → 「可撿」(葛拉漢標準；打折 = 應收算 75%、存貨算 50%)
    P/NCAV ≤ 1.00        → 「觀察」(還不夠便宜，先放觀察名單)
    地雷排除：董監質押 ≥ 30%、營業現金流近 3 年有 2 年以上為負
    (存貨跌價損失只寫在財報附註，程式還沒檢查)

資料來源 (都是一次抓全市場的公開 API，不需要 token，不會被 FinMind 每小時次數卡住)：
    上市資產負債表  TWSE OpenAPI  t187ap07_L_ci  (一般業；金融保險業在別的表，等於自動排除)
    上櫃資產負債表  TPEx OpenAPI  mopsfin_t187ap07_O_ci
    上市/上櫃收盤價 TWSE STOCK_DAY_ALL / TPEx 上櫃收盤行情
    上市/上櫃基本資料 (產業別) t187ap03_L / mopsfin_t187ap03_O
    上市/上櫃董監事持股餘額明細 (算質押比) t187ap11_L / mopsfin_t187ap11_O
    應收、存貨明細與現金流量表：FinMind (一檔一檔查，只查進觀察門檻的約 30 多檔；
                               有 FINMIND_API_TOKEN 就帶上，和 MACD 共用每小時額度)

單位處理：股數 = 股本 ÷ 面額 10 元。流動資產、負債、股本在同一張表、同一個單位，
          所以「每股 NCAV」算出來單位會互相抵銷，不管 API 給的是元還是仟元都正確。
          (少數面額不是 10 元的公司會算錯，這類多是 KY 股，已經預設排除)

用法：
    python net_net.py                 # 篩選並輸出 net_net_list.csv
    python net_net.py --debug-fields  # API 欄位名稱對不上時，印出實際欄位方便修正
    python net_net.py --selftest      # 不連網，用假資料驗證計算邏輯
"""

import os
import sys
import json
import time
import datetime
from concurrent.futures import ThreadPoolExecutor
import requests
import pandas as pd

# =============================================================================
# 🔧 參數 (集中在這裡，方便調整)
# =============================================================================
BUY_MAX_P_NCAV = 0.67        # 可撿門檻：股價 ≤ 每股 NCAV × 0.67
WATCH_MAX_P_NCAV = 1.00      # 觀察門檻
MAX_POSITIONS = 30           # 最多持有幾檔 (上限，不是目標；符合條件的少就少買，不硬湊)
MIN_POSITIONS_WARN = 5       # 可撿少於這個數字時提醒：分散不足，寧可留現金
# 資金：每檔固定 1/MAX_POSITIONS (2026-12 使用者確認)，不管可撿幾檔；一檔出事最多虧 1/30

# --- 賣出規則 (2026-12 使用者確認；等待辦第 3 項模擬倉有持股紀錄後才會實際執行，目前只顯示在網頁) ---
SELL_P_NCAV = 1.00           # 到價：股價 ≥ 每股 NCAV (原本的，未打折) 就賣，每天檢查
HOLD_MAX_YEARS = 2           # 時間停損：持有滿 2 年還沒到價就賣 (葛拉漢原始設定)
NCAV_DROP_STOP_PCT = 20      # 基本面停損：每股 NCAV 比買進時縮水超過 20% 就賣 (另外：全額交割、財報逾期、踩地雷也賣)
PAR_VALUE = 10.0             # 台股面額

EXCLUDE_KY = True            # 排除 KY 股 (海外註冊，資產難查證、面額常不是 10 元)
EXCLUDE_INDUSTRY_CODES = {   # 依證交所產業代碼排除
    "14": "建材營造",         # 存貨是土地與房屋，會被算進流動資產，容易出現假便宜
    "17": "金融保險",         # 保險起見 (金融業本來就不在一般業的表裡)
    "22": "生技醫療",         # 帳上多是募資來的現金，研發失敗股價直接崩，現金也會被燒光
}
# 名稱後面帶「*」= 面額不是 10 元 (例如長華*)，用股本 ÷ 10 算股數會錯好幾倍，先排除
EXCLUDE_NON_10_PAR = True
EXCLUDE_NAME_KEYWORDS = ["-創"]  # 創新板，資訊揭露與流動性不同，先排除
MIN_AVG_LOTS = 0             # 當天成交量至少幾張 (0 = 不過濾，只在報表顯示)；單日量雜訊大，先觀察再決定

# --- 地雷排除 (2026-12 新增，門檻使用者確認過) ---
PLEDGE_MAX_PCT = 30.0        # 董監質押比 ≥ 30% 排除：大股東缺錢，股價一跌可能被斷頭賣壓；其餘在表格顯示質押比
OCF_YEARS = 3                # 看最近幾個完整年度的營業現金流
OCF_MAX_NEG_YEARS = 1        # 其中負的年數超過這個就排除 (3 年有 2 年以上為負 = 本業常在燒錢)
# 葛拉漢打折法：只用來判斷「可撿」，「觀察」仍用原本的 NCAV
#   打折後流動資產 = 流動資產 − 應收 × (1 − 0.75) − 存貨 × (1 − 0.5)
#   應收帳款 (含應收票據) 收不回來的風險 → 算 75%；存貨變賣常要賤價 → 算 50%
AR_KEEP = 0.75
INV_KEEP = 0.50
# --- 財報新舊 (2026-12 新增，使用者確認過) ---
# 各季財報法定公布期限 (月, 日)；Q4 年報在隔年
REPORT_DEADLINES = {1: (5, 15), 2: (8, 14), 3: (11, 14), 4: (3, 31)}
# 過了期限 (+ 寬限天數) 還沒交新財報 → 直接排除：逾期通常代表公司出問題 (會計師有疑慮、財務不佳)
# 寬限 3 天：證交所 API 在期限後一兩天才更新完，避免最後一天才交的公司被誤殺
OVERDUE_GRACE_DAYS = 3
# 公布期間 (已有公司交新一季、但還沒過期限)：財報比最新一季舊的公司只能放觀察，不列可撿 (新舊財報不能直接比)
FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
FINMIND_WORKERS = 4          # 同時查幾檔；只查進入觀察門檻的股票 (約 30 多檔 × 2 次)，和 MACD 共用每小時額度
# 質押比與 FinMind 明細一季只抓一次，存在 Postgres 的 netnet_cache 表 (撿煙頭專用，不碰 MACD 的表)
# 「一季」= 證交所財報季別 (例如 115Q3)；季別一變就重抓，舊季資料刪掉
CACHE_VERSION = 2            # 存的資料格式或來源改了就 +1，部署後會當成新的一季重抓 (v2：質押改用每月明細)

OUTPUT_CSV = "net_net_list.csv"

TWSE = "https://openapi.twse.com.tw/v1"
TPEX = "https://www.tpex.org.tw/openapi/v1"
URLS = {
    "bs_L":    f"{TWSE}/opendata/t187ap07_L_ci",
    "bs_O":    f"{TPEX}/mopsfin_t187ap07_O_ci",
    "px_L":    f"{TWSE}/exchangeReport/STOCK_DAY_ALL",
    "px_O":    f"{TPEX}/tpex_mainboard_daily_close_quotes",
    "info_L":  f"{TWSE}/opendata/t187ap03_L",
    "info_O":  f"{TPEX}/mopsfin_t187ap03_O",
    # 董監事持股餘額明細 (每月更新，每位董監一行，含設質股數)。
    # 不用 t187ap09「質權設定彙總表」：2026-12 檢查時它停在 8/19 沒更新
    "pledge_L": f"{TWSE}/opendata/t187ap11_L",
    "pledge_O": f"{TPEX}/mopsfin_t187ap11_O",
}
PLEDGE_KEYS = ["pledge_L", "pledge_O"]               # 一季抓一次，不跟每天的財報股價一起抓
DAILY_KEYS = [k for k in URLS if k not in PLEDGE_KEYS]
TPEX_SWAGGER ="https://www.tpex.org.tw/openapi/swagger.json"  # 注意不在 /v1 底下 (/v1/swagger.json 回傳的是網頁)

# API 欄位名稱候選 (中英文 API 命名不一，依序比對，找不到就用 --debug-fields 看實際名稱再補)
F_CODE = ["公司代號", "Code", "SecuritiesCompanyCode", "CompanyCode"]
F_NAME = ["公司名稱", "公司簡稱", "Name", "CompanyName", "CompanyAbbreviation"]
F_CUR_ASSETS = ["流動資產"]
F_TOTAL_LIAB = ["負債總額", "負債總計", "負債合計"]
F_CAPITAL = ["股本"]
F_NCI = ["非控制權益"]
F_YEAR = ["年度"]
F_SEASON = ["季別"]
F_CLOSE = ["ClosingPrice", "Close", "收盤價"]
F_VOLUME = ["TradeVolume", "TradingShares", "成交股數"]
F_INDUSTRY = ["產業別", "SecuritiesIndustryCode", "產業類別"]


# =============================================================================
# 工具函式
# =============================================================================
def pick(row, candidates, exact_first=True):
    """從 dict 取欄位：先完全相符，再找「包含」候選字的欄位 (避開 '非流動資產' 這類)"""
    for c in candidates:
        if c in row:
            return row[c]
    for c in candidates:
        for k in row:
            if c in k and not k.startswith("非") and "_per" not in k:
                return row[k]
    return None


def to_num(v):
    if v is None:
        return None
    s = str(v).replace(",", "").strip()
    if s in ("", "--", "---", "-", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def norm_code(v):
    return str(v).strip() if v is not None else ""


JSON_HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}


def get_json(url, params=None, tries=3, timeout=(10, 90), sleep=time.sleep):
    """抓 JSON，失敗重試 (間隔 2、6 秒)。
    櫃買一包幾十萬 bytes，常傳到一半斷線 (ChunkedEncodingError / IncompleteRead)；
    證交所連續查太快會回「因為安全性考量」的 HTML 網頁 (解析 JSON 失敗)，等幾秒就好"""
    err = None
    for i in range(tries):
        try:
            res = requests.get(url, params=params, timeout=timeout, headers=JSON_HEADERS)
            res.raise_for_status()
            return res.json()
        except Exception as e:
            err = e
            if i < tries - 1:
                sleep(2 * 3 ** i)
    raise err


def fetch_json(url):
    return get_json(url)


# =============================================================================
# 抓資料
# =============================================================================
def load_balance_sheets(raw):
    rows = []
    for market, key in (("上市", "bs_L"), ("上櫃", "bs_O")):
        for r in raw.get(key, []):
            code = norm_code(pick(r, F_CODE))
            if not code:
                continue
            rows.append({
                "code": code,
                "name": str(pick(r, F_NAME) or "").strip(),
                "market": market,
                "period": f"{pick(r, F_YEAR) or ''}Q{pick(r, F_SEASON) or ''}",
                "current_assets": to_num(pick(r, F_CUR_ASSETS)),
                "total_liab": to_num(pick(r, F_TOTAL_LIAB)),
                "capital": to_num(pick(r, F_CAPITAL)),
                "nci": to_num(pick(r, F_NCI)) or 0.0,   # 空白 = 沒有子公司少數股東
            })
    return pd.DataFrame(rows)


def load_prices(raw):
    rows = []
    for key in ("px_L", "px_O"):
        for r in raw.get(key, []):
            code = norm_code(pick(r, F_CODE))
            close = to_num(pick(r, F_CLOSE))
            if code and close:
                vol = to_num(pick(r, F_VOLUME)) or 0
                rows.append({"code": code, "close": close, "lots": vol / 1000})
    return pd.DataFrame(rows).drop_duplicates("code") if rows else pd.DataFrame(columns=["code", "close", "lots"])


def load_industry(raw):
    m = {}
    for key in ("info_L", "info_O"):
        for r in raw.get(key, []):
            code = norm_code(pick(r, F_CODE))
            ind = pick(r, F_INDUSTRY)
            if code and ind is not None:
                m[code] = str(ind).strip().zfill(2)
    return m


def load_pledge(raw):
    """董監質押比 {代號: 百分比} = 董事、監察人的設質股數合計 ÷ 目前持股合計
    (跟證交所 t187ap09 彙總表同一個定義；2026-12 比對：1971 家裡 1598 家差距 < 1 個百分點，其餘是月份不同的真實變動)"""
    agg = {}
    for key in ("pledge_L", "pledge_O"):
        for r in raw.get(key, []):
            title = str(r.get("職稱", ""))
            if "董事" not in title and "監察人" not in title:   # 經理人、大股東不算
                continue
            code = norm_code(pick(r, F_CODE))
            if not code:
                continue
            a = agg.setdefault(code, [0.0, 0.0])
            a[0] += to_num(r.get("設質股數")) or 0
            a[1] += to_num(r.get("目前持股")) or 0
    return {c: round(p / h * 100, 2) if h else 0.0 for c, (p, h) in agg.items()}


def _finmind_token():
    return (os.environ.get("FINMIND_API_TOKEN") or os.environ.get("FINMIND_TOKEN", "")).strip()


def _finmind(dataset, code, start_date):
    token = _finmind_token()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    res = requests.get(FINMIND_URL, params={"dataset": dataset, "data_id": code, "start_date": start_date},
                       headers=headers, timeout=30)
    if res.status_code == 402:
        raise RuntimeError("FinMind 每小時額度用完 (402)" + ("" if token else "，本機沒設 FINMIND_API_TOKEN 用的是較少的匿名額度")
                           + "，約一小時後再試")
    res.raise_for_status()
    j = res.json()
    if j.get("status") != 200:
        raise RuntimeError(f"FinMind {j.get('status')}: {j.get('msg')}")
    return j.get("data", [])


class NoFinData(RuntimeError):
    """FinMind 確定沒有這檔的資料 (不是連線或額度問題)，本季不用再重試"""


def fetch_finmind_one(code, period_date, ocf_before_year=None):
    """單一股票的明細：應收、存貨占流動資產比例，與近幾年全年營業現金流。
    period_date = 對應證交所財報季的日期 (例如 2026-09-30)；FinMind 沒有那季就用最新一季。
    ocf_before_year = 回測用：只看這一年以前的全年現金流 (避免用到買進當下還沒公布的年報)"""
    today = datetime.date.today()
    base_year = int(period_date[:4]) if period_date else today.year
    bs = _finmind("TaiwanStockBalanceSheet", code, f"{base_year - 1}-01-01")
    dates = sorted({r["date"] for r in bs})
    if not dates:
        raise NoFinData("FinMind 沒有資產負債表")
    use = period_date if period_date in dates else dates[-1]
    row = {r["type"]: r["value"] for r in bs if r["date"] == use}
    ca = row.get("CurrentAssets") or 0
    if ca <= 0:
        raise NoFinData("FinMind 流動資產為 0")
    # 應收帳款、應收票據 (含關係人)；不含「其他應收款」
    ar = sum(v or 0 for t, v in row.items()
             if not t.endswith("_per") and ("AccountsReceivable" in t or "BillsReceivable" in t or "NotesReceivable" in t))
    inv = row.get("Inventories") or 0

    # 現金流量表是「當年累計」，12/31 那筆就是全年數字
    cf = _finmind("TaiwanStockCashFlowsStatement", code, f"{(ocf_before_year or today.year) - OCF_YEARS - 1}-01-01")
    ocf = {}
    for t in ("NetCashInflowFromOperatingActivities", "CashFlowsFromOperatingActivities"):
        for r in cf:
            if r["type"] == t and r["date"].endswith("-12-31"):
                y = int(r["date"][:4])
                if ocf_before_year is None or y < ocf_before_year:
                    ocf[y] = r["value"]
    years = sorted(ocf)[-OCF_YEARS:]
    return {"ar_ratio": ar / ca, "inv_ratio": inv / ca, "fin_date": use,
            "ocf": {y: ocf[y] for y in years}}


NODATA_PREFIX = "無資料："


def fetch_finmind_many(codes_periods, ocf_before_year=None):
    """codes_periods: {代號: 財報季日期}。回傳 ({代號: 明細}, {代號: 錯誤訊息})"""
    got, errs = {}, {}

    def one(item):
        code, pdate = item
        try:
            return code, fetch_finmind_one(code, pdate, ocf_before_year), None
        except NoFinData as e:
            return code, None, NODATA_PREFIX + str(e)[:80]
        except Exception as e:
            return code, None, str(e)[:80]

    if not codes_periods:
        return got, errs
    with ThreadPoolExecutor(FINMIND_WORKERS) as ex:
        for code, data, err in ex.map(one, codes_periods.items()):
            if data:
                got[code] = data
            else:
                errs[code] = err
    print(f"✅ FinMind 明細：{len(got)} 檔成功，{len(errs)} 檔失敗", flush=True)
    return got, errs


def period_key(p):
    """'115Q3' → (115, 3)；格式不對回傳 (0, 0)"""
    try:
        y, q = (int(x) for x in str(p).split("Q"))
        return (y, q) if 1 <= q <= 4 else (0, 0)
    except ValueError:
        return (0, 0)


def report_deadline(roc_year, season):
    m, d = REPORT_DEADLINES[season]
    return datetime.date(roc_year + 1911 + (1 if season == 4 else 0), m, d)


def required_period(today=None):
    """到 today 為止「一定要交了」的最新一季 (期限 + 寬限天數已過)，例如 2026-12-03 → (115, 3)"""
    today = today or datetime.date.today()
    y = today.year - 1911
    for ry, q in ((y, 4), (y, 3), (y, 2), (y, 1), (y - 1, 4), (y - 1, 3), (y - 1, 2), (y - 1, 1)):
        if report_deadline(ry, q) + datetime.timedelta(days=OVERDUE_GRACE_DAYS) < today:
            return (ry, q)
    return (y - 2, 4)


def current_period(bs):
    """全市場財報裡最新的季別，例如 '115Q3'"""
    best = None
    for p in bs["period"].dropna().unique():
        try:
            y, q = (int(x) for x in str(p).split("Q"))
        except ValueError:
            continue
        if best is None or (y, q) > best:
            best = (y, q)
    return f"{best[0]}Q{best[1]}" if best else ""


# =============================================================================
# 一季抓一次的快取 (Postgres)
# =============================================================================
class QuarterCache:
    """netnet_cache 表：(季別, 種類, 代號) → JSON。種類 pledge 存全市場質押比 (代號 '*')；fin 存單檔 FinMind 明細"""

    def __init__(self, conn, placeholder="%s"):
        self.conn, self.ph = conn, placeholder
        self.dry = False     # True = 不 commit，最後 rollback (試跑用，資料庫完全不變)
        self._exec("""CREATE TABLE IF NOT EXISTS netnet_cache (
                          period TEXT NOT NULL, kind TEXT NOT NULL, code TEXT NOT NULL,
                          data TEXT NOT NULL, fetched_at TEXT NOT NULL,
                          PRIMARY KEY (period, kind, code))""")

    def _exec(self, sql, args=(), fetch=False):
        cur = self.conn.cursor()
        cur.execute(sql.replace("%s", self.ph), args)
        rows = cur.fetchall() if fetch else None
        cur.close()
        if not self.dry:
            self.conn.commit()
        return rows

    def _put(self, period, kind, code, data):
        now = datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M")
        self._exec("""INSERT INTO netnet_cache (period, kind, code, data, fetched_at) VALUES (%s, %s, %s, %s, %s)
                      ON CONFLICT (period, kind, code) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at""",
                   (period, kind, code, json.dumps(data, ensure_ascii=False), now))

    def drop_other_periods(self, period):
        self._exec("DELETE FROM netnet_cache WHERE period <> %s AND kind <> 'page'", (period,))

    # 最後一次產生的網頁：Render 休眠或重新部署後記憶體會清空，先拿這份舊的顯示
    def get_page(self):
        rows = self._exec("SELECT data FROM netnet_cache WHERE period = '*' AND kind = 'page' AND code = '*'", fetch=True)
        if not rows:
            return None, None
        d = json.loads(rows[0][0])
        return d["html"], d["at"]

    def put_page(self, html, at):
        self._put("*", "page", "*", {"html": html, "at": at})

    def get_pledge(self, period):
        rows = self._exec("SELECT data, fetched_at FROM netnet_cache WHERE period = %s AND kind = 'pledge' AND code = '*'",
                          (period,), fetch=True)
        return (json.loads(rows[0][0]), rows[0][1]) if rows else (None, None)

    def put_pledge(self, period, pledge):
        self._put(period, "pledge", "*", pledge)

    def get_fin(self, period):
        rows = self._exec("SELECT code, data FROM netnet_cache WHERE period = %s AND kind = 'fin'", (period,), fetch=True)
        out = {}
        for code, data in rows:
            d = json.loads(data)
            if "ocf" in d:
                d["ocf"] = {int(y): v for y, v in d["ocf"].items()}   # JSON 的 key 會變字串，轉回年份
            out[code] = d
        return out

    def put_fin(self, period, code, data):
        self._put(period, "fin", code, data)


CACHE_INFO = {}   # 給網頁顯示：本季資料何時抓的、資料庫有沒有連上


def open_cache():
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        return None
    try:
        import psycopg2
        if "sslmode" not in url:
            url += ("&" if "?" in url else "?") + "sslmode=require"
        return QuarterCache(psycopg2.connect(url, connect_timeout=10))
    except Exception as e:
        print(f"⚠️ 撿煙頭快取資料庫連不上：{e}", flush=True)
        CACHE_INFO["db_error"] = str(e)[:80]
        return None


def load_quarter_data(bs, cache):
    """回傳 (質押比 dict, fin_loader)。有 cache 就同一季只抓一次，沒有就每次即時抓"""
    period = current_period(bs)
    CACHE_INFO.update(period=period, pledge_at=None, fin_cached=0, fin_fetched=0)
    period = f"{period}/v{CACHE_VERSION}"     # 資料庫裡的 key；版本不同就跟換季一樣重抓

    pledge = None
    if cache:
        try:
            pledge, CACHE_INFO["pledge_at"] = cache.get_pledge(period)
            if pledge is None:            # 新的一季：清掉舊季資料
                cache.drop_other_periods(period)
        except Exception as e:
            print(f"⚠️ 讀取撿煙頭快取失敗：{e}", flush=True)
            CACHE_INFO["db_error"] = str(e)[:80]
            cache = None
    if pledge is None:
        pledge = load_pledge(fetch_all(PLEDGE_KEYS, clear_errors=False))
        if pledge and cache:
            try:
                cache.put_pledge(period, pledge)
                CACHE_INFO["pledge_at"] = "剛剛"
            except Exception as e:
                print(f"⚠️ 寫入質押快取失敗：{e}", flush=True)

    def loader(codes_periods):
        stored = {}
        if cache:
            try:
                stored = cache.get_fin(period)
            except Exception as e:
                print(f"⚠️ 讀取明細快取失敗：{e}", flush=True)
        got, errs = {}, {}
        for c in codes_periods:
            if c in stored:
                if "error" in stored[c]:
                    errs[c] = stored[c]["error"] + " (本季已確認，不再重抓)"
                else:
                    got[c] = stored[c]
        missing = {c: p for c, p in codes_periods.items() if c not in stored}
        new_got, new_errs = fetch_finmind_many(missing)
        CACHE_INFO["fin_cached"] = len(codes_periods) - len(missing)
        CACHE_INFO["fin_fetched"] = len(missing)
        got.update(new_got)
        errs.update(new_errs)
        if cache:
            try:
                for c, d in new_got.items():
                    if d["fin_date"] == missing[c]:          # FinMind 還沒更新到這季的先不存，下次再試
                        cache.put_fin(period, c, d)
                for c, e in new_errs.items():
                    if e.startswith(NODATA_PREFIX):           # 確定沒資料才存；連線或額度問題下次重試
                        cache.put_fin(period, c, {"error": e})
            except Exception as e:
                print(f"⚠️ 寫入明細快取失敗：{e}", flush=True)
        return got, errs

    return pledge, loader


def period_to_date(period):
    """'115Q3' → '2026-09-30'"""
    try:
        y, q = period.split("Q")
        return f"{int(y) + 1911}-{['03-31', '06-30', '09-30', '12-31'][int(q) - 1]}"
    except Exception:
        return ""


FETCH_ERRORS = {}


def discover_tpex_url(keyword):
    """網址猜錯時，讀櫃買中心 swagger.json 找出含 keyword 的正確 API 路徑"""
    spec = fetch_json(TPEX_SWAGGER)
    for path in spec.get("paths", {}):
        if keyword in path:
            return TPEX + path
    return None


def fetch_all(keys=None, clear_errors=True):
    """keys = 只抓哪幾個來源 (None = 全部)"""
    raw = {}
    if clear_errors:
        FETCH_ERRORS.clear()
    for key, url in URLS.items():
        if keys is not None and key not in keys:
            continue
        try:
            raw[key] = fetch_json(url)
        except Exception as e:
            raw[key] = []
            FETCH_ERRORS[key] = str(e)[:120]
            if url.startswith(TPEX):  # 櫃買中心網址命名不一，自動查 swagger 重試
                kw = url.rsplit("/", 1)[-1].replace("mopsfin_", "").replace("tpex_", "")
                try:
                    alt = discover_tpex_url(kw)
                    if alt and alt != url:
                        raw[key] = fetch_json(alt)
                        FETCH_ERRORS.pop(key, None)
                        print(f"🔁 {key} 改用 {alt}", flush=True)
                except Exception as e2:
                    FETCH_ERRORS[key] += f" / swagger 重試失敗：{str(e2)[:80]}"
        if raw[key]:
            print(f"✅ {key}: {len(raw[key])} 筆", flush=True)
        else:
            print(f"⚠️ {key} 抓取失敗：{FETCH_ERRORS.get(key, '回傳 0 筆')}", flush=True)
    return raw


# =============================================================================
# 篩選
# =============================================================================
FIN_ERRORS = {}
SCREEN_WARNINGS = []   # 篩選過程中要顯示在網頁上的提醒
LANDMINE_PREFIXES = ("董監質押", "營業現金流", "逾期未交")   # 排除原因以這些開頭的，在網頁列為「踩到地雷」


def screen(bs, px, industry, pledge=None, fin_loader=None, today=None):
    """pledge = {代號: 董監質押比}；fin_loader = 函式，給 {代號: 財報季日期} 回傳 ({代號: 明細}, {代號: 錯誤})。
    兩者都是 None 時只做原本的 NCAV 篩選 (不排地雷)。today = 判斷財報是否逾期用 (回測傳買進日)"""
    pledge = pledge or {}
    FIN_ERRORS.clear()
    SCREEN_WARNINGS.clear()
    df = bs.merge(px, on="code", how="inner")
    excluded = []

    def drop(mask, reason):
        nonlocal df
        for _, r in df[mask].iterrows():
            excluded.append((r["code"], r["name"], reason))
        df = df[~mask]

    drop(df[["current_assets", "total_liab", "capital"]].isna().any(axis=1) | (df["capital"] <= 0), "財報欄位缺漏")

    # 財報新舊：過期限還沒交新財報 → 排除；公布期間財報較舊 → 下面只放觀察
    keys = df["period"].map(period_key)
    need = required_period(today)
    latest = max(keys) if len(keys) else (0, 0)
    if latest < need:
        # 全市場都還沒到該交的那季：是證交所 API 還沒更新，不是公司逾期 → 不排除，提醒
        SCREEN_WARNINGS.append(f"財報資料還沒更新到 {need[0]}Q{need[1]}（已過公布期限），這次沒有排除逾期未交的公司")
    else:
        drop(keys.map(lambda k: k < need), f"逾期未交 {need[0]}Q{need[1]} 財報")
        keys = df["period"].map(period_key)
    older = keys.map(lambda k: k < latest)    # 新一季公布期間，還沒交 (也還沒逾期) 的公司

    if EXCLUDE_KY:
        drop(df["name"].str.contains("KY", case=False, na=False), "KY 股")
    if EXCLUDE_NON_10_PAR:
        drop(df["name"].str.contains("*", regex=False, na=False), "面額非 10 元 (名稱帶 *)")
    for kw in EXCLUDE_NAME_KEYWORDS:
        drop(df["name"].str.contains(kw, regex=False, na=False), f"名稱含 {kw}")
    ind = df["code"].map(industry)
    drop(ind.isin(EXCLUDE_INDUSTRY_CODES.keys()), "排除產業")
    if MIN_AVG_LOTS:
        drop(df["lots"] < MIN_AVG_LOTS, "成交量過低")

    df = df.copy()
    df["shares"] = df["capital"] / PAR_VALUE           # 與財報同單位，下面相除後抵銷
    # 合併財報把子公司流動資產 100% 算進來，但子公司其他股東那份 (非控制權益) 不屬於母公司股東，要扣掉
    # (全部扣掉略偏保守：子公司股東分到的不全是流動資產。煙頭寧可錯過也不要買錯)
    df["ncav"] = df["current_assets"] - df["total_liab"] - df["nci"]
    df["ncav_ps"] = df["ncav"] / df["shares"]
    drop(df["ncav_ps"] <= 0, "淨流動資產為負")
    df = df.copy()
    df["p_ncav"] = df["close"] / df["ncav_ps"]
    df["discount_pct"] = (1 - df["p_ncav"]) * 100      # 股價比每股 NCAV 便宜幾 %

    # 只有進到觀察門檻的才需要看地雷 (打折後只會更貴，所以可撿一定在這群裡)
    df = df[df["p_ncav"] <= WATCH_MAX_P_NCAV].copy()
    df["pledge_pct"] = df["code"].map(pledge)
    drop(df["pledge_pct"] >= PLEDGE_MAX_PCT, f"董監質押 ≥ {PLEDGE_MAX_PCT:g}%")

    df = df.copy()
    df["adj_ncav_ps"] = float("nan")
    df["note"] = ""
    if fin_loader is not None and len(df):
        fin, errs = fin_loader({c: period_to_date(p) for c, p in zip(df["code"], df["period"])})
        FIN_ERRORS.update(errs)
        neg_mask = pd.Series(False, index=df.index)
        for i, r in df.iterrows():
            f = fin.get(r["code"])
            if not f:
                df.at[i, "note"] = "缺明細，未打折、未查現金流"
                continue
            ocf = list(f["ocf"].values())
            n_neg = sum(v < 0 for v in ocf)
            if len(ocf) >= 2 and n_neg > OCF_MAX_NEG_YEARS:
                neg_mask[i] = True
            elif len(ocf) < OCF_YEARS:
                df.at[i, "note"] = f"現金流只有 {len(ocf)} 年資料"
            adj_ca = r["current_assets"] * (1 - (1 - AR_KEEP) * f["ar_ratio"] - (1 - INV_KEEP) * f["inv_ratio"])
            df.at[i, "adj_ncav_ps"] = (adj_ca - r["total_liab"] - r["nci"]) / r["shares"]
        drop(neg_mask, f"營業現金流近 {OCF_YEARS} 年有 {OCF_MAX_NEG_YEARS + 1} 年以上為負")
        df = df.copy()

    # 可撿：有明細時用打折後 NCAV 判斷；沒跑地雷檢查 (fin_loader=None) 時退回原本的 NCAV
    if fin_loader is not None:
        adj = df["adj_ncav_ps"].where(df["adj_ncav_ps"] > 0)
        df["adj_p_ncav"] = df["close"] / adj
        buy = df["adj_p_ncav"] <= BUY_MAX_P_NCAV
    else:
        df["adj_p_ncav"] = float("nan")
        buy = df["p_ncav"] <= BUY_MAX_P_NCAV
    is_older = older.reindex(df.index, fill_value=False)
    buy = buy & ~is_older
    for i in df.index[is_older]:
        tag = f"財報較舊 ({df.at[i, 'period']})，新一季公布期間只放觀察"
        df.at[i, "note"] = "；".join(x for x in (tag, df.at[i, "note"]) if x)
    df["tier"] = "觀察"
    df.loc[buy, "tier"] = "可撿"

    out = df.sort_values(["tier", "adj_p_ncav", "p_ncav"], ascending=[False, True, True],
                         key=lambda s: s.map({"可撿": 1, "觀察": 0}) if s.name == "tier" else s).reset_index(drop=True)
    for c, n in (("ncav_ps", 2), ("adj_ncav_ps", 2), ("p_ncav", 3), ("adj_p_ncav", 3), ("discount_pct", 1), ("lots", 0)):
        out[c] = out[c].round(n)
    return out[["tier", "code", "name", "market", "period", "close", "ncav_ps", "p_ncav",
                "adj_ncav_ps", "adj_p_ncav", "discount_pct", "pledge_pct", "lots", "note"]], excluded


def report(out, excluded, total):
    buy = out[out["tier"] == "可撿"]
    watch = out[out["tier"] == "觀察"]
    picks = buy.head(MAX_POSITIONS)
    print(f"\n📊 撿煙頭篩選 {datetime.date.today()}  (有財報+股價：{total} 家，排除 {len(excluded)} 家)")
    print(f"   可撿 (打折後 P/NCAV ≤ {BUY_MAX_P_NCAV})：{len(buy)} 檔   觀察 (P/NCAV ≤ {WATCH_MAX_P_NCAV})：{len(watch)} 檔")
    landmines = [e for e in excluded if e[2].startswith(LANDMINE_PREFIXES)]
    for code, name, reason in landmines:
        print(f"   💣 排除 {code} {name}：{reason}")
    if len(buy) > MAX_POSITIONS:
        print(f"   可撿超過上限 {MAX_POSITIONS} 檔，取最便宜的 {MAX_POSITIONS} 檔")
    if 0 < len(picks) < MIN_POSITIONS_WARN:
        print(f"   ⚠️ 可撿只有 {len(picks)} 檔，分散不足；建議每檔仍只放 1/{MAX_POSITIONS} 資金，其餘留現金")
    if len(picks):
        print(f"\n🚬 建議名單 (每檔固定 1/{MAX_POSITIONS} 資金，其餘留現金)：")
        print(picks.to_string(index=False))
    if len(watch):
        print("\n👀 觀察名單 (前 15)：")
        print(watch.head(15).to_string(index=False))
    out.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    print(f"\n💾 已輸出 {OUTPUT_CSV} (Excel 可直接開)")
    print("⚠️ 程式尚未檢查：存貨跌價損失 (只寫在財報附註)，買前仍要自己看")


def debug_fields(raw):
    for key, rows in raw.items():
        print(f"\n[{key}] {len(rows)} 筆")
        if rows:
            for k, v in rows[0].items():
                print(f"   {k!r}: {v!r}")


TEST_TODAY = datetime.date(2026, 12, 3)   # 測試資料是 115Q3，固定「今天」避免以後跨季時測試自己失效


def selftest():
    raw = {
        "bs_L": [
            {"年度": "115", "季別": "3", "公司代號": "1111", "公司名稱": "便宜甲", "流動資產": "1,000,000", "非流動資產": "9", "負債總額": "200,000", "股本": "1,000,000"},
            {"年度": "115", "季別": "3", "公司代號": "2222", "公司名稱": "普通乙", "流動資產": "500000", "負債總額": "400000", "股本": "1000000"},
            {"年度": "115", "季別": "3", "公司代號": "3333", "公司名稱": "營建丙", "流動資產": "900000", "負債總額": "100000", "股本": "1000000"},
            {"年度": "115", "季別": "3", "公司代號": "4444", "公司名稱": "海外-KY", "流動資產": "900000", "負債總額": "100000", "股本": "1000000"},
        ],
        "bs_O": [
            {"年度": "115", "季別": "3", "公司代號": "5555", "公司名稱": "觀察丁", "流動資產": "800,000", "負債總計": "300,000", "股本": "500,000"},
        ],
        "px_L": [
            {"Code": "1111", "Name": "便宜甲", "ClosingPrice": "4.00", "TradeVolume": "120000"},
            {"Code": "2222", "Name": "普通乙", "ClosingPrice": "30.00", "TradeVolume": "1000"},
            {"Code": "3333", "Name": "營建丙", "ClosingPrice": "1.00", "TradeVolume": "1000"},
            {"Code": "4444", "Name": "海外-KY", "ClosingPrice": "1.00", "TradeVolume": "1000"},
        ],
        "px_O": [{"SecuritiesCompanyCode": "5555", "CompanyName": "觀察丁", "Close": "9.00", "TradingShares": "5000"}],
        "info_L": [{"公司代號": "3333", "產業別": "14"}, {"公司代號": "1111", "產業別": "05"}],
        "info_O": [],
        "pledge_L": [],
        "pledge_O": [],
    }
    bs, px, ind = load_balance_sheets(raw), load_prices(raw), load_industry(raw)
    out, excluded = screen(bs, px, ind, today=TEST_TODAY)
    # 甲：NCAV/股 = 800000/(1000000/10) = 8，股價 4 → P/NCAV 0.5 → 可撿
    # 丁：NCAV/股 = 500000/(500000/10) = 10，股價 9 → 0.9 → 觀察
    # 乙：NCAV/股 = 1，股價 30 → 不入選；丙營建、KY 被排除
    got = {r.code: (r.tier, r.p_ncav) for r in out.itertuples()}
    assert got == {"1111": ("可撿", 0.5), "5555": ("觀察", 0.9)}, got
    assert {e[0] for e in excluded} == {"3333", "4444"}, excluded
    print("✅ selftest 1 (不排地雷) 通過", got)

    # --- 地雷排除 ---
    cheap = {"流動資產": "1000000", "負債總額": "200000", "股本": "1000000"}   # 每股 NCAV 8，股價 4 → P/NCAV 0.5
    for code, name in (("6666", "庫存己"), ("7777", "質押庚"), ("8888", "燒錢辛")):
        raw["bs_L"].append({"年度": "115", "季別": "3", "公司代號": code, "公司名稱": name, **cheap})
        raw["px_L"].append({"Code": code, "Name": name, "ClosingPrice": "4.00", "TradeVolume": "1000"})
    def holder(code, title, held, pledged):
        return {"公司代號": code, "職稱": title, "目前持股": str(held), "設質股數": str(pledged)}
    raw["pledge_L"] = [
        holder("7777", "董事長本人", 1000, 600), holder("7777", "董事本人", 1000, 302),   # (600+302)/2000 = 45.1%
        holder("7777", "總經理", 5000, 5000),                                          # 經理人不算
        holder("1111", "董事本人", 2000, 70), holder("6666", "監察人本人", 500, 0),
    ]
    # 子公司少數股東占很多的集團：每股 NCAV 8 → 扣掉非控制權益 600000 後 (1000000-200000-600000)/100000 = 2，股價 4 → 不入選
    raw["bs_L"].append({"年度": "115", "季別": "3", "公司代號": "9999", "公司名稱": "集團壬", **cheap, "非控制權益": "600,000"})
    raw["px_L"].append({"Code": "9999", "Name": "集團壬", "ClosingPrice": "4.00", "TradeVolume": "1000"})
    pos = {2023: 1, 2024: 1, 2025: 1}
    fake = {
        "1111": {"ar_ratio": 0.2, "inv_ratio": 0.2, "ocf": pos, "fin_date": ""},          # 打折後 0.615 → 仍可撿
        "6666": {"ar_ratio": 0.0, "inv_ratio": 0.6, "ocf": pos, "fin_date": ""},          # 存貨多，打折後 0.8 → 降為觀察
        "7777": {"ar_ratio": 0.0, "inv_ratio": 0.0, "ocf": pos, "fin_date": ""},          # 質押 45% → 排除
        "8888": {"ar_ratio": 0.0, "inv_ratio": 0.0, "ocf": {2023: -1, 2024: 5, 2025: -2}, "fin_date": ""},  # 3 年 2 負 → 排除
        # 5555 沒有明細 → 留在觀察、備註缺明細
    }
    asked = {}

    def loader(cp):
        asked.update(cp)
        return {c: fake[c] for c in cp if c in fake}, {c: "測試缺資料" for c in cp if c not in fake}

    bs, px, pledge = load_balance_sheets(raw), load_prices(raw), load_pledge(raw)
    assert pledge == {"7777": 45.1, "1111": 3.5, "6666": 0.0}, pledge
    out, excluded = screen(bs, px, ind, pledge, loader, today=TEST_TODAY)
    got = {r.code: (r.tier, r.adj_p_ncav) for r in out.itertuples()}
    assert got["1111"] == ("可撿", 0.615), got
    assert got["6666"] == ("觀察", 0.8), got
    assert got["5555"][0] == "觀察" and pd.isna(got["5555"][1]), got
    assert set(got) == {"1111", "6666", "5555"}, got     # 9999 扣掉非控制權益後太貴，不在名單
    assert {e[0] for e in excluded} >= {"7777", "8888"}, excluded
    assert "7777" not in asked, "質押排除的不該再去查 FinMind"
    assert out.loc[out.code == "5555", "note"].iloc[0].startswith("缺明細")
    assert len(finmind_warnings()) == 1
    render_html(out, excluded, 10, finmind_warnings(), "selftest")
    print("✅ selftest 2 (地雷排除) 通過", got)
    selftest_cache()
    selftest_periods()


def selftest_periods():
    """財報新舊：公布期間較舊的只放觀察、逾期未交的排除、API 還沒更新時不誤殺"""
    D = datetime.date
    assert required_period(D(2026, 12, 3)) == (115, 3)
    assert required_period(D(2026, 11, 17)) == (115, 2)      # 11/14 期限 + 寬限 3 天，當天還不算逾期
    assert required_period(D(2026, 11, 18)) == (115, 3)
    assert required_period(D(2026, 4, 5)) == (114, 4)        # 年報 3/31
    assert required_period(D(2027, 1, 10)) == (115, 3)

    def run(periods, today):
        cheap = {"流動資產": "1000000", "負債總額": "200000", "股本": "1000000"}   # P/NCAV 0.5
        raw = {"bs_L": [{"年度": p.split("Q")[0], "季別": p.split("Q")[1], "公司代號": c, "公司名稱": c, **cheap}
                        for c, p in periods.items()],
               "px_L": [{"Code": c, "ClosingPrice": "4.00", "TradeVolume": "1000"} for c in periods]}
        out, ex = screen(load_balance_sheets(raw), load_prices(raw), {}, today=today)
        return {r.code: (r.tier, r.note) for r in out.itertuples()}, {e[0]: e[2] for e in ex}

    # 公布期間 (11/1)：Q3 已交 → 可撿；還是 Q2 → 觀察；Q1 (Q2 都沒交) → 逾期排除
    got, ex = run({"N1": "115Q3", "N2": "115Q2", "N3": "115Q1"}, D(2026, 11, 1))
    assert got["N1"][0] == "可撿" and got["N2"][0] == "觀察" and "財報較舊" in got["N2"][1], got
    assert ex == {"N3": "逾期未交 115Q2 財報"}, ex
    # 過期限 + 寬限 (11/20)：還是 Q2 → 排除
    got, ex = run({"N1": "115Q3", "N2": "115Q2"}, D(2026, 11, 20))
    assert set(got) == {"N1"} and ex == {"N2": "逾期未交 115Q3 財報"}, (got, ex)
    # 證交所 API 還沒更新 (全市場都還是 Q2)：不排除，只提醒
    got, ex = run({"N1": "115Q2", "N2": "115Q2"}, D(2026, 11, 20))
    assert {c: t for c, (t, _) in got.items()} == {"N1": "可撿", "N2": "可撿"} and not ex, (got, ex)
    assert SCREEN_WARNINGS and "還沒更新" in SCREEN_WARNINGS[0], SCREEN_WARNINGS
    print("✅ selftest 4 (財報新舊、逾期未交) 通過")
    selftest_retry()


def selftest_retry():
    """下載斷線、證交所回安全性網頁時要重試，不能整個失敗"""
    class Res:
        def __init__(self, data):
            self.data = data

        def raise_for_status(self):
            pass

        def json(self):
            if isinstance(self.data, Exception):
                raise self.data
            return self.data

    calls, waits = [], []
    replies = [requests.exceptions.ChunkedEncodingError("Response ended prematurely"),
               Res(ValueError("Expecting value")), Res({"stat": "OK"})]

    def fake_get(url, **kw):
        calls.append(url)
        r = replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    real = requests.get
    requests.get = fake_get
    try:
        assert get_json("http://x", sleep=waits.append) == {"stat": "OK"} and len(calls) == 3 and waits == [2, 6]
        replies[:] = [Res(ValueError("bad"))] * 3
        try:
            get_json("http://x", sleep=waits.append)
            raise AssertionError("三次都失敗應該要報錯")
        except ValueError:
            pass
    finally:
        requests.get = real
    print("✅ selftest 5 (下載斷線重試) 通過")


def selftest_cache():
    """一季抓一次：用 SQLite 模擬 Postgres，把網路抓取換成假的並計次"""
    import sqlite3
    g = globals()
    real_fetch_all, real_many = g["fetch_all"], g["fetch_finmind_many"]
    calls = {"pledge": 0, "fin": []}

    def fake_fetch_all(keys=None, clear_errors=True):
        calls["pledge"] += 1
        return {"pledge_L": [{"公司代號": "1111", "職稱": "董事本人", "目前持股": "1000", "設質股數": "35"}], "pledge_O": []}

    def fake_many(cp):
        calls["fin"].append(set(cp))
        d = {"ar_ratio": 0.1, "inv_ratio": 0.1, "ocf": {2024: 1, 2025: 1}}
        got = {"A": {**d, "fin_date": cp["A"]}} if "A" in cp else {}          # 有當季資料 → 存
        if "B" in cp:
            got["B"] = {**d, "fin_date": "2000-01-01"}                          # FinMind 還沒更新 → 不存
        errs = {}
        if "C" in cp:
            errs["C"] = NODATA_PREFIX + "沒有資產負債表"                         # 確定沒資料 → 存，不再重抓
        if "D" in cp:
            errs["D"] = "HTTP 402 額度用完"                                      # 暫時性錯誤 → 不存，下次重試
        return got, errs

    g["fetch_all"], g["fetch_finmind_many"] = fake_fetch_all, fake_many
    try:
        cache = QuarterCache(sqlite3.connect(":memory:"), placeholder="?")
        ask = {"A": "2026-09-30", "B": "2026-09-30", "C": "2026-09-30", "D": "2026-09-30"}

        def run(period):
            pledge, loader = load_quarter_data(pd.DataFrame({"period": [period, "115Q1"]}), cache)
            return pledge, loader(ask)

        cache.put_pledge("115Q3", {"1111": 99.0})        # 模擬資料庫裡有舊版 (沒版本號) 的資料
        pledge, (got, errs) = run("115Q3")               # 第 1 次：版本不同 → 全部重抓、舊版刪掉
        assert pledge == {"1111": 3.5} and calls["pledge"] == 1, (pledge, calls)
        assert ("115Q3",) not in cache._exec("SELECT DISTINCT period FROM netnet_cache", fetch=True)
        assert calls["fin"][-1] == {"A", "B", "C", "D"} and set(got) == {"A", "B"} and set(errs) == {"C", "D"}
        assert got["A"]["ocf"] == {2024: 1, 2025: 1}

        pledge, (got, errs) = run("115Q3")               # 同一季第 2 次：質押不抓，明細只補 B、D
        assert pledge == {"1111": 3.5} and calls["pledge"] == 1, calls
        assert calls["fin"][-1] == {"B", "D"}, calls["fin"][-1]
        assert got["A"]["ocf"] == {2024: 1, 2025: 1}, got["A"]       # 從資料庫讀回來，年份要是數字
        assert "本季已確認" in errs["C"]
        assert CACHE_INFO["fin_cached"] == 2 and CACHE_INFO["fin_fetched"] == 2

        run("115Q4")                                      # 換季：全部重抓、舊季刪掉
        assert calls["pledge"] == 2 and calls["fin"][-1] == {"A", "B", "C", "D"}, calls
        left = cache._exec("SELECT DISTINCT period FROM netnet_cache", fetch=True)
        assert left == [(f"115Q4/v{CACHE_VERSION}",)], left
    finally:
        g["fetch_all"], g["fetch_finmind_many"] = real_fetch_all, real_many
    print("✅ selftest 3 (一季抓一次的快取) 通過")


def run_screen():
    """給網頁用：回傳 (結果 DataFrame, 排除清單, 有效家數, 警告訊息 list)"""
    CACHE_INFO.clear()
    raw = fetch_all(DAILY_KEYS)
    bs, px, ind = load_balance_sheets(raw), load_prices(raw), load_industry(raw)
    warnings = [f"{k} 抓取失敗：{FETCH_ERRORS.get(k, '回傳 0 筆')}" for k, v in raw.items() if not v]
    if bs.empty or px.empty:
        raise RuntimeError("財報或股價抓不到資料 (請在本機跑 python net_net.py --debug-fields 檢查)")
    if not ind:
        warnings.append("產業別抓不到，營建股這次沒有被排除")
    cache = open_cache()
    if not cache:
        warnings.append("撿煙頭快取資料庫連不上，質押與現金流這次是即時抓的、沒有存起來"
                        + (f"：{CACHE_INFO['db_error']}" if CACHE_INFO.get("db_error") else " (沒有 DATABASE_URL)"))
    try:
        pledge, loader = load_quarter_data(bs, cache)
        if not pledge:
            warnings.append("董監質押比抓不到，這次沒有排除高質押")
        out, excluded = screen(bs, px, ind, pledge, loader)
    finally:
        if cache:
            cache.conn.close()
    warnings += SCREEN_WARNINGS + finmind_warnings()
    return out, excluded, len(bs.merge(px, on="code")), warnings


def build_page(updated_at):
    """重新篩選並產生網頁 (約 5 秒～1 分鐘，給 app.py 在背景執行緒呼叫)，順便存進資料庫"""
    out, excluded, total, warnings = run_screen()
    html = render_html(out, excluded, total, warnings, updated_at)
    cache = open_cache()
    if cache:
        try:
            cache.put_page(html, updated_at)
        except Exception as e:
            print(f"⚠️ 寫入網頁快取失敗：{e}", flush=True)
        finally:
            cache.conn.close()
    return html


def load_saved_page():
    """回傳 (html, 'YYYY-MM-DD HH:MM')，沒有就 (None, None)"""
    cache = open_cache()
    if not cache:
        return None, None
    try:
        return cache.get_page()
    except Exception as e:
        print(f"⚠️ 讀取網頁快取失敗：{e}", flush=True)
        return None, None
    finally:
        cache.conn.close()


def with_banner(html, banner_html, auto_reload_sec=0):
    """在網頁最上面插一段提示；auto_reload_sec > 0 時幾秒後自動重新整理 (回到不帶 ?refresh 的網址)"""
    meta = f'<meta http-equiv="refresh" content="{auto_reload_sec};url=/netnet">' if auto_reload_sec else ""
    return html.replace("</head>", meta + "</head>", 1).replace("<body>", "<body>" + banner_html, 1)


def waiting_page(msg, auto_reload_sec=10):
    """還沒有任何舊資料可以顯示時的頁面"""
    import html as _h
    return with_banner(f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>撿煙頭選股</title></head>
<body style="font-family:-apple-system,'PingFang TC','Microsoft JhengHei',sans-serif;padding:16px">
<h1 style="font-size:20px">🚬 撿煙頭選股</h1><p>{_h.escape(msg)}</p></body></html>""", "", auto_reload_sec)


def cache_note():
    """網頁上那行小字：本季資料是什麼時候抓的"""
    if not CACHE_INFO.get("period"):
        return ""
    at = CACHE_INFO.get("pledge_at")
    at = f"{at} (UTC)" if at and at != "剛剛" else (at or "未存")
    return (f"質押與現金流資料：{CACHE_INFO['period']} 季，一季抓一次；質押比抓取於 {at}；"
            f"明細這次讀快取 {CACHE_INFO.get('fin_cached', 0)} 檔、新抓 {CACHE_INFO.get('fin_fetched', 0)} 檔")


def finmind_warnings():
    if not FIN_ERRORS:
        return []
    sample = "；".join(f"{c} {e}" for c, e in list(FIN_ERRORS.items())[:3])
    return [f"FinMind 明細有 {len(FIN_ERRORS)} 檔抓不到 (這幾檔不會列入可撿，也沒查現金流)：{sample}"]


def render_html(out, excluded, total, warnings, updated_at):
    """把篩選結果做成手機也好看的單頁 HTML"""
    import html as _h
    buy = out[out["tier"] == "可撿"].head(MAX_POSITIONS)
    watch = out[out["tier"] == "觀察"]
    cols = [("code", "代號"), ("name", "名稱"), ("market", "市場"), ("close", "股價"),
            ("ncav_ps", "每股NCAV"), ("p_ncav", "P/NCAV"), ("adj_ncav_ps", "打折後NCAV"), ("adj_p_ncav", "打折後P/NCAV"),
            ("discount_pct", "折價%"), ("pledge_pct", "董監質押%"), ("lots", "當日量(張)"), ("period", "財報季"), ("note", "備註")]

    def cell(v):
        return "-" if pd.isna(v) else _h.escape(str(v))

    def table(df):
        if df.empty:
            return "<p class='muted'>目前沒有符合條件的股票</p>"
        head = "".join(f"<th>{t}</th>" for _, t in cols)
        body = "".join(
            "<tr>" + "".join(f"<td>{cell(r[c])}</td>" for c, _ in cols) + "</tr>"
            for _, r in df.iterrows())
        return f"<div class='wrap'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"

    note = (f"<p class='muted'>每檔固定 1/{MAX_POSITIONS} 資金，其餘留現金。賣出：股價 ≥ 每股 NCAV（P/NCAV ≥ 1）、"
            f"持有滿 {HOLD_MAX_YEARS} 年、或基本面停損（全額交割、財報逾期、每股 NCAV 比買進時縮水超過 "
            f"{NCAV_DROP_STOP_PCT:g}%、踩到地雷），任一成立就賣。</p>") if len(buy) else ""
    if 0 < len(buy) < MIN_POSITIONS_WARN:
        note = f"<p class='warn'>可撿只有 {len(buy)} 檔，分散不足：每檔仍只放 1/{MAX_POSITIONS} 資金，其餘留現金。</p>" + note
    warn_html = "".join(f"<p class='warn'>⚠️ {_h.escape(w)}</p>" for w in warnings)
    landmines = [e for e in excluded if e[2].startswith(LANDMINE_PREFIXES)]
    landmine_html = ""
    if landmines:
        items = "".join(f"<li>{_h.escape(c)} {_h.escape(n)}：{_h.escape(why)}</li>" for c, n, why in landmines)
        landmine_html = f"<h2>💣 踩到地雷被排除 {len(landmines)} 檔</h2><ul class='muted'>{items}</ul>"
    return f"""<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>撿煙頭選股</title>
<style>
body{{font-family:-apple-system,"PingFang TC","Microsoft JhengHei",sans-serif;margin:0;padding:16px;background:#f6f6f4;color:#222}}
h1{{font-size:20px;margin:0 0 4px}} h2{{font-size:16px;margin:24px 0 8px}}
.muted{{color:#777;font-size:13px}} .warn{{background:#fff4d6;padding:8px 10px;border-radius:6px;font-size:13px}}
.wrap{{overflow-x:auto;background:#fff;border-radius:8px;box-shadow:0 1px 3px #0001}}
table{{border-collapse:collapse;width:100%;font-size:13px;white-space:nowrap}}
th,td{{padding:8px 10px;border-bottom:1px solid #eee;text-align:right}}
th:nth-child(-n+3),td:nth-child(-n+3){{text-align:left}} th{{background:#fafafa;position:sticky;top:0}}
</style></head><body>
<h1>🚬 撿煙頭選股</h1>
<p class="muted">更新：{updated_at}｜有財報+股價 {total} 家，排除 {len(excluded)} 家（KY、營建、金融、生技、面額非 10 元、資料缺漏、NCAV 為負、董監質押 ≥ {PLEDGE_MAX_PCT:g}%、營業現金流近 {OCF_YEARS} 年有 {OCF_MAX_NEG_YEARS + 1} 年以上為負）</p>
<p class="muted">{_h.escape(cache_note())}</p>
{warn_html}
<h2>可撿（打折後 P/NCAV ≤ {BUY_MAX_P_NCAV}）{len(buy)} 檔</h2>{note}{table(buy)}
<h2>觀察（P/NCAV ≤ {WATCH_MAX_P_NCAV}）{len(watch)} 檔</h2>{table(watch)}
{landmine_html}
<p class="muted">P/NCAV = 股價 ÷ 每股（流動資產 − 負債總額）。打折後 = 應收帳款與票據算 {AR_KEEP:.0%}、存貨算 {INV_KEEP:.0%}，用來判斷可撿。程式還沒檢查存貨跌價損失（只寫在財報附註），買前仍要自己看。非投資建議。</p>
</body></html>"""


def main():
    if "--selftest" in sys.argv:
        return selftest()
    if "--debug-fields" in sys.argv:
        return debug_fields(fetch_all())
    raw = fetch_all(DAILY_KEYS)
    bs, px, ind = load_balance_sheets(raw), load_prices(raw), load_industry(raw)
    if bs.empty or px.empty:
        print("❌ 財報或股價抓不到資料，請用 --debug-fields 檢查 API 回傳的欄位名稱")
        sys.exit(1)
    if not ind:
        print("⚠️ 產業別抓不到，營建股這次不會被排除，請留意名單中的建設公司")
    cache = open_cache()   # 本機沒設 DATABASE_URL 就每次即時抓
    pledge, loader = load_quarter_data(bs, cache)
    if not pledge:
        print("⚠️ 董監質押比抓不到，這次沒有排除高質押")
    total = len(bs.merge(px, on="code"))
    out, excluded = screen(bs, px, ind, pledge, loader)
    if cache:
        cache.conn.close()
    print(f"ℹ️ {cache_note()}" + ("" if cache else " (沒有連資料庫，沒存)"))
    for w in SCREEN_WARNINGS + finmind_warnings():
        print(f"⚠️ {w}")
    report(out, excluded, total)


if __name__ == "__main__":
    main()
