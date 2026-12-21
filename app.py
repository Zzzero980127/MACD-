import os
import requests
import psycopg2
import re
import datetime
import threading
import pandas as pd
from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError
from linebot.models import MessageEvent, TextMessage, TextSendMessage

# 匯入模擬倉模組
from sim_portfolio import init_sim_db, process_simulation, PER_TRADE_AMOUNT, exit_label, next_trading_day

app = Flask(__name__)

# -----------------------------------------------------------------------------
# 1. 讀取環境變數與 LINE 設定
# -----------------------------------------------------------------------------
LINE_CHANNEL_ACCESS_TOKEN = os.environ.get('LINE_CHANNEL_ACCESS_TOKEN', '').strip()
LINE_CHANNEL_SECRET = os.environ.get('LINE_CHANNEL_SECRET', '').strip()
DATABASE_URL = os.environ.get('DATABASE_URL', '').strip()
FINMIND_TOKEN =os.environ.get('FINMIND_API_TOKEN', '').strip()

line_bot_api = LineBotApi(LINE_CHANNEL_ACCESS_TOKEN)
handler = WebhookHandler(LINE_CHANNEL_SECRET)

STOCK_MAP = {}

def update_stock_map():
    """從證交所 API 載入全台股代號與名稱對照表"""
    global STOCK_MAP
    try:
        url = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
        res = requests.get(url, timeout=8)
        if res.status_code == 200:
            for item in res.json():
                code = item.get("Code", "").strip()
                name = item.get("Name", "").strip()
                if len(code) == 4 and code.isdigit():
                    STOCK_MAP[code] = name
                    STOCK_MAP[name] = code
            print(f"✅ [App Log] 股票對照表載入完成，共 {len(STOCK_MAP)//2} 檔個股！", flush=True)
    except Exception as e:
        print(f"⚠️ [App Log] 股票對照表更新失敗: {e}", flush=True)

def get_db_connection():
    """建立 PostgreSQL 資料庫連線"""
    if not DATABASE_URL: return None
    try:
        url = DATABASE_URL
        if "sslmode" not in url:
            sep = "&" if "?" in url else "?"
            url += f"{sep}sslmode=require"
        return psycopg2.connect(url, connect_timeout=10)
    except Exception: return None

def get_report_by_date(date_key="LATEST"):
    """從資料庫讀取特定日期或最新版本的選股報告"""
    conn = get_db_connection()
    if not conn: return "⚠️ 資料庫未連線，請檢查 DATABASE_URL 設定。"
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT content FROM history WHERE date = %s;", (date_key,))
        row = cursor.fetchone()
        cursor.close()
        conn.close()
        if row: return row[0]
        return f"ℹ️ 找不到 [{date_key}] 的歷史選股紀錄。"
    except Exception as e:
        return f"❌ 讀取報告失敗: {e}"

# -----------------------------------------------------------------------------
# 2. 模擬倉戰報生成邏輯 (固定投入小額金額測試，升級加入當前持倉總損益與勝率)
# -----------------------------------------------------------------------------
def fill_date(recommend_date):
    """buy_date 記的是推薦日，實際以隔一個交易日開盤價成交，戰報顯示成交日 (MM-DD)"""
    try:
        return next_trading_day(datetime.datetime.strptime(recommend_date, '%Y-%m-%d').date()).strftime('%m-%d')
    except Exception:
        return recommend_date[5:]

