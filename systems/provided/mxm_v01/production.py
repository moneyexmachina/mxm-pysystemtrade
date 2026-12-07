"""Native PySystemTrade production integration for MXM v0.1.

Based on examples/production/example_of_custom_run_system.py,
using the economic stages of systems/provided/rob_system/run_system.py.
"""

from syscore.constants import arg_not_supplied
from sysdata.config.configdata import Config
from sysdata.data_blob import dataBlob

from sysproduction.data.sim_data import get_sim_data_object_for_production
from sysproduction.strategy_code.run_dynamic_optimised_system import (
    runSystemCarryTrendDynamic,
)

from systems.basesystem import System
from systems.forecasting import Rules
from systems.forecast_combine import ForecastCombine
from systems.positionsizing import PositionSizing
from systems.portfolio import Portfolios
from systems.risk import Risk

from systems.provided.rob_system.rawdata import myFuturesRawData
from systems.provided.attenuate_vol.vol_attenuation_forecast_scale_cap import (
    volAttenForecastScaleCap,
)
from systems.provided.dynamic_small_system_optimise.optimised_positions_stage import (
    optimisedPositions,
)
from systems.provided.dynamic_small_system_optimise.accounts_stage import (
    accountForOptimisedStage,
)


class runSystemMXMv01(runSystemCarryTrendDynamic):
    def system_method(
        self,
        notional_trading_capital=arg_not_supplied,
        base_currency=arg_not_supplied,
    ) -> System:
        return production_system(
            data=self.data,
            config_filename=self.backtest_config_filename,
            notional_trading_capital=notional_trading_capital,
            base_currency=base_currency,
        )


def production_system(
    data: dataBlob,
    config_filename: str,
    notional_trading_capital=arg_not_supplied,
    base_currency=arg_not_supplied,
) -> System:
    sim_data = get_sim_data_object_for_production(data)
    config = Config(config_filename)

    if notional_trading_capital is not arg_not_supplied:
        config.notional_trading_capital = notional_trading_capital

    if base_currency is not arg_not_supplied:
        config.base_currency = base_currency

    system = System(
        [
            Risk(),
            accountForOptimisedStage(),
            optimisedPositions(),
            Portfolios(),
            PositionSizing(),
            myFuturesRawData(),
            ForecastCombine(),
            volAttenForecastScaleCap(),
            Rules(),
        ],
        sim_data,
        config,
    )

    system._log = data.log

    return system
