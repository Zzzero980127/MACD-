import os
import time
import requests
from requests.adapters import HTTPAdapter
import pandas as pd
import datetime
import psycopg2
import fcntl  # Linux / Render 防重複執行鎖
from linebot import LineBotApi
from linebot.models import TextSendMessage
import stock_score

# 🤖 匯入模擬倉模組
try:
    import sim_portfolio
except ImportError:
    sim_portfolio = None

# -----------------------------------------------------------------------------
# 1. 環境變數設定與 Token 檢查
# -----------------------------------------------------------------------------
FINMIND_TOKEN = (os.environ.get('FINMIND_API_TOKEN') or os.environ.get('FINMIND_TOKEN', '')).strip()
DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get('LINE_CHANNEL_ACCESS_TOKEN', '').strip()

# 🕗 一律用台灣時間 (Render 主機預設 UTC，台灣早上 8 點前會被算成前一天)
TW_TZ = datetime.timezone(datetime.timedelta(hours=8))

def now_tw():
    return datetime.datetime.now(TW_TZ).replace(tzinfo=None)

if not FINMIND_TOKEN:
    print("❌ [Fatal Error] 未偵測到 FINMIND_API_TOKEN 或 FINMIND_TOKEN！程式強制終止。", flush=True)
    exit(1)

# -----------------------------------------------------------------------------
# 🔒 防重複執行機制 (File Locking)
# -----------------------------------------------------------------------------
LOCK_FILE_PATH = "/tmp/cron_job.lock"
lock_file = open(LOCK_FILE_PATH, "w")

try:
    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
except IOError:
    print("⚠️ [Lock Log] 偵測到已有另一個選股程序正在執行中，自動終止！", flush=True)
    exit(0)

# -----------------------------------------------------------------------------
# 2. 連線與工具函式
# -----------------------------------------------------------------------------
def create_robust_session():
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=1)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
    })
    return session

http = create_robust_session()

def get_db_connection():
    if not DATABASE_URL: return None
    try:
        url = DATABASE_URL
        if "sslmode" not in url:
            sep = "&" if "?" in url else "?"
            url += f"{sep}sslmode=require"
        return psycopg2.connect(url, connect_timeout=10)
    except Exception as e:
        print(f"⚠️ [DB Log] 資料庫連線失敗: {e}", flush=True)
        return None