def get_sim_portfolio_report():
    """計算並組合模擬倉當前持股明細與歷史勝率戰報"""
    conn = get_db_connection()
    if not conn:
        return "❌ 資料庫連線失敗，無法讀取模擬倉資料。"

    try:
        cursor = conn.cursor()

        # A. 抓取目前【持倉中】股票
        cursor.execute("SELECT id, stock_code, stock_name, strategy_type, buy_date, buy_price FROM sim_trades WHERE status = 'HOLD' ORDER BY buy_date ASC;")
        holds = cursor.fetchall()

        lines = [
            "📊 【AI 模擬倉即時戰報】",
            f"💰 測試設定：每檔固定投入 {PER_TRADE_AMOUNT:,.0f} 元",
            "===================="
        ]

        if not holds:
            lines.append("🛒 【當前持股明細】\n目前空倉中（無持股）")
        else:
            headers = {"Authorization": f"Bearer {FINMIND_TOKEN}"} if FINMIND_TOKEN else {}
            
            # 用於計算當前持倉總體戰力
            total_hold_cost = 0.0
            total_hold_market_val = 0.0
            hold_winning_count = 0
            total_hold_stocks = len(holds)
            
            hold_lines_temp = []

            for item in holds:
                trade_id, code, name, st_type, buy_date, buy_price = item
                buy_price = float(buy_price)

                curr_price = buy_price
                try:
                    price_url = "https://api.finmindtrade.com/api/v4/data"
                    res = requests.get(price_url, params={"dataset": "TaiwanStockPrice", "data_id": code, "start_date": buy_date}, headers=headers, timeout=5)
                    if res.status_code == 200 and res.json().get("data"):
                        df_p = pd.DataFrame(res.json()["data"])
                        curr_price = float(df_p.iloc[-1]['close'])
                except Exception:
                    pass

                # 計算每檔固定金額買入的股數與即時損益
                shares = int(PER_TRADE_AMOUNT / buy_price)
                cost_actual = shares * buy_price
                curr_val = shares * curr_price
                pnl_dollars = curr_val - cost_actual
                pnl_pct = ((curr_price - buy_price) / buy_price) * 100 if buy_price > 0 else 0.0

                total_hold_cost += cost_actual
                total_hold_market_val += curr_val
                if pnl_dollars > 0:
                    hold_winning_count += 1

                emoji = "🔺" if pnl_dollars >= 0 else "🔻"
                sign = "+" if pnl_dollars >= 0 else ""

                hold_lines_temp.append(
                    f"🔹 {code} {name} ({st_type[:3]})\n"
                    f"    📅 推薦 {buy_date[5:]} → {fill_date(buy_date)} 開盤買入 | 成本: ${buy_price:.2f}\n"
                    f"    📈 現價: ${curr_price:.2f} | 股數: {shares:,}股\n"
                    f"    👉 損益: {emoji} {sign}${pnl_dollars:,.0f} ({sign}{pnl_pct:.2f}%)"
                )

            # 計算當前持股統計
            hold_total_pnl = total_hold_market_val - total_hold_cost
            hold_total_return = (hold_total_pnl / total_hold_cost * 100) if total_hold_cost > 0 else 0.0
            hold_win_rate = (hold_winning_count / total_hold_stocks * 100) if total_hold_stocks > 0 else 0.0

            total_emoji = "🔺" if hold_total_pnl >= 0 else "🔻"
            total_sign = "+" if hold_total_pnl >= 0 else ""

            # 組合頂部總計看板
            lines.append(f"🏆 當前未實現勝率：{hold_win_rate:.1f}% ({hold_winning_count}/{total_hold_stocks} 檔獲利)")
            lines.append(f"💵 當前持股總成本：${total_hold_cost:,.0f}")
            lines.append(f"💼 當前持股總市值：${total_hold_market_val:,.0f}")
            lines.append(f"📈 未實現總損益：{total_emoji} {total_sign}${hold_total_pnl:,.0f} ({total_sign}{hold_total_return:.2f}%)")
            lines.append("--------------------")
            lines.append("🛒 【當前持股明細】")
            lines.append("\n┈┈┈┈┈┈┈┈┈┈\n".join(hold_lines_temp))

        # A-2. 尚未成交的掛單 (下一個交易日以開盤價成交)
        cursor.execute("SELECT stock_code, stock_name, strategy_type, buy_date FROM sim_trades WHERE status = 'PENDING' ORDER BY id;")
        pendings = cursor.fetchall()
        if pendings:
            lines.append("--------------------")
            lines.append("📝 【待成交掛單】(推薦隔日以開盤價買進)")
            for code, name, st_type, buy_date in pendings:
                lines.append(f"🔸 {code} {name} ({st_type[:3]}) | 推薦日: {buy_date}")

        # A-3. 本週已平倉 (依停利 / 鎖利 / 停損 / 到期清倉分組，一眼看出哪檔為什麼不見)
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).replace(tzinfo=None)
        monday = (now - datetime.timedelta(days=now.weekday())).strftime('%Y-%m-%d')
        cursor.execute("SELECT stock_code, stock_name, strategy_type, buy_date, sell_date, buy_price, sell_price, "
                       "return_rate, exit_reason FROM sim_trades "
                       "WHERE status = 'CLOSED' AND sell_date >= %s ORDER BY sell_date, id;", (monday,))
        week_closed = cursor.fetchall()
        lines.append("--------------------")
        lines.append(f"✅ 【本週已平倉】共 {len(week_closed)} 檔")
        if not week_closed:
            lines.append("本週尚無平倉")
        else:
            groups = {}
            for code, name, st_type, bd, sd, bp, sp_, ret, reason in week_closed:
                groups.setdefault(exit_label(reason), []).append((code, name, st_type, bd, sd, float(bp), float(sp_), float(ret)))
            order = ["🎯 停利", "🔒 鎖利", "📉 MACD 減弱", "📅 週五清倉", "📅 到期清倉", "🚨 停損", "其他"]
            for label in sorted(groups, key=lambda k: order.index(k) if k in order else 99):
                lines.append(f"{label} ({len(groups[label])} 檔)")
                for code, name, st_type, bd, sd, bp, sp_, ret in groups[label]:
                    shares = int(PER_TRADE_AMOUNT / bp) if bp > 0 else 0
                    pnl = shares * (sp_ - bp)
                    sign = "+" if pnl >= 0 else ""
                    lines.append(f"  {code} {name} ({st_type[:3]}) 買{fill_date(bd)}→賣{sd[5:]} {sign}{ret:.2f}% ({sign}${pnl:,.0f})")
            week_rets = [r[7] for r in week_closed]
            lines.append(f"本週勝率 {sum(r > 0 for r in week_rets) / len(week_rets) * 100:.0f}% | 平均 {sum(week_rets) / len(week_rets):+.2f}%")

        lines.append("\n====================\n")

        # B. 抓取【歷史平倉】戰績統計
        cursor.execute("SELECT buy_price, sell_price, return_rate FROM sim_trades WHERE status = 'CLOSED';")
        closed = cursor.fetchall()

        lines.append("📈 【歷史已平倉戰績彙整】")
        if not closed:
            lines.append("尚無已平倉交易紀錄")
        else:
            total_trades = len(closed)
            wins = 0
            total_pnl = 0

            for buy_p, sell_p, ret_rate in closed:
                buy_p, sell_p = float(buy_p), float(sell_p)
                shares = int(PER_TRADE_AMOUNT / buy_p)
                pnl = (shares * sell_p) - (shares * buy_p)
                total_pnl += pnl
                if pnl > 0: wins += 1

            win_rate = (wins / total_trades) * 100
            pnl_emoji = "🎉" if total_pnl >= 0 else "📉"

            lines.append(f"🔹 總已平倉筆數: {total_trades} 筆")
            lines.append(f"🏆 平倉勝率 (Win Rate): {win_rate:.1f}% ({wins}勝 / {total_trades - wins}敗)")
            lines.append(f"{pnl_emoji} 累計淨損益: ${total_pnl:+,.0f} 元")

        cursor.close()
        conn.close()
        return "\n".join(lines)

    except Exception as e:
        return f"⚠️ 讀取模擬倉報表時發生錯誤: {e}"

