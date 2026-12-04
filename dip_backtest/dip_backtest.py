"""
錯殺股 (大跌撿好股) 回測
========================
規則 (全部是固定數字，參數集中在 Params)：

  何時開始找：加權指數比過去 250 個交易日 (約一年) 的最高點跌超過 mkt_drop (預設 20%)
  找誰 (每天收盤後檢查，隔天收盤買)：
      1. 過去 div_years (預設 5) 個完整年度「每年都有配現金股利」 → 代表獲利穩定
      2. 殖利率 = 前 3 個完整年度現金股利的「中位數」÷ 股價 ≥ min_yield (預設 5%)
         (用中位數，一次性的特別股利不會把殖利率灌高)
      3. 自己比一年內高點跌超過 stock_drop (預設 30%)，而且跌得比大盤多 (被錯殺)
      4. 近 60 天平均每天成交金額 ≥ 1,000 萬 (太冷門的不買)
      符合的照殖利率由高到低排，每天最多買 max_new_per_day 檔 (預設 1，分批買)，最多同時 slots 檔 (預設 5)
      每檔 = 當下總資產 ÷ slots
  何時賣 (收盤後檢查，隔天收盤賣)，任一成立：
      - 漲回：還原股價 ≥ 買進時那檔的一年高點 × target (預設 0.9，漲回高點九成)
      - 時間：持有滿 hold_days 天 (預設 365)
  沒買股票的錢：idle = "cash" 放現金 (0 利息)，或 "0050" 平常抱 0050、要買錯殺股時賣 0050 換
  成本：買 0.1425%、賣 0.1425% + 證交稅 0.3% (0050 是 0.1%)；min_fee 可設最低手續費 (小額零股用)

資料：Yahoo Finance 日線 (fetch_yahoo.py 抓)，用「還原股價」算報酬 (含股利)。
     減資、配股 Yahoo 常沒還原，單日漲跌超過漲跌停 (2015/6 前 7%、之後 10%) 視為公司行動、當天報酬算 0。
限制：Yahoo 沒有已下市股票 → 倖存者偏差 (大跌後倒掉的公司不在名單裡，結果偏樂觀)；
     假設收盤價買得到賣得掉；股利只看 Yahoo 的除息紀錄。
"""
import os, sys, json, glob, math, datetime
from dataclasses import dataclass, replace, asdict
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")


@dataclass
class Params:
    mkt_drop: float = 0.20
    stock_drop: float = 0.30
    min_yield: float = 0.05
    div_years: int = 5
    target: float = 0.90
    hold_days: int = 365
    slots: int = 5
    max_new_per_day: int = 1
    min_turnover: float = 1e7
    idle: str = "cash"          # "cash" or "0050"
    capital: float = 1_000_000
    min_fee: float = 0.0        # 最低手續費 (元)
    int_shares: bool = False    # 用整數股 (零股) 買
    # 停利方式：target = 漲回一年高點 × target；fixed = 賺 tp 就賣；trail = 賺到 trail_trigger 後，從最高點回落 trail_pct 賣；
    #          ma = 賺到 trail_trigger 後跌破 ma_n 日線賣；target+trail = target 或 trail 先到先賣 (都另外有 hold_days 時間到)
    exit_mode: str = "target"
    tp: float = 0.30
    trail_trigger: float = 0.20
    trail_pct: float = 0.10
    ma_n: int = 20
    stop_loss: float = 0.0      # > 0：還原股價比買進時跌超過這個比例就賣 (例如 0.2 = 跌 20%)
    # 其他停損 (stop_mode)：atr = 跌破 買進價 − k×ATR；chandelier = 跌破 買進後最高價 − k×ATR；trail = 從買進後最高點回落 k；
    #   ma = 站上 n 日線後又跌破；prior_low = 跌破買進前 n 天的最低價；time = 持有 n 天還在買進價以下；
    #   mkt_low = 加權指數跌破買進時近 60 天低點的 (1−k)
    stop_mode: str = ""
    stop_k: float = 0.0
    stop_n: int = 0


