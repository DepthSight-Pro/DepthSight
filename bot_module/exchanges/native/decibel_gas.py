"""Read-only Decibel APT budget and conservative future-write planning."""

from .catalog import NativeVenueError, integer

# Conservative reserve floor per future mutation; actual signed caps are
# independently simulated. This isn't a guarantee of execution gas.
DECIBEL_GAS_FLOOR = 50_000
DECIBEL_BASE_FUTURE_OPERATIONS = 6
DECIBEL_MAX_PLAN_OPERATIONS = 512


def gas_price_from_estimate(response):
    if not isinstance(response, dict):
        raise NativeVenueError("Malformed Aptos gas price estimate")
    value = response.get("gas_estimate")
    if type(value) is not int and not (
        isinstance(value, str) and value.isascii() and value.isdecimal()
    ):
        raise NativeVenueError("Malformed Aptos gas price estimate")
    return integer(value, 1, 2**64 - 1)


def reserve_octas(price, operations=DECIBEL_BASE_FUTURE_OPERATIONS + 1):
    if (
        type(operations) is not int
        or not 1 <= operations <= DECIBEL_MAX_PLAN_OPERATIONS + 1
    ):
        raise NativeVenueError("Invalid Decibel gas reserve operation count")
    return integer(DECIBEL_GAS_FLOOR * price * operations, 1, 2**64 - 1)


def simulation_cap(used, sdk_max):
    used = integer(used, 1, sdk_max)
    return min(sdk_max, max(DECIBEL_GAS_FLOOR, used * 2 + 1000))
