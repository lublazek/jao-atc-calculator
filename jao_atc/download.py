"""Download Core intraday ATCs (IDCC runs a-e) from the JAO publication tool.

Each IDCC run is published as its own dataset, ``IDCC{RUN}_intradayAtc``.
The result for one run is a DataFrame indexed by MTU (local time) with one
column per directed border, named ``FROM>TO`` (e.g. ``CZ>SK``).

Default delivery day per run, used when no day is given:

    IDCC(a), IDCC(b)             tomorrow   (calculated today for the next day)
    IDCC(c), IDCC(d), IDCC(e)    today

Usage from Python::

    from jao_atc.download import fetch_all, fetch_run
    dfs = fetch_all()                    # every run for its default day, prints a check table
    dfs = fetch_all('2026-11-21')        # every run for one given day
    df  = fetch_run('B', 'tomorrow')     # one run

Usage from the command line (saves CSVs to ``data/``)::

    python -m jao_atc.download                         # default day per run
    python -m jao_atc.download --day 2026-11-21 --runs CD

Run timing (delivery day D, local time) is in RUN_INFO: IDCC(a) at D-1 15:00
and IDCC(b) at D-1 22:00 cover the whole of D; IDCC(c) at 04:00 for 06:00 onwards,
IDCC(d) at 10:00 for 12:00 onwards, IDCC(e) at 16:00 for 18:00 onwards.
"""
from __future__ import annotations

import argparse
import time
import warnings
from pathlib import Path

import pandas as pd
import requests

TZ = 'Europe/Luxembourg'
BASE_URL = 'https://publicationtool.jao.eu/coreID/api/data'
RUNS = ('A', 'B', 'C', 'D', 'E')
TIMEOUT = 60
RETRY_WAIT = (2, 5)          # seconds to wait before the 2nd and the 3rd attempt
MTU = pd.Timedelta(minutes=15)

# When each run is calculated, from which MTU of delivery day D it applies
# (local time) and which day it is downloaded for by default.
RUN_INFO = {
    'A': {'calc_day': 'D-1', 'calc_time': '15:00', 'from': '00:00', 'default_day': 'tomorrow'},
    'B': {'calc_day': 'D-1', 'calc_time': '22:00', 'from': '00:00', 'default_day': 'tomorrow'},
    'C': {'calc_day': 'D',   'calc_time': '04:00', 'from': '06:00', 'default_day': 'today'},
    'D': {'calc_day': 'D',   'calc_time': '10:00', 'from': '12:00', 'default_day': 'today'},
    'E': {'calc_day': 'D',   'calc_time': '16:00', 'from': '18:00', 'default_day': 'today'},
}


class NotPublishedError(LookupError):
    """The requested IDCC run has no data for the requested day.

    ``reason`` is the explanation without the run name, for the check table.
    """

    def __init__(self, msg: str, reason: str | None = None):
        super().__init__(msg)
        self.reason = reason or msg


def dataset_name(run: str) -> str:
    run = run.upper()
    if run not in RUNS:
        raise ValueError(f'Unknown IDCC run {run!r}; expected one of {", ".join(RUNS)}')
    return f'IDCC{run}_intradayAtc'


def _delivery_day(day=None, tz: str = TZ) -> pd.Timestamp:
    """Midnight (local time) of the delivery day.

    ``day`` may be None / 'today', 'tomorrow', or anything pd.Timestamp accepts.
    """
    if day is None or (isinstance(day, str) and day.lower() == 'today'):
        return pd.Timestamp.now(tz=tz).normalize()
    if isinstance(day, str) and day.lower() == 'tomorrow':
        return (pd.Timestamp.now(tz=tz).normalize() + pd.DateOffset(days=1)).normalize()
    ts = pd.Timestamp(day)
    ts = ts.tz_localize(tz) if ts.tzinfo is None else ts.tz_convert(tz)
    return ts.normalize()


def default_day(run: str, tz: str = TZ) -> pd.Timestamp:
    """Delivery day a run is downloaded for when no day is given."""
    return _delivery_day(RUN_INFO[run.upper()]['default_day'], tz)


def _utc(ts: pd.Timestamp) -> str:
    return ts.tz_convert('UTC').strftime('%Y-%m-%dT%H:%M:%S.000Z')


