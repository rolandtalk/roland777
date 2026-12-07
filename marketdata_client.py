"""Market Data (api.marketdata.app) client for 23-hour US equity quotes and snapshots."""

from __future__ import annotations

import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request

API_BASE = os.environ.get("MARKETDATA_API_BASE", "https://api.marketdata.app").rstrip("/")
DEFAULT_BATCH_SIZE = 200
DEFAULT_MAX_SPREAD_PCT = 0.05


class MarketDataError(RuntimeError):
    """Raised when the Market Data API returns an unexpected error."""


class RateLimitError(MarketDataError):
    """Raised when Market Data credits are exhausted or below the safety reserve."""


def get_token() -> str:
    return os.environ.get("MARKETDATA_API_TOKEN", "").strip()


def min_credit_reserve() -> int:
    raw = os.environ.get("ROLAND777_MARKETDATA_MIN_CREDITS", "").strip()
    try:
        return max(0, int(raw)) if raw else 1500
    except ValueError:
        return 1500


def to_marketdata_symbol(symbol: str) -> str:
    """Convert Yahoo share-class hyphens (BRK-B) to Market Data dot notation (BRK.B)."""
    text = str(symbol or "").strip().upper()
    return re.sub(r"^([A-Z]+)-([A-Z])$", r"\1.\2", text)


def is_us_equity_symbol(symbol: str) -> bool:
    """Return True for US stock/ETF tickers supported by Market Data bulk quotes."""
    text = str(symbol or "").strip().upper()
    return bool(re.fullmatch(r"[A-Z0-9]+(?:-[A-Z])?", text))


