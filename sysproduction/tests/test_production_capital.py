from unittest.mock import Mock, PropertyMock, patch

import pandas as pd
import pytest

from sysproduction.data.capital import dataCapital
from sysproduction.reporting.data.pandl import (
    get_strategy_capital_series,
)


@pytest.fixture(params=[0, 1, 2, 10])
def capital_frame(request):
    n_rows = request.param

    return pd.DataFrame(
        {"capital": [1000000.0 + i for i in range(n_rows)]},
        index=pd.date_range(
            "2026-12-01", periods=n_rows, freq="D"
        ),
    )


@pytest.fixture
def capital_accessor(capital_frame):
    storage = Mock()
    storage.get_capital_pd_df_for_strategy.return_value = capital_frame

    # Bypass production data registration; only storage is mocked.
    accessor = object.__new__(dataCapital)

    with patch.object(
        dataCapital,
        "db_capital_data",
        new_callable=PropertyMock,
        return_value=storage,
    ):
        yield accessor, storage


def test_strategy_capital_series(
    capital_frame, capital_accessor
):
    accessor, storage = capital_accessor

    result = accessor.get_capital_pd_series_for_strategy(
        "test_strategy"
    )

    assert isinstance(result, pd.Series)
    pd.testing.assert_series_equal(
        result, capital_frame.iloc[:, 0]
    )

    storage.get_capital_pd_df_for_strategy.assert_called_once_with(
        "test_strategy"
    )


def test_reporting_strategy_capital_series(
    capital_frame, capital_accessor
):
    accessor, storage = capital_accessor

    with patch(
        "sysproduction.reporting.data.pandl.dataCapital",
        return_value=accessor,
    ):
        result = get_strategy_capital_series(
            Mock(), "test_strategy"
        )

    assert isinstance(result, pd.Series)
    pd.testing.assert_series_equal(
        result, capital_frame.iloc[:, 0]
    )

    storage.get_capital_pd_df_for_strategy.assert_called_once_with(
        "test_strategy"
    )