BUY_FEE, SELL_FEE, TAX_STOCK, TAX_ETF = 0.001425, 0.001425, 0.003, 0.001


# =============================================================================
# 資料
# =============================================================================
class Data:
    def __init__(self, start="2000-01-01"):
        tw = json.load(open(os.path.join(CACHE, "TWII.json")))
        twii = pd.Series(tw["close"], index=pd.to_datetime(tw["date"]), dtype=float).dropna()
        twii = twii[~twii.index.duplicated()]
        self.cal = twii.index[twii.index >= start]
        self.twii = twii.reindex(self.cal).ffill()
        adj, close, vol, div, names = {}, {}, {}, {}, []
        for f in sorted(glob.glob(os.path.join(CACHE, "*.json"))):
            code = os.path.basename(f)[:-5]
            if code == "TWII":
                continue
            d = json.load(open(f))
            if not d.get("symbol"):
                continue
            idx = pd.to_datetime(d["date"])
            df = pd.DataFrame({"adj": d["adj"], "close": d["close"], "vol": d["volume"]}, index=idx, dtype=float)
            df = df[~df.index.duplicated()].dropna(subset=["close"])
            df = df[df["close"] > 0]
            if len(df) < 30:
                continue
            adj[code], close[code], vol[code] = df["adj"], df["close"], df["vol"]
            if d["div"]:
                s = pd.Series(d["div"], dtype=float)
                s.index = pd.to_datetime(s.index)
                div[code] = s.groupby(level=0).sum()
        self.codes = sorted(adj)
        A = pd.DataFrame(adj).reindex(self.cal)
        C = pd.DataFrame(close).reindex(self.cal)
        V = pd.DataFrame(vol).reindex(self.cal)
        self.traded = C.notna() & (V.fillna(0) > 0)
        self.close = C.ffill()
        # 還原指數：日報酬超過漲跌停視為沒還原的公司行動 → 當天算 0
        r = A.ffill().pct_change(fill_method=None)
        limit = pd.Series(np.where(self.cal < pd.Timestamp("2015-06-01"), 0.075, 0.105), index=self.cal)
        bad = r.abs().gt(limit, axis=0)
        self.n_fixed = int(bad.sum().sum())
        r = r.mask(bad, 0.0).fillna(0.0)
        self.adj = (1 + r).cumprod().where(A.ffill().notna())   # 上市前 NaN
        self.listed = self.adj.notna()
        # 股利：除息日放到當天或之後第一個交易日
        D = pd.DataFrame(0.0, index=self.cal, columns=self.codes)
        for c, s in div.items():
            pos = self.cal.searchsorted(s.index)
            for p, amt in zip(pos, s.values):
                if p < len(self.cal):
                    D.iat[p, D.columns.get_loc(c)] += amt
        self.div_year = D.groupby(D.index.year).sum()          # 年 × 代號
        med = self.div_year.rolling(3).median().shift(1)        # 前 3 個完整年度的中位數
        self.div_med = med.reindex(self.cal.year).set_axis(self.cal)
        self.turnover = (self.close * V.fillna(0)).rolling(60, min_periods=40).mean()
        hi = self.adj.rolling(250, min_periods=200).max()
        self.hi = hi
        self.dd = self.adj / hi - 1
        mh = self.twii.rolling(250, min_periods=200).max()
        self.mkt_dd = self.twii / mh - 1
        # 0050 (含股利)。Yahoo 的 0050 從 2009 年才有，之前用「加權指數 + 每年 3.5% 股利」估算接起來
        e = self.adj["0050"].dropna()
        est = self.twii * np.exp(np.log(1.035) * (self.cal - self.cal[0]).days / 365.25)
        est = est[est.index < e.index[0]] / est.loc[:e.index[0]].iloc[-1] * e.iloc[0]
        self.b0050 = pd.concat([est, e]).reindex(self.cal).ffill()
        self.b0050_real_from = e.index[0]

    def paid_years_ok(self, years):
        """(年, 代號) → 前 years 個完整年度每年都有配現金"""
        paid = self.div_year > 0
        ok = {}
        for y in self.div_year.index:
            prev = [yy for yy in range(y - years, y)]
            if all(p in paid.index for p in prev):
                ok[y] = paid.loc[prev].all()
            else:
                ok[y] = pd.Series(False, index=self.div_year.columns)
        return pd.DataFrame(ok).T


