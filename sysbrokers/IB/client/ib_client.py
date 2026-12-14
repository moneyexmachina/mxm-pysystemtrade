import datetime

from typing import List, Union
from ib_async import IB, ContractDetails as ibContractDetails

from sysbrokers.IB.ib_connection import connectionIB
from sysbrokers.IB.ib_contracts import ibContract
from sysbrokers.IB.config.ib_instrument_config import (
    IBconfig,
    read_ib_config_from_file,
    get_instrument_code_from_broker_instrument_identity,
    IBInstrumentIdentity,
)

from syscore.constants import arg_not_supplied
from syscore.cache import Cache
from syscore.exceptions import missingContract

from syslogging.logger import get_logger


# IB state that pacing violations only occur for bar sizes of less than 1 minute
# See footnote at bottom of
# https://interactivebrokers.github.io/tws-api/historical_limitations.html#pacing_violations
PACING_INTERVAL_SECONDS = 0.5


STALE_SECONDS_ALLOWED_ACCOUNT_SUMMARY = 600

# Maximum blocking duration for IB contract metadata requests.
CONTRACT_DETAILS_TIMEOUT_SECONDS = 60


class _UncacheableBrokerIdentity(Exception):
    """Return an identity through the native cache without storing it."""

    def __init__(self, identity_fields: tuple):
        super().__init__("Broker identity is not eligible for caching")
        self.identity_fields = identity_fields


def _eligible_for_identity_cache(contract: ibContract) -> bool:
    return (
        contract.secType == "FUT"
        and isinstance(contract.conId, int)
        and contract.conId > 0
    )


def _broker_identity_cache_key(contract: ibContract) -> tuple:
    # Primitive, stable fields only. Preserve differences in request
    # context rather than assuming that conId alone is sufficient.
    return (
        contract.conId,
        contract.exchange,
        contract.primaryExchange,
        contract.symbol,
        contract.currency,
        contract.multiplier,
        contract.lastTradeDateOrContractMonth,
        contract.localSymbol,
        contract.tradingClass,
    )


def _broker_identity_fields(contract_details) -> tuple:
    return (
        str(contract_details.contract.symbol),
        float(contract_details.contract.multiplier),
        str(contract_details.contract.exchange),
        str(contract_details.validExchanges),
    )