def _to_frame(rows: list[dict], tz: str) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(index=pd.DatetimeIndex([], tz=tz, name='mtu'))
    df = pd.DataFrame(rows)
    df['mtu'] = pd.to_datetime(df['dateTimeUtc'], utc=True).dt.tz_convert(tz)
    df = df.set_index('mtu').sort_index()
    df = df[[c for c in df.columns if c.startswith('border_')]]
    df.columns = [c.removeprefix('border_').replace('_', '>') for c in df.columns]
    return df.apply(pd.to_numeric, errors='coerce')


def coverage_start(run: str, day=None, tz: str = TZ) -> pd.Timestamp:
    """First MTU (local time) of delivery day ``day`` that ``run`` applies to."""
    h, m = map(int, RUN_INFO[run.upper()]['from'].split(':'))
    return _delivery_day(day, tz).replace(hour=h, minute=m)


def _expected_mtus(first: pd.Timestamp, end: pd.Timestamp) -> pd.DatetimeIndex:
    """All 15-min MTUs in [first, end), stepping in UTC so DST days get 92/100 MTUs."""
    idx = pd.date_range(first.tz_convert('UTC'), end.tz_convert('UTC'), freq=MTU, inclusive='left')
    return idx.tz_convert(first.tz)


def _get(http, url: str, params: dict):
    """GET with up to 3 attempts on timeouts, lost connections and server errors (5xx)."""
    for wait in (*RETRY_WAIT, None):
        try:
            r = http.get(url, params=params, timeout=TIMEOUT)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            status = getattr(e.response, 'status_code', None)
            if wait is None or (status is not None and status < 500):
                raise                                  # last attempt, or a 4xx that will not change
            time.sleep(wait)


def _why_empty(start: pd.Timestamp, end: pd.Timestamp, first: pd.Timestamp, raw: pd.DataFrame) -> str:
    """Explain why nothing was left for the requested day, from what the API returned."""
    if raw.empty:
        return f'not published for {start.date()} - the API returned no data'
    if not ((raw.index >= start) & (raw.index < end)).any():
        days = ', '.join(sorted({f'{t:%Y-%m-%d}' for t in raw.index}))
        return f'the API returned data for {days}, none for the requested {start.date()}'
    return f'the API returned {start.date()} only before {first:%H:%M}; the run covers {first:%H:%M} onwards'


def fetch_run(run: str = 'D', day=None, tz: str = TZ, trim: bool = True,
              session: requests.Session | None = None) -> pd.DataFrame:
    """Fetch one IDCC run for one delivery day.

    ``day=None`` uses the run's default day (see RUN_INFO). With ``trim``
    (default) only the MTUs the run covers are kept, e.g. IDCC(d) from 12:00.
    ``df.attrs`` records the requested day and what was dropped, for the check
    table. Raises NotPublishedError if nothing is left, saying what the API returned.
    """
    run = run.upper()
    start = default_day(run, tz) if day is None else _delivery_day(day, tz)
    end = start + pd.DateOffset(days=1)         # calendar day: 23h/25h on DST switch days
    r = _get(session or requests, f'{BASE_URL}/{dataset_name(run)}',
             {'FromUtc': _utc(start), 'ToUtc': _utc(end)})
    raw = _to_frame(r.json().get('data') or [], tz)
    first = coverage_start(run, start, tz) if trim else start
    df = raw[(raw.index >= first) & (raw.index < end)]
    df = df[~df.index.duplicated(keep='last')]
    if df.empty:
        reason = _why_empty(start, end, first, raw)
        raise NotPublishedError(f'IDCC({run.lower()}): {reason}', reason)
    missing = _expected_mtus(first, end).difference(df.index)
    if len(missing):
        warnings.warn(f'IDCC({run.lower()}) {start.date()}: {len(missing)} MTU(s) missing, '
                      f'first {missing[0]:%H:%M}', stacklevel=2)
    df = df.copy()
    df.attrs.update(requested=start, missing=len(missing),
                    other_days=int(((raw.index < start) | (raw.index >= end)).sum()))
    return df