# =============================================================================
# 模擬
# =============================================================================
def run(data, p: Params, start, end=None, keep_log=False, gate=None, only=None, ladder=None, cap_series=None,
        fair=None, fair_k=1.0, entry_ok=None, fund_stop=None):
    """fair：合理價表 (日期 × 代號，原始股價單位)，收盤 ≥ 合理價 × fair_k 就賣 (取代漲回高點)；
    entry_ok：日期 × 代號 True/False，額外的買進條件 (例如合理價離現價還有 30% 以上)"""
    return _run(data, p, start, end, gate, only, ladder, cap_series, fair, fair_k, entry_ok, fund_stop)


def _run(data, p, start, end, gate, only, ladder, cap_series, fair, fair_k, entry_ok, fund_stop):
    """gate：每天能不能買的 True/False (None = 大盤跌超過 mkt_drop)；only：只買這一檔 (例如 0050)
    ladder：分批，[(大盤跌幅, 最多持有幾檔), ...]，例如 [(0.2, 2), (0.3, 4), (0.4, 5)]"""
    cal = data.cal[(data.cal >= pd.Timestamp(start)) & ((data.cal <= pd.Timestamp(end)) if end else True)]
    paid = data.paid_years_ok(p.div_years)
    ylds = data.div_med / data.close
    adj, close, traded = data.adj, data.close, data.traded
    use_etf = p.idle == "0050" and data.b0050 is not None

    def fee(amount):
        return max(p.min_fee, amount * BUY_FEE) if amount > 0 else 0.0

    cash, etf_units = p.capital, 0.0
    pos, trades, curve = {}, [], []
    pend_buy, pend_sell = [], []

    def etf_px(d):
        v = data.b0050.get(d) if use_etf else np.nan
        return v if v == v else None

    def to_etf(d):
        nonlocal cash, etf_units
        px = etf_px(d)
        if px and cash > 1:
            spend = cash - fee(cash)
            if spend > 0:
                etf_units += spend / px
                cash = 0.0

    def from_etf(d, need):
        nonlocal cash, etf_units
        px = etf_px(d)
        if not px or etf_units <= 0 or need <= cash:
            return
        gross = min(etf_units * px, (need - cash) / (1 - SELL_FEE - TAX_ETF) + p.min_fee)
        etf_units -= gross / px
        cash += gross - fee(gross) - gross * TAX_ETF

    for i, d in enumerate(cal):
        # ---- 執行昨天決定的賣出 ----
        for code, why in pend_sell:
            if code not in pos or not traded.at[d, code]:
                continue
            ps = pos[code]
            val = ps["units"] * adj.at[d, code]
            got = val - fee(val) - val * TAX_STOCK
            cash += got
            trades.append({"code": code, "buy": ps["day"].date(), "sell": d.date(), "days": (d - ps["day"]).days,
                           "ret_pct": (got / ps["cost"] - 1) * 100, "why": why, "buy_dd": ps["buy_dd"],
                           "mkt_dd": ps["mkt_dd"], "yield": ps["yield"]})
            del pos[code]
        pend_sell = [(c, w) for c, w in pend_sell if c in pos]
        # ---- 執行昨天決定的買進 ----
        if pend_buy:
            equity = cash + etf_units * (etf_px(d) or 0) + sum(ps["units"] * adj.at[d, c] for c, ps in pos.items())
            for code, info in pend_buy:
                if code in pos or len(pos) >= p.slots or not traded.at[d, code]:
                    continue
                alloc = equity / p.slots
                from_etf(d, alloc)
                alloc = min(alloc, cash)
                px_raw = close.at[d, code]
                if p.int_shares:
                    sh = math.floor((alloc - p.min_fee) / (px_raw * (1 + BUY_FEE)))
                    spend = sh * px_raw
                else:
                    spend = (alloc - p.min_fee) / (1 + BUY_FEE) if p.min_fee else alloc / (1 + BUY_FEE)
                if spend <= 0:
                    continue
                cost = spend + fee(spend)
                if cost > cash + 1e-6:
                    continue
                cash -= cost
                pos[code] = {"units": spend / adj.at[d, code], "day": d, "cost": cost, "a0": adj.at[d, code],
                             "peak": adj.at[d, code], "above": False, **info}
                if p.stop_mode:
                    _stop_init(data, p, d, code, pos[code])
            pend_buy = []
        if use_etf:
            to_etf(d)

        # ---- 收盤後檢查：要賣的 ----
        if p.exit_mode == "ma" and not hasattr(data, f"_ma{p.ma_n}"):
            setattr(data, f"_ma{p.ma_n}", adj.rolling(p.ma_n).mean())
        for code, ps in pos.items():
            a = adj.at[d, code]
            ps["peak"] = max(ps["peak"], a)
            armed = ps["peak"] >= ps["a0"] * (1 + p.trail_trigger)
            hit = None
            fv = fair.at[d, code] if fair is not None and code in fair.columns else np.nan
            if fair is not None:
                if fv == fv and close.at[d, code] >= fv * fair_k:
                    hit = "到合理價"
            elif p.exit_mode in ("target", "target+trail") and a >= ps["target"]:
                hit = "漲回"
            elif p.exit_mode == "fixed" and a >= ps["a0"] * (1 + p.tp):
                hit = "停利"
            elif p.exit_mode in ("trail", "target+trail") and armed and a <= ps["peak"] * (1 - p.trail_pct):
                hit = "回落停利"
            elif p.exit_mode == "ma" and armed and a < getattr(data, f"_ma{p.ma_n}").at[d, code]:
                hit = "破均線停利"
            if not hit and p.stop_loss and a <= ps["a0"] * (1 - p.stop_loss):
                hit = "停損"
            if not hit and p.stop_mode:
                hit = _stop_hit(data, p, d, code, ps, a)
            if not hit and fund_stop is not None and code in fund_stop.columns and bool(fund_stop.at[d, code])                     and not bool(fund_stop.at[ps["day"], code]):
                hit = "基本面停損"
            if hit:
                pend_sell.append((code, hit))
            elif (d - ps["day"]).days >= p.hold_days:
                pend_sell.append((code, "時間到"))
            elif not data.listed.at[d, code] or (i + 1 < len(cal) and not data.listed.at[cal[i + 1], code]):
                pend_sell.append((code, "資料結束"))
        # ---- 收盤後檢查：要買的 ----
        mdd = data.mkt_dd.at[d]
        cap = p.slots if ladder is None else max([n for t, n in ladder if mdd <= -t] or [0])
        if cap_series is not None:
            cap = int(cap_series.get(d, 0))
        free = min(cap, p.slots) - len(pos)
        open_ = bool(gate.get(d, False)) if gate is not None else mdd <= -p.mkt_drop
        if open_ and free > 0 and only:
            if only not in pos and traded.at[d, only]:
                pend_buy.append((only, {"target": data.hi.at[d, only] * p.target, "buy_dd": data.dd.at[d, only],
                                        "mkt_dd": mdd, "yield": 0.0}))
        elif open_ and free > 0:
            row_dd = data.dd.loc[d]
            ok = (row_dd <= -p.stock_drop) & (row_dd < mdd) & (ylds.loc[d] >= p.min_yield) \
                & (data.turnover.loc[d] >= p.min_turnover) & traded.loc[d]
            if d.year in paid.index:
                ok &= paid.loc[d.year].reindex(ok.index).fillna(False).astype(bool)
            ok &= ~ok.index.str.startswith("0")          # 不買 ETF
            if entry_ok is not None:
                ok &= entry_ok.loc[d].reindex(ok.index).fillna(False).astype(bool)
            cand = ok[ok].index.difference(list(pos))
            if len(cand):
                y = ylds.loc[d, cand].sort_values(ascending=False)
                for code in y.index[: min(free, p.max_new_per_day)]:
                    pend_buy.append((code, {"target": data.hi.at[d, code] * p.target, "buy_dd": row_dd[code],
                                            "mkt_dd": mdd, "yield": y[code]}))

        stock_val = sum(ps["units"] * adj.at[d, c] for c, ps in pos.items())
        etf_val = etf_units * (etf_px(d) or 0)
        curve.append((d, cash + etf_val + stock_val, stock_val, len(pos)))

    cv = pd.DataFrame(curve, columns=["date", "equity", "stock", "n"]).set_index("date")
    tr = pd.DataFrame(trades)
    return cv, tr, pos


