"""Stock lists used by the closing scan, independent of the editable portfolio."""

import csv
import html
import io
import json
import logging
import os
import re
import urllib.request

import yfinance as yf


MARKET_LISTS_CSV = os.environ.get(
    "ROLAND777_MARKET_LISTS_CSV",
    "https://docs.google.com/spreadsheets/d/1msS_7fXj5WglcniWO-_R-121lUq6jL5ItLEwptccC84/export?format=csv&gid=0",
)
REVERSAL_ALERT_CSV = os.environ.get(
    "ROLAND777_REVERSAL_ALERT_CSV",
    "https://docs.google.com/spreadsheets/d/1Rq-qt_rg6JiGX63xOcr2pvR-HWoILhL2fqeOrrO37Og/export?format=csv&gid=550955253",
)
SP500_PAGE = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
SP500_MIRROR = "https://raw.githubusercontent.com/datasets/s-and-p-500-companies/main/data/constituents.csv"
MIDCAP400_PAGE = "https://en.wikipedia.org/wiki/List_of_S%26P_400_companies"
DOW_PAGE = "https://en.wikipedia.org/wiki/List_of_Dow_Jones_Industrial_Average_companies"
NASDAQ_LIST = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt"
RUSSELL2000_HOLDINGS = "https://www.ishares.com/us/products/239710/ishares-russell-2000-etf/latest-holdings.csv"
AI_POWER_SYMBOLS = ["CEG", "VST", "TLN", "NRG", "NEE", "AEP", "SO", "FE", "DUK", "GEV", "BE", "ETN", "PWR", "XLU", "GRID"]
NON_COMMON_INSTRUMENT = re.compile(
    r"\b(?:preferred|warrants?|units?|rights?|notes?|debentures?|bonds?|depositary receipts?)\b", re.I
)