# -----------------------------------------------------------------------------
# 3. 查詢單檔股票 (公開無 Token 請求，避免占用配額)
# -----------------------------------------------------------------------------
def query_single_stock(user_input):
    """查詢單檔股票的即時 MACD 動能狀態"""
    global STOCK_MAP
    if not STOCK_MAP: update_stock_map()

    stock_id = user_input
    stock_name = ""

    if user_input in STOCK_MAP and not user_input.isdigit():
        stock_id = STOCK_MAP[user_input]
        stock_name = user_input
    elif user_input in STOCK_MAP and user_input.isdigit():
        stock_name = STOCK_MAP[user_input]

    start_date = (datetime.datetime.now() - datetime.timedelta(days=60)).strftime("%Y-%m-%d")
    url = f"https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockPrice&data_id={stock_id}&start_date={start_date}"

    try:
        res = requests.get(url, timeout=5)
        if res.status_code == 200 and res.json().get("data"):
            data = res.json()["data"]
            if len(data) >= 30:
                df = pd.DataFrame(data).rename(columns={'close': 'Close', 'Trading_Volume': 'Volume'})
                df['Close'] = pd.to_numeric(df['Close'], errors='coerce')
                df = df.dropna(subset=['Close'])

                exp1 = df['Close'].ewm(span=12, adjust=False).mean()
                exp2 = df['Close'].ewm(span=26, adjust=False).mean()
                df['DIF'] = exp1 - exp2
                df['MACD'] = df['DIF'].ewm(span=9, adjust=False).mean()
                df['OSC'] = df['DIF'] - df['MACD']

                latest = df.iloc[-1]
                prev = df.iloc[-2]
                close = float(latest['Close'])
                prev_close = float(prev['Close'])
                pct = ((close - prev_close) / prev_close) * 100
                osc_today = float(latest['OSC'])
                osc_prev = float(prev['OSC'])

                if osc_today < 0 and osc_today > osc_prev:
                    macd_status = "📉 綠柱縮短 (空方衰退/轉折中)"
                elif osc_today > 0 and osc_prev <= 0:
                    macd_status = "💥 紅柱第1天 (剛起漲轉折)"
                elif osc_today > 0 and osc_today > osc_prev:
                    macd_status = "🔥 紅柱擴態強 (多頭動態強)"
                elif osc_today > 0:
                    macd_status = "⚠️ 紅柱縮短中 (多頭力道減弱)"
                else:
                    macd_status = "❄️ 空頭控盤中 (綠柱)"

                display_title = f"{stock_id} {stock_name}".strip()
                return (
                    f"📊 【個股即時解析 - {display_title}】\n"
                    f"--------------------\n"
                    f"🔹 最新收盤: {close:.2f} ({pct:+.2f}%)\n"
                    f"🔹 MACD狀態: {macd_status}\n"
                    f"🔹 當日成交量: {int(latest['Volume'])/1000:.0f} 張"
                )
    except Exception as e:
        print(f"❌ [Query Log] 查詢失敗: {e}", flush=True)
        
    return f"⚠️ 無法取得個股 [{user_input}] 的數據，請確認名稱或代號是否正確。"