class ibClient(object):
    """
    Client specific to interactive brokers

    We inherit from this to do interesting stuff, so this base class just offers error handling and get time

    """

    def __init__(self, ibconnection: connectionIB, log=get_logger("ibClient")):
        # means our first call won't be throttled for pacing
        self.last_historic_price_calltime = (
            datetime.datetime.now()
            - datetime.timedelta(seconds=PACING_INTERVAL_SECONDS)
        )

        self._ib_connnection = ibconnection
        self._log = log
        self._cache = Cache(self)

    @property
    def cache(self) -> Cache:
        return self._cache

    @property
    def ib_connection(self) -> connectionIB:
        return self._ib_connnection

    @property
    def ib(self) -> IB:
        return self.ib_connection.ib

    @property
    def client_id(self) -> int:
        return self.ib.client.clientId

    @property
    def log(self):
        return self._log

    def refresh(self):
        self.ib.sleep(0.00001)

    def get_instrument_code_from_broker_contract_object(
        self, broker_contract_object: ibContract
    ) -> str:
        broker_identity = self.broker_identity_for_contract(broker_contract_object)
        instrument_code = self.get_instrument_code_from_broker_identity_for_contract(
            broker_identity
        )

        return instrument_code

    def get_instrument_code_from_broker_identity_for_contract(
        self, ib_instrument_identity: IBInstrumentIdentity, config=arg_not_supplied
    ) -> str:
        if config is arg_not_supplied:
            config = self.ib_config

        instrument_code = get_instrument_code_from_broker_instrument_identity(
            ib_instrument_identity=ib_instrument_identity,
            log=self.log,
            config=config,
        )
        return instrument_code

    @property
    def ib_config(self) -> IBconfig:
        config = getattr(self, "_config", None)
        if config is None:
            config = self._get_and_set_ib_config_from_file()

        return config

    def _get_and_set_ib_config_from_file(self) -> IBconfig:
        config_data = read_ib_config_from_file(log=self.log)

        return config_data

    def broker_identity_for_contract(
        self,
        ib_contract_pattern: ibContract,
    ) -> IBInstrumentIdentity:
        """
        Cache only validated identities of qualified futures contracts.

        General contract metadata and internal instrument mappings remain
        uncached by this mechanism.
        """
        if not _eligible_for_identity_cache(ib_contract_pattern):
            return self._uncached_broker_identity_for_contract(
                ib_contract_pattern
            )

        # Preserve the existing request's includeExpired semantics.
        ib_contract_pattern.includeExpired = False

        cache_key = _broker_identity_cache_key(ib_contract_pattern)

        def _resolve_qualified_futures_identity(*identity_key):
            return self._resolve_cacheable_broker_identity(
                ib_contract_pattern
            )

        try:
            identity_fields = self.cache.get(
                _resolve_qualified_futures_identity, *cache_key
            )
        except _UncacheableBrokerIdentity as exc:
            identity_fields = exc.identity_fields

        # Return a fresh mutable identity object, not the cached object.
        return IBInstrumentIdentity(*identity_fields)

    def _uncached_broker_identity_for_contract(
        self,
        ib_contract_pattern: ibContract,
    ) -> IBInstrumentIdentity:
        contract_details = self.get_contract_details(
            ib_contract_pattern=ib_contract_pattern,
            allow_expired=False,
            allow_multiple_contracts=False,
        )

        return IBInstrumentIdentity(
            *_broker_identity_fields(contract_details)
        )

    def _resolve_cacheable_broker_identity(
        self,
        ib_contract_pattern: ibContract,
    ) -> tuple:
        contract_details = self.get_contract_details(
            ib_contract_pattern=ib_contract_pattern,
            allow_expired=False,
            allow_multiple_contracts=True,
        )

        # Preserve native ambiguity handling without caching its result.
        if len(contract_details) > 1:
            self.log.critical(
                "Multiple contracts and only expected one - returning the first"
            )

        first = contract_details[0]
        identity_fields = _broker_identity_fields(first)

        if (
            len(contract_details) != 1
            or first.contract.conId != ib_contract_pattern.conId
            or first.contract.secType != "FUT"
        ):
            raise _UncacheableBrokerIdentity(identity_fields)

        return identity_fields

    def get_contract_details(
        self,
        ib_contract_pattern: ibContract,
        allow_expired: bool = False,
        allow_multiple_contracts: bool = False,
    ) -> Union[ibContractDetails, List[ibContractDetails]]:
        contract_details = self._get_contract_details(
            ib_contract_pattern, allow_expired=allow_expired
        )

        if len(contract_details) == 0:
            raise missingContract

        if allow_multiple_contracts:
            return contract_details

        elif len(contract_details) > 1:
            self.log.critical(
                "Multiple contracts and only expected one - returning the first"
            )

        return contract_details[0]

    def _get_contract_details(
        self, ib_contract_pattern: ibContract, allow_expired: bool = False
    ) -> List[ibContractDetails]:
        ## in case of caching
        ib_contract_pattern.includeExpired = allow_expired

        return self._request_contract_details(ib_contract_pattern)

    def _request_contract_details(
        self, ib_contract_pattern: ibContract
    ) -> List[ibContractDetails]:
        """Bound a raw metadata request without changing its semantics."""
        # Bound contract metadata requests without changing timeout
        # semantics for other IB operations.
        ib = self.ib
        previous_timeout = ib.RequestTimeout

        if previous_timeout:
            request_timeout = min(
                previous_timeout, CONTRACT_DETAILS_TIMEOUT_SECONDS
            )
        else:
            request_timeout = CONTRACT_DETAILS_TIMEOUT_SECONDS

        ib.RequestTimeout = request_timeout

        try:
            return ib.reqContractDetails(ib_contract_pattern)
        finally:
            ib.RequestTimeout = previous_timeout
