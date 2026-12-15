"""Regression tests for execution quotation validity.

Incident: MUMMY, 2026-12-15.
An incoherent quotation (bid 674, ask 0) passed native
validation and resulted in eleven rejected zero-price
sell limit orders.

All tests are independent of broker connectivity and
production state.
"""

import numpy as np
import pytest

from syscore.exceptions import missingData
from sysexecution.tick_data import tickerObject


class SyntheticTicker(tickerObject):
    """Deterministic market data source for execution tests."""

    def __init__(self, bid, ask, bid_size=7, ask_size=40):
        super().__init__(ticker=None, qty=-1)
        self._bid = bid
        self._ask = ask
        self._bid_size = bid_size
        self._ask_size = ask_size

    def bid(self):
        return self._bid

    def ask(self):
        return self._ask

    def bid_size(self):
        return self._bid_size

    def ask_size(self):
        return self._ask_size

    def refresh(self):
        pass


@pytest.mark.parametrize(
    "bid,ask",
    [
        (675.0, 676.0),
        (675.0, 675.0),
        (-10.0, -9.0),
        (-1.0, 1.0),
        (0.0, 1.0),
    ],
)
def test_valid_quotation_is_accepted(bid, ask):
    ticker = SyntheticTicker(bid, ask)

    tick = ticker.wait_for_valid_bid_and_ask_and_return_current_tick(
        wait_time_seconds=0.05
    )

    assert tick.bid_price == bid
    assert tick.ask_price == ask


@pytest.mark.parametrize(
    "bid,ask",
    [
        pytest.param(674.0, 0.0, id="mummy-20261215"),
        pytest.param(676.0, 675.0, id="crossed"),
        pytest.param(np.nan, 676.0, id="missing-bid"),
        pytest.param(675.0, np.nan, id="missing-ask"),
        pytest.param(-np.inf, 676.0, id="infinite-bid"),
        pytest.param(675.0, np.inf, id="infinite-ask"),
        pytest.param(np.inf, np.inf, id="both-infinite"),
    ],
)
def test_invalid_quotation_is_not_returned(bid, ask):
    ticker = SyntheticTicker(bid, ask)

    with pytest.raises(missingData):
        ticker.wait_for_valid_bid_and_ask_and_return_current_tick(
            wait_time_seconds=0.05
        )


def test_valid_quotation_recovery():
    """Execution may proceed when a valid quotation arrives."""

    class RecoveringTicker(SyntheticTicker):
        def __init__(self):
            super().__init__(674.0, 0.0)
            self.refresh_count = 0

        def refresh(self):
            self.refresh_count += 1
            if self.refresh_count >= 3:
                self._bid = 674.0
                self._ask = 675.0

    ticker = RecoveringTicker()

    tick = ticker.wait_for_valid_bid_and_ask_and_return_current_tick(
        wait_time_seconds=0.1
    )

    assert tick.bid_price == 674.0
    assert tick.ask_price == 675.0
    assert ticker.refresh_count >= 3


# Active execution regression tests

from unittest.mock import Mock

from sysexecution.algos.algo_original_best import (
    algoOriginalBest,
    no_need_to_switch,
)
from sysexecution.algos.common_functions import (
    check_current_limit_price_at_inside_spread,
    limit_price_is_at_inside_spread,
)
from sysexecution.tick_data import oneTick


def make_order_control(ticker, limit_price=676.0):
    control = Mock()
    control.ticker = ticker
    control.broker_limit_price.return_value = limit_price
    control.seconds_since_submission.return_value = 30.0
    control.order.log_attributes.return_value = {}
    return control


def make_execution_algo():
    # Avoid production dataBlob and broker initialisation.
    algo = object.__new__(algoOriginalBest)
    algo._data = Mock()
    algo.is_market_about_to_close = Mock(return_value=False)
    return algo


def test_invalid_quote_does_not_trigger_aggression():
    ticker = SyntheticTicker(674.0, 0.0)
    ticker.reference_tick = oneTick(675.0, 676.0, 7, 40)

    control = make_order_control(ticker)
    algo = make_execution_algo()

    reason = algo.reason_to_switch_to_aggressive(control)

    assert reason == no_need_to_switch


