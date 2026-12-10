"""
Pulls full MSCI ACWI ETF holdings + 16-metric Buffett/Technical/Revision data via yfinance,
with financialdatasets.ai fallback for missing fundamentals and net share issuance.
Run locally where outbound internet & yfinance are enabled:
    pip install yfinance pandas requests
    python pull_acwi_yfinance.py   (or: py pull_acwi_yfinance.py)
Then upload the generated `acwi_yfinance_export.csv` back to Gemini.
"""

import io
import os
import sys
import pandas as pd
import requests
import yfinance as yf

ISHARES_ACWI_CSV_URL = (
    "https://www.ishares.com/us/products/239600/ishares-msci-acwi-etf/"
    "1467271812596.ajax?fileType=csv&fileName=ACWI_holdings&dataType=fund"
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}
LOCAL_HOLDINGS_CSV = "ACWI_holdings.csv"
OUTPUT_CSV = "acwi_yfinance_export.csv"

FD_API_KEY = os.getenv("FINANCIAL_DATASETS_API_KEY")
FD_BASE_URL = "https://api.financialdatasets.ai"
FD_SUFFIX_TO_MARKET = {
    ".L": "UK",
    ".PA": "FR",
    ".DE": "DE",
    ".AS": "NL",
    ".MI": "IT",
    ".MC": "ES",
    ".SW": "CH",
    ".ST": "SE",
    ".T": "JP",
    ".HK": "HK",
    ".TO": "CA",
    ".AX": "AU",
}


def load_acwi_tickers():
    if os.path.exists(LOCAL_HOLDINGS_CSV):
        print(f"Reading local {LOCAL_HOLDINGS_CSV}...")
        with open(LOCAL_HOLDINGS_CSV, "r", encoding="utf-8-sig", errors="ignore") as f:
            raw = f.read()
    else:
        print("Downloading latest ACWI holdings from iShares...")
        resp = requests.get(ISHARES_ACWI_CSV_URL, headers=HEADERS, timeout=30)
        if resp.status_code != 200 or "Ticker" not in resp.text:
            raise RuntimeError(
                f"iShares download returned HTTP {resp.status_code}. "
                "Please manually download ACWI_holdings.csv from iShares into this folder and re-run."
            )
        raw = resp.text.lstrip("\ufeff")

    if "<html" in raw[:1500].lower() or "<!doctype" in raw[:1500].lower():
        raise RuntimeError(
            "iShares returned an HTML page instead of CSV (cookie/bot check). "
            "Please download ACWI_holdings.csv manually from iShares into this folder and re-run."
        )

    lines = raw.splitlines()
    header_idx = next(
        (i for i, l in enumerate(lines) if l.strip().lstrip('"').startswith("Ticker") and "Sector" in l),
        None,
    )
    if header_idx is None:
        raise RuntimeError("Could not find 'Ticker,Name,Sector' header row in ACWI CSV.")

    df = pd.read_csv(io.StringIO("\n".join(lines[header_idx:])), on_bad_lines="skip")
    df = df[df["Asset Class"].astype(str).str.contains("Equity", na=False)].copy()
    return df[["Ticker", "Name", "Sector", "Exchange", "Location", "Weight (%)"]].dropna(subset=["Ticker"])


def to_yf_symbol(ticker, exchange):
    t = str(ticker).strip().replace(" ", "-").replace(".", "-")
    ex = str(exchange).strip().upper()
    suffix_map = {
        "TOKYO": ".T", "LONDON": ".L", "EURONEXT AMSTERDAM": ".AS",
        "XETRA": ".DE", "SIX SWISS": ".SW", "EURONEXT PARIS": ".PA",
        "TORONTO": ".TO", "ASX": ".AX", "HONG KONG": ".HK",
        "TAIWAN": ".TW", "KOREA": ".KS", "NSE": ".NS",
        "OMX NORDIC COPENHAGEN": ".CO", "OMX NORDIC STOCKHOLM": ".ST",
        "BORSA ITALIANA": ".MI", "MADRID": ".MC",
    }
    for k, sfx in suffix_map.items():
        if k in ex and not t.endswith(sfx):
            if sfx == ".HK" and t.isdigit():
                t = t.zfill(4)
            return f"{t}{sfx}"
    return t


