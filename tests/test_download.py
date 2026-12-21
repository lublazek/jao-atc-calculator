import pandas as pd
import pytest
import requests

from jao_atc import download as dl

# Most fixtures hold only a few MTUs; the completeness warning is tested on its own.
pytestmark = pytest.mark.filterwarnings('ignore:IDCC.*MTU')

ROWS = [
    {'dateTimeUtc': '2026-11-20T23:15:00Z', 'border_CZ_SK': 500, 'border_SK_CZ': -20, 'id': 2},
    {'dateTimeUtc': '2026-11-20T23:00:00Z', 'border_CZ_SK': 400, 'border_SK_CZ': 100, 'id': 1},
]


class FakeResp:
    def __init__(self, rows, status=200): self.rows, self.status_code = rows, status
    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f'{self.status_code} error', response=self)
    def json(self): return {'data': self.rows}


class FakeSession:
    def __init__(self, by_dataset): self.by_dataset, self.calls = by_dataset, []
    def get(self, url, params, timeout):
        self.calls.append((url, params))
        return FakeResp(self.by_dataset.get(url.rsplit('/', 1)[1], []))
    def __enter__(self): return self
    def __exit__(self, *a): pass


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch):
    monkeypatch.setattr(dl, 'RETRY_WAIT', (0, 0))


def _today():
    return pd.Timestamp.now(tz=dl.TZ).normalize()


def _tomorrow():
    return (_today() + pd.DateOffset(days=1)).normalize()


def _rows(*local_times, value=100, day='2026-11-21'):
    return [{'dateTimeUtc': pd.Timestamp(f'{day} {t}', tz=dl.TZ).tz_convert('UTC').isoformat(),
             'border_CZ_SK': value} for t in local_times]


def _full_day(day, value=100, extra=()):
    start = pd.Timestamp(day, tz=dl.TZ) if not isinstance(day, pd.Timestamp) else day
    idx = dl._expected_mtus(start, start + pd.DateOffset(days=1))
    return [{'dateTimeUtc': t.tz_convert('UTC').isoformat(), 'border_CZ_SK': value} for t in idx] + list(extra)


# --- request and parsing ------------------------------------------------------

def test_fetch_run_parses_and_requests_local_day():
    s = FakeSession({'IDCCD_intradayAtc': ROWS})
    df = dl.fetch_run('d', '2026-11-21', trim=False, session=s)
    assert list(df.columns) == ['CZ>SK', 'SK>CZ']
    assert df.index[0] == pd.Timestamp('2026-11-21 00:00', tz=dl.TZ)   # sorted, local time
    assert df.iloc[0]['CZ>SK'] == 400
    assert s.calls[0][1] == {'FromUtc': '2026-11-20T23:00:00.000Z', 'ToUtc': '2026-11-21T23:00:00.000Z'}


def test_dst_day_is_25h():
    s = FakeSession({})
    with pytest.raises(dl.NotPublishedError):
        dl.fetch_run('A', '2026-10-25', session=s)
    assert s.calls[0][1] == {'FromUtc': '2026-10-24T22:00:00.000Z', 'ToUtc': '2026-10-25T23:00:00.000Z'}


def test_spring_dst_day_is_23h():
    s = FakeSession({})
    with pytest.raises(dl.NotPublishedError):
        dl.fetch_run('A', '2026-03-29', session=s)
    assert s.calls[0][1] == {'FromUtc': '2026-03-28T23:00:00.000Z', 'ToUtc': '2026-03-29T22:00:00.000Z'}


def test_unknown_run():
    with pytest.raises(ValueError):
        dl.dataset_name('F')


def test_tomorrow():
    assert dl._delivery_day('tomorrow') == _tomorrow()
    assert dl._delivery_day('today') == _today()


# --- default day per run --------------------------------------------------------

def test_default_day_per_run():
    assert [dl.default_day(r) for r in 'ABCDE'] == [_tomorrow(), _tomorrow(), _today(), _today(), _today()]


