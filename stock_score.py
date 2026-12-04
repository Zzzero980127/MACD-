"""
選股評分 (cron_job 實盤與 rescore_backtest 回測共用)：第一階段技術面初篩 + 第二階段籌碼綜合評分。
只做計算，不打 API；輸入的 df 欄位為 date / Open / High / Low / Close / Volume (股數)。
"""

# =============================================================================
# 🔧 扣分機制開關 (2026-10 新增，None / False = 關閉，方便回測比較)
#    起因：10/22 元晶 (外資賣 4,377 張、開高走低收最低) 與環科 (漲停隔天爆量長黑) 都進了策略一
# =============================================================================
# 外資賣超佔當天成交量 ≥ N% 扣分 (用比例而非張數，大小型股才公平)
FOREIGN_SELL_RATIO_PENALTY = [(20.0, 30), (10.0, 15)]
# 長黑殺盤：收黑、實體佔當天振幅 ≥ N 且跌幅 ≤ M% → 扣分
LONG_BLACK_BODY_RATIO = 0.5
LONG_BLACK_MAX_PCT = -2.0
LONG_BLACK_PENALTY = 30
# 帶量攻擊只算收紅 (收盤 > 開盤且上漲)；爆量收黑改扣分
VOLUME_NEEDS_RED = True
VOLUME_BLACK_PENALTY = 15
# 綠柱止跌最低門檻：OSC 改善幅度至少為前一天綠柱的 N 倍，且當天跌幅不可超過 M%；不符只標記不加分
GREEN_MIN_IMPROVE = 0.10
GREEN_MIN_PCT = -2.0

import pandas as pd


def daily_chip_table(df_c):
    """FinMind 三大法人明細 → 每日 total_net / foreign_net / trust_net (張)，依日期排序"""
    df_c = df_c.copy()
    df_c['net_buy'] = (pd.to_numeric(df_c['buy'], errors='coerce').fillna(0) - pd.to_numeric(df_c['sell'], errors='coerce').fillna(0)) / 1000
    daily_total = df_c.groupby('date')['net_buy'].sum().reset_index(name='total_net')
    foreign_df = df_c[df_c['name'].astype(str).str.contains('Foreign|外資', case=False)].groupby('date')['net_buy'].sum().reset_index(name='foreign_net')
    trust_df = df_c[df_c['name'].astype(str).str.contains('Trust|投信', case=False)].groupby('date')['net_buy'].sum().reset_index(name='trust_net')
    return daily_total.merge(foreign_df, on='date', how='left').merge(trust_df, on='date', how='left').fillna(0).sort_values('date')


def add_indicators(df):
    """補上 MACD (DIF / MACD / OSC)、MA5、MA20、Vol_MA5"""
    exp1 = df['Close'].ewm(span=12, adjust=False).mean()
    exp2 = df['Close'].ewm(span=26, adjust=False).mean()
    df['DIF'] = exp1 - exp2
    df['MACD'] = df['DIF'].ewm(span=9, adjust=False).mean()
    df['OSC'] = df['DIF'] - df['MACD']
    df['MA5'] = df['Close'].rolling(window=5).mean()
    df['MA20'] = df['Close'].rolling(window=20).mean()
    df['Vol_MA5'] = df['Volume'].rolling(window=5).mean()
    return df


def day_pct(df):
    return (float(df['Close'].iloc[-1]) - float(df['Close'].iloc[-2])) / float(df['Close'].iloc[-2]) * 100


def technical_reject_reason(df):
    """第一階段初篩：回傳淘汰原因，通過回傳空字串 (df 需已 add_indicators)"""
    latest, prev1 = df.iloc[-1], df.iloc[-2]
    if float(latest['OSC']) <= float(prev1['OSC']):
        return "MACD 未轉折"
    pct_change = day_pct(df)
    if pct_change > 6.5 or pct_change < -5.0:
        return f"漲跌幅過大 ({pct_change:+.2f}%)"
    # 🛑 上影線過長檢測（第一階段直接淘汰極端上影線）
    high_p, low_p = float(latest['High']), float(latest['Low'])
    total_range = high_p - low_p
    upper_shadow = high_p - max(float(latest['Open']), float(latest['Close']))
    if total_range > 0 and (upper_shadow / total_range) > 0.60:
        return f"衝高大砸盤(上影線過長: {(upper_shadow/total_range)*100:.1f}%)"
    return ""