def _finite(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive(value) -> float | None:
    number = _finite(value)
    return number if number is not None and number > 0 else None


def _parse_rate_headers(headers) -> dict[str, int]:
    info: dict[str, int] = {}
    for key, label in (
        ("x-api-ratelimit-limit", "limit"),
        ("x-api-ratelimit-remaining", "remaining"),
        ("x-api-ratelimit-consumed", "consumed"),
        ("x-api-ratelimit-reset", "reset"),
    ):
        raw = headers.get(key)
        if raw is not None:
            try:
                info[label] = int(raw)
            except ValueError:
                pass
    return info


def _request_json(path: str, token: str, *, timeout: int = 30) -> tuple[dict, dict[str, int]]:
    if not token:
        raise MarketDataError("未設定 MARKETDATA_API_TOKEN。")
    url = f"{API_BASE}{path}"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "Roland777/1.0 (+https://roland777.usdollar.win)",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            rate = _parse_rate_headers(response.headers)
            if response.status not in (200, 203):
                raise MarketDataError(f"Market Data HTTP {response.status}")
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        rate = _parse_rate_headers(exc.headers)
        if exc.code in (402, 429):
            raise RateLimitError(f"Market Data 額度不足或頻率受限（HTTP {exc.code}）。") from exc
        if exc.code in (401, 403):
            raise MarketDataError(f"Market Data Token 驗證失敗（HTTP {exc.code}）。") from exc
        if exc.code == 404:
            return {"s": "no_data"}, rate
        raise MarketDataError(f"Market Data 請求失敗（HTTP {exc.code}）。") from exc
    except (OSError, ValueError) as exc:
        raise MarketDataError(f"Market Data 連線失敗：{exc}") from exc
    if not isinstance(payload, dict):
        raise MarketDataError("Market Data 回傳格式異常。")
    status = payload.get("s")
    if status == "no_data":
        return {"s": "no_data"}, rate
    if status != "ok":
        raise MarketDataError(payload.get("errmsg") or f"Market Data 狀態異常：{status}")
    return payload, rate


def _parse_bulk_quotes(payload: dict) -> dict[str, dict]:
    symbols = payload.get("symbol")
    if not isinstance(symbols, list):
        return {}
    fields = ("bid", "ask", "mid", "last", "change", "changepct", "volume", "updated", "o", "h", "l", "c")
    columns = {name: payload.get(name) if isinstance(payload.get(name), list) else [] for name in fields}
    parsed: dict[str, dict] = {}
    for index, raw_symbol in enumerate(symbols):
        if not isinstance(raw_symbol, str) or not raw_symbol:
            continue
        row = {}
        for name in fields:
            col = columns[name]
            row[name] = _finite(col[index]) if index < len(col) else None
        parsed[raw_symbol.upper()] = row
    return parsed


def fetch_snapshot(token: str | None = None, *, timeout: int = 35) -> tuple[dict[str, dict], dict[str, int]]:
    """Fetch the cached full-market snapshot (1 credit for all ~18k US tickers, includes OHLCV)."""
    resolved = token if token is not None else get_token()
    payload, rate = _request_json(
        "/v1/stocks/bulkquotes/?snapshot=true&feed=cached&extended=true",
        resolved,
        timeout=timeout,
    )
    return _parse_bulk_quotes(payload), rate


def fetch_bulk_quotes(
    symbols,
    token: str | None = None,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    timeout: int = 25,
    min_remaining: int | None = None,
) -> tuple[dict[str, dict], dict[str, int]]:
    """Fetch cached extended/23-hour bulk quotes (1 credit per batch of up to 200 symbols)."""
    resolved = token if token is not None else get_token()
    md_to_canonical: dict[str, str] = {}
    md_symbols: list[str] = []
    for raw in symbols:
        if not is_us_equity_symbol(raw):
            continue
        md_sym = to_marketdata_symbol(raw)
        if md_sym not in md_to_canonical:
            md_to_canonical[md_sym] = raw
            md_symbols.append(md_sym)

    quotes: dict[str, dict] = {}
    rate: dict[str, int] = {}
    for start in range(0, len(md_symbols), batch_size):
        if min_remaining is not None and "remaining" in rate and rate["remaining"] < min_remaining:
            raise RateLimitError(
                f"Market Data 剩餘額度 {rate['remaining']} 低於保留值 {min_remaining}。"
            )
        batch = md_symbols[start:start + batch_size]
        encoded = urllib.parse.quote(",".join(batch), safe=",.")
        payload, batch_rate = _request_json(
            f"/v1/stocks/bulkquotes/?symbols={encoded}&feed=cached&extended=true",
            resolved,
            timeout=timeout,
        )
        if batch_rate:
            rate = batch_rate
        for md_sym, quote in _parse_bulk_quotes(payload).items():
            canonical = md_to_canonical.get(md_sym)
            if canonical:
                quotes[canonical] = quote
    return quotes, rate


def smart_quote_price(
    quote: dict | None,
    *,
    session_open_ts: float,
    overnight_start_ts: float,
    regular_only: bool = False,
    max_spread_pct: float = DEFAULT_MAX_SPREAD_PCT,
) -> tuple[float, bool, bool] | None:
    """Return (price, is_regular_volume, is_fresh) for a Market Data quote."""
    if not quote:
        return None
    bid = _positive(quote.get("bid"))
    ask = _positive(quote.get("ask"))
    mid = _positive(quote.get("mid"))
    if mid is None and bid is not None and ask is not None and ask >= bid:
        mid = (bid + ask) / 2.0
    last = _positive(quote.get("last"))
    close = _positive(quote.get("c"))
    updated = _finite(quote.get("updated"))

    tight_mid = (
        mid is not None
        and bid is not None
        and ask is not None
        and ask >= bid
        and (ask - bid) / mid <= max_spread_pct
    )

    if regular_only:
        if updated is None or updated < session_open_ts:
            return None
        price = close or last
        if price is None:
            return None
        return price, True, True

    if updated is not None and updated >= session_open_ts:
        price = mid if tight_mid else (last or close)
        if price is None:
            return None
        return price, True, True

    if updated is not None and updated >= overnight_start_ts:
        price = mid if tight_mid else last
        if price is None:
            return None
        return price, False, True

    price = last or close
    if price is None:
        return None
    return price, False, False


def build_session_bar(
    quote: dict | None,
    *,
    session_open_ts: float,
    overnight_start_ts: float,
    regular_only: bool = False,
    existing_today_bar: dict | None = None,
    snapshot_quote: dict | None = None,
    allow_carry_forward: bool = False,
) -> tuple[float, float, float, float, float] | None:
    """Construct an (Open, High, Low, Close, Volume) bar for the target trading session."""
    primary = quote or snapshot_quote
    selected = smart_quote_price(
        primary,
        session_open_ts=session_open_ts,
        overnight_start_ts=overnight_start_ts,
        regular_only=regular_only,
    )
    if selected is None:
        return None
    price, is_regular_volume, is_fresh = selected
    if not is_fresh and not allow_carry_forward:
        return None

    snap = snapshot_quote or primary
    snap_updated = _finite(snap.get("updated")) if snap else None
    snap_has_regular_ohlc = (
        snap is not None
        and snap_updated is not None
        and snap_updated >= session_open_ts
        and _positive(snap.get("o")) is not None
        and _positive(snap.get("h")) is not None
        and _positive(snap.get("l")) is not None
    )

    if regular_only:
        if not snap_has_regular_ohlc:
            return None
        vol = _finite(snap.get("volume"))
        if vol is None or vol < 0:
            return None
        o = _positive(snap.get("o"))
        h = _positive(snap.get("h"))
        lo = _positive(snap.get("l"))
        c = _positive(snap.get("c")) or price
        return o, max(h, o, c), min(lo, o, c), c, vol

    if snap_has_regular_ohlc:
        o = _positive(snap.get("o"))
        h = max(_positive(snap.get("h")), price)
        lo = min(_positive(snap.get("l")), price)
        vol = _finite((primary or {}).get("volume")) if is_regular_volume else _finite(snap.get("volume"))
        volume = vol if vol is not None and vol >= 0 else 0.0
        return o, h, lo, price, volume

    if (
        existing_today_bar
        and _positive(existing_today_bar.get("open")) is not None
        and _positive(existing_today_bar.get("high")) is not None
        and _positive(existing_today_bar.get("low")) is not None
    ):
        o = float(existing_today_bar["open"])
        h = max(float(existing_today_bar["high"]), price)
        lo = min(float(existing_today_bar["low"]), price)
    else:
        o = h = lo = price

    if is_regular_volume:
        vol = _finite((primary or {}).get("volume"))
        volume = vol if vol is not None and vol >= 0 else 0.0
    else:
        volume = 0.0
    return o, h, lo, price, volume


def looks_like_split(
    price: float,
    prev_close: float,
    quote: dict | None,
    *,
    is_regular_volume: bool,
) -> bool:
    """Detect likely split/reverse-split discontinuities so history refreshes from yfinance."""
    if prev_close <= 0 or price <= 0:
        return False
    implied_pct = (price / prev_close) - 1.0
    if abs(implied_pct) <= 0.35:
        return False
    if quote:
        reported_pct = _finite(quote.get("changepct"))
        if is_regular_volume and reported_pct is not None:
            return abs(implied_pct - reported_pct) > 0.15
        last = _positive(quote.get("last"))
        if not is_regular_volume and last is not None:
            return abs((last / prev_close) - 1.0) > 0.35
    return False