def save_to_db(report_text, date_str="LATEST"):
    conn = get_db_connection()
    if not conn: return
    try:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS history (
                date VARCHAR(20) PRIMARY KEY, 
                content TEXT NOT NULL
            );
        ''')
        cursor.execute('''
            INSERT INTO history (date, content) 
            VALUES (%s, %s) 
            ON CONFLICT (date) 
            DO UPDATE SET content = EXCLUDED.content;
        ''', (date_str, report_text))
        conn.commit()
        cursor.close()
        conn.close()
        print(f"💾 [DB Log] 報告成功寫入資料庫 (Key: {date_str})", flush=True)
    except Exception as e:
        print(f"⚠️ [DB Log] 資料庫寫入失敗: {e}", flush=True)

def load_from_db(date_str):
    conn = get_db_connection()
    if not conn: return None
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT content FROM history WHERE date = %s;", (date_str,))
        row = cursor.fetchone()
        cursor.close()
        conn.close()
        return row[0] if row else None
    except Exception as e:
        print(f"⚠️ [DB Log] 讀取今日報告失敗: {e}", flush=True)
        return None

def send_line_push(report_text):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        print("⚠️ [LINE Log] 未設定 LINE Token，略過推播", flush=True)
        return
    try:
        line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)
        line_bot_api.broadcast(TextSendMessage(text=report_text))
        print("✅ [LINE Log] LINE 推播成功發送！", flush=True)
    except Exception as e:
        print(f"❌ [LINE Log] LINE 推播發送失敗: {e}", flush=True)

# 全市場主力數據拉取工具 (一次 Request 解決全場)
def fetch_market_major_holders():
    api_url = "https://api.finmindtrade.com/api/v4/data"
    today_str = now_tw().strftime("%Y-%m-%d")
    params = {
        "dataset": "TaiwanStockMarketShareholding",
        "start_date": today_str,
        "token": FINMIND_TOKEN
    }
    major_dict = {}
    try:
        res = http.get(api_url, params=params, timeout=8.0)
        if res.status_code == 200 and res.json().get("data"):
            for item in res.json()["data"]:
                stock_id = item.get("stock_id")
                # 買賣超張數計算
                buy_vol = float(item.get("buy", 0)) / 1000
                sell_vol = float(item.get("sell", 0)) / 1000
                net_vol = buy_vol - sell_vol
                if stock_id:
                    major_dict[stock_id] = net_vol
            print(f"✅ [Market Log] 成功批次讀取全市場 {len(major_dict)} 檔主力籌碼資料！", flush=True)
    except Exception as e:
        print(f"⚠️ [Market Log] 批次讀取主力籌碼失敗，將降級為標準模式: {e}", flush=True)
    return major_dict

# -----------------------------------------------------------------------------
# 3. 兩階段核心個股分析
# -----------------------------------------------------------------------------

# ⚡ 第一階段：技術面初篩 (1秒1檔)
def check_technical_pass(stock_info, current_idx, total_count):
    stock_id = stock_info["code"]
    stock_name = stock_info["name"]
    prefix = f"[{current_idx}/{total_count}]"
    
    start_date = (now_tw() - datetime.timedelta(days=90)).strftime("%Y-%m-%d")
    api_url = "https://api.finmindtrade.com/api/v4/data"
    params = {
        "dataset": "TaiwanStockPrice",
        "data_id": stock_id,
        "start_date": start_date,
        "token": FINMIND_TOKEN
    }
    
    res = None
    try:
        res = http.get(api_url, params=params, timeout=5.0)
    except Exception as e:
        print(f"  ⚪ {prefix} [{stock_id} {stock_name}] 連線超時，跳過", flush=True)
        return None

    if not res or res.status_code != 200 or not res.json().get("data"):
        status_msg = res.status_code if res else "No Response"
        print(f"  ⚪ {prefix} [{stock_id} {stock_name}] 無資料或 API 異常 (Status: {status_msg})，跳過", flush=True)
        return None
        
    df = pd.DataFrame(res.json()["data"]).rename(
        columns={'close': 'Close', 'Trading_Volume': 'Volume', 'max': 'High', 'min': 'Low', 'open': 'Open'}
    )
    for col in ['Close', 'Volume', 'High', 'Low', 'Open']:
        df[col] = pd.to_numeric(df[col], errors='coerce')
        
    df = df.dropna(subset=['Close', 'Volume', 'High', 'Low', 'Open'])
    if df['date'].iloc[-1] != now_tw().strftime("%Y-%m-%d"):
        print(f"  ⚪ {prefix} [{stock_id} {stock_name}] 今日 K 棒尚未更新 (最新 {df['date'].iloc[-1]})，跳過", flush=True)
        return None

    if len(df) < 35:
        print(f"  ⚪ {prefix} [{stock_id} {stock_name}] K線天數不足 35 天，跳過", flush=True)
        return None

    df = stock_score.add_indicators(df)
    latest = df.iloc[-1]
    prev1 = df.iloc[-2]
    prev2 = df.iloc[-3]
    prev3 = df.iloc[-4]
    close_price = float(latest['Close'])
    pct_change = stock_score.day_pct(df)

    reject = stock_score.technical_reject_reason(df)
    if reject:
        print(f"  🔍 {prefix} [{stock_id} {stock_name}] {reject}，淘汰", flush=True)
        return None

    print(f"  🎯 {prefix} [{stock_id} {stock_name}] 通過初篩 (漲跌: {pct_change:+.2f}%)，入圍！", flush=True)

    return {
        "code": stock_id,
        "name": stock_name,
        "df": df,
        "latest": latest,
        "prev1": prev1,
        "prev2": prev2,
        "prev3": prev3,
        "pct_change": pct_change,
        "close_price": close_price
    }

def entry_block_reasons(df):
    """套用模擬倉的進場過濾 (RSI/KD 過熱、5日乖離、當天漲幅、ADX、20日漲幅)，回傳不買原因；無法判斷時放行"""
    if not sim_portfolio:
        return []
    try:
        df_sp = df.rename(columns={'Close': 'close', 'High': 'max', 'Low': 'min', 'Open': 'open'})
        return sim_portfolio.buy_block_reasons(df_sp)[0]
    except Exception as e:
        print(f"  ⚠️ 進場過濾計算失敗，直接放行: {e}", flush=True)
        return []

# 🔍 第二階段：籌碼與綜合評分 (結合外資與主力雙重濾網)
def fetch_chip_and_score(tech_data, market_major_map):
    stock_id = tech_data["code"]
    stock_name = tech_data["name"]
    latest = tech_data["latest"]
    prev1 = tech_data["prev1"]
    prev2 = tech_data["prev2"]
    prev3 = tech_data["prev3"]
    close_price = tech_data["close_price"]
    pct_change = tech_data["pct_change"]

    api_url = "https://api.finmindtrade.com/api/v4/data"
    chip_start = (now_tw() - datetime.timedelta(days=15)).strftime("%Y-%m-%d")
    chip_params = {
        "dataset": "TaiwanStockInstitutionalInvestorsBuySell",
        "data_id": stock_id,
        "start_date": chip_start,
        "token": FINMIND_TOKEN
    }
    
    today_total, today_foreign, prev_foreign, today_trust = 0, 0, 0, 0

    try:
        res_c = http.get(api_url, params=chip_params, timeout=5.0)
        if res_c.status_code == 200 and res_c.json().get("data"):
            df_c = pd.DataFrame(res_c.json()["data"])
            if not df_c.empty:
                daily_chip = stock_score.daily_chip_table(df_c)

                if daily_chip.iloc[-1]['date'] != now_tw().strftime("%Y-%m-%d"):
                    print(f"  ⚠️ [{stock_id} {stock_name}] 今日法人資料尚未更新，籌碼以 0 計算", flush=True)
                elif len(daily_chip) >= 2:
                    today_total = float(daily_chip.iloc[-1]['total_net'])
                    today_foreign = float(daily_chip.iloc[-1]['foreign_net'])
                    prev_foreign = float(daily_chip.iloc[-2]['foreign_net'])
                    today_trust = float(daily_chip.iloc[-1]['trust_net'])
    except Exception as e:
        print(f"  ⚠️ [{stock_id} {stock_name}] 籌碼抓取失敗，以 0 計算: {e}", flush=True)

    # 取得當日主力籌碼 (若批次查無則為 0)
    today_major = market_major_map.get(stock_id, 0.0)

    score, tags, is_wash_breakout = stock_score.score_stock(
        tech_data["df"], today_total, today_foreign, prev_foreign, today_trust, today_major)

    return {
        "code": stock_id,
        "name": stock_name,
        "close": close_price,
        "pct": pct_change,
        "score": score,
        "is_wash_breakout": is_wash_breakout,
        "status_label": " ".join(tags)
    }

# -----------------------------------------------------------------------------
# 4. 主流程
# -----------------------------------------------------------------------------
def run_precalculation():
    print("==================================================", flush=True)
    print(f"🚀 [Cron Job] 開始執行 AI 排程選股 ({now_tw().strftime('%Y-%m-%d %H:%M')})...", flush=True)

    # 🗓️ 休市日 (國定假日/補假) 沒有新行情，不重發前一天的報告
    if sim_portfolio and not sim_portfolio.is_trading_day(now_tw().date()):
        print("🗓️ [Cron Job] 今天休市，不產生選股報告、不推播", flush=True)
        return

    # ⏳ FinMind 日K 約 17:30、三大法人約 20:00 才更新；資料不完整時算出來的分數會混到前一天的籌碼，乾脆不跑
    if sim_portfolio and not sim_portfolio.market_data_ready(now_tw().date(), need_chip=True):
        print("⏳ [Cron Job] FinMind 今日股價 / 三大法人尚未更新完成，不產生報告 (請排在 20:00 之後或稍後重跑)", flush=True)
        return

    # ⚡ 開頭先批次獲取全市場主力籌碼
    market_major_map = fetch_market_major_holders()

    twse_url = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
    candidates = []
    
    try:
        res = http.get(twse_url, timeout=10)
        if res.status_code == 200:
            data = res.json()
            stocks = []
            for item in data:
                code = item.get("Code", "").strip()
                name = item.get("Name", "").strip()
                if len(code) == 4 and code.isdigit():
                    try:
                        vol = int(item.get("TradeVolume", 0))
                        stocks.append({"code": code, "name": name, "volume": vol})
                    except ValueError:
                        continue
            
            df_stocks = pd.DataFrame(stocks).sort_values(by=["volume", "code"], ascending=[False, True])
            candidates = df_stocks.head(200).to_dict('records')
            print(f"✅ [TWSE Log] 成功取得成交量前 200 大個股清單！", flush=True)
        else:
            print(f"❌ [TWSE Log] 證交所 API 拒絕存取，HTTP Code: {res.status_code}", flush=True)
            return
    except Exception as e:
        print(f"❌ [TWSE Log] 讀取失敗: {e}", flush=True)
        return

    print("--------------------------------------------------", flush=True)
    print("⚡ [Phase 1] 開始進行技術面形態極速初篩 (排除 MACD 未轉折/急漲跌/極端上影線)...", flush=True)
    tech_passed_list = []
    total_candidates = len(candidates)

    for idx, stock_info in enumerate(candidates, 1):
        pass_data = check_technical_pass(stock_info, idx, total_candidates)
        if pass_data:
            tech_passed_list.append(pass_data)
        time.sleep(1.0)

    print(f"✅ [Phase 1 完成] 200 檔個股初篩完畢，共有 {len(tech_passed_list)} 檔符合型態標的！", flush=True)

    print("--------------------------------------------------", flush=True)
    print("🔍 [Phase 2] 開始對入圍個股進行籌碼深度分析 (外資+主力同向評估)...", flush=True)
    all_passed_stocks = []

    for idx, tech_data in enumerate(tech_passed_list, 1):
        scored_stock = fetch_chip_and_score(tech_data, market_major_map)
        scored_stock['block_reasons'] = entry_block_reasons(tech_data['df'])
        all_passed_stocks.append(scored_stock)
        block_note = f" | 🧊 不符進場條件: {' / '.join(scored_stock['block_reasons'])}" if scored_stock['block_reasons'] else ""
        print(f"  ✅ [{idx}/{len(tech_passed_list)}] {scored_stock['code']} {scored_stock['name']} 評分完成: {scored_stock['score']}分{block_note}", flush=True)
        time.sleep(1.0)

    # 🧊 先剔除不符模擬倉進場條件的標的再排名，讓推薦名單 = 模擬倉實際會買的名單 (被剔除的由下一名遞補)
    buyable_stocks = [s for s in all_passed_stocks if not s['block_reasons']]
    blocked_stocks = sorted([s for s in all_passed_stocks if s['block_reasons']], key=lambda x: x['score'], reverse=True)

    wash_breakout_stocks = [s for s in buyable_stocks if s['is_wash_breakout']]
    wash_breakout_stocks.sort(key=lambda x: x['score'], reverse=True)
    top_wash_breakout = wash_breakout_stocks[:5]

    strategy_1_candidates = [s for s in buyable_stocks if not s['is_wash_breakout']]
    strategy_1_candidates.sort(key=lambda x: x['score'], reverse=True)
    top_bottom_turn = strategy_1_candidates[:5]

    date_display = now_tw().strftime('%Y/%m/%d')
    today_str = now_tw().strftime('%Y%m%d')

    lines = [
        f"📊 【AI 精選雙策略雙軌選股報告】({date_display})",
        "===================="
    ]

    lines.append("🌱 【策略一：底部止跌 + 法人合買翻多】")
    lines.append("💡 特性：空轉多拐點，低基期、獲利空間極大 (已排除策略二標的)")
    lines.append("--------------------")
    if not top_bottom_turn:
        lines.append("今日暫無符合條件之標的。")
    else:
        for idx, item in enumerate(top_bottom_turn):
            lines.append(
                f"🔹 {item['code']} {item['name']} | 收: {item['close']:.2f} ({item['pct']:+.2f}%)\n"
                f"    👉 得分:{item['score']}分 | {item['status_label']}"
            )
            if idx < len(top_bottom_turn) - 1:
                lines.append("┈┈┈┈┈┈┈┈┈┈")

    lines.append("\n====================\n")

    lines.append("🔥 【策略二：洗盤結束 + 外資3倍/反轉暴買突破】")
    lines.append("💡 特性：OSC連3跌後翻紅 + 外資買超大於前日賣超/3倍買超 (當日漲幅<5.5%)")
    lines.append("--------------------")
    if not top_wash_breakout:
        lines.append("今日暫無符合條件之標的。")
    else:
        for idx, item in enumerate(top_wash_breakout):
            lines.append(
                f"🔹 {item['code']} {item['name']} | 收: {item['close']:.2f} ({item['pct']:+.2f}%)\n"
                f"    👉 得分:{item['score']}分 | {item['status_label']}"
            )
            if idx < len(top_wash_breakout) - 1:
                lines.append("┈┈┈┈┈┈┈┈┈┈")

    # 被進場過濾擋下的高分股只列代號與原因 (不寫收盤價，模擬倉解析報告時不會當成買進標的)
    if blocked_stocks:
        lines.append("\n====================\n")
        lines.append("🧊 【高分但不符進場條件 (僅供參考，不建議追)】")
        for item in blocked_stocks[:5]:
            lines.append(f"▫️ {item['code']} {item['name']} {item['score']}分 | {' / '.join(item['block_reasons'])}")

    report = "\n".join(lines)

    prev_report = load_from_db(today_str)
    save_to_db(report, "LATEST")
    save_to_db(report, today_str)
    if prev_report == report:
        print("📭 [LINE Log] 報告與今天稍早推播的內容相同，不重複推播", flush=True)
    elif prev_report:
        send_line_push("🔄 今日選股報告已更新 (以此版為準，模擬倉也改用此版掛單)\n" + report)
    else:
        send_line_push(report)

    print("\n🎉 [Cron Job Log] 排程選股與 LINE 推播全數完畢！", flush=True)

if __name__ == "__main__":
    run_precalculation()
