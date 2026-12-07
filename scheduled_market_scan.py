"""Publish intraday (including 23-hour extended), preliminary, and confirmation US market scans."""

import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
from dotenv import load_dotenv


load_dotenv(Path(__file__).with_name(".env"))

NEW_YORK = ZoneInfo("America/New_York")
OVERNIGHT_START_HOUR = 21  # 21:00 ET the evening before a US trading session (23/5 schedule)
INTRADAY_START_DELAY = timedelta(minutes=5)
INTRADAY_REFRESH_INTERVAL = timedelta(
    minutes=max(5, int(os.environ.get("ROLAND777_INTRADAY_INTERVAL_MINUTES") or 30))
)
PRELIMINARY_DELAY = timedelta(minutes=20)
CONFIRMATION_DELAY = timedelta(minutes=60)


def _latest_due_close(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    cutoff = now.astimezone(timezone.utc) - PRELIMINARY_DELAY
    market = xcals.get_calendar("XNYS")
    session = market.date_to_session(cutoff.astimezone(NEW_YORK).date(), direction="previous")
    if market.session_close(session) > cutoff:
        session = market.previous_session(session)
    return market.session_close(session)


def latest_due_session(now: datetime) -> date:
    """Return the most recent closed session eligible for its preliminary scan."""
    return _latest_due_close(now).date()


def session_boundaries(session: date) -> tuple[datetime, datetime, datetime]:
    """Return (overnight_start_utc, session_open_utc, session_close_utc) for a US session."""
    prev_day = session - timedelta(days=1)
    overnight_start = datetime(
        prev_day.year, prev_day.month, prev_day.day, OVERNIGHT_START_HOUR, 0, tzinfo=NEW_YORK
    ).astimezone(timezone.utc)
    market = xcals.get_calendar("XNYS")
    day_label = session.isoformat()
    if market.is_session(day_label):
        session_open = market.session_open(day_label).to_pydatetime().astimezone(timezone.utc)
        session_close = market.session_close(day_label).to_pydatetime().astimezone(timezone.utc)
    else:
        session_open = datetime(session.year, session.month, session.day, 9, 30, tzinfo=NEW_YORK).astimezone(timezone.utc)
        session_close = datetime(session.year, session.month, session.day, 16, 0, tzinfo=NEW_YORK).astimezone(timezone.utc)
    return overnight_start, session_open, session_close


def _extended_hours_enabled(extended: bool | None) -> bool:
    if extended is not None:
        return bool(extended)
    return bool(os.environ.get("MARKETDATA_API_TOKEN", "").strip())


def intraday_session(now: datetime, *, extended: bool | None = None) -> date | None:
    """Return the active US trading session during regular hours (or 23-hour extended hours with Market Data)."""
    if now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    use_extended = _extended_hours_enabled(extended)
    now_utc = now.astimezone(timezone.utc)
    ny_today = now_utc.astimezone(NEW_YORK).date()
    market = xcals.get_calendar("XNYS")

    if market.is_session(ny_today.isoformat()):
        overnight_start, session_open, session_close = session_boundaries(ny_today)
        window_start = (overnight_start if use_extended else session_open) + INTRADAY_START_DELAY
        if window_start <= now_utc < session_close + PRELIMINARY_DELAY:
            return ny_today

    if use_extended:
        ny_tomorrow = ny_today + timedelta(days=1)
        if market.is_session(ny_tomorrow.isoformat()):
            overnight_start, _, _ = session_boundaries(ny_tomorrow)
            if now_utc >= overnight_start + INTRADAY_START_DELAY:
                return ny_tomorrow
    return None


def scheduled_target(now: datetime, *, extended: bool | None = None) -> tuple[date, str]:
    """Return (session_date, phase) due at the given aware timestamp."""
    active = intraday_session(now, extended=extended)
    if active is not None:
        return active, "intraday"
    close = _latest_due_close(now)
    phase = "confirmation" if now.astimezone(timezone.utc) >= close + CONFIRMATION_DELAY else "preliminary"
    return close.date(), phase


def run_if_due(db_path: Path, now: datetime):
    from market_scan_store import needs_scheduled_scan, run_scan

    target, phase = scheduled_target(now)
    if phase == "intraday":
        if not needs_scheduled_scan(
            db_path, target, phase="intraday", now=now, intraday_interval=INTRADAY_REFRESH_INTERVAL
        ):
            return None
        return run_scan(db_path, target, phase="intraday")
    if not needs_scheduled_scan(db_path, target, phase=phase):
        return None
    return run_scan(db_path, target, phase=phase)


PORTANAHUNG_MAX_AGE = timedelta(minutes=5)
REVERSAL_ALERT_MAX_AGE = timedelta(minutes=15)


def refresh_portanahung_if_stale(db_path: Path, now: datetime):
    """Mirror Portanahung's holdings into the 股票區塊 roster hourly; keep the last good copy on failure."""
    from market_scan_store import persisted_list_updated_at, save_persisted_list, save_portanahung_positions
    from market_universe import portanahung_positions

    updated = persisted_list_updated_at(db_path, "portanahung")
    if updated is not None and now - updated < PORTANAHUNG_MAX_AGE:
        return None
    try:
        positions = portanahung_positions()
        symbols = list(positions)
    except Exception as exc:
        print(f"Portanahung refresh failed: {type(exc).__name__}: {exc}", flush=True)
        return None
    save_persisted_list(db_path, "portanahung", symbols)
    save_portanahung_positions(db_path, positions)
    try:
        from market_scan_store import backfill_symbols
        added = backfill_symbols(db_path, symbols)
        if added:
            print(f"Backfilled {added} Portanahung symbols into the latest session", flush=True)
    except Exception as exc:
        print(f"Portanahung backfill failed: {type(exc).__name__}: {exc}", flush=True)
    return len(symbols)


def refresh_reversal_alert_if_stale(db_path: Path, now: datetime):
    """Mirror active tickers from the Reversal Alert Google Sheet; keep the last good copy on failure."""
    from market_scan_store import persisted_list_updated_at, save_persisted_list
    from market_universe import reversal_alert_symbols

    updated = persisted_list_updated_at(db_path, "reversal_alert")
    if updated is not None and now - updated < REVERSAL_ALERT_MAX_AGE:
        return None
    try:
        symbols = reversal_alert_symbols()
    except Exception as exc:
        print(f"Reversal Alert refresh failed: {type(exc).__name__}: {exc}", flush=True)
        return None
    if not symbols:
        print("Reversal Alert refresh returned 0 symbols; keeping previous roster", flush=True)
        return None
    save_persisted_list(db_path, "reversal_alert", symbols)
    try:
        from market_scan_store import backfill_symbols
        added = backfill_symbols(db_path, symbols, skip_missing=True)
        if added:
            print(f"Backfilled {added} Reversal Alert symbols into the latest session", flush=True)
    except Exception as exc:
        print(f"Reversal Alert backfill failed: {type(exc).__name__}: {exc}", flush=True)
    return len(symbols)


def refresh_market_caps_if_stale(db_path: Path, now: datetime):
    """Keep the >= $10B market-cap roster fresh; failures never block the price scan."""
    from market_scan_store import market_caps_stale, refresh_market_caps

    if not market_caps_stale(db_path, now):
        return None
    try:
        return refresh_market_caps(db_path)
    except Exception as exc:  # provider hiccups are retried on the next timer tick
        print(f"Market cap refresh failed: {type(exc).__name__}: {exc}", flush=True)
        return None


if __name__ == "__main__":
    db_path = Path(os.environ.get("DENNY888_DB_PATH") or Path(__file__).with_name("portfolio.db"))
    now = datetime.now(timezone.utc)
    refreshed = refresh_market_caps_if_stale(db_path, now)
    if refreshed is not None:
        print(f"Market caps refreshed ({refreshed} symbols >= $10B)", flush=True)
    holdings = refresh_portanahung_if_stale(db_path, now)
    if holdings is not None:
        print(f"Portanahung holdings refreshed ({holdings} symbols)", flush=True)
    reversal = refresh_reversal_alert_if_stale(db_path, now)
    if reversal is not None:
        print(f"Reversal Alert refreshed ({reversal} symbols)", flush=True)
    result = run_if_due(db_path, now)
    if result is not None:
        source = f" [{result['data_source']}]" if result.get("data_source") else ""
        print(f"Market scan {result['as_of']} {result['phase']} {result['status']}{source} "
              f"({result['count']}/{result['target_count']} symbols)", flush=True)