def _atr(data):
    if not hasattr(data, "_atr14"):
        data._atr14 = data.adj.diff().abs().rolling(14).mean()     # 只有收盤價，用每日漲跌絕對值平均代替 ATR
    return data._atr14


def _ma(data, n):
    k = f"_ma{n}"
    if not hasattr(data, k):
        setattr(data, k, data.adj.rolling(n).mean())
    return getattr(data, k)


def _stop_init(data, p, d, code, ps):
    m = p.stop_mode
    if m == "atr":
        ps["stop_px"] = ps["a0"] - p.stop_k * _atr(data).at[d, code]
    elif m == "prior_low":
        ps["stop_px"] = data.adj[code].loc[:d].tail(p.stop_n).min()
    elif m == "mkt_low":
        ps["mkt_stop"] = data.twii.loc[:d].tail(p.stop_n or 60).min() * (1 - p.stop_k)


def _stop_hit(data, p, d, code, ps, a):
    m = p.stop_mode
    if m in ("atr", "prior_low"):
        return "停損" if a < ps["stop_px"] else None
    if m == "chandelier":
        return "停損" if a < ps["peak"] - p.stop_k * _atr(data).at[d, code] else None
    if m == "trail":
        return "停損" if a <= ps["peak"] * (1 - p.stop_k) else None
    if m == "ma":
        ma = _ma(data, p.stop_n).at[d, code]
        if a > ma:
            ps["above"] = True
            return None
        return "停損" if ps["above"] else None
    if m == "time":
        return "停損" if (d - ps["day"]).days >= p.stop_n and a < ps["a0"] else None
    if m == "mkt_low":
        return "停損" if data.twii.at[d] < ps["mkt_stop"] else None
    return None