def test_valid_adverse_price_still_triggers_aggression():
    ticker = SyntheticTicker(673.0, 674.0)
    ticker.reference_tick = oneTick(675.0, 676.0, 7, 40)

    control = make_order_control(ticker)
    algo = make_execution_algo()

    reason = algo.reason_to_switch_to_aggressive(control)

    assert reason == "Adverse price movement"


@pytest.mark.parametrize(
    "bid,ask",
    [
        (674.0, 0.0),
        (677.0, 675.0),
        (np.nan, 675.0),
        (674.0, np.nan),
        (np.inf, np.inf),
    ],
)
def test_invalid_quote_does_not_trigger_repricing(bid, ask):
    ticker = SyntheticTicker(bid, ask)
    control = make_order_control(ticker)

    result = check_current_limit_price_at_inside_spread(control)

    assert result is limit_price_is_at_inside_spread


def test_valid_quote_allows_aggressive_repricing():
    ticker = SyntheticTicker(674.0, 675.0)
    control = make_order_control(ticker)

    result = check_current_limit_price_at_inside_spread(control)

    assert result == 674.0


def test_existing_aggressive_price_is_retained():
    ticker = SyntheticTicker(674.0, 675.0)
    control = make_order_control(ticker, limit_price=674.0)

    result = check_current_limit_price_at_inside_spread(control)

    assert result is limit_price_is_at_inside_spread


def test_aggressive_repricing_resumes_after_quote_recovery():
    ticker = SyntheticTicker(674.0, 0.0)
    control = make_order_control(ticker)

    result = check_current_limit_price_at_inside_spread(control)
    assert result is limit_price_is_at_inside_spread

    ticker._ask = 675.0

    result = check_current_limit_price_at_inside_spread(control)
    assert result == 674.0


# Price assessment exception containment


@pytest.mark.parametrize(
    "error_type",
    [missingData, RuntimeError, ConnectionError],
)
def test_passive_quote_exception_does_not_trigger_aggression(
    error_type,
):
    ticker = SyntheticTicker(675.0, 676.0)
    ticker.reference_tick = oneTick(675.0, 676.0, 7, 40)

    control = make_order_control(ticker)
    algo = make_execution_algo()

    ticker.refresh = Mock(
        side_effect=error_type("Injected quotation failure")
    )

    result = algo.reason_to_switch_to_aggressive(control)

    assert result == no_need_to_switch


@pytest.mark.parametrize(
    "error_type",
    [missingData, RuntimeError, ConnectionError],
)
def test_aggressive_quote_exception_does_not_trigger_repricing(
    error_type,
):
    ticker = SyntheticTicker(675.0, 676.0)
    control = make_order_control(ticker)

    ticker.refresh = Mock(
        side_effect=error_type("Injected quotation failure")
    )

    result = check_current_limit_price_at_inside_spread(
        control
    )

    assert result is limit_price_is_at_inside_spread


# Diagnostic logging and recovery


@pytest.mark.parametrize("assessment", ["passive", "aggressive"])
def test_repeated_quote_exceptions_are_reported_once(
    assessment, caplog
):
    import logging

    ticker = SyntheticTicker(675.0, 676.0)
    ticker.reference_tick = oneTick(675.0, 676.0, 7, 40)

    control = make_order_control(ticker)
    algo = make_execution_algo()

    ticker.refresh = Mock(
        side_effect=RuntimeError("Repeated quotation failure")
    )

    with caplog.at_level(logging.WARNING):
        for _ in range(100):
            if assessment == "passive":
                result = algo.reason_to_switch_to_aggressive(
                    control
                )
                assert result == no_need_to_switch
            else:
                result = (
                    check_current_limit_price_at_inside_spread(
                        control
                    )
                )
                assert result is limit_price_is_at_inside_spread

    warnings = [
        record for record in caplog.records
        if "Price assessment failed" in record.getMessage()
    ]

    assert len(warnings) == 1
    assert assessment in warnings[0].getMessage()
    assert warnings[0].exc_info is not None