def score_stock(df, today_total=0.0, today_foreign=0.0, prev_foreign=0.0, today_trust=0.0, today_major=0.0):
    """第二階段綜合評分 (法人張數；df 需已 add_indicators)。回傳 (score, tags, is_wash_breakout)"""
    latest, prev1, prev2, prev3 = df.iloc[-1], df.iloc[-2], df.iloc[-3], df.iloc[-4]
    close_price = float(latest['Close'])
    open_p = float(latest['Open'])
    high_p = float(latest['High'])
    low_p = float(latest['Low'])
    pct_change = day_pct(df)

    dif_today = float(latest['DIF'])
    osc_today = float(latest['OSC'])
    osc_p1 = float(prev1['OSC'])
    osc_p2 = float(prev2['OSC'])
    osc_p3 = float(prev3['OSC'])
    today_volume = float(latest['Volume'])
    vol_ma5 = float(latest['Vol_MA5'])

    osc_3day_declining = (osc_p3 > osc_p2) and (osc_p2 > osc_p1)
    is_above_zero_axis = (osc_today > 0) or (dif_today > 0)

    if prev_foreign > 0:
        foreign_surge_valid = (today_foreign >= prev_foreign * 3)
    else:
        foreign_surge_valid = (today_foreign > abs(prev_foreign))

    # 洗盤突破需兼顧主力不可大賣
    is_wash_breakout = (
        is_above_zero_axis and
        osc_3day_declining and
        (osc_today > osc_p1) and
        foreign_surge_valid and
        (1.0 <= pct_change <= 5.5) and
        (today_major >= 0)  # 確保主力沒有大倒貨
    )

    score = 50
    tags = []

    if osc_today > 0 and osc_p1 <= 0:
        score += 15
        tags.append("💥綠轉紅第1天(金叉形)")
    elif osc_today < 0 and osc_p1 < 0:
        # 綠柱只縮一點點、或當天其實在跌 (MACD 是被前一天大漲撐住的) 不算止跌
        weak_turn = GREEN_MIN_IMPROVE is not None and (
            (osc_today - osc_p1) < abs(osc_p1) * GREEN_MIN_IMPROVE or pct_change < GREEN_MIN_PCT)
        if weak_turn:
            tags.append("📉綠柱微縮(不加分)")
        elif (osc_today > osc_p1) and (osc_p2 > osc_p1):
            score += 30
            tags.append("📉綠柱極限止跌V轉")
        else:
            score += 20
            tags.append("📉綠柱止跌")
    elif osc_today > 0 and osc_p1 > 0:
        tags.append("🔥紅柱延伸")

    if close_price >= float(latest['MA20']):
        score += 10
        tags.append("🛡️站上月線")
    elif close_price > float(latest['MA5']):
        score += 5
        tags.append("⚡站上5日線")

    if today_volume >= vol_ma5 * 1.2:
        is_red = close_price > open_p and pct_change > 0
        if is_red or not VOLUME_NEEDS_RED:
            score += 10
            tags.append("🚀帶量攻擊")
        elif close_price < open_p and pct_change < 0:
            score -= VOLUME_BLACK_PENALTY
            tags.append(f"⚠️爆量收黑(-{VOLUME_BLACK_PENALTY}分)")

    if today_total >= 10000:
        score += 25
        tags.append(f"⚡萬張爆買({round(today_total)}張)")
    elif today_total >= 3000:
        score += 15
        tags.append(f"🔥法人大買({round(today_total)}張)")
    elif today_total >= 800:
        score += 10
        tags.append(f"🔄法人買超({round(today_total)}張)")

    if today_foreign > 0 and today_trust > 0:
        score += 10
        tags.append("🤝土洋同買")

    # 🛑 外資賣超扣分 (以佔當天成交量的比例計算)
    if FOREIGN_SELL_RATIO_PENALTY and today_foreign < 0 and today_volume > 0:
        sell_ratio = -today_foreign / (today_volume / 1000) * 100
        for ratio, penalty in FOREIGN_SELL_RATIO_PENALTY:
            if sell_ratio >= ratio:
                score -= penalty
                tags.append(f"⚠️外資賣超{round(-today_foreign)}張(佔量{sell_ratio:.0f}%,-{penalty}分)")
                break

    # 🛑 新增：主力買賣超檢測機制 (解決對倒與倒貨問題)
    if today_major < 0:
        score -= 30
        tags.append("⚠️主力倒貨(-30分)")
    elif today_major > 0 and today_foreign > 0:
        score += 15
        tags.append(f"👑主力外資同買({round(today_major)}張)")

    if is_wash_breakout:
        score += 20
        tags.append("⚡洗盤結束起漲")

    total_range = high_p - low_p
    if total_range > 0:
        # 🛑 中度上影線扣分機制
        upper_shadow = high_p - max(open_p, close_price)
        if upper_shadow / total_range >= 0.40:
            score -= 30
            tags.append("⚠️留長上影線(-30分)")
        # 🛑 長黑殺盤扣分 (開高走低、收在低檔)
        body = open_p - close_price
        if (LONG_BLACK_BODY_RATIO is not None and body > 0 and body / total_range >= LONG_BLACK_BODY_RATIO
                and pct_change <= LONG_BLACK_MAX_PCT):
            score -= LONG_BLACK_PENALTY
            tags.append(f"⚠️長黑殺盤(-{LONG_BLACK_PENALTY}分)")

    return score, tags, is_wash_breakout
