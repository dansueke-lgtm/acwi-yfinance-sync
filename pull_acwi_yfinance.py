"""
Pulls full MSCI ACWI ETF holdings + 16-metric Buffett/Technical/Revision data via yfinance,
with financialdatasets.ai fallback for missing fundamentals and net share issuance.
"""

import io
import os
import sys
import pandas as pd
import requests
import yfinance as yf

ISHARES_ACWI_CSV_URL = "https://www.ishares.com/us/products/239600/ishares-msci-acwi-etf/1467271812596.ajax?fileType=csv&fileName=ACWI_holdings&dataType=fund"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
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
                out["debt_to_equity"] = (float(total_debt) / float(equity)) * 100.0

    if len(inc_list) >= 5:
        sh_now = inc_list[0].get("weighted_average_shares_diluted")
        sh_1y = inc_list[4].get("weighted_average_shares_diluted")
        if sh_now and sh_1y and sh_1y > 0:
            out["net_issuance_12m"] = (float(sh_now) / float(sh_1y)) - 1.0

    if ttm_ni and ttm_ni > 0:
        try:
            snap_params = {"ticker": clean_ticker}
            if market:
                snap_params["market"] = market
            s_resp = requests.get(f"{FD_BASE_URL}/prices/snapshot", headers=headers, params=snap_params, timeout=10)
            if s_resp.status_code == 200:
                mcap = (s_resp.json().get("snapshot") or {}).get("market_cap")
                if mcap and mcap > 0:
                    out["trailing_pe"] = float(mcap) / float(ttm_ni)
        except Exception:
            pass

    return out