# -----------------------------------------------------------------------------
# 4. Flask 路由與事件處理
# -----------------------------------------------------------------------------
@app.route("/", methods=['GET'])
def home():
    return "OK - LINE Bot Running!", 200

@app.route("/callback", methods=['POST'])
def callback():
    signature = request.headers.get('X-Line-Signature', '')
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return 'OK', 200

# 🚬 撿煙頭網頁：結果快取 12 小時；過期或 ?refresh=1 時在背景重抓，網頁先顯示舊資料加「更新中」，不會卡住
#    最後一份網頁也存在資料庫 (netnet_cache)，Render 休眠或重新部署後記憶體清空，仍有舊資料可先顯示
_NETNET_CACHE = {"html": None, "at": None, "running": False, "error": None, "failed_at": None, "db_checked": False}
_NETNET_LOCK = threading.Lock()
NETNET_CACHE_HOURS = 12
NETNET_RELOAD_SEC = 15   # 更新中時，網頁幾秒後自動重新整理
NETNET_RETRY_MIN = 10    # 更新失敗後幾分鐘內不自動重試 (避免資料源掛掉時一直重抓)；?refresh=1 可立刻重試

def _tw_now():
    return datetime.datetime.utcnow() + datetime.timedelta(hours=8)

def _netnet_refresh():
    import net_net
    now = _tw_now()
    try:
        html = net_net.build_page(now.strftime("%Y-%m-%d %H:%M"))
        with _NETNET_LOCK:
            _NETNET_CACHE.update(html=html, at=now, error=None, failed_at=None)
        print("✅ [NetNet] 背景更新完成", flush=True)
    except Exception as e:
        print(f"❌ [NetNet] 篩選失敗: {e}", flush=True)
        with _NETNET_LOCK:
            _NETNET_CACHE.update(error=str(e)[:150], failed_at=_tw_now())
    finally:
        with _NETNET_LOCK:
            _NETNET_CACHE["running"] = False