@pytest.mark.parametrize("assessment", ["passive", "aggressive"])
def test_expected_missing_data_is_not_logged_as_unexpected(
    assessment, caplog
):
    ticker = SyntheticTicker(675.0, 676.0)
    ticker.reference_tick = oneTick(675.0, 676.0, 7, 40)

    control = make_order_control(ticker)
    algo = make_execution_algo()

    ticker.refresh = Mock(
        side_effect=missingData("Quotation unavailable")
    )

    if assessment == "passive":
        result = algo.reason_to_switch_to_aggressive(control)
        assert result == no_need_to_switch
    else:
        result = check_current_limit_price_at_inside_spread(
            control
        )
        assert result is limit_price_is_at_inside_spread

    assert not any(
        "Price assessment failed" in record.getMessage()
        for record in caplog.records
    )


def test_passive_execution_recovers_after_quote_exception():
    ticker = SyntheticTicker(673.0, 674.0)
    ticker.reference_tick = oneTick(675.0, 676.0, 7, 40)

    control = make_order_control(ticker)
    algo = make_execution_algo()

    ticker.refresh = Mock(
        side_effect=[
            RuntimeError("Temporary quotation failure"),
            None,
        ]
    )

    assert (
        algo.reason_to_switch_to_aggressive(control)
        == no_need_to_switch
    )

    assert (
        algo.reason_to_switch_to_aggressive(control)
        == "Adverse price movement"
    )


def test_aggressive_execution_recovers_after_quote_exception():
    ticker = SyntheticTicker(674.0, 675.0)
    control = make_order_control(ticker)

    ticker.refresh = Mock(
        side_effect=[
            RuntimeError("Temporary quotation failure"),
            None,
        ]
    )

    assert (
        check_current_limit_price_at_inside_spread(control)
        is limit_price_is_at_inside_spread
    )

    assert (
        check_current_limit_price_at_inside_spread(control)
        == 674.0
    )


# Diagnostic quotation reporting must not interrupt execution.

from sysexecution.algos.common_functions import (
    current_tick_for_diagnostic_report,
)


@pytest.mark.parametrize(
    "bid,ask",
    [(675.0, 676.0), (674.0, 0.0)],
)
def test_diagnostic_report_preserves_observed_quote(bid, ask):
    ticker = SyntheticTicker(bid, ask)
    control = make_order_control(ticker)

    result = current_tick_for_diagnostic_report(control)

    assert result == str(oneTick(bid, ask, 7, 40))


@pytest.mark.parametrize(
    "error_type",
    [missingData, RuntimeError, ConnectionError],
)
def test_diagnostic_report_contains_quote_exception(error_type):
    ticker = SyntheticTicker(675.0, 676.0)
    control = make_order_control(ticker)

    ticker.refresh = Mock(
        side_effect=error_type("Diagnostic quotation failure")
    )

    assert (
        current_tick_for_diagnostic_report(control)
        == "Quotation unavailable"
    )


def test_diagnostic_reporting_exception_is_reported_once(caplog):
    import logging

    ticker = SyntheticTicker(675.0, 676.0)
    control = make_order_control(ticker)

    ticker.refresh = Mock(
        side_effect=RuntimeError("Repeated diagnostic failure")
    )

    with caplog.at_level(logging.WARNING):
        for _ in range(100):
            assert (
                current_tick_for_diagnostic_report(control)
                == "Quotation unavailable"
            )

    warnings = [
        record for record in caplog.records
        if "Price assessment failed" in record.getMessage()
    ]

    assert len(warnings) == 1
    assert "reporting" in warnings[0].getMessage()


def test_diagnostic_reporting_recovers_after_exception():
    ticker = SyntheticTicker(675.0, 676.0)
    control = make_order_control(ticker)

    ticker.refresh = Mock(
        side_effect=[RuntimeError("Temporary failure"), None]
    )

    assert (
        current_tick_for_diagnostic_report(control)
        == "Quotation unavailable"
    )

    assert (
        current_tick_for_diagnostic_report(control)
        == str(oneTick(675.0, 676.0, 7, 40))
    )
