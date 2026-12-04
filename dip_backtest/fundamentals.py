"""錯殺股的基本面檢查：最新月營收 (證交所/櫃買 OpenAPI) 與前三季 EPS 跟去年比 (公開資訊觀測站)。
存在 cache_fund/，同一天重跑不重抓。"""
import os, json, datetime, re
from html.parser import HTMLParser
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CF = os.path.join(HERE, "cache_fund")
os.makedirs(CF, exist_ok=True)
H = {"User-Agent": "Mozilla/5.0"}


def _cached(name, fn):
    p = os.path.join(CF, name + ".json")
    if os.path.exists(p):
        return json.load(open(p, encoding="utf-8"))
    v = fn()
    json.dump(v, open(p, "w", encoding="utf-8"), ensure_ascii=False)
    return v


def num(s):
    try:
        return float(str(s).replace(",", "").strip())
    except Exception:
        return None


def revenue():
    """{代號: {名稱, 月份, 月營收YoY%, 累計YoY%}}"""
    today = datetime.date.today().isoformat()
    out = {}
    for url in ("https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
                "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"):
        rows = _cached(f"rev_{url[-1]}_{today}", lambda: requests.get(url, headers=H, timeout=60).json())
        for r in rows:
            out[r["公司代號"]] = {"名稱": r.get("公司名稱"), "月份": r.get("資料年月"),
                               "月營收YoY%": num(r.get("營業收入-去年同月增減(%)")),
                               "累計YoY%": num(r.get("累計營業收入-前期比較增減(%)"))}
    return out


class _T(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables, self.row, self.cell, self.inc = [], None, "", False

    def handle_starttag(self, t, a):
        if t == "table":
            self.tables.append([])
        elif t == "tr":
            self.row = []
        elif t in ("td", "th"):
            self.inc, self.cell = True, ""

    def handle_endtag(self, t):
        if t in ("td", "th") and self.row is not None:
            self.row.append(self.cell.strip()); self.inc = False
        elif t == "tr" and self.row is not None and self.tables:
            self.tables[-1].append(self.row); self.row = None

    def handle_data(self, d):
        if self.inc:
            self.cell += d


def eps(roc_year, season):
    """{代號: 累計基本每股盈餘}（各產業格式的表全部合併）"""
    def get():
        out = {}
        for typek in ("sii", "otc"):
            res = requests.post("https://mopsov.twse.com.tw/mops/web/ajax_t163sb04", headers=H, timeout=120,
                                data={"encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "isQuery": "Y",
                                      "TYPEK": typek, "year": roc_year, "season": f"{season:02d}"})
            res.raise_for_status()
            p = _T(); p.feed(res.text)
            for t in p.tables:
                if not t or "公司代號" not in t[0]:
                    continue
                head = t[0]
                col = next((i for i, h in enumerate(head) if "基本每股盈餘" in h), None)
                if col is None:
                    continue
                for r in t[1:]:
                    if len(r) == len(head) and r[0] != "公司代號":
                        out[r[0]] = num(r[col])
        if not out:
            raise RuntimeError(f"觀測站 {roc_year}Q{season} 損益表抓不到")
        return out
    return _cached(f"eps_{roc_year}Q{season}", get)


if __name__ == "__main__":
    r = revenue(); print(len(r), r.get("2330"))
    e = eps(115, 3); print(len(e), e.get("2330"), e.get("6176"))