def fetch_text(url, timeout=25):
    request = urllib.request.Request(url, headers={"User-Agent": "Roland777/1.0 (+https://roland777.usdollar.win)"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8-sig")


def yahoo_symbol(value):
    symbol = value.strip().upper()
    symbol = re.sub(r"^(NASDAQ|NYSE|NYSEARCA|NYSEAMERICAN|AMEX):", "", symbol)
    if not re.fullmatch(r"[A-Z0-9^][A-Z0-9.^=\-]{0,19}", symbol):
        raise ValueError("無效的股票代號")
    # US share classes use a hyphen on Yahoo. Preserve other exchange suffixes.
    return re.sub(r"^([A-Z]+)\.([AB])$", r"\1-\2", symbol)


def symbols_from_column(source, column_name, list_name):
    reader = csv.DictReader(io.StringIO(source))
    fields = {name.strip().casefold(): name for name in reader.fieldnames or []}
    column = fields.get(column_name.strip().casefold())
    if column is None:
        raise ValueError(f"Google Sheet 缺少「{column_name}」欄")
    symbols = []
    for number, row in enumerate(reader, start=2):
        value = (row.get(column) or "").strip()
        if value:
            try:
                symbols.append(yahoo_symbol(value))
            except ValueError as exc:
                raise ValueError(f"{list_name}第 {number} 列的股票代號無法辨識") from exc
    return list(dict.fromkeys(symbols))


def watchlist_symbols(source, list_name="觀察清單"):
    reader = csv.DictReader(io.StringIO(source))
    fields = {name.strip().casefold(): name for name in reader.fieldnames or []}
    column = next((fields[k] for k in ("代號", "股票代號", "ticker", "symbol") if k in fields), None)
    if column is None:
        raise ValueError(f"{list_name}缺少股票代號欄")
    return symbols_from_column(source, column, list_name)


def reversal_alert_symbols_from_csv(source, list_name="Reversal Alert"):
    """Parse active tickers from the Reversal Alert Google Sheet CSV."""
    reader = csv.DictReader(io.StringIO(source))
    fields = {name.strip().casefold(): name for name in reader.fieldnames or []}
    symbol_col = next((fields[k] for k in ("symbol", "ticker", "代號", "股票代號") if k in fields), None)
    if symbol_col is None:
        raise ValueError(f"{list_name}缺少股票代號欄")
    active_col = fields.get("active")
    symbols = []
    for number, row in enumerate(reader, start=2):
        if active_col is not None:
            active = (row.get(active_col) or "").strip().casefold()
            if active in {"false", "0", "no", "f", "n"}:
                continue
        value = (row.get(symbol_col) or "").strip()
        if not value:
            continue
        try:
            symbols.append(yahoo_symbol(value))
        except ValueError:
            logging.warning("%s 第 %d 列的股票代號無法辨識：%r", list_name, number, value)
    return list(dict.fromkeys(symbols))


def reversal_alert_symbols(url=None):
    return reversal_alert_symbols_from_csv(fetch_text(url or REVERSAL_ALERT_CSV))


def optional_reversal_alert_symbols():
    try:
        return reversal_alert_symbols()
    except Exception as exc:  # never block the market scan on an external sheet
        logging.warning("Reversal Alert sheet unavailable: %s", exc)
        return []


def validate_sp500(values):
    members = list(dict.fromkeys(yahoo_symbol(value) for value in values))
    if len(members) < 490:
        raise ValueError(f"S&P 500 成分清單僅取得 {len(members)} 檔")
    return members


def _strip_wiki_cell(cell):
    cleaned = re.sub(r"<sup\b[^>]*>.*?</sup>", "", cell, flags=re.S | re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", cleaned)).strip()


def sp500_symbols():
    try:
        page = fetch_text(SP500_PAGE)
        table = re.search(r'<table\b[^>]*\bid="constituents"[^>]*>(.*?)</table>', page, re.S)
        if not table:
            raise ValueError("找不到 S&P 500 成分表")
        cells = re.findall(r"<tr\b[^>]*>\s*<td\b[^>]*>(.*?)</td>", table[1], re.S)
        return validate_sp500(_strip_wiki_cell(cell) for cell in cells)
    except (OSError, ValueError) as exc:
        logging.warning("S&P 500 constituent table unavailable (%s); trying CSV mirror", exc)
        rows = csv.DictReader(io.StringIO(fetch_text(SP500_MIRROR)))
        return validate_sp500(row["Symbol"] for row in rows)


def midcap400_symbols():
    """Return current S&P MidCap 400 constituents from the component table."""
    page = fetch_text(MIDCAP400_PAGE)
    table = re.search(r'<table\b[^>]*\bid="constituents"[^>]*>(.*?)</table>', page, re.S)
    if not table:
        # Wikipedia's S&P 400 page uses a different table id than its S&P 500 page.
        table = re.search(r'<table\b[^>]*\bclass="[^\"]*wikitable[^\"]*"[^>]*>(.*?)</table>', page, re.S)
    if not table:
        raise ValueError("找不到 S&P MidCap 400 成分表")
    symbols = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table[1], re.S):
        cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", row, re.S)
        if not cells:
            continue
        ticker = _strip_wiki_cell(cells[0])
        if ticker.casefold() in {"symbol", "ticker"}:
            continue
        if ticker:
            symbols.append(yahoo_symbol(ticker))
    members = list(dict.fromkeys(symbols))
    if not 380 <= len(members) <= 410:
        raise ValueError(f"S&P MidCap 400 成分清單取得 {len(members)} 檔，數量超出預期")
    return members


def dow_symbols():
    """Return the current 30 Dow Jones Industrial Average constituents."""
    page = fetch_text(DOW_PAGE)
    table = re.search(r'<table\b[^>]*\bid="constituents"[^>]*>(.*?)</table>', page, re.S)
    if not table:
        raise ValueError("找不到道瓊工業成分表")
    symbols = []
    for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table[1], re.S):
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)
        if len(cells) >= 3:
            value = _strip_wiki_cell(cells[2])
            if value:
                symbols.append(yahoo_symbol(value))
    symbols = list(dict.fromkeys(symbols))
    if len(symbols) != 30:
        raise ValueError(f"道瓊工業成分清單僅取得 {len(symbols)} 檔")
    return symbols