def _netnet_start_refresh():
    """已經在更新就不重複開"""
    with _NETNET_LOCK:
        if _NETNET_CACHE["running"]:
            return
        _NETNET_CACHE["running"] = True
    threading.Thread(target=_netnet_refresh, daemon=True).start()

@app.route("/netnet", methods=['GET'])
def netnet_page():
    import net_net
    import html as _h
    tw_now = _tw_now()

    # 主機剛醒來：記憶體是空的，先從資料庫拿上一份
    with _NETNET_LOCK:
        need_db = not _NETNET_CACHE["html"] and not _NETNET_CACHE["db_checked"]
        _NETNET_CACHE["db_checked"] = True
    if need_db:
        html, at = net_net.load_saved_page()
        if html:
            with _NETNET_LOCK:
                if not _NETNET_CACHE["html"]:
                    _NETNET_CACHE.update(html=html, at=datetime.datetime.strptime(at, "%Y-%m-%d %H:%M"))

    with _NETNET_LOCK:
        at, failed_at = _NETNET_CACHE["at"], _NETNET_CACHE["failed_at"]
    fresh = at and (tw_now - at).total_seconds() < NETNET_CACHE_HOURS * 3600
    recently_failed = failed_at and (tw_now - failed_at).total_seconds() < NETNET_RETRY_MIN * 60
    if request.args.get("refresh") == "1" or (not fresh and not recently_failed):
        _netnet_start_refresh()

    with _NETNET_LOCK:
        html, at, running, error = (_NETNET_CACHE[k] for k in ("html", "at", "running", "error"))
    headers = {"Content-Type": "text/html; charset=utf-8"}

    if not html:   # 完全沒有舊資料 (第一次使用)
        if running:
            return net_net.waiting_page("第一次產生名單中，約需 5 秒～1 分鐘，頁面會自動重新整理…", NETNET_RELOAD_SEC), 200, headers
        return net_net.waiting_page(f"⚠️ 撿煙頭篩選失敗：{error}（{NETNET_RETRY_MIN} 分鐘後打開會自動再試，"
                                    f"或在網址後加 ?refresh=1 立刻重試）", 0), 500, headers

    shown = at.strftime("%Y-%m-%d %H:%M")
    style = "background:#e8f1ff;padding:8px 10px;border-radius:6px;font-size:13px;margin-bottom:8px"
    if running:
        banner = f"<p style='{style}'>🔄 更新中…目前顯示的是 {shown} 的資料，完成後頁面會自動重新整理</p>"
        return net_net.with_banner(html, banner, NETNET_RELOAD_SEC), 200, headers
    if error:
        banner = (f"<p style='{style};background:#fff4d6'>⚠️ 上次更新失敗：{_h.escape(error)}。"
                  f"目前顯示的是 {shown} 的資料（{NETNET_RETRY_MIN} 分鐘後會自動再試，或加 ?refresh=1 立刻重試）</p>")
        return net_net.with_banner(html, banner), 200, headers
    return html, 200, headers

def background_job():
    """在背景執行選股任務與模擬倉運算的封裝函式"""
    # 1. 執行每日 AI 選股與 LINE 推播
    try:
        from cron_job import run_precalculation
        run_precalculation()
        print("✅ [Background] 後台 AI 選股與推播順利完成！", flush=True)
    except Exception as e:
        print(f"❌ [Background] 後台選股執行失敗: {e}", flush=True)

    # 2. 執行模擬倉更新與計算 (獨立隔離，避免互相干擾)
    try:
        init_sim_db()
        process_simulation()
        print("✅ [Background] 後台模擬倉結算與掃描順利完成！", flush=True)
    except Exception as e:
        print(f"❌ [Background] 後台模擬倉執行失敗: {e}", flush=True)

@app.route("/run-job", methods=['GET', 'POST'])
def trigger_job():
    """cron-job.org 呼叫的端點"""
    print("⏰ [Cron Endpoint] 收到觸發請求，立即響應並丟至後台執行...", flush=True)
    thread = threading.Thread(target=background_job)
    thread.start()
    return "✅ 任務已在後台啟動！", 200