def test_fetch_all_requests_default_day_per_run(monkeypatch):
    s = FakeSession({})
    monkeypatch.setattr(dl.requests, 'Session', lambda: s)
    dl.fetch_all(verbose=False)
    sent = {url.rsplit('/', 1)[1][4]: params['FromUtc'] for url, params in s.calls}
    assert sent == {'A': dl._utc(_tomorrow()), 'B': dl._utc(_tomorrow()),
                    'C': dl._utc(_today()), 'D': dl._utc(_today()), 'E': dl._utc(_today())}


def test_fetch_run_without_day_uses_default(monkeypatch):
    s = FakeSession({})
    with pytest.raises(dl.NotPublishedError, match=str(_tomorrow().date())):
        dl.fetch_run('B', session=s)
    assert s.calls[0][1]['FromUtc'] == dl._utc(_tomorrow())


def test_given_day_applies_to_all_runs(monkeypatch):
    s = FakeSession({})
    monkeypatch.setattr(dl.requests, 'Session', lambda: s)
    dl.fetch_all('2026-11-21', verbose=False)
    assert {p['FromUtc'] for _, p in s.calls} == {'2026-11-20T23:00:00.000Z'}
    assert len(s.calls) == 5


# --- not published: say what the API returned ----------------------------------

def test_not_published_says_no_data():
    with pytest.raises(dl.NotPublishedError, match='the API returned no data'):
        dl.fetch_run('E', '2026-11-21', session=FakeSession({}))


def test_data_for_other_day_is_reported():
    rows = _rows('00:00', '00:15', day='2026-11-22')
    with pytest.raises(dl.NotPublishedError, match='data for 2026-11-22, none for the requested 2026-11-21'):
        dl.fetch_run('B', '2026-11-21', session=FakeSession({'IDCCB_intradayAtc': rows}))


def test_only_uncovered_rows_are_reported():
    with pytest.raises(dl.NotPublishedError, match='only before 18:00'):
        dl.fetch_run('E', '2026-11-21', session=FakeSession({'IDCCE_intradayAtc': _rows('10:00')}))


@pytest.mark.parametrize('run,first', [('A', '00:00'), ('B', '00:00'), ('C', '06:00'), ('D', '12:00'), ('E', '18:00')])
def test_trim_to_coverage(run, first):
    rows = _rows('00:00', '05:45', '06:00', '11:45', '12:00', '17:45', '18:00', '23:45')
    df = dl.fetch_run(run, '2026-11-21', session=FakeSession({dl.dataset_name(run): rows}))
    assert df.index[0] == pd.Timestamp(f'2026-11-21 {first}', tz=dl.TZ)
    assert df.index[-1] == pd.Timestamp('2026-11-21 23:45', tz=dl.TZ)


# --- check table ----------------------------------------------------------------

def test_check_table_shows_day_from_data(monkeypatch, capsys):
    s = FakeSession({'IDCCA_intradayAtc': _full_day(_tomorrow()),
                     'IDCCD_intradayAtc': _full_day(_today())})
    monkeypatch.setattr(dl.requests, 'Session', lambda: s)
    dfs = dl.fetch_all()
    out = capsys.readouterr().out
    lines = {l[:3]: l for l in out.splitlines() if l.startswith('(')}
    t, d = f'{_tomorrow():%Y-%m-%d}', f'{_today():%Y-%m-%d}'
    assert lines['(a)'].split()[1:3] == [t, t]
    assert lines['(a)'].split()[4:6] == ['00:00', '23:45'] and lines['(a)'].endswith('ok')
    assert lines['(d)'].split()[1:3] == [d, d] and lines['(d)'].split()[4] == '12:00'
    assert 'the API returned no data' in lines['(b)'] and lines['(b)'].split()[2] == '-'
    assert sorted(dfs) == ['A', 'D']


def test_check_table_flags_missing_and_other_days(capsys):
    day = pd.Timestamp('2026-11-21', tz=dl.TZ)
    rows = _full_day(day)[:-4] + _rows('00:00', day='2026-11-22')
    df = dl.fetch_run('A', day, session=FakeSession({'IDCCA_intradayAtc': rows}))
    line = dl.check_table({'A': day}, {'A': df}, {}).splitlines()[-1]
    assert line.endswith('ok, 4 MTUs missing, 1 MTUs of other days dropped')