def fetch_all(day=None, runs=RUNS, tz: str = TZ, trim: bool = True,
              verbose: bool = True) -> dict[str, pd.DataFrame]:
    """Fetch several IDCC runs and print a check table.

    ``day=None``: every run for its own default day - IDCC(a), (b) tomorrow,
    IDCC(c), (d), (e) today. A given ``day`` ('2026-11-21', 'today',
    'tomorrow') is used for all runs. Runs that are not published, or whose
    download fails, are skipped, so one bad run does not lose the others.
    """
    days = {r.upper(): default_day(r, tz) if day is None else _delivery_day(day, tz) for r in runs}
    out: dict[str, pd.DataFrame] = {}
    problems: dict[str, str] = {}
    with requests.Session() as s:
        for run, d in days.items():
            try:
                out[run] = fetch_run(run, d, tz, trim=trim, session=s)
            except NotPublishedError as e:
                problems[run] = e.reason
            except (requests.RequestException, ValueError) as e:
                problems[run] = f'download failed - {e}'
    if verbose:
        print(check_table(days, out, problems))
    return out


def check_table(days: dict, dfs: dict[str, pd.DataFrame], problems: dict[str, str]) -> str:
    """Per run: requested day, the day of the first MTU in the downloaded data, MTUs, status."""
    head = f'{"IDCC":<6}{"requested":<12}{"in data":<12}{"MTUs":>5}  {"from":<7}{"to":<7}status'
    lines = ['Check of downloaded IDCC runs', head, '-' * len(head)]
    for run, day in days.items():
        df = dfs.get(run)
        if df is None:
            lines.append(f'({run.lower()})   {day:%Y-%m-%d}  {"-":<12}{0:>5}  {"-":<7}{"-":<7}{problems[run]}')
            continue
        status = 'ok' if df.index[0].normalize() == day else 'DAY MISMATCH'
        if df.attrs.get('missing'):
            status += f', {df.attrs["missing"]} MTUs missing'
        if df.attrs.get('other_days'):
            status += f', {df.attrs["other_days"]} MTUs of other days dropped'
        lines.append(f'({run.lower()})   {day:%Y-%m-%d}  {df.index[0]:%Y-%m-%d}  {len(df):>5}  '
                     f'{df.index[0]:%H:%M}  {df.index[-1]:%H:%M}  {status}')
    return '\n'.join(lines)


def select(dfs: dict[str, pd.DataFrame], run: str) -> pd.DataFrame:
    """Pick one run from fetch_all() output."""
    run = run.upper()
    if run not in dfs:
        avail = ', '.join(sorted(dfs)) or 'none'
        raise NotPublishedError(f'IDCC({run.lower()}) was not downloaded - available runs: {avail}. '
                                f'The check table above says why.')
    return dfs[run]


def _file(folder, run: str, day, tz: str) -> Path:
    return Path(folder) / f'IDCC{run.upper()}_{_delivery_day(day, tz).date()}.csv'


def save(dfs: dict[str, pd.DataFrame], folder: str | Path = 'data', tz: str = TZ) -> list[Path]:
    """Save each run as data/IDCC{RUN}_{YYYY-MM-DD}.csv, the day taken from its own data."""
    Path(folder).mkdir(parents=True, exist_ok=True)
    paths = []
    for run, df in dfs.items():
        p = _file(folder, run, df.index[0], tz)
        df.to_csv(p)
        paths.append(p)
    return paths


def load(run: str, day=None, folder: str | Path = 'data', tz: str = TZ) -> pd.DataFrame:
    """Load a run previously saved with save(). ``day=None`` uses the run's default day."""
    d = default_day(run, tz) if day is None else day
    df = pd.read_csv(_file(folder, run, d, tz), index_col='mtu')
    df.index = pd.to_datetime(df.index, utc=True).tz_convert(tz)
    return df


def main(argv=None) -> None:
    p = argparse.ArgumentParser(description='Download JAO Core IDCC ATCs.')
    p.add_argument('--day', help="Delivery day YYYY-MM-DD, 'today' or 'tomorrow' for all runs "
                                 "(default: IDCC(a), (b) tomorrow; IDCC(c), (d), (e) today)")
    p.add_argument('--runs', default=''.join(RUNS), help='Runs to fetch, e.g. ABCDE or D')
    p.add_argument('--out', default='data', help='Output folder (default: data/)')
    a = p.parse_args(argv)
    dfs = fetch_all(a.day, runs=a.runs)
    for path in save(dfs, a.out):
        print(f'saved {path}')


if __name__ == '__main__':
    main()