# 🚬 撿煙頭每日持股檢查：cron-job.org 每個交易日收盤後打這裡 (建議台灣時間 17:00 以後)，結果用 LINE 推播
#    跟 MACD 的 /run-job 分開，互不影響。?dry=1 只回傳文字不推播 (手動測試用)；?force=1 同一天重跑
def _netnet_daily(force):
    try:
        import netnet_portfolio
        msg = netnet_portfolio.run_daily(push_fn=lambda t: line_bot_api.broadcast(TextSendMessage(text=t)), force=force)
        print(f"✅ [NetNet Daily] {msg[:80]}", flush=True)
    except Exception as e:
        print(f"❌ [NetNet Daily] 失敗: {e}", flush=True)
        try:
            line_bot_api.broadcast(TextSendMessage(text=f"🚬 撿煙頭每日檢查失敗：{str(e)[:200]}"))
        except Exception:
            pass

@app.route("/netnet-check", methods=['GET', 'POST'])
def netnet_check():
    force = request.args.get("force") == "1"
    if request.args.get("dry") == "1":
        import netnet_portfolio
        return netnet_portfolio.run_daily(dry=True), 200, {"Content-Type": "text/plain; charset=utf-8"}
    threading.Thread(target=_netnet_daily, args=(force,), daemon=True).start()
    return "✅ 撿煙頭每日檢查已在後台啟動", 200

# 📉 錯殺股 (大跌撿好股) 每日檢查：cron-job.org 每個交易日台灣時間 17:00 以後打這裡。平常沒事不推播，
#    大盤跌 15% 預告一次、跌超過 20% 每天推錯殺名單。跟 MACD、撿煙頭互相獨立。?dry=1 試跑；?force=1 同一天重跑
def _dip_daily(force):
    try:
        import dip_alert
        msg = dip_alert.run_daily(push_fn=lambda t: line_bot_api.broadcast(TextSendMessage(text=t)), force=force)
        print(f"✅ [Dip Daily] {msg[:80]}", flush=True)
    except Exception as e:
        print(f"❌ [Dip Daily] 失敗: {e}", flush=True)
        try:
            line_bot_api.broadcast(TextSendMessage(text=f"📉 錯殺股每日檢查失敗：{str(e)[:200]}"))
        except Exception:
            pass

@app.route("/dip-check", methods=['GET', 'POST'])
def dip_check():
    force = request.args.get("force") == "1"
    if request.args.get("dry") == "1":
        import dip_alert
        return dip_alert.run_daily(dry=True), 200, {"Content-Type": "text/plain; charset=utf-8"}
    threading.Thread(target=_dip_daily, args=(force,), daemon=True).start()
    return "✅ 錯殺股每日檢查已在後台啟動", 200

# 📈 VIX 恐慌指數提醒：cron-job.org 建議每天台灣時間 08:00 打一次 (美股已收盤)，也可以每小時打 (不會重複推)。
#    20～30 進區推一次、30 以上緊急每天推、降回 20 以下推一次。跟其他策略互相獨立。?dry=1 試跑；?force=1 緊急區同一天再推一次
def _vix_check(force):
    try:
        import vix_alert
        msg = vix_alert.run_check(push_fn=lambda t: line_bot_api.broadcast(TextSendMessage(text=t)), force=force)
        print(f"✅ [VIX] {msg[:80]}", flush=True)
    except Exception as e:
        print(f"❌ [VIX] 失敗: {e}", flush=True)

@app.route("/vix-check", methods=['GET', 'POST'])
def vix_check():
    force = request.args.get("force") == "1"
    if request.args.get("dry") == "1":
        import vix_alert
        return vix_alert.run_check(dry=True), 200, {"Content-Type": "text/plain; charset=utf-8"}
    threading.Thread(target=_vix_check, args=(force,), daemon=True).start()
    return "✅ VIX 檢查已在後台啟動", 200

def _dip_now_push(user_id):
    """LINE「錯殺」：抓資料要十幾秒，先回「掃描中」，算完再推給這個人"""
    try:
        import dip_alert
        text = dip_alert.now_report()
    except Exception as e:
        text = ("📉 錯殺股名單這次沒抓到資料，通常是證交所／櫃買／Yahoo 網站一時連線不穩，"
                f"請過幾分鐘再輸入「錯殺」一次。\n（技術訊息：{str(e)[:150]}）")
    line_bot_api.push_message(user_id, TextSendMessage(text=text))