def russell2000_symbols():
    """Use current IWM equity holdings as the free, daily-updated Russell 2000 roster."""
    source = fetch_text(RUSSELL2000_HOLDINGS)
    rows = list(csv.reader(io.StringIO(source)))
    header = next((index for index, row in enumerate(rows)
                   if len(row) > 3 and row[0].strip() == "Ticker" and row[1].strip() == "Name"), None)
    if header is None:
        raise ValueError("iShares Russell 2000 持股 CSV 格式無法辨識")
    members = []
    reader = csv.DictReader(io.StringIO("\n".join(source.splitlines()[header:])))
    for row in reader:
        if (row.get("Asset Class") or "").strip().casefold() != "equity":
            continue
        ticker = (row.get("Ticker") or "").strip().upper()
        if not ticker or ticker == "-":
            continue
        members.append(yahoo_symbol(ticker.replace(" ", "-")))
    members = list(dict.fromkeys(members))
    if len(members) < 1800:
        raise ValueError(f"羅素2000名單僅取得 {len(members)} 檔")
    return members


def nasdaq_symbols(sp500=None):
    """Return Nasdaq-listed equity symbols, excluding funds, special issues, and S&P 500 members."""
    text = fetch_text(NASDAQ_LIST)
    reader = csv.DictReader(io.StringIO(text), delimiter="|")
    required = {"Symbol", "Security Name", "Test Issue", "ETF"}
    if not reader.fieldnames or not required.issubset(reader.fieldnames):
        raise ValueError("Nasdaq Trader 名單格式無法辨識。")
    excluded = {yahoo_symbol(symbol) for symbol in (sp500 if sp500 is not None else sp500_symbols())}
    members = []
    for row in reader:
        symbol = (row.get("Symbol") or "").strip()
        name = (row.get("Security Name") or "").strip()
        if not symbol or row.get("Test Issue") != "N" or row.get("ETF") != "N":
            continue
        if NON_COMMON_INSTRUMENT.search(name):
            continue
        ticker = yahoo_symbol(symbol)
        if ticker not in excluded:
            members.append(ticker)
    members = list(dict.fromkeys(members))
    if len(members) < 3000:
        raise ValueError(f"Nasdaq 股票名單僅取得 {len(members)} 檔，低於預期。")
    return members


def ranked_stocks(field, values, limit):
    matches = [yf.EquityQuery("eq", [field, value]) for value in values]
    classification = matches[0] if len(matches) == 1 else yf.EquityQuery("or", matches)
    query = yf.EquityQuery("and", [yf.EquityQuery("eq", ["region", "us"]), classification])
    result = yf.screen(query, size=limit, sortField="intradaymarketcap", sortAsc=False)
    members = list(dict.fromkeys(yahoo_symbol(item["symbol"]) for item in result["quotes"]))
    if len(members) != limit:
        raise ValueError(f"{', '.join(values)} 僅取得 {len(members)} / {limit} 檔")
    return members


LARGE_CAP_THRESHOLD = 10_000_000_000


def large_cap_market_caps(threshold=LARGE_CAP_THRESHOLD, page_size=250):
    """Return {symbol: market cap} for every US-listed equity at or above the threshold."""
    query = yf.EquityQuery("and", [yf.EquityQuery("eq", ["region", "us"]),
                                   yf.EquityQuery("gte", ["intradaymarketcap", threshold])])
    caps, offset, total = {}, 0, None
    while total is None or offset < total:
        result = yf.screen(query, offset=offset, size=page_size, sortField="intradaymarketcap", sortAsc=False)
        quotes = result.get("quotes") or []
        total = int(result.get("total") or 0)
        if not quotes:
            break
        for item in quotes:
            cap = item.get("marketCap")
            try:
                symbol = yahoo_symbol(item.get("symbol") or "")
            except ValueError:
                continue
            if isinstance(cap, (int, float)) and cap >= threshold:
                caps[symbol] = float(cap)
        offset += len(quotes)
    if len(caps) < 300 or (total and len(caps) < total * 0.9):
        raise ValueError(f"市值資料僅取得 {len(caps)} / {total} 檔")
    return caps