def fetch_fd_fallback(yf_sym: str) -> dict:
    """
    Pulls TTM/quarterly statements from financialdatasets.ai when yfinance leaves
    roe, op_margin, debt_to_equity, trailing_pe, or net_issuance_12m blank.
    """
    if not FD_API_KEY:
        return {}

    clean_ticker = yf_sym
    market = None
    for sfx, mkt in FD_SUFFIX_TO_MARKET.items():
        if yf_sym.endswith(sfx):
            clean_ticker = yf_sym[: -len(sfx)]
            market = mkt
            break

    # Skip exchange suffixes not mapped above to avoid wasted API calls
    if market is None and "." in yf_sym:
        return {}

    headers = {"X-API-KEY": FD_API_KEY}
    params = {"ticker": clean_ticker, "period": "quarterly", "limit": 5}
    if market:
        params["market"] = market

    try:
        resp = requests.get(f"{FD_BASE_URL}/financials", headers=headers, params=params, timeout=15)
        if resp.status_code != 200:
            return {}
        data = resp.json()
    except Exception:
        return {}

    inc_list = data.get("income_statements") or []
    bal_list = data.get("balance_sheets") or []
    if not inc_list and not bal_list:
        return {}

    out = {}

    # TTM Revenue, Operating Income & Net Income from last 4 quarters (or latest annual fallback)
    if len(inc_list) >= 4:
        revs = [q.get("revenue") for q in inc_list[:4]]
        ops = [q.get("operating_income") for q in inc_list[:4]]
        nis = [q.get("net_income") for q in inc_list[:4]]
        ttm_rev = sum(revs) if all(v is not None for v in revs) else None
        ttm_op = sum(ops) if all(v is not None for v in ops) else None
        ttm_ni = sum(nis) if all(v is not None for v in nis) else None
    elif inc_list:
        ttm_rev = inc_list[0].get("revenue")
        ttm_op = inc_list[0].get("operating_income")
        ttm_ni = inc_list[0].get("net_income")
    else:
        ttm_rev = ttm_op = ttm_ni = None

    if ttm_rev and ttm_rev != 0 and ttm_op is not None:
        out["op_margin"] = float(ttm_op) / float(ttm_rev)

    if bal_list:
        latest_bal = bal_list[0]
        equity = latest_bal.get("shareholders_equity") or latest_bal.get("total_equity")
        total_debt = latest_bal.get("total_debt")
        if equity and equity > 0:
            if ttm_ni is not None:
                out["roe"] = float(ttm_ni) / float(equity)
            if total_debt is not None:
                # Match yfinance debtToEquity convention (percentage, e.g. 45.2 for 0.452x)
                out["debt_to_equity"] = (float(total_debt) / float(equity)) * 100.0

    # 12-month YoY diluted share issuance (Q0 vs Q-4)
    if len(inc_list) >= 5:
        sh_now = inc_list[0].get("weighted_average_shares_diluted")
        sh_1y = inc_list[4].get("weighted_average_shares_diluted")
        if sh_now and sh_1y and sh_1y > 0:
            out["net_issuance_12m"] = (float(sh_now) / float(sh_1y)) - 1.0

    # Trailing P/E via snapshot market cap if TTM net income is positive
    if ttm_ni and ttm_ni > 0:
        try:
            snap_params = {"ticker": clean_ticker}
            if market:
                snap_params["market"] = market
            s_resp = requests.get(
                f"{FD_BASE_URL}/prices/snapshot", headers=headers, params=snap_params, timeout
