"""
撿煙頭 (Graham net-net) 選股 — 初版
=====================================
跟 MACD 策略完全獨立，只做「全市場篩選 → 輸出名單」，不下單、不寫資料庫。

邏輯：
    淨流動資產 (NCAV) = 流動資產 − 負債總額 (全部負債，不只流動負債)
    每股 NCAV       = NCAV ÷ 股數
    P/NCAV          = 股價 ÷ 每股 NCAV
    P/NCAV ≤ 0.67   → 「可撿」(葛拉漢原始標準：股價低於淨流動資產的 2/3)
    P/NCAV ≤ 1.00   → 「觀察」(還不夠便宜，先放觀察名單)

資料來源 (都是一次抓全市場的公開 API，不需要 token，不會被 FinMind 每小時次數卡住)：
    上市資產負債表  TWSE OpenAPI  t187ap07_L_ci  (一般業；金融保險業在別的表，等於自動排除)
    上櫃資產負債表  TPEx OpenAPI  mopsfin_t187ap07_O_ci
    上市/上櫃收盤價 TWSE STOCK_DAY_ALL / TPEx 上櫃收盤行情
    上市/上櫃基本資料 (產業別) t187ap03_L / mopsfin_t187ap03_O

單位處理：股數 = 股本 ÷ 面額 10 元。流動資產、負債、股本在同一張表、同一個單位，
          所以「每股 NCAV」算出來單位會互相抵銷，不管 API 給的是元還是仟元都正確。
          (少數面額不是 10 元的公司會算錯，這類多是 KY 股，已經預設排除)

用法：
    python net_net.py                 # 篩選並輸出 net_net_list.csv
    python net_net.py --debug-fields  # API 欄位名稱對不上時，印出實際欄位方便修正
    python net_net.py --selftest      # 不連網，用假資料驗證計算邏輯
"""

import sys
import datetime
import requests
import pandas as pd

# =============================================================================
# 🔧 參數 (集中在這裡，方便調整)
# =============================================================================
BUY_MAX_P_NCAV = 0.67        # 可撿門檻：股價 ≤ 每股 NCAV × 0.67
WATCH_MAX_P_NCAV = 1.00      # 觀察門檻
MAX_POSITIONS = 30           # 最多持有幾檔 (上限，不是目標；符合條件的少就少買，不硬湊)
MIN_POSITIONS_WARN = 5       # 可撿少於這個數字時提醒：分散不足，寧可留現金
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
}

# API 欄位名稱候選 (中英文 API 命名不一，依序比對，找不到就用 --debug-fields 看實際名稱再補)
F_CODE = ["公司代號", "Code", "SecuritiesCompanyCode", "CompanyCode"]
F_NAME = ["公司名稱", "公司簡稱", "Name", "CompanyName", "CompanyAbbreviation"]
F_CUR_ASSETS = ["流動資產"]
F_TOTAL_LIAB = ["負債總額", "負債總計", "負債合計"]
F_CAPITAL = ["股本"]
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


def fetch_json(url):
    res = requests.get(url, timeout=30, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    res.raise_for_status()
    return res.json()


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


FETCH_ERRORS = {}


def discover_tpex_url(keyword):
    """網址猜錯時，讀櫃買中心 swagger.json 找出含 keyword 的正確 API 路徑"""
    spec = fetch_json(f"{TPEX}/swagger.json")
    for path in spec.get("paths", {}):
        if keyword in path:
            return TPEX + path
    return None


def fetch_all():
    raw = {}
    FETCH_ERRORS.clear()
    for key, url in URLS.items():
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
def screen(bs, px, industry):
    df = bs.merge(px, on="code", how="inner")
    excluded = []

    def drop(mask, reason):
        nonlocal df
        for _, r in df[mask].iterrows():
            excluded.append((r["code"], r["name"], reason))
        df = df[~mask]

    drop(df[["current_assets", "total_liab", "capital"]].isna().any(axis=1) | (df["capital"] <= 0), "財報欄位缺漏")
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
    df["ncav"] = df["current_assets"] - df["total_liab"]
    df["ncav_ps"] = df["ncav"] / df["shares"]
    drop(df["ncav_ps"] <= 0, "淨流動資產為負")
    df = df.copy()
    df["p_ncav"] = df["close"] / df["ncav_ps"]
    df["discount_pct"] = (1 - df["p_ncav"]) * 100      # 股價比每股 NCAV 便宜幾 %

    df["tier"] = pd.cut(df["p_ncav"], [0, BUY_MAX_P_NCAV, WATCH_MAX_P_NCAV, float("inf")],
                        labels=["可撿", "觀察", "-"])
    out = df[df["tier"] != "-"].sort_values("p_ncav").reset_index(drop=True)
    out["ncav_ps"] = out["ncav_ps"].round(2)
    out["p_ncav"] = out["p_ncav"].round(3)
    out["discount_pct"] = out["discount_pct"].round(1)
    out["lots"] = out["lots"].round(0)
    return out[["tier", "code", "name", "market", "period", "close", "ncav_ps", "p_ncav", "discount_pct", "lots"]], excluded


def report(out, excluded, total):
    buy = out[out["tier"] == "可撿"]
    watch = out[out["tier"] == "觀察"]
    picks = buy.head(MAX_POSITIONS)
    print(f"\n📊 撿煙頭篩選 {datetime.date.today()}  (有財報+股價：{total} 家，排除 {len(excluded)} 家)")
    print(f"   可撿 (P/NCAV ≤ {BUY_MAX_P_NCAV})：{len(buy)} 檔   觀察 (≤ {WATCH_MAX_P_NCAV})：{len(watch)} 檔")
    if len(buy) > MAX_POSITIONS:
        print(f"   可撿超過上限 {MAX_POSITIONS} 檔，取最便宜的 {MAX_POSITIONS} 檔")
    if 0 < len(picks) < MIN_POSITIONS_WARN:
        print(f"   ⚠️ 可撿只有 {len(picks)} 檔，分散不足；建議每檔仍只放 1/{MAX_POSITIONS} 資金，其餘留現金")
    if len(picks):
        print(f"\n🚬 建議名單 (等權重，每檔 1/{max(len(picks), MIN_POSITIONS_WARN)} 以內)：")
        print(picks.to_string(index=False))
    if len(watch):
        print("\n👀 觀察名單 (前 15)：")
        print(watch.head(15).to_string(index=False))
    out.to_csv(OUTPUT_CSV, index=False, encoding="utf-8-sig")
    print(f"\n💾 已輸出 {OUTPUT_CSV} (Excel 可直接開)")
    print("⚠️ 下一步 (程式尚未做)：逐檔確認營業現金流、存貨、應收帳款、董監質押，再決定買不買")


def debug_fields(raw):
    for key, rows in raw.items():
        print(f"\n[{key}] {len(rows)} 筆")
        if rows:
            for k, v in rows[0].items():
                print(f"   {k!r}: {v!r}")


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
    }
    bs, px, ind = load_balance_sheets(raw), load_prices(raw), load_industry(raw)
    out, excluded = screen(bs, px, ind)
    # 甲：NCAV/股 = 800000/(1000000/10) = 8，股價 4 → P/NCAV 0.5 → 可撿
    # 丁：NCAV/股 = 500000/(500000/10) = 10，股價 9 → 0.9 → 觀察
    # 乙：NCAV/股 = 1，股價 30 → 不入選；丙營建、KY 被排除
    got = {r.code: (r.tier, r.p_ncav) for r in out.itertuples()}
    assert got == {"1111": ("可撿", 0.5), "5555": ("觀察", 0.9)}, got
    assert {e[0] for e in excluded} == {"3333", "4444"}, excluded
    print("✅ selftest 通過", got)


