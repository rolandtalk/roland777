"""Compute one closed-session scan and publish it transactionally for web readers."""

import json
import math
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf


GROUP_LABELS = {
    "sp500": "S&P 500", "midcap400": "MidCap 400", "dow": "道瓊工業", "healthcare": "醫療保健", "financial": "金融",
    "telecom": "電信營運商", "consumer": "消費品", "energy": "AI電力",
    "russell2000": "羅素2000", "sheet": "觀察清單", "etf": "ETF清單", "reversal_alert": "Reversal Alert",
    "nasdaq": "Nasdaq", "portanahung": "Portanahung 持股",
}
# Rosters that may legitimately be empty and are persisted outside the daily snapshot.
PERSISTED_LISTS = ("sheet", "etf", "reversal_alert", "portanahung")
OPTIONAL_GROUPS = ("sheet", "etf", "reversal_alert", "portanahung")
PRICE_WINDOW = 200
EVENT_WINDOW = 3
MACD_CROSS_WINDOW = 120
VOLUME_WINDOW = 5
VOLUME_BASELINE_WINDOW = 60
MINIMUM_PRICE_BARS = 35


class ScanUnavailable(RuntimeError):
    """A scheduled run could not publish a usable market snapshot."""


def _keep_latest_opposed_signal(events, first_kind, second_kind):
    first_date, second_date = events.get(first_kind, ""), events.get(second_kind, "")
    if first_date and second_date:
        older_kind = second_kind if first_date > second_date else first_kind
        events[older_kind] = ""
    return events


def _normalize_recent_signals(events):
    _keep_latest_opposed_signal(events, "positive", "negative")
    _keep_latest_opposed_signal(events, "golden", "death")
    return events