def stats(cv, tr, bench=None):
    yrs = (cv.index[-1] - cv.index[0]).days / 365.25
    eq = cv["equity"]
    out = {
        "總報酬%": (eq.iloc[-1] / eq.iloc[0] - 1) * 100,
        "年化%": ((eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1) * 100,
        "最大回檔%": (eq / eq.cummax() - 1).min() * 100,
        "交易次數": len(tr),
        "勝率%": (tr["ret_pct"] > 0).mean() * 100 if len(tr) else np.nan,
        "每筆平均%": tr["ret_pct"].mean() if len(tr) else np.nan,
        "平均持有天": tr["days"].mean() if len(tr) else np.nan,
        "資金使用率%": (cv["stock"] / cv["equity"]).mean() * 100,
        "有持股天數%": (cv["n"] > 0).mean() * 100,
    }
    if bench is not None:
        b = bench.reindex(cv.index).ffill()
        out["0050年化%"] = ((b.iloc[-1] / b.iloc[0]) ** (1 / yrs) - 1) * 100
        out["0050最大回檔%"] = (b / b.cummax() - 1).min() * 100
    return out


def bench_series(data, start, end=None):
    """0050 還原 (含股利)，扣一次買進手續費"""
    b = data.b0050.dropna()
    b = b[(b.index >= pd.Timestamp(start)) & ((b.index <= pd.Timestamp(end)) if end else True)]
    return b / b.iloc[0]


if __name__ == "__main__":
    data = Data()
    print(f"股票 {len(data.codes)} 檔，修正公司行動 {data.n_fixed} 處")
    p = Params()
    cv, tr, pos = run(data, p, "2009-01-05")
    print(stats(cv, tr, bench_series(data, "2009-01-05")))
    print(tr.to_string())