# Portanahung runs on the same Pi; read it over the local loopback, never the public tunnel.
PORTANAHUNG_PORTFOLIOS = os.environ.get("PORTANAHUNG_PORTFOLIOS_URL", "http://127.0.0.1:8176/api/portfolios")


def portanahung_snapshot(url=None, timeout=10):
    """Holdings (total shares per symbol) plus Portanahung's own latest quotes.

    Quotes come from Portanahung (Marketdata.app SmartMid in trading hours, otherwise
    its verified completed close), so this app never calls a quote API itself."""
    payload = json.loads(fetch_text(url or PORTANAHUNG_PORTFOLIOS, timeout=timeout))
    portfolios = payload.get("portfolios")
    if not isinstance(portfolios, dict) or not portfolios:
        raise ValueError("Portanahung 持股格式無法辨識")
    positions, quotes = {}, {}
    for holdings in portfolios.values():
        for holding in holdings or []:
            try:
                symbol = yahoo_symbol(str(holding.get("symbol") or ""))
            except ValueError:
                continue
            try:
                shares = float(holding.get("shares") or 0)
            except (TypeError, ValueError):
                shares = 0.0
            positions[symbol] = positions.get(symbol, 0.0) + shares
            price = holding.get("price")
            as_of = holding.get("priceAsOf")
            if isinstance(price, (int, float)) and price > 0 and isinstance(as_of, str):
                quotes[symbol] = dict(price=float(price), day_change=holding.get("dayChange"), as_of=as_of,
                                      mode=holding.get("priceMode"), updated_at=holding.get("quoteUpdatedAt"))
    if not positions:
        raise ValueError("Portanahung 沒有持股")
    stale = set(payload.get("staleSymbols") or [])
    for symbol in stale:
        quotes.pop(symbol, None)
    return dict(positions=dict(sorted(positions.items())), quotes=quotes,
                market_open=bool(payload.get("marketOpen")), price_mode=payload.get("priceMode"),
                retrieved_at=payload.get("retrievedAt"))


def portanahung_positions(url=None, timeout=10):
    """Total shares per symbol across every broker portfolio published by Portanahung."""
    return portanahung_snapshot(url, timeout)["positions"]


def portanahung_symbols(url=None):
    """Union of every broker portfolio published by Portanahung."""
    return list(portanahung_positions(url))


def optional_portanahung_symbols():
    try:
        return portanahung_symbols()
    except Exception as exc:  # never block the market scan on the portfolio site
        logging.warning("Portanahung holdings unavailable: %s", exc)
        return []


def load_universe():
    market_lists = fetch_text(MARKET_LISTS_CSV)
    sp500 = sp500_symbols()
    return {
        "nasdaq": nasdaq_symbols(sp500),
        "sp500": sp500,
        "midcap400": midcap400_symbols(),
        "dow": dow_symbols(),
        "russell2000": russell2000_symbols(),
        "healthcare": ranked_stocks("sector", ["Healthcare"], 50),
        "financial": ranked_stocks("sector", ["Financial Services"], 10),
        "telecom": ranked_stocks("industry", ["Telecom Services"], 10),
        "consumer": ranked_stocks("sector", ["Consumer Defensive", "Consumer Cyclical"], 50),
        "energy": AI_POWER_SYMBOLS.copy(),
        "sheet": symbols_from_column(market_lists, "美股觀察名單", "觀察清單"),
        "etf": symbols_from_column(market_lists, "美股ETF名單", "ETF清單"),
        "reversal_alert": optional_reversal_alert_symbols(),
        "portanahung": optional_portanahung_symbols(),
    }