def extract_ticker_row(row):
    yf_sym = to_yf_symbol(row["Ticker"], row["Exchange"])
    t = yf.Ticker(yf_sym)
    try:
        info = t.info or {}
    except Exception:
        info = {}

    hist = t.history(period="2y", interval="1d", auto_adjust=True)
    if hist is None or hist.empty or len(hist) < 200:
        return None

    close = hist["Close"].dropna()
    vol = hist["Volume"].dropna()
    p_now = float(close.iloc[-1])
    sma_200 = float(close.iloc[-200:].mean())
    below_5d = bool((close.iloc[-5:] < 0.97 * sma_200).all())

    p_1m = float(close.iloc[-22]) if len(close) >= 22 else float(close.iloc[0])
    p_6m = float(close.iloc[-127]) if len(close) >= 127 else float(close.iloc[0])
    p_12m = float(close.iloc[-253]) if len(close) >= 253 else float(close.iloc[0])

    rets = close.pct_change().dropna()
    rets_12m = rets.iloc[-252:]
    rets_1m = rets.iloc[-21:]

    rev_b_3m = rev_m_3m = rev_m_1m = disp = None
    try:
        et = t.eps_trend
        er = t.eps_revisions
        ee = t.earnings_estimate
        if et is not None and not et.empty and "0y" in et.index and "+1y" in et.index:
            fy1_now = float(et.loc["0y", "current"])
            fy1_30 = float(et.loc["0y", "30daysAgo"])
            fy1_90 = float(et.loc["0y", "90daysAgo"])
            fy2_now = float(et.loc["+1y", "current"])
            fy2_30 = float(et.loc["+1y", "30daysAgo"])
            fy2_90 = float(et.loc["+1y", "90daysAgo"])
            f12_now = 0.5 * (fy1_now + fy2_now)
            f12_30 = 0.5 * (fy1_30 + fy2_30)
            f12_90 = 0.5 * (fy1_90 + fy2_90)
            if abs(f12_90) > 0:
                rev_m_3m = (f12_now - f12_90) / abs(f12_90)
            if abs(f12_30) > 0:
                rev_m_1m = (f12_now - f12_30) / abs(f12_30)
        if er is not None and not er.empty and "0y" in er.index:
            up = float(er.loc["0y", "upLast30days"])
            dn = float(er.loc["0y", "downLast30days"])
            if (up + dn) > 0:
                rev_b_3m = (up - dn) / (up + dn)
        if ee is not None and not ee.empty and "0y" in ee.index:
            avg_e = float(ee.loc["0y", "avg"])
            hi_e = float(ee.loc["0y", "high"])
            lo_e = float(ee.loc["0y", "low"])
            if abs(avg_e) > 0:
                disp = ((hi_e - lo_e) / 4.0) / abs(avg_e)
    except Exception:
        pass

    net_iss = None
    try:
        qis = t.quarterly_income_stmt
        if qis is not None and "Diluted Average Shares" in qis.index:
            sh = qis.loc["Diluted Average Shares"].dropna()
            if len(sh) >= 5 and sh.iloc[4] > 0:
                net_iss = float((sh.iloc[0] / sh.iloc[4]) - 1.0)
    except Exception:
        pass

    roe = info.get("returnOnEquity")
    op_margin = info.get("operatingMargins")
    debt_to_equity = info.get("debtToEquity")
    trailing_pe = info.get("trailingPE")
    forward_pe = info.get("forwardPE")

    if any(v is None for v in (roe, op_margin, debt_to_equity, trailing_pe, net_iss)):
        fd = fetch_fd_fallback(yf_sym)
        if fd:
            if roe is None:
                roe = fd.get("roe")
            if op_margin is None:
                op_margin = fd.get("op_margin")
            if debt_to_equity is None:
                debt_to_equity = fd.get("debt_to_equity")
            if trailing_pe is None:
                trailing_pe = fd.get("trailing_pe")
            if net_iss is None:
                net_iss = fd.get("net_issuance_12m")

    info_disc = (1.0 if p_1m >= p_12m else -1.0) - ((rets_12m < 0).mean() - (rets_12m > 0).mean())

    return {
        "ticker": row["Ticker"],
        "yf_symbol": yf_sym,
        "name": row["Name"],
        "gics_sector": row["Sector"],
        "location": row["Location"],
        "acwi_weight_pct": row["Weight (%)"],
        "roe": roe,
        "op_margin": op_margin,
        "debt_to_equity": debt_to_equity,
        "trailing_pe": trailing_pe,
        "forward_pe": forward_pe,
        "p_now": p_now,
        "sma_200": sma_200,
        "trend_state": "BELOW TREND" if below_5d else "AT/ABOVE TREND",
        "mom_12_1": (p_1m / p_12m) - 1.0,
        "interm_mom": (p_6m / p_12m) - 1.0,
        "ret_6m": (p_now / p_6m) - 1.0,
        "ret_1m": (p_now / p_1m) - 1.0,
        "max_1d": float(rets_1m.max()),
        "vol_12m": float(rets_12m.std() * (252 ** 0.5)),
        "prox_52w": p_now / float(close.iloc[-252:].max()),
        "info_disc": info_disc,
        "abn_vol_20d": float(vol.iloc[-20:].mean() / vol.iloc[-252:].mean()) if len(vol) >= 252 else None,
        "ret_20d": float((close.iloc[-1] / close.iloc[-21]) - 1.0) if len(close) >= 21 else None,
        "rev_breadth_3m": rev_b_3m,
        "rev_mag_3m": rev_m_3m,
        "rev_mag_1m": rev_m_1m,
        "dispersion": disp,
        "net_issuance_12m": net_iss,
    }


if __name__ == "__main__":
    print("Starting ACWI extraction...")
    try:
        holdings = load_acwi_tickers()
    except Exception as e:
        print(f"ERROR loading holdings: {e}")
        sys.exit(1)

    print(f"Loaded {len(holdings)} ACWI equity constituents.")
    rows = []
    for i, (_, r) in enumerate(holdings.iterrows(), 1):
        try:
            res = extract_ticker_row(r)
            if res:
                rows.append(res)
        except Exception as exc:
            print(f"Skip {r['Ticker']}: {exc}")
        if i % 100 == 0:
            print(f"Processed {i}/{len(holdings)}...")

    out_df = pd.DataFrame(rows)
    out_df.to_csv(OUTPUT_CSV, index=False)
    print(f"Saved {len(out_df)} rows to {OUTPUT_CSV}")