@handler.add(MessageEvent, message=TextMessage)
def handle_message(event):
    user_msg = event.message.text.strip()
    
    # 🎯 模擬倉與勝率戰報查詢 (支援多種常見關鍵字)
    if user_msg in ["模擬倉", "持倉", "模擬倉持倉", "勝率", "戰績", "戰報"]:
        report = get_sim_portfolio_report()
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=report))
    
    elif "選股" in user_msg or "推薦" in user_msg:
        report = get_report_by_date("LATEST")
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=report))
    
    elif "歷史" in user_msg or re.match(r'^\d{8}$', user_msg):
        date_key = user_msg if re.match(r'^\d{8}$', user_msg) else "LATEST"
        report = get_report_by_date(date_key)
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"📜 歷史選股查詢結果 ({date_key}):\n\n" + report))
        
    elif user_msg in ["煙頭", "撿煙頭", "netnet"]:
        url = request.host_url.replace("http://", "https://") + "netnet"
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=f"🚬 撿煙頭選股名單：\n{url}"))

    elif user_msg.startswith(("煙頭買", "煙頭賣", "煙頭持股")):
        # 撿煙頭實際持股登記 (要放在單檔查詢前面，不然「煙頭買 4432 15.8」會被當成查股票)
        try:
            import netnet_portfolio
            reply_msg = netnet_portfolio.handle_line_command(user_msg, STOCK_MAP)
        except Exception as e:
            reply_msg = f"🚬 撿煙頭持股指令失敗：{str(e)[:200]}"
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))

    elif user_msg in ["錯殺", "錯殺股"]:
        threading.Thread(target=_dip_now_push, args=(event.source.user_id,), daemon=True).start()
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text="📉 錯殺股名單掃描中，約 20 秒後傳給你（換季後第一次會久一點）"))

    elif user_msg.startswith(("錯殺買", "錯殺賣", "錯殺持股")):
        # 錯殺股持股登記 (要放在單檔查詢前面)
        try:
            import dip_alert
            reply_msg = dip_alert.handle_line_command(user_msg, STOCK_MAP)
        except Exception as e:
            reply_msg = f"📉 錯殺股持股指令失敗：{str(e)[:200]}"
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))

    elif user_msg.upper() in ["VIX", "恐慌指數", "恐慌"]:
        try:
            import vix_alert
            reply_msg = vix_alert.now_report()
        except Exception as e:
            reply_msg = f"📈 VIX 這次沒抓到資料，請過幾分鐘再試。（{str(e)[:150]}）"
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))

    elif re.match(r'^\d{4}$', user_msg) or (len(user_msg) >= 2 and not user_msg.isdigit()):
        reply_msg = query_single_stock(user_msg)
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply_msg))
        
    else:
        hint = (
            "🤖 AI 選股機器人使用指南：\n"
            "1. 輸入「選股」：查看今日 Top 200 加分精選強勢股\n"
            "2. 輸入「戰報」或「模擬倉」：查看持倉明細與回測勝率\n"
            "3. 輸入「代號或中文名」(如 2606 或 裕民)：即時解析單檔動態\n"
            "4. 輸入「8位西元年日期」(如 20260825)：查詢歷史選股紀錄\n"
            "5. 輸入「煙頭」：開啟撿煙頭選股網頁\n"
            "6. 撿煙頭實際持股：「煙頭買 4432 15.8 2000」登記買進 (股數可省略)、"
            "「煙頭賣 4432 18.5」登記賣出、「煙頭持股」查看\n"
            "7. 輸入「錯殺」：大跌時被錯殺的好股票名單；「錯殺買 6261 62.2 5」登記買進、「錯殺賣 6261 80」、「錯殺持股」\n"
            "8. 輸入「VIX」或「恐慌指數」：看美股恐慌指數 (20～30 注意、30 以上緊急會自動推播)"
        )
        line_bot_api.reply_message(event.reply_token, TextSendMessage(text=hint))

if __name__ == "__main__":
    update_stock_map()
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