# --- robustness -----------------------------------------------------------------

@pytest.mark.parametrize('day,n', [('2026-11-21', 96), ('2026-03-29', 92), ('2026-10-25', 100)])
def test_complete_day_has_no_warning(day, n, recwarn):
    df = dl.fetch_run('A', day, session=FakeSession({'IDCCA_intradayAtc': _full_day(day)}))
    assert len(df) == n
    assert not [w for w in recwarn if 'missing' in str(w.message)]


def test_missing_mtus_warn():
    rows = _full_day('2026-11-21')[:-4]
    with pytest.warns(UserWarning, match='4 MTU'):
        dl.fetch_run('A', '2026-11-21', session=FakeSession({'IDCCA_intradayAtc': rows}))


def test_rows_outside_day_and_duplicates_are_dropped():
    other_day = {'dateTimeUtc': '2026-11-22T23:00:00Z', 'border_CZ_SK': 1}
    dup = dict(_full_day('2026-11-21')[0], border_CZ_SK=999)
    rows = _full_day('2026-11-21', extra=[other_day, dup])
    df = dl.fetch_run('A', '2026-11-21', session=FakeSession({'IDCCA_intradayAtc': rows}))
    assert len(df) == 96
    assert df.index.is_unique
    assert df['CZ>SK'].iloc[0] == 999                 # last duplicate wins


def test_fetch_all_skips_missing(monkeypatch):
    s = FakeSession({'IDCCA_intradayAtc': ROWS, 'IDCCC_intradayAtc': ROWS})  # C rows are before 06:00
    monkeypatch.setattr(dl.requests, 'Session', lambda: s)
    assert sorted(dl.fetch_all('2026-11-21', verbose=False)) == ['A']   # C trimmed to nothing -> skipped
    assert sorted(dl.fetch_all('2026-11-21', trim=False, verbose=False)) == ['A', 'C']


def test_fetch_all_survives_http_error(monkeypatch, capsys):
    class Flaky(FakeSession):
        def get(self, url, params, timeout):
            if 'IDCCE' in url:
                self.calls.append((url, params))
                raise requests.ConnectionError('timeout')
            return super().get(url, params, timeout)
    s = Flaky({'IDCCA_intradayAtc': ROWS})
    monkeypatch.setattr(dl.requests, 'Session', lambda: s)
    assert sorted(dl.fetch_all('2026-11-21')) == ['A']
    assert 'download failed - timeout' in capsys.readouterr().out
    assert sum('IDCCE' in url for url, _ in s.calls) == 3          # retried 3x before giving up


def test_retry_after_server_error():
    class OnceBroken(FakeSession):
        def get(self, url, params, timeout):
            self.calls.append((url, params))
            return FakeResp([], 503) if len(self.calls) == 1 else FakeResp(ROWS)
    s = OnceBroken({})
    df = dl.fetch_run('A', '2026-11-21', session=s)
    assert len(df) == 2 and len(s.calls) == 2


def test_no_retry_on_client_error():
    class NotFound(FakeSession):
        def get(self, url, params, timeout):
            self.calls.append((url, params))
            return FakeResp([], 404)
    s = NotFound({})
    with pytest.raises(requests.HTTPError):
        dl.fetch_run('A', '2026-11-21', session=s)
    assert len(s.calls) == 1


# --- select, save, load ---------------------------------------------------------

def test_select():
    dfs = {'A': dl._to_frame(_rows('00:00'), dl.TZ)}
    assert dl.select(dfs, 'a') is dfs['A']
    with pytest.raises(dl.NotPublishedError, match='available runs: A'):
        dl.select(dfs, 'D')


def test_save_load_roundtrip_uses_day_from_data(tmp_path):
    df = dl.fetch_run('C', '2026-11-21', session=FakeSession({'IDCCC_intradayAtc': _rows('06:00', '06:15')}))
    paths = dl.save({'C': df}, tmp_path)
    assert [p.name for p in paths] == ['IDCCC_2026-11-21.csv']
    back = dl.load('C', '2026-11-21', tmp_path)
    pd.testing.assert_frame_equal(df, back, check_freq=False, check_dtype=False, check_names=False)
