import datetime

import pandas as pd
import pytest

from sysdata.parquet.parquet_access import ParquetAccess
from sysdata.parquet.parquet_capital import parquetCapitalData
from sysdata.production.capital import df_to_series


@pytest.mark.parametrize("n_rows", [0, 1, 2, 10])
def test_capital_df_to_series(n_rows):
    frame = pd.DataFrame(
        {"capital": [1000000.0 + i for i in range(n_rows)]},
        index=pd.date_range("2026-12-01", periods=n_rows, freq="D"),
    )

    result = df_to_series(frame)

    assert isinstance(result, pd.Series)
    pd.testing.assert_series_equal(result, frame.iloc[:, 0])


def test_repeated_strategy_capital_allocation(tmp_path):
    store_path = str(tmp_path)
    strategy = "test_strategy"

    dates = [
        datetime.datetime(2026, 12, 7, 12, 19, 37, 492932),
        datetime.datetime(2026, 12, 8, 0, 15, 9, 597656),
        datetime.datetime(2026, 12, 9, 0, 15, 9, 123456),
    ]

    values = [
        1000956.17,
        1000414.52,
        1001250.00,
    ]

    for n, (date, value) in enumerate(zip(dates, values), start=1):
        writer = parquetCapitalData(ParquetAccess(store_path))

        writer.update_capital_value_for_strategy(
            strategy_name=strategy,
            new_capital_value=value,
            date=date,
        )

        # Independent read-back from persisted storage.
        reader = parquetCapitalData(ParquetAccess(store_path))

        actual = reader.get_capital_pd_df_for_strategy(strategy)

        expected = pd.DataFrame(
            {"capital": values[:n]},
            index=pd.DatetimeIndex(dates[:n]).as_unit("us"),
        )

        pd.testing.assert_frame_equal(actual, expected)

        assert actual.index.is_unique
        assert actual.index.is_monotonic_increasing
        assert reader.get_current_capital_for_strategy(strategy) == value
