from datetime import UTC, datetime

import pytest
from conftest import ZRH

from ticket.domain import ValidationFailed
from ticket.timeutil import aware_to_utc, local_to_utc, utc_to_local


def test_local_to_utc_winter_and_summer():
    assert local_to_utc("2027-01-10T08:00", ZRH) == datetime(2027, 1, 10, 7)
    assert local_to_utc("2027-07-10T08:00", ZRH) == datetime(2027, 7, 10, 6)


def test_time_skipped_by_dst_moves_forward():
    utc = local_to_utc("2027-03-28T02:30", ZRH)
    assert utc == datetime(2027, 3, 28, 1, 30)
    assert utc_to_local(utc, ZRH).strftime("%H:%M") == "03:30"


@pytest.mark.parametrize(
    "value", ["", "tomorrow", "2027-13-01T00:00", "0001-01-01T00:00", "9999-12-31T22:59"]
)
def test_invalid_local_time_rejected(value):
    with pytest.raises(ValidationFailed):
        local_to_utc(value, ZRH)


def test_aware_required():
    with pytest.raises(ValidationFailed):
        aware_to_utc(datetime(2027, 1, 1))
    assert aware_to_utc(datetime(2027, 1, 1, tzinfo=UTC)) == datetime(2027, 1, 1)
