"""XBTUSD tab arithmetic adapted to capital already denominated in USDT.

The original widget feeds displayed values back into subsequent calculations.
Only this reference calculation mirrors JS Number/toFixed. Trading limits,
price steps, quantity and fee accounting use Decimal throughout.
"""

from decimal import ROUND_HALF_UP, Decimal
from math import isfinite

from bybit_agent.config import Model


class Reference(Model):
    risk: Decimal
    stop_pct: Decimal
    notional: Decimal
    leverage: Decimal


def fixed(value: float, places=0):
    if not isfinite(value) or value >= 1e21:
        raise ValueError("Calculator input out of range")
    return Decimal.from_float(value).quantize(
        Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP
    )


def calculate(
    capital: Decimal, risk_fraction: Decimal, entry: Decimal, stop: Decimal
) -> Reference:
    if min(capital, entry, stop, risk_fraction) <= 0 or entry == stop:
        raise ValueError("Positive capital, risk and a distinct stop are required")
    capital_usdt = fixed(float(capital), 2)
    risk = fixed(float(capital_usdt) / 100 * float(risk_fraction * 100))
    pct = fixed(float(abs(entry - stop)) / float(entry) * 100, 2)
    if not risk or not pct:
        raise ValueError("Calculator rounds risk or stop distance to zero")
    notional = fixed(float(risk) / float(pct) * 100)
    leverage = fixed(float(notional) / float(risk))
    return Reference(risk=risk, stop_pct=pct, notional=notional, leverage=leverage)
