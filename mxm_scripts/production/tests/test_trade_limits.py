import datetime

import pytest

from sysobjects.production.trade_limits import (
    listOfTradeLimits,
    tradeLimit,
)
from sysobjects.production.tradeable_object import (
    instrumentStrategy,
)


def make_limit(
    limit=4,
    consumed=0,
    expired=False,
    period_days=1,
    strategy="mxm_v01",
):
    elapsed = (
        datetime.timedelta(days=period_days, hours=1)
        if expired
        else datetime.timedelta(minutes=1)
    )

    return tradeLimit(
        trade_limit=limit,
        instrument_strategy=instrumentStrategy(
            strategy_name=strategy,
            instrument_code="TEST",
        ),
        period_days=period_days,
        trades_since_last_reset=consumed,
        last_reset_time=datetime.datetime.now() - elapsed,
    )


def reload_limit(limit):
    return tradeLimit.from_dict(limit.as_dict())


def test_normal_consumption():
    limit = make_limit(consumed=1)

    limit.add_trade(2)

    assert limit.trades_since_last_reset == 3
    assert limit.trade_capacity_remaining == 1


@pytest.mark.parametrize("quantity", [1, -1])
def test_first_trade_after_expiry_is_preserved(quantity):
    limit = make_limit(consumed=4, expired=True)

    limit.add_trade(quantity)

    restored = reload_limit(limit)

    assert restored.trades_since_last_reset == 1
    assert restored.trade_capacity_remaining == 3


def test_second_trade_after_expiry_accumulates():
    limit = make_limit(consumed=4, expired=True)

    limit.add_trade(1)
    limit = reload_limit(limit)

    limit.add_trade(-2)
    limit = reload_limit(limit)

    assert limit.trades_since_last_reset == 3
    assert limit.trade_capacity_remaining == 1


def test_eligibility_check_on_separate_loaded_object():
    persisted = make_limit(
        consumed=4, expired=True
    )

    # Preserve the expired record without triggering
    # the lazy reset through as_dict().
    raw_record = {
        "trade_limit": 4,
        "instrument_strategy_key":
            persisted.instrument_strategy.key,
        "period_days": 1,
        "trades_since_last_reset": 4,
        "last_reset_time": persisted._last_reset_time,
    }

    eligibility = tradeLimit.from_dict(raw_record.copy())

    assert eligibility.what_abs_trade_is_possible(1) == 1

    # The persistence layer loads a fresh object
    # when recording consumption.
    accounting = tradeLimit.from_dict(raw_record.copy())
    accounting.add_trade(1)

    restored = reload_limit(accounting)

    assert restored.trades_since_last_reset == 1
    assert restored.trade_capacity_remaining == 3


@pytest.mark.parametrize("consumed", [4, 5, 10])
def test_exhausted_capacity_is_zero(consumed):
    limit = make_limit(consumed=consumed)

    assert limit.trade_capacity_remaining == 0
    assert limit.what_abs_trade_is_possible(3) == 0

    # Preserve the actual historical consumption.
    assert limit.trades_since_last_reset == consumed


@pytest.mark.parametrize("proposed", [-5, -1, 0, 1, 5])
def test_exceeded_limit_never_generates_trade(proposed):
    limits = listOfTradeLimits([
        make_limit(consumed=5),
    ])

    assert limits.what_trade_is_possible(proposed) == 0


@pytest.mark.parametrize(
    "proposed, expected",
    [(5, 2), (-5, -2), (1, 1), (-1, -1), (0, 0)],
)
def test_available_capacity_preserves_direction(
    proposed, expected
):
    limits = listOfTradeLimits([
        make_limit(consumed=2),
    ])

    assert limits.what_trade_is_possible(proposed) == expected


def test_most_restrictive_limit_governs():
    limits = listOfTradeLimits([
        make_limit(limit=10, consumed=2, strategy=""),
        make_limit(limit=5, consumed=4),
    ])

    assert limits.what_trade_is_possible(5) == 1
    assert limits.what_trade_is_possible(-5) == -1


def test_exceeded_limit_governs_combined_capacity():
    limits = listOfTradeLimits([
        make_limit(limit=10, consumed=2, strategy=""),
        make_limit(limit=5, consumed=6),
    ])

    assert limits.what_trade_is_possible(5) == 0
    assert limits.what_trade_is_possible(-5) == 0


def test_zero_limit():
    limit = make_limit(limit=0)

    assert limit.trade_capacity_remaining == 0
    assert limit.what_abs_trade_is_possible(5) == 0


def test_zero_trade_does_not_consume_capacity():
    limit = make_limit(consumed=1)

    limit.add_trade(0)

    assert limit.trades_since_last_reset == 1


def test_longer_period_does_not_reset_early():
    limit = make_limit(consumed=2, period_days=7)

    limit._last_reset_time = (
        datetime.datetime.now()
        - datetime.timedelta(days=2)
    )

    limit.add_trade(1)

    assert limit.trades_since_last_reset == 3


def test_longer_expired_period_resets_before_consumption():
    limit = make_limit(
        consumed=4, expired=True, period_days=7
    )

    limit.add_trade(2)

    assert reload_limit(limit).trades_since_last_reset == 2


def test_no_applicable_limits_preserves_trade():
    limits = listOfTradeLimits([])

    assert limits.what_trade_is_possible(5) == 5
    assert limits.what_trade_is_possible(-5) == -5
