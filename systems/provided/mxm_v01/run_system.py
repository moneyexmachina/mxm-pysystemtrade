"""Money Ex Machina v0.1 strategy."""

from syscore.constants import arg_not_supplied
from systems.provided.rob_system.run_system import (
    futures_system as rob_futures_system,
)


def futures_system(
    sim_data=arg_not_supplied,
    config_filename="systems.provided.mxm_v01.config.yaml",
    rules=arg_not_supplied,
):
    return rob_futures_system(
        sim_data=sim_data,
        config_filename=config_filename,
        rules=rules,
    )