def run_screen():
    """給網頁用：回傳 (結果 DataFrame, 排除清單, 有效家數, 警告訊息 list)"""
    raw = fetch_all()
    bs, px, ind = load_balance_sheets(raw), load_prices(raw), load_industry(raw)
    warnings = [f"{k} 抓取失敗：{FETCH_ERRORS.get(k, '回傳 0 筆')}" for k, v in raw.items() if not v]
    if bs.empty or px.empty:
        raise RuntimeError("財報或股價抓不到資料 (請在本機跑 python net_net.py --debug-fields 檢查)")
    if not ind:
        warnings.append("產業別抓不到，營建股這次沒有被排除")
    out, excluded = screen(bs, px, ind)
    return out, excluded, len(bs.merge(px, on="code")), warnings


def render_html(out, excluded, total, warnings, updated_at):
    """把篩選結果做成手機也好看的單頁 HTML"""
    import html as _h
    buy = out[out["tier"] == "可撿"].head(MAX_POSITIONS)
    watch = out[out["tier"] == "觀察"]
    cols = [("code", "代號"), ("name", "名稱"), ("market", "市場"), ("close", "股價"),
            ("ncav_ps", "每股NCAV"), ("p_ncav", "P/NCAV"), ("discount_pct", "折價%"), ("lots", "當日量(張)"), ("period", "財報季")]

    def table(df):
        if df.empty:
            return "<p class='muted'>目前沒有符合條件的股票</p>"
        head = "".join(f"<th>{t}</th>" for _, t in cols)
        body = "".join(
            "<tr>" + "".join(f"<td>{_h.escape(str(r[c]))}</td>" for c, _ in cols) + "</tr>"
            for _, r in df.iterrows())
        return f"<div class='wrap'><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"

    note = ""
    if 0 < len(buy) < MIN_POSITIONS_WARN:
        note = f"<p class='warn'>可撿只有 {len(buy)} 檔，分散不足：每檔仍只放 1/{MAX_POSITIONS} 資金，其餘留現金。</p>"
    warn_html = "".join(f"<p class='warn'>⚠️ {_h.escape(w)}</p>" for w in warnings)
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
<p class="muted">更新：{updated_at}｜有財報+股價 {total} 家，排除 {len(excluded)} 家（KY、營建、金融、生技、面額非 10 元、資料缺漏、NCAV 為負）</p>
{warn_html}
<h2>可撿（P/NCAV ≤ {BUY_MAX_P_NCAV}）{len(buy)} 檔</h2>{note}{table(buy)}
<h2>觀察（P/NCAV ≤ {WATCH_MAX_P_NCAV}）{len(watch)} 檔</h2>{table(watch)}
<p class="muted">P/NCAV = 股價 ÷ 每股（流動資產 − 負債總額）。名單只是初篩，買前仍要確認營業現金流、存貨、應收帳款、董監質押。非投資建議。</p>
</body></html>"""


def main():
    if "--selftest" in sys.argv:
        return selftest()
    raw = fetch_all()
    if "--debug-fields" in sys.argv:
        return debug_fields(raw)
    bs, px, ind = load_balance_sheets(raw), load_prices(raw), load_industry(raw)
    if bs.empty or px.empty:
        print("❌ 財報或股價抓不到資料，請用 --debug-fields 檢查 API 回傳的欄位名稱")
        sys.exit(1)
    if not ind:
        print("⚠️ 產業別抓不到，營建股這次不會被排除，請留意名單中的建設公司")
    total = len(bs.merge(px, on="code"))
    out, excluded = screen(bs, px, ind)
    report(out, excluded, total)


if __name__ == "__main__":
    main()