def init_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS daily_market_scans (
        session_date TEXT PRIMARY KEY, published_at TEXT NOT NULL, members TEXT NOT NULL,
        results TEXT NOT NULL, missing TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan_attempts (
        id INTEGER PRIMARY KEY, session_date TEXT NOT NULL, started_at TEXT NOT NULL,
        finished_at TEXT, status TEXT NOT NULL, target_count INTEGER NOT NULL DEFAULT 0,
        result_count INTEGER NOT NULL DEFAULT 0, error TEXT, missing TEXT NOT NULL DEFAULT '{}')""")
    attempt_columns = {row[1] for row in db.execute("PRAGMA table_info(market_scan_attempts)")}
    if "phase" not in attempt_columns:
        db.execute("ALTER TABLE market_scan_attempts ADD COLUMN phase TEXT")
    # NULL pending means a confirmation has started but none has been published yet.
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan_confirmations (
        session_date TEXT PRIMARY KEY, first_attempt_id INTEGER NOT NULL, pending TEXT)""")
    # Track published scan phase ('intraday', 'preliminary', 'confirmation') and provider
    # separately so existing 5-column daily_market_scans snapshots stay schema-compatible.
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan_phases (
        session_date TEXT PRIMARY KEY, phase TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    phase_columns = {row[1] for row in db.execute("PRAGMA table_info(market_scan_phases)")}
    if "source" not in phase_columns:
        db.execute("ALTER TABLE market_scan_phases ADD COLUMN source TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS market_bars (
        symbol TEXT NOT NULL, day TEXT NOT NULL, close REAL NOT NULL, volume REAL NOT NULL,
        PRIMARY KEY(symbol,day))""")
    # Keep old market snapshots readable while adding the OHLC required for
    # database-backed candlestick charts.
    bar_columns = {row[1] for row in db.execute("PRAGMA table_info(market_bars)")}
    for column in ("open", "high", "low"):
        if column not in bar_columns:
            db.execute(f"ALTER TABLE market_bars ADD COLUMN {column} REAL")
    db.execute("""CREATE TABLE IF NOT EXISTS market_universe_lists (
        list_key TEXT NOT NULL, symbol TEXT NOT NULL, position INTEGER NOT NULL,
        updated_at TEXT NOT NULL, read_at TEXT, confirmed_at TEXT,
        PRIMARY KEY(list_key,symbol))""")
    columns = {row[1] for row in db.execute("PRAGMA table_info(market_universe_lists)")}
    if "read_at" not in columns:
        db.execute("ALTER TABLE market_universe_lists ADD COLUMN read_at TEXT")
    if "confirmed_at" not in columns:
        db.execute("ALTER TABLE market_universe_lists ADD COLUMN confirmed_at TEXT")
    # Large-cap roster (market cap >= MARKET_CAP_THRESHOLD) refreshed by the scheduler.
    db.execute("""CREATE TABLE IF NOT EXISTS portanahung_positions (
        symbol TEXT PRIMARY KEY, shares REAL NOT NULL, updated_at TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS market_caps (
        symbol TEXT PRIMARY KEY, market_cap REAL NOT NULL, updated_at TEXT NOT NULL)""")


MARKET_CAP_THRESHOLD = 10_000_000_000
MARKET_CAP_MAX_AGE = timedelta(hours=20)


def market_caps_updated_at(db_path):
    if not Path(db_path).is_file():
        return None
    with _db(db_path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_caps'").fetchone():
            return None
        value = db.execute("SELECT MAX(updated_at) FROM market_caps").fetchone()[0]
    return datetime.fromisoformat(value) if value else None


def market_caps_stale(db_path, now=None):
    updated = market_caps_updated_at(db_path)
    return updated is None or (now or datetime.now(timezone.utc)) - updated >= MARKET_CAP_MAX_AGE


def refresh_market_caps(db_path, fetch=None):
    """Replace the stored large-cap roster with a fresh screener result."""
    if fetch is None:
        from market_universe import large_cap_market_caps
        fetch = large_cap_market_caps
    caps = fetch()
    if not caps:
        raise ScanUnavailable("無法取得市值資料。")
    updated_at = _now()
    with _db(db_path) as db:
        init_schema(db)
        db.execute("DELETE FROM market_caps")
        db.executemany("INSERT INTO market_caps(symbol,market_cap,updated_at) VALUES(?,?,?)",
                       [(symbol, float(cap), updated_at) for symbol, cap in caps.items()])
    return len(caps)


def read_market_caps(db_path):
    if not Path(db_path).is_file():
        return {}
    with _db(db_path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_caps'").fetchone():
            return {}
        return {row[0]: row[1] for row in db.execute("SELECT symbol, market_cap FROM market_caps")}


def save_sheet_lists(db_path, groups, *, read_at=None):
    """Replace the persisted Google Sheet lists with the scan's roster-read time."""
    updated_at = read_at or _now()
    with _db(db_path) as db:
        init_schema(db)
        for list_key in PERSISTED_LISTS:
            symbols = groups.get(list_key, [])
            if list_key in ("portanahung", "reversal_alert") and not symbols:
                continue  # keep the last good roster when an external source is unreachable
            db.execute("DELETE FROM market_universe_lists WHERE list_key=?", (list_key,))
            db.executemany(
                "INSERT INTO market_universe_lists(list_key,symbol,position,updated_at,read_at) VALUES(?,?,?,?,?)",
                [(list_key, symbol, position, updated_at, updated_at) for position, symbol in enumerate(symbols, 1)],
            )


def confirm_sheet_lists(db_path, confirmed_at):
    """Stamp Google Sheet lists with the completion time of the shared confirmation scan."""
    with _db(db_path) as db:
        init_schema(db)
        db.execute("UPDATE market_universe_lists SET confirmed_at=? WHERE list_key IN ('sheet','etf','reversal_alert')",
                   (confirmed_at,))


def save_persisted_list(db_path, list_key, symbols):
    """Replace one persisted roster (e.g. Portanahung holdings) between full scans."""
    if list_key not in PERSISTED_LISTS:
        raise ValueError(list_key)
    updated_at = _now()
    with _db(db_path) as db:
        init_schema(db)
        db.execute("DELETE FROM market_universe_lists WHERE list_key=?", (list_key,))
        db.executemany(
            "INSERT INTO market_universe_lists(list_key,symbol,position,updated_at,read_at) VALUES(?,?,?,?,?)",
            [(list_key, symbol, position, updated_at, updated_at) for position, symbol in enumerate(symbols, 1)],
        )


def save_portanahung_positions(db_path, positions):
    """Persist total shares per symbol; used for the MktVal column of the Portanahung group."""
    updated_at = _now()
    with _db(db_path) as db:
        init_schema(db)
        db.execute("DELETE FROM portanahung_positions")
        db.executemany("INSERT INTO portanahung_positions(symbol,shares,updated_at) VALUES(?,?,?)",
                       [(symbol, float(shares), updated_at) for symbol, shares in positions.items()])


def persisted_list_updated_at(db_path, list_key):
    if not Path(db_path).is_file():
        return None
    with _db(db_path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_universe_lists'").fetchone():
            return None
        value = db.execute("SELECT MAX(updated_at) FROM market_universe_lists WHERE list_key=?", (list_key,)).fetchone()[0]
    return datetime.fromisoformat(value) if value else None


@contextmanager

def _db(path, *, readonly=False):
    address = Path(path).resolve().as_uri() + "?mode=ro" if readonly else str(path)
    with closing(sqlite3.connect(address, uri=readonly, timeout=30)) as db, db:
        db.row_factory = sqlite3.Row
        yield db


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def latest_completed_session(db_path):
    if not Path(db_path).is_file():
        return None
    with _db(db_path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='daily_market_scans'").fetchone():
            return None
        latest = db.execute("SELECT MAX(session_date) FROM daily_market_scans").fetchone()[0]
    return date.fromisoformat(latest) if latest else None


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _confirmation(db, day):
    # Web requests and the scheduler also read snapshots written before this table existed.
    if not _has_table(db, "market_scan_confirmations"):
        return None
    return db.execute("SELECT * FROM market_scan_confirmations WHERE session_date=?", (day,)).fetchone()


def _stored_phase(db, day, confirmation=None):
    if _has_table(db, "market_scan_phases"):
        row = db.execute("SELECT phase FROM market_scan_phases WHERE session_date=?", (day,)).fetchone()
        if row and row["phase"]:
            return row["phase"]
    if confirmation is None:
        confirmation = _confirmation(db, day)
    checked = confirmation is not None and confirmation["pending"] is not None
    return "confirmation" if checked else "preliminary"


def _stored_source(db, day):
    if not _has_table(db, "market_scan_phases"):
        return None
    columns = {row[1] for row in db.execute("PRAGMA table_info(market_scan_phases)")}
    if "source" not in columns:
        return None
    row = db.execute("SELECT source FROM market_scan_phases WHERE session_date=?", (day,)).fetchone()
    return row["source"] if row and row["source"] else None


def _attempt_phase(attempt, attempt_confirmation):
    if "phase" in attempt.keys() and attempt["phase"]:
        return attempt["phase"]
    confirmation_attempt = attempt_confirmation and attempt["id"] >= attempt_confirmation["first_attempt_id"]
    return "confirmation" if confirmation_attempt else "preliminary"


def published_phase(db_path, session_date):
    if not Path(db_path).is_file():
        return None
    day = session_date.isoformat() if isinstance(session_date, date) else str(session_date)
    with _db(db_path, readonly=True) as db:
        if not _has_table(db, "daily_market_scans"):
            return None
        if not db.execute("SELECT 1 FROM daily_market_scans WHERE session_date=?", (day,)).fetchone():
            return None
        return _stored_phase(db, day)


INTRADAY_RETRY_BACKOFF = timedelta(minutes=15)


def needs_scheduled_scan(db_path, session_date, *, phase="preliminary", max_partial_retries=2,
                         now=None, intraday_interval=timedelta(minutes=30)):
    if phase not in ("intraday", "preliminary", "confirmation"):
        raise ValueError("未知的掃描階段。")
    latest = latest_completed_session(db_path)
    if latest is not None and latest > session_date:
        return False
    if not Path(db_path).is_file():
        return True
    day = session_date.isoformat()
    with _db(db_path, readonly=True) as db:
        db.execute("BEGIN")
        has_attempts = _has_table(db, "market_scan_attempts")
        has_attempt_phase = has_attempts and any(
            row[1] == "phase" for row in db.execute("PRAGMA table_info(market_scan_attempts)")
        )
        non_intraday_filter = " AND (phase IS NULL OR phase != 'intraday')" if has_attempt_phase else ""

        if phase == "intraday":
            current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            if latest == session_date:
                confirmation = _confirmation(db, day)
                if _stored_phase(db, day, confirmation) != "intraday":
                    return False
                snapshot = db.execute("SELECT published_at FROM daily_market_scans WHERE session_date=?",
                                      (day,)).fetchone()
                if snapshot and snapshot["published_at"]:
                    published_at = datetime.fromisoformat(snapshot["published_at"])
                    if current - published_at < intraday_interval:
                        return False
            if has_attempts and has_attempt_phase:
                last_intraday = db.execute(
                    "SELECT status, started_at, finished_at FROM market_scan_attempts "
                    "WHERE session_date=? AND phase='intraday' ORDER BY id DESC LIMIT 1",
                    (day,),
                ).fetchone()
                if last_intraday and last_intraday["finished_at"]:
                    finished_at = datetime.fromisoformat(last_intraday["finished_at"])
                    cooldown = (
                        min(intraday_interval, INTRADAY_RETRY_BACKOFF)
                        if last_intraday["status"] in ("failed", "partial")
                        else intraday_interval
                    )
                    if current - finished_at < cooldown:
                        return False
            return True

        confirmation = _confirmation(db, day) if latest == session_date else None
        saved_phase = _stored_phase(db, day, confirmation) if latest == session_date else None

        if latest != session_date or (phase == "preliminary" and saved_phase == "intraday"):
            if not has_attempts:
                return True
            attempted = db.execute(
                f"SELECT COUNT(*) FROM market_scan_attempts WHERE session_date=?{non_intraday_filter}",
                (day,),
            ).fetchone()[0]
            return attempted <= max_partial_retries

        if phase == "confirmation":
            if confirmation is None:
                return True
            if confirmation["pending"] == "[]":
                return False
            retries = db.execute("SELECT COUNT(*) FROM market_scan_attempts WHERE session_date=? AND id>?",
                                 (day, confirmation["first_attempt_id"])).fetchone()[0]
            return retries < max_partial_retries
        if confirmation is not None:
            return False
        snapshot = db.execute("SELECT missing FROM daily_market_scans WHERE session_date=?", (day,)).fetchone()
        if not json.loads(snapshot["missing"]):
            return False
        attempts = db.execute(
            f"""SELECT COUNT(*) FROM market_scan_attempts WHERE session_date=?{non_intraday_filter} AND id >
                (SELECT MIN(id) FROM market_scan_attempts WHERE session_date=?{non_intraday_filter} AND status='complete')""",
            (day, day),
        ).fetchone()[0]
        return attempts < max_partial_retries

def _load_groups(loader):
    if loader is None:
        from market_universe import load_universe
        loader = load_universe
    try:
        raw = loader()
        groups = {}
        for name in GROUP_LABELS:
            symbols = raw.get(name, []) if name in ("portanahung", "reversal_alert") else raw[name]
            if not isinstance(symbols, (list, tuple)) or not all(isinstance(s, str) and s for s in symbols):
                raise ValueError(name)
            groups[name] = list(dict.fromkeys(symbols))
            if name not in OPTIONAL_GROUPS and not groups[name]:
                raise ValueError(name)
        return groups
    except Exception as exc:
        raise ScanUnavailable("無法取得完整的掃描名單。") from exc


def _symbol_frame(frame, symbol, batch_size):
    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return None
    if not isinstance(frame.columns, pd.MultiIndex):
        return frame if batch_size == 1 else None
    for level in range(frame.columns.nlevels):
        if symbol in frame.columns.get_level_values(level):
            return frame.xs(symbol, axis=1, level=level)
    return None


def _extend_confirmed_history(db_path, symbol, fresh, published_count):
    """Reuse the older prefix only when the fresh bars match the published series' suffix."""
    if len(fresh) < 2 or not 35 <= published_count <= PRICE_WINDOW:
        return fresh
    with _db(db_path, readonly=True) as db:
        previous = db.execute("""SELECT day,open,high,low,close,volume FROM market_bars WHERE symbol=? AND day<=?
                                 ORDER BY day DESC LIMIT ?""",
                              (symbol, fresh.index[-1].date().isoformat(), published_count)).fetchall()
    if len(previous) != published_count:
        return fresh
    stored = pd.DataFrame.from_records(previous[::-1], columns=["day", "Open", "High", "Low", "Close", "Volume"])
    stored.index = pd.to_datetime(stored.pop("day"))
    # Compare strictly prior sessions so intraday/preliminary updates to the latest bar
    # still reuse the verified historical prefix unless earlier closes split-adjusted.
    prior_stored = stored.loc[stored.index < fresh.index[-1]]
    overlap = prior_stored.loc[prior_stored.index.intersection(fresh.index)]
    if overlap.empty or not np.allclose(
            overlap["Close"], fresh.loc[overlap.index, "Close"], rtol=0, atol=0.00001):
        return fresh
    # Keep the verified stored prefix and replace its overlapping tail with the
    # fresh suffix. This also handles providers that return only the latest few
    # bars, while rejecting a discontinuous or mismatching history.
    prefix = stored.loc[stored.index < fresh.index[0]]
    return pd.concat([prefix, fresh]).tail(PRICE_WINDOW)


def qualifying_macd_crosses(macd, signal):
    """Return effective signal-line crosses confirmed after the latest MACD extreme in each zero-axis phase."""
    result = {"golden": [], "death": []}
    if len(macd) != len(signal) or len(macd) < 2:
        return result

    side = -1 if float(macd.iloc[0]) <= 0 else 1
    extreme_index = 0
    extreme_value = float(macd.iloc[0])
    candidate = None

    def finish():
        if candidate is not None:
            result["golden" if side < 0 else "death"].append(candidate)

    for index in range(1, len(macd)):
        current_macd = float(macd.iloc[index])
        current_signal = float(signal.iloc[index])
        current_side = -1 if current_macd <= 0 else 1
        if current_side != side:
            finish()
            side = current_side
            extreme_index = index
            extreme_value = current_macd
            candidate = None
            continue

        makes_new_extreme = current_macd < extreme_value if side < 0 else current_macd > extreme_value
        if makes_new_extreme:
            extreme_index = index
            extreme_value = current_macd
            candidate = None

        if index <= extreme_index:
            continue
        previous_macd = float(macd.iloc[index - 1])
        previous_signal = float(signal.iloc[index - 1])
        crossed_up = previous_macd <= previous_signal and current_macd > current_signal
        crossed_down = previous_macd >= previous_signal and current_macd < current_signal
        if side < 0 and crossed_up:
            candidate = index
        elif side > 0 and crossed_down:
            candidate = index

    finish()
    return result


def _cached_history_count(db_path, symbol, session):
    if not db_path or not Path(db_path).is_file():
        return 0
    with _db(db_path, readonly=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_bars'").fetchone():
            return 0
        rows = db.execute("SELECT open,high,low FROM market_bars WHERE symbol=? AND day<=? "
                          "ORDER BY day DESC LIMIT ?",
                          (symbol, session.isoformat(), PRICE_WINDOW)).fetchall()
    count = 0
    for row in rows:
        if any(row[column] is None for column in ("open", "high", "low")):
            break
        count += 1
    return count

def _calculate(symbol, frame, session, *, db_path=None, published_count=0, intraday=False):
    if frame is None or not {"Close", "Volume"}.issubset(frame.columns):
        raise ValueError("無可用日線")
    columns = [column for column in ("Open", "High", "Low", "Close", "Volume") if column in frame.columns]
    if not {"Close", "Volume"}.issubset(columns):
        raise ValueError("無可用日線")
    data = frame[columns].apply(pd.to_numeric, errors="coerce").copy()
    # Daily labels are exchange-local trading dates. Do not convert midnight to a different timezone.
    dates = pd.DatetimeIndex(data.index).tz_localize(None).normalize()
    data.index = dates
    data = data[~data.index.duplicated(keep="last")].sort_index().loc[:session.isoformat()]
    data = data.replace([np.inf, -np.inf], np.nan).dropna(subset=["Close"])
    if data.empty:
        raise ValueError("無可用日線")
    if data.index[-1].date() != session:
        label = "盤中行情" if intraday else "收盤"
        raise ValueError(f"缺少當日{label}，最近資料為 {data.index[-1].date().isoformat()}")
    fresh_count = len(data)
    required_volume_bars = VOLUME_WINDOW + VOLUME_BASELINE_WINDOW
    if fresh_count < required_volume_bars and published_count:
        data = _extend_confirmed_history(db_path, symbol, data, published_count)
    if len(data) < MINIMUM_PRICE_BARS:
        raise ValueError(f"日線不足 {MINIMUM_PRICE_BARS} 根（目前 {len(data)} 根）")
    close, volume = data["Close"], data["Volume"]
    checked_volume_bars = min(len(volume), required_volume_bars)
    if (close <= 0).any() or volume.tail(checked_volume_bars).isna().any() or (volume.tail(checked_volume_bars) < 0).any():
        raise ValueError("價格或成交量不完整")
    macd = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    signal = macd.ewm(span=9, adjust=False).mean()
    previous_macd, previous_signal = macd.shift(), signal.shift()
    cross_window = min(len(macd), MACD_CROSS_WINDOW)
    cross_offset = len(macd) - cross_window
    qualifying_crosses = qualifying_macd_crosses(macd.tail(cross_window), signal.tail(cross_window))
    crosses = {
        "golden": pd.Series(False, index=macd.index),
        "death": pd.Series(False, index=macd.index),
        "positive": (previous_macd <= 0) & (macd > 0),
        "negative": (previous_macd >= 0) & (macd < 0),
    }
    for kind, indexes in qualifying_crosses.items():
        if indexes:
            crosses[kind].iloc[[cross_offset + index for index in indexes]] = True
    events = {}
    for kind, condition in crosses.items():
        recent = condition.tail(EVENT_WINDOW)
        days = recent.index[recent]
        events[kind] = days[-1].date().isoformat() if len(days) else ""
    _normalize_recent_signals(events)
    # Compare the highest-volume day in the latest five sessions with a trimmed
    # prior-60-session mean, excluding the two largest baseline volumes.
    baseline = volume.iloc[-required_volume_bars:-VOLUME_WINDOW] if len(volume) >= required_volume_bars else None
    baseline_volume = (float(baseline.nlargest(VOLUME_BASELINE_WINDOW - 2).mean())
                       if baseline is not None and len(baseline) == VOLUME_BASELINE_WINDOW else 0.0)
    last_volume = float(volume.iloc[-1])
    recent_volumes = volume.iloc[-VOLUME_WINDOW:]
    highest_volume_date = recent_volumes.idxmax()
    highest_volume = float(recent_volumes.loc[highest_volume_date])
    volume_pct = (highest_volume / baseline_volume - 1) * 100 if baseline_volume else 0.0
    spike_dates = [highest_volume_date.date().isoformat()] if baseline_volume and highest_volume > 1.5 * baseline_volume else []
    row = dict(symbol=symbol, date=session.isoformat(), close=float(close.iloc[-1]),
               change_pct=float((close.iloc[-1] / close.iloc[-2] - 1) * 100),
               volume=last_volume, vol_pct=volume_pct, spike=bool(spike_dates), spike_dates=spike_dates,
               avg_dollar_volume=float((close * volume).tail(20).mean()), macd=float(macd.iloc[-1]),
               signal=float(signal.iloc[-1]), bar_count=min(len(close), PRICE_WINDOW), **events)
    if len(data) > fresh_count:
        row["stored_history_bars"] = len(data) - fresh_count
    if any(not math.isfinite(value) for value in row.values() if isinstance(value, float)):
        raise ValueError("無法計算有限的行情指標")
    bars = []
    for index, values in data.tail(PRICE_WINDOW).iterrows():
        turnover = values["Volume"]
        if pd.isna(turnover) or turnover < 0:
            continue
        ohlc = [float(values[column]) if column in data and pd.notna(values[column]) else None
                for column in ("Open", "High", "Low")]
        bars.append((symbol, index.date().isoformat(), *ohlc, float(values["Close"]), float(turnover)))
    return row, bars

def _download_results(symbols, session, download, *, db_path, published_rows, intraday=False):
    rows, bars, missing = {}, [], {}
    pending = list(symbols)
    cached_counts = {symbol: _cached_history_count(db_path, symbol, session) for symbol in pending}
    for size in (40, 12, 1):
        # A provider-wide outage should not trigger hundreds of single-name requests.
        if not pending or (size == 1 and len(pending) > 32):
            break
        for start in range(0, len(pending), size):
            batch = pending[start:start + size]
            # Reuse the 200-bar SQLite history on routine daily scans. Newly added
            # symbols (or symbols whose prefix failed a split/dividend overlap check)
            # get a long download so their indicators warm up.
            history_days = 45 if all(
                cached_counts.get(symbol, 0) >= PRICE_WINDOW and not missing.get(symbol, "").startswith("日線不足")
                for symbol in batch
            ) else 390
            try:
                frame = download(batch, start=(session - timedelta(days=history_days)).isoformat(),
                                 end=(session + timedelta(days=1)).isoformat(), interval="1d", auto_adjust=True,
                                 group_by="ticker", threads=4, progress=False, timeout=25, multi_level_index=True)
            except Exception:
                frame = None
            for symbol in batch:
                try:
                    # Retry the provider for full history before considering the stored prefix.
                    published = published_rows.get(symbol, {})
                    # Only extend with a stored prefix when that prefix already
                    # contains complete OHLC bars suitable for detail charts.
                    published_count = min(int(published.get("bar_count") or PRICE_WINDOW),
                                           cached_counts.get(symbol, 0))
                    row, history = _calculate(symbol, _symbol_frame(frame, symbol, len(batch)), session,
                                              db_path=db_path, published_count=published_count, intraday=intraday)
                except ValueError as exc:
                    reason = str(exc) if str(exc).startswith(("無", "缺少", "日線", "價格")) else "無法讀取日線資料"
                    if reason != "無可用日線" or symbol not in missing:
                        missing[symbol] = reason
                else:
                    rows[symbol] = row
                    bars.extend(history)
                    missing.pop(symbol, None)
        pending = list(missing)
    return rows, bars, missing

UPSERT_BARS_SQL = """INSERT INTO market_bars(symbol,day,open,high,low,close,volume)
                            VALUES(?,?,?,?,?,?,?)
                            ON CONFLICT(symbol,day) DO UPDATE SET open=excluded.open,high=excluded.high,
                            low=excluded.low,close=excluded.close,volume=excluded.volume
                            WHERE market_bars.open IS NOT excluded.open OR market_bars.high IS NOT excluded.high
                               OR market_bars.low IS NOT excluded.low OR market_bars.close != excluded.close
                               OR market_bars.volume != excluded.volume"""


def backfill_symbols(db_path, symbols, *, download=None, skip_missing=False):
    """Add symbols missing from the latest published session (e.g. new Portanahung or Reversal Alert tickers)."""
    session = latest_completed_session(db_path)
    if session is None:
        return 0
    day = session.isoformat()
    with _db(db_path, readonly=True) as db:
        saved = db.execute("SELECT results, missing FROM daily_market_scans WHERE session_date=?", (day,)).fetchone()
        saved_phase = _stored_phase(db, day)
    known = set(json.loads(saved["results"]))
    if skip_missing:
        known.update(json.loads(saved["missing"]))
    todo = [s for s in dict.fromkeys(symbols) if s not in known]
    if not todo:
        return 0
    lock_path = str(Path(db_path).resolve()) + ".scan-lock"
    with closing(sqlite3.connect(lock_path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            return 0  # a full scan is running; it will pick these symbols up
        fresh, bars, missing = _download_results(todo, session, download or yf.download,
                                                 db_path=db_path, published_rows={},
                                                 intraday=(saved_phase == "intraday"))
        with _db(db_path) as db:
            db.executemany(UPSERT_BARS_SQL, bars)
            row = db.execute("SELECT results, missing FROM daily_market_scans WHERE session_date=?", (day,)).fetchone()
            results, reasons = json.loads(row["results"]), json.loads(row["missing"])
            results.update(fresh)
            for symbol in fresh:
                reasons.pop(symbol, None)
            if fresh or len(todo) < 10:
                for symbol, reason in missing.items():
                    if symbol not in results:
                        reasons[symbol] = reason
            db.execute("UPDATE daily_market_scans SET results=?, missing=? WHERE session_date=?",
                       (json.dumps(results, allow_nan=False), json.dumps(reasons), day))
    return len(fresh)


def _load_stored_bars_for_marketdata(db, symbol, day):
    """Return (prior_ohlcv_records, existing_today_bar_or_None) for one symbol."""
    rows = db.execute(
        "SELECT day,open,high,low,close,volume FROM market_bars "
        "WHERE symbol=? AND day<=? ORDER BY day DESC LIMIT ?",
        (symbol, day, PRICE_WINDOW),
    ).fetchall()
    existing_today = None
    prior_desc = []
    for row in rows:
        if row["day"] == day:
            existing_today = dict(row)
            continue
        if any(row[col] is None for col in ("open", "high", "low")):
            break
        prior_desc.append(row)
        if len(prior_desc) >= PRICE_WINDOW - 1:
            break
    return list(reversed(prior_desc)), existing_today


def _download_results_marketdata(
    symbols,
    session,
    *,
    db_path,
    phase,
    published_rows,
    fallback_download=None,
    now=None,
):
    """Fetch 23-hour intraday or closing OHLCV via Market Data, falling back to yfinance as needed."""
    import marketdata_client
    from scheduled_market_scan import session_boundaries

    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    overnight_start, session_open, _ = session_boundaries(session)
    overnight_start_ts = overnight_start.timestamp() - 300  # 5-minute clock tolerance before 21:00 ET
    session_open_ts = session_open.timestamp()
    regular_only = phase != "intraday"
    day = session.isoformat()
    reserve = marketdata_client.min_credit_reserve()

    try:
        snapshot, rate = marketdata_client.fetch_snapshot()
        live_quotes = {}
        if not regular_only:
            if "remaining" in rate and rate["remaining"] < reserve:
                raise marketdata_client.RateLimitError(
                    f"Market Data 剩餘額度 {rate['remaining']} 低於保留值 {reserve}。"
                )
            live_quotes, rate = marketdata_client.fetch_bulk_quotes(symbols, min_remaining=reserve)
    except marketdata_client.MarketDataError as exc:
        print(f"Market Data fetch unavailable ({type(exc).__name__}): {exc}", flush=True)
        if regular_only or current >= session_open:
            rows, bars, missing = _download_results(
                symbols, session, fallback_download or yf.download,
                db_path=db_path, published_rows=published_rows, intraday=(phase == "intraday"),
            )
            return rows, bars, missing, "yfinance"
        return {}, [], {s: "Market Data 暫時無法連線" for s in symbols}, "marketdata"

    # Verify Market Data actually has fresh quotes for this session before allowing carry-forward.
    fresh_quotes = 0
    for symbol in symbols:
        md_sym = marketdata_client.to_marketdata_symbol(symbol)
        q = live_quotes.get(symbol) if not regular_only else snapshot.get(md_sym)
        if q is None:
            q = snapshot.get(md_sym)
        selected = marketdata_client.smart_quote_price(
            q, session_open_ts=session_open_ts, overnight_start_ts=overnight_start_ts, regular_only=regular_only
        )
        if selected and selected[2]:
            fresh_quotes += 1

    if fresh_quotes == 0:
        if regular_only or current >= session_open:
            rows, bars, missing = _download_results(
                symbols, session, fallback_download or yf.download,
                db_path=db_path, published_rows=published_rows, intraday=(phase == "intraday"),
            )
            return rows, bars, missing, "yfinance"
        return {}, [], {s: "尚無當日盤中報價" for s in symbols}, "marketdata"

    rows, bars, missing = {}, [], {}
    yf_fallback = []
    allow_carry_forward = not regular_only

    with _db(db_path, readonly=True) as db:
        has_bars_table = _has_table(db, "market_bars")
        for symbol in symbols:
            if not has_bars_table or not marketdata_client.is_us_equity_symbol(symbol):
                yf_fallback.append(symbol)
                continue
            md_sym = marketdata_client.to_marketdata_symbol(symbol)
            snap_q = snapshot.get(md_sym)
            live_q = live_quotes.get(symbol) if not regular_only else None
            primary_q = live_q or snap_q
            if primary_q is None:
                yf_fallback.append(symbol)
                continue
            prior_rows, existing_today = _load_stored_bars_for_marketdata(db, symbol, day)
            if len(prior_rows) < MINIMUM_PRICE_BARS - 1:
                yf_fallback.append(symbol)
                continue
            today_bar = marketdata_client.build_session_bar(
                live_q,
                session_open_ts=session_open_ts,
                overnight_start_ts=overnight_start_ts,
                regular_only=regular_only,
                existing_today_bar=existing_today,
                snapshot_quote=snap_q,
                allow_carry_forward=allow_carry_forward,
            )
            if today_bar is None:
                yf_fallback.append(symbol)
                continue
            o, h, lo, c, vol = today_bar
            prev_close = float(prior_rows[-1]["close"])
            selected = marketdata_client.smart_quote_price(
                primary_q,
                session_open_ts=session_open_ts,
                overnight_start_ts=overnight_start_ts,
                regular_only=regular_only,
            )
            is_regular_vol = bool(selected and selected[1])
            if marketdata_client.looks_like_split(c, prev_close, primary_q, is_regular_volume=is_regular_vol):
                yf_fallback.append(symbol)
                continue

            records = [
                (r["day"], float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]), float(r["volume"]))
                for r in prior_rows
            ]
            records.append((day, o, h, lo, c, vol))
            frame = pd.DataFrame.from_records(records, columns=["day", "Open", "High", "Low", "Close", "Volume"])
            frame.index = pd.to_datetime(frame.pop("day"))
            try:
                row, _ = _calculate(symbol, frame, session, intraday=(phase == "intraday"))
            except ValueError as exc:
                missing[symbol] = str(exc) if str(exc).startswith(("無", "缺少", "日線", "價格")) else "無法讀取日線資料"
            else:
                rows[symbol] = row
                bars.append((symbol, day, o, h, lo, c, vol))

    if yf_fallback:
        if regular_only or current >= session_open:
            fb_rows, fb_bars, fb_missing = _download_results(
                yf_fallback, session, fallback_download or yf.download,
                db_path=db_path, published_rows=published_rows, intraday=(phase == "intraday"),
            )
            rows.update(fb_rows)
            bars.extend(fb_bars)
            for sym, reason in fb_missing.items():
                if sym not in rows:
                    missing[sym] = reason
        else:
            for sym in yf_fallback:
                missing[sym] = "等待美股開盤或歷史日線補齊"

    return rows, bars, missing, "marketdata"


def run_scan(db_path, session_date, *, phase="preliminary", load_universe=None, download=None, use_marketdata=None):
    """Publish one session; intraday refreshes and closing phases each re-fetch the roster."""
    if type(session_date) is not date:
        raise TypeError("session_date must be a date")
    if phase not in ("intraday", "preliminary", "confirmation"):
        raise ValueError("未知的掃描階段。")
    # This lock database has no portfolio data. SQLite releases its lock after a process crash.
    lock_path = str(Path(db_path).resolve()) + ".scan-lock"
    with closing(sqlite3.connect(lock_path, timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            raise ScanUnavailable("已有掃描正在執行。") from exc
        if use_marketdata is None:
            import marketdata_client
            use_md = download is None and bool(marketdata_client.get_token())
        else:
            use_md = bool(use_marketdata)
        return _run_locked(db_path, session_date, phase, load_universe, download or yf.download, use_marketdata=use_md)

def _run_locked(db_path, session, phase, loader, download, *, use_marketdata=False):
    day = session.isoformat()
    with _db(db_path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        init_schema(db)
        db.execute("""UPDATE market_scan_attempts SET status='interrupted', finished_at=?,
                      error='上次掃描未完成。' WHERE status='running'""", (_now(),))
        saved = db.execute("SELECT * FROM daily_market_scans WHERE session_date=?", (day,)).fetchone()
        confirmation = _confirmation(db, day)
        saved_phase = _stored_phase(db, day, confirmation) if saved else None
        groups = json.loads(saved["members"]) if saved else None
        rows = json.loads(saved["results"]) if saved else {}
        missing = json.loads(saved["missing"]) if saved else {}
        pending = json.loads(confirmation["pending"]) if confirmation and confirmation["pending"] is not None else None
        if saved and (
            (phase == "intraday" and saved_phase != "intraday")
            or (phase == "preliminary" and saved_phase != "intraday" and (confirmation or not missing))
            or pending == []
        ):
            return dict(status="skipped", phase=phase, as_of=day, count=len(rows), target_count=len(rows) + len(missing),
                        missing_count=len(missing))
        attempt_started = _now()
        attempt = db.execute(
            "INSERT INTO market_scan_attempts(session_date,started_at,status,phase) VALUES(?,?,'running',?)",
            (day, attempt_started, phase),
        ).lastrowid
        if phase == "confirmation" and confirmation is None:
            db.execute("INSERT INTO market_scan_confirmations(session_date,first_attempt_id) VALUES(?,?)", (day, attempt))
    upgrading_from_intraday = saved is not None and saved_phase == "intraday" and phase != "intraday"
    try:
        if groups is None:
            groups = _load_groups(loader)
            save_sheet_lists(db_path, groups, read_at=attempt_started)
        elif upgrading_from_intraday:
            try:
                groups = _load_groups(loader)
                save_sheet_lists(db_path, groups, read_at=attempt_started)
            except ScanUnavailable:
                pass
        targets = list(dict.fromkeys(s for symbols in groups.values() for s in symbols))
        # Include browser-specific holdings in the shared scan pass so their
        # prices, signals, and history are available from SQLite intraday.
        with _db(db_path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='user_holdings'").fetchone():
                personal_symbols = [row[0] for row in db.execute(
                    "SELECT DISTINCT symbol FROM user_holdings ORDER BY symbol").fetchall()]
            else:
                personal_symbols = []
            # The Portanahung and Reversal Alert rosters may change between sessions; scan their latest copies too.
            personal_symbols += [row[0] for row in db.execute(
                "SELECT symbol FROM market_universe_lists WHERE list_key IN ('portanahung', 'reversal_alert') "
                "ORDER BY list_key, position").fetchall()]
        targets = list(dict.fromkeys([*targets, *personal_symbols]))
        with _db(db_path) as db:
            db.execute("UPDATE market_scan_attempts SET target_count=?, result_count=? WHERE id=?",
                       (len(targets), len(rows), attempt))
        if phase == "intraday":
            requested = targets
            published_rows = rows
            base_rows = dict(rows)
        elif phase == "confirmation":
            requested = targets if pending is None else pending
            published_rows = rows
            base_rows = {} if upgrading_from_intraday else dict(rows)
        elif upgrading_from_intraday:
            requested = targets
            published_rows = rows
            base_rows = {}
        else:
            requested = [s for s in targets if s not in rows]
            published_rows = {}
            base_rows = dict(rows)
        if use_marketdata:
            fresh, bars, missing, data_source = _download_results_marketdata(
                requested, session, db_path=db_path, phase=phase,
                published_rows=published_rows, fallback_download=download,
            )
        else:
            fresh, bars, missing = _download_results(
                requested, session, download, db_path=db_path,
                published_rows=published_rows, intraday=(phase == "intraday"),
            )
            data_source = "yfinance"
        if phase == "confirmation" and not fresh:
            # Keep the already-published preliminary/intraday snapshot visible and retry
            # the confirmation later. A provider miss for one or every symbol
            # must not turn good quotes into a failed publication.
            retry_symbols = list(missing) or list(requested)
            finished = _now()
            message = "複核未取得新行情；保留先前資料，稍後重試。" if upgrading_from_intraday else "複核未取得新行情；保留初掃資料，稍後重試。"
            with _db(db_path) as db:
                db.execute("UPDATE market_scan_confirmations SET pending=? WHERE session_date=?",
                           (json.dumps(retry_symbols), day))
                db.execute("""UPDATE market_scan_attempts SET status='partial',finished_at=?,result_count=?,error=?,missing=?
                            WHERE id=?""", (finished, len(rows), message, json.dumps(missing), attempt))
            return dict(status="partial", phase=phase, as_of=day, count=len(rows), target_count=len(targets),
                        missing_count=len(missing), confirmation_pending_count=len(retry_symbols),
                        data_source=data_source)
        if phase == "intraday" and saved is not None and not fresh:
            finished = _now()
            message = "盤中更新未取得新行情；保留先前盤中資料，稍後重試。"
            with _db(db_path) as db:
                db.execute("""UPDATE market_scan_attempts SET status='partial',finished_at=?,result_count=?,error=?,missing=?
                            WHERE id=?""", (finished, len(rows), message, json.dumps(missing), attempt))
            return dict(status="partial", phase=phase, as_of=day, count=len(rows), target_count=len(targets),
                        missing_count=len(missing), confirmation_pending_count=None, data_source=data_source)
        if not fresh and not base_rows:
            if phase == "intraday":
                raise ScanUnavailable("盤中掃描尚未取得任何有效行情；保留上一交易日資料並稍後重試。")
            raise ScanUnavailable("初掃尚未取得任何有效行情；保留上一交易日資料並稍後重試。")
        rows = dict(base_rows)
        rows.update(fresh)
        finished = _now()
        unavailable = {s: reason for s, reason in missing.items() if s not in rows}
        with _db(db_path) as db:
            db.executemany(UPSERT_BARS_SQL, bars)
            db.execute("""INSERT INTO daily_market_scans(session_date,published_at,members,results,missing)
                        VALUES(?,?,?,?,?) ON CONFLICT(session_date) DO UPDATE SET
                        published_at=excluded.published_at,members=excluded.members,
                        results=excluded.results,missing=excluded.missing""",
                       (day, finished, json.dumps(groups), json.dumps(rows, allow_nan=False), json.dumps(unavailable)))
            db.execute("""INSERT INTO market_scan_phases(session_date,phase,updated_at,source)
                        VALUES(?,?,?,?) ON CONFLICT(session_date) DO UPDATE SET
                        phase=excluded.phase,updated_at=excluded.updated_at,source=excluded.source""",
                       (day, phase, finished, data_source))
            if phase == "confirmation":
                db.execute("UPDATE market_scan_confirmations SET pending=? WHERE session_date=?",
                           (json.dumps(list(missing)), day))
            db.execute("""UPDATE market_scan_attempts SET status='complete',finished_at=?,result_count=?,missing=?
                        WHERE id=?""", (finished, len(rows), json.dumps(missing), attempt))
        if phase == "confirmation":
            confirm_sheet_lists(db_path, finished)
        return dict(status="complete", phase=phase, as_of=day, count=len(rows), target_count=len(targets),
                    missing_count=len(unavailable), confirmation_pending_count=len(missing) if phase == "confirmation" else None,
                    data_source=data_source)
    except Exception as exc:
        message = str(exc) if isinstance(exc, ScanUnavailable) else "掃描未完成，請查看排程紀錄。"
        with _db(db_path) as db:
            db.execute("""UPDATE market_scan_attempts SET status='failed',finished_at=?,result_count=?,error=?,missing=?
                        WHERE id=?""", (_now(), len(rows), message, json.dumps(missing), attempt))
        if isinstance(exc, ScanUnavailable):
            raise
        raise ScanUnavailable(message) from exc

def read_scan(db_path, group="all", as_of=None, *, portanahung_positions=None):
    """Return one coherent persisted publication; no source or quote calls on the request path."""
    if group != "all" and group not in GROUP_LABELS:
        raise ValueError("未知的股票分類。")
    if as_of:
        try:
            as_of = date.fromisoformat(as_of).isoformat()
        except ValueError:
            raise ValueError("資料日期須為 YYYY-MM-DD。") from None
    with _db(db_path, readonly=True) as db:
        db.execute("BEGIN")
        if as_of:
            saved = db.execute("SELECT * FROM daily_market_scans WHERE session_date=?", (as_of,)).fetchone()
        else:
            saved = db.execute("SELECT * FROM daily_market_scans ORDER BY session_date DESC LIMIT 1").fetchone()
        attempt = db.execute("SELECT * FROM market_scan_attempts ORDER BY id DESC LIMIT 1").fetchone()
        confirmation = _confirmation(db, saved["session_date"]) if saved else None
        saved_phase = _stored_phase(db, saved["session_date"], confirmation) if saved else None
        saved_source = _stored_source(db, saved["session_date"]) if saved else None
        attempt_confirmation = _confirmation(db, attempt["session_date"]) if attempt else None
        persisted_lists = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_universe_lists'").fetchone():
            for key in PERSISTED_LISTS:
                persisted_lists[key] = [row[0] for row in db.execute(
                    "SELECT symbol FROM market_universe_lists WHERE list_key=? ORDER BY position", (key,)
                )]
        market_caps, market_caps_at = {}, None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_caps'").fetchone():
            market_caps = {row[0]: row[1] for row in db.execute("SELECT symbol, market_cap FROM market_caps")}
            market_caps_at = db.execute("SELECT MAX(updated_at) FROM market_caps").fetchone()[0]
        positions = dict(portanahung_positions or {})
        if group == "portanahung" and portanahung_positions is None and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='portanahung_positions'").fetchone():
            positions = {row[0]: row[1] for row in db.execute("SELECT symbol, shares FROM portanahung_positions")}
    latest_attempt = None
    if attempt:
        latest_attempt = dict(as_of=attempt["session_date"], status=attempt["status"],
                              phase=_attempt_phase(attempt, attempt_confirmation),
                              started_at=attempt["started_at"], finished_at=attempt["finished_at"],
                              target_count=attempt["target_count"], count=attempt["result_count"],
                              error=attempt["error"], missing=json.loads(attempt["missing"]))
    if not saved:
        return dict(status="pending", error="此交易日尚無已發布的掃描結果。", rows=[], latest_attempt=latest_attempt)
    groups, results, missing_reasons = (json.loads(saved[k]) for k in ("members", "results", "missing"))
    # The energy roster is maintained in code. Older published snapshots may
    # still contain the retired energy-sector list, so present the current
    # AI-power roster even before the next scheduled market scan refreshes it.
    from market_universe import AI_POWER_SYMBOLS
    groups["energy"] = AI_POWER_SYMBOLS.copy()
    # Normalize persisted rows so opposite directions cannot be selected together.
    for row in results.values():
        _normalize_recent_signals(row)
    # These two rosters are editable in Google Sheets and are stored separately
    # so a newly imported list is visible before the next full market scan.
    for key, roster in persisted_lists.items():
        if roster:
            groups[key] = roster
    # A live read from Portanahung (web request path) supersedes the scheduler's stored copy.
    if portanahung_positions is not None:
        groups["portanahung"] = list(portanahung_positions)
    membership, summaries = {}, {}
    for key, symbols in groups.items():
        for rank, symbol in enumerate(symbols, start=1):
            membership.setdefault(symbol, {})[key] = rank
        count = sum(symbol in results for symbol in symbols)
        summaries[key] = dict(label=GROUP_LABELS[key], count=count, target_count=len(symbols), missing_count=len(symbols)-count)
    for key, label in GROUP_LABELS.items():
        summaries.setdefault(key, dict(label=label, count=0, target_count=0, missing_count=0))
    symbols = list(membership) if group == "all" else groups.get(group, [])
    rows, missing = [], []
    for symbol in symbols:
        ranks = membership[symbol]
        if symbol in results:
            row = dict(results[symbol], groups=list(ranks), group_ranks=ranks, market_cap=market_caps.get(symbol))
            if symbol in positions:
                row["shares"] = positions[symbol]
                row["market_value"] = positions[symbol] * row["close"]
            rows.append(row)
        else:
            reason = missing_reasons.get(symbol, "尚未有此交易日的掃描行情。")
            missing.append(dict(symbol=symbol, reason=reason, groups=list(ranks), group_ranks=ranks))
    if group == "all":
        rows.sort(key=lambda row: (-row["avg_dollar_volume"], row["symbol"]))
    checked = saved_phase == "confirmation" and confirmation is not None and confirmation["pending"] is not None
    pending = set(json.loads(confirmation["pending"])) if checked else membership.keys()
    awaiting = [s for s in symbols if s in pending]
    return dict(status="complete", group=group, group_label=GROUP_LABELS.get(group, "全部"), groups=summaries,
                as_of=saved["session_date"], published_at=saved["published_at"], latest_attempt=latest_attempt,
                phase=saved_phase, data_source=saved_source or "yfinance", confirmation_pending=awaiting,
                confirmation_pending_count=len(awaiting),
                target_count=len(symbols), count=len(rows), missing_count=len(missing), missing=missing, rows=rows,
                volume_threshold=1.5, volume_window=VOLUME_WINDOW,
                volume_baseline_window=VOLUME_BASELINE_WINDOW,
                price_window=PRICE_WINDOW, event_window=EVENT_WINDOW,
                market_cap_threshold=MARKET_CAP_THRESHOLD, market_caps_updated_at=market_caps_at,
                market_cap_count=len(market_caps))
