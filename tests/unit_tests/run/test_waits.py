"""The record of waits for the Gateway, whatever its file holds (design section 4.7)."""

import json
from datetime import UTC, date, datetime
from random import Random
lazy from pathlib import Path

from quant_trading.run.scheduled import Job
from quant_trading.run.waits import (
    Wait,
    WaitRecord,
    WaitsFileError,
    missed_text,
    read_waits,
    summary,
    write_waits,
)

SINCE = datetime(2026, 12, 4, 21, 12, tzinfo=UTC)
LATEST = datetime(2026, 12, 7, 14, 28, tzinfo=UTC)
WAIT = Wait(
    Job.RUN,
    date(2026, 12, 4),
    SINCE,
    SINCE,
    datetime(2026, 12, 7, 14, 17, 30, tzinfo=UTC),
    LATEST,
    'refused the connection',
    'f' * 64,
)
ODD: tuple[object, ...] = (
    None,
    '',
    0,
    1.5,
    True,
    [],
    {},
    '0001-01-01T00:00:00+00:00',
    '9999-12-31T23:59:59-12:00',
    '2026-12-04T21:12:00',
    '2026-12-06T00:00:00+00:00',
    '2026-12-05T00:00:00+23:59',
    'x' * 200,
    'a\nb',
    'settle',
    '9999-12-31',
)
MOMENTS = tuple(
    datetime(2026, 12, day, hour, tzinfo=UTC) for day, hour in ((1, 0), (5, 3), (9, 0))
)


def test_no_content_of_the_file_reaches_the_tick_as_an_error(tmp_path: Path):
    """A thousand damaged records: each is refused, or all that is done with it works."""
    random = Random(5)  # noqa: S311 - reproducible damage
    path = tmp_path / 'waits.json'
    write_waits(path, [WAIT])
    (good,) = json.loads(path.read_text())
    outcomes = {True: 0, False: 0}
    for _ in range(1000):
        entry = dict(good)
        for name in random.sample(sorted(entry), random.randint(0, 3)):
            entry[name] = random.choice(ODD)
        text = json.dumps([entry])
        if random.random() < 0.1:
            text = text[: random.randrange(len(text))]
        path.write_text(text)
        try:
            kept = read_waits(path)
        except WaitsFileError:
            kept = []
        outcomes[bool(kept)] += 1
        for now in MOMENTS:
            record = WaitRecord(path, lambda _line: None)
            record.warn()
            record.needs_a_tick(now)
            for wait in record.expire(now):
                missed_text(wait)
            record.closed(WAIT)
            record.opened(now)
            for wait in record.unrecorded():
                record.recorded(wait)
            summary(kept, now)
        if not kept:
            assert path.read_text() == text, 'what cannot be read is left alone'
    assert min(outcomes.values()) > 100, outcomes


def test_a_clock_set_back_or_a_new_cutoff_moves_no_kept_time(tmp_path: Path):
    """The next look may seem to be before the last one, or after the last moment."""
    path = tmp_path / 'waits.json'
    for seen in (SINCE.replace(hour=20), LATEST.replace(day=9)):
        write_waits(path, [WAIT])
        look = Wait(
            WAIT.job,
            WAIT.day,
            min(seen, SINCE),
            seen,
            WAIT.login_by,
            max(seen, LATEST),
            WAIT.reason,
            WAIT.settings,
        )

        assert not WaitRecord(path, print).closed(look)

        (kept,) = read_waits(path)
        assert kept.since == SINCE
        assert SINCE <= kept.seen <= LATEST
