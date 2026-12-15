# functions used by multiple algos
import time
import logging
from sysdata.data_blob import dataBlob
from sysproduction.data.broker import dataBroker
from syscore.genutils import quickTimer
from syscore.exceptions import missingData
from sysexecution.tick_data import bid_ask_prices_are_valid
from sysexecution.order_stacks.broker_order_stack import orderWithControls

# how often do algos talk
MESSAGING_FREQUENCY = 30


def report_price_assessment_exception(
    order_control, assessment: str, error: Exception
):
    """Report the first unexpected failure per order and assessment.

    Diagnostic state only: does not affect order eligibility,
    execution scheduling or economic state.
    """
    flag = "_reported_%s_price_assessment_failure" % assessment

    if getattr(order_control, flag, False) is True:
        return

    logging.getLogger(__name__).warning(
        "Price assessment failed (%s); retaining existing order. "
        "Order: %s. Error: %s: %s",
        assessment,
        order_control.order,
        type(error).__name__,
        str(error),
        exc_info=True,
    )

    setattr(order_control, flag, True)


def current_tick_for_diagnostic_report(order_control) -> str:
    """Read a quotation for reporting without disrupting execution.

    Invalid numerical quotations are retained for diagnostics.
    Unavailable quotations must not interrupt order management.
    """
    try:
        return str(order_control.ticker.current_tick())
    except missingData:
        return "Quotation unavailable"
    except Exception as error:
        report_price_assessment_exception(
            order_control, "reporting", error
        )
        return "Quotation unavailable"

# how long to cancel an order
CANCEL_WAIT_TIME = 60


def post_trade_processing(
    data: dataBlob, broker_order_with_controls: orderWithControls
) -> orderWithControls:
    data_broker = dataBroker(data)
    data_broker.cancel_market_data_for_order(broker_order_with_controls.order)

    # update the order one more time
    broker_order_with_controls.update_order()

    # This order will now contain all fills so we set trades==fills
    # so the order is treated as completed
    # FIXME don't think I need to do this
    # broker_order_with_controls.order.change_trade_qty_to_filled_qty()

    return broker_order_with_controls


def cancel_order(
    data: dataBlob, broker_order_with_controls: orderWithControls
) -> orderWithControls:
    log_attrs = {**broker_order_with_controls.order.log_attributes(), "method": "temp"}
    data_broker = dataBroker(data)
    data_broker.cancel_order_given_control_object(broker_order_with_controls)

    # Wait for cancel. It's vital we do this since if a fill comes in before we finish it will screw
    #   everything up...
    timer = quickTimer(seconds=CANCEL_WAIT_TIME)
    not_cancelled = True
    while not_cancelled:
        time.sleep(0.001)
        is_cancelled = data_broker.check_order_is_cancelled_given_control_object(
            broker_order_with_controls
        )
        if is_cancelled:
            data.log.debug("Cancelled order", **log_attrs)
            break
        if timer.finished:
            data.log.warning(
                "Ran out of time to cancel order - may cause weird behaviour!",
                **log_attrs,
            )
            break

    return broker_order_with_controls


limit_price_is_at_inside_spread = -99999999999999.99


def check_current_limit_price_at_inside_spread(
    broker_order_with_controls: orderWithControls,
) -> float:
    # When we are aggressive we want to remain on the correct side of the
    # spread

    ## We store two types of limit price. The limit price saved in the broker order (current_limit_price),
    ##   and the limit price in the IB control object (broker_limit_price)
    ## The former is changed when we change a limit price, the latter is not, we wait for IB to
    ##    update it and reflect the object
    current_limit_price = broker_order_with_controls.broker_limit_price()

    ticker_object = broker_order_with_controls.ticker

    try:
        tick = ticker_object.current_tick()

        if not bid_ask_prices_are_valid(
            tick.bid_price, tick.ask_price
        ):
            return limit_price_is_at_inside_spread

        current_side_price = ticker_object.analyse_for_tick(
            tick
        ).side_price

    except missingData:
        return limit_price_is_at_inside_spread

    except Exception as error:
        report_price_assessment_exception(
            broker_order_with_controls,
            "aggressive",
            error,
        )
        return limit_price_is_at_inside_spread

    if current_limit_price == current_side_price:
        return limit_price_is_at_inside_spread

    # change limit
    new_limit_price = current_side_price

    return new_limit_price
