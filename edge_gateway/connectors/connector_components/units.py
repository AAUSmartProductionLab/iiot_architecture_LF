"""Linear unit conversion for the interface mapping (scaling between unit symbols).

Each unit is (dimension, factor, offset) so that `si = value * factor + offset`.
Two units convert only within the same dimension. The symbols are the ones
operators type into the dashboard and AIDs carry in `unit` (schema.org unitCode is
free text in AID 1.x), so common spellings are listed as aliases. Unknown symbols
are rejected when a mapping is validated, never guessed at runtime.
"""

from __future__ import annotations

_UNITS: dict[str, tuple[str, float, float]] = {}


def _add(dimension: str, factor: float, offset: float, *symbols: str) -> None:
    for s in symbols:
        _UNITS[s] = (dimension, factor, offset)


# temperature (SI: K)
_add("temperature", 1.0, 273.15, "°C", "degC", "C", "Cel")
_add("temperature", 1.0, 0.0, "K")
_add("temperature", 5 / 9, 273.15 - 32 * 5 / 9, "°F", "degF", "F", "[degF]")
# length (m)
_add("length", 1.0, 0.0, "m")
_add("length", 1e-3, 0.0, "mm")
_add("length", 1e-2, 0.0, "cm")
_add("length", 1e-6, 0.0, "um", "µm")
_add("length", 1e3, 0.0, "km")
_add("length", 0.0254, 0.0, "in", "[in_i]")
_add("length", 0.3048, 0.0, "ft", "[ft_i]")
# mass (kg)
_add("mass", 1.0, 0.0, "kg")
_add("mass", 1e-3, 0.0, "g")
_add("mass", 1e3, 0.0, "t")
_add("mass", 0.45359237, 0.0, "lb", "[lb_av]")
# time (s)
_add("time", 1.0, 0.0, "s")
_add("time", 1e-3, 0.0, "ms")
_add("time", 60.0, 0.0, "min")
_add("time", 3600.0, 0.0, "h")
# pressure (Pa)
_add("pressure", 1.0, 0.0, "Pa")
_add("pressure", 1e2, 0.0, "hPa", "mbar")
_add("pressure", 1e3, 0.0, "kPa")
_add("pressure", 1e6, 0.0, "MPa")
_add("pressure", 1e5, 0.0, "bar")
_add("pressure", 6894.757293168, 0.0, "psi", "[psi]")
# force (N)
_add("force", 1.0, 0.0, "N")
_add("force", 1e3, 0.0, "kN")
# torque (N.m)
_add("torque", 1.0, 0.0, "Nm", "N.m", "N·m", "N m")
_add("torque", 1e-3, 0.0, "mNm", "mN.m")
_add("torque", 1e3, 0.0, "kNm", "kN.m")
_add("torque", 0.1129848290276167, 0.0, "lbf.in", "lbf·in", "in.lbf")
# energy (J)
_add("energy", 1.0, 0.0, "J")
_add("energy", 1e3, 0.0, "kJ")
_add("energy", 1e6, 0.0, "MJ")
_add("energy", 3600.0, 0.0, "Wh", "W.h")
_add("energy", 3.6e6, 0.0, "kWh", "kW.h")
_add("energy", 3.6e9, 0.0, "MWh", "MW.h")
# power (W)
_add("power", 1.0, 0.0, "W")
_add("power", 1e-3, 0.0, "mW")
_add("power", 1e3, 0.0, "kW")
_add("power", 1e6, 0.0, "MW")
# voltage (V), current (A)
_add("voltage", 1.0, 0.0, "V")
_add("voltage", 1e-3, 0.0, "mV")
_add("voltage", 1e3, 0.0, "kV")
_add("current", 1.0, 0.0, "A")
_add("current", 1e-3, 0.0, "mA")
# frequency and rotational speed (1/s)
_add("frequency", 1.0, 0.0, "Hz", "1/s")
_add("frequency", 1e3, 0.0, "kHz")
_add("frequency", 1 / 60, 0.0, "rpm", "1/min", "/min")
# velocity (m/s)
_add("velocity", 1.0, 0.0, "m/s")
_add("velocity", 1e-3, 0.0, "mm/s")
_add("velocity", 1 / 60, 0.0, "m/min")
_add("velocity", 1 / 3.6, 0.0, "km/h")
# volume (m3) and volumetric flow (m3/s)
_add("volume", 1.0, 0.0, "m3", "m³")
_add("volume", 1e-3, 0.0, "l", "L")
_add("volume", 1e-6, 0.0, "ml", "mL")
_add("flow", 1.0, 0.0, "m3/s", "m³/s")
_add("flow", 1 / 3600, 0.0, "m3/h", "m³/h")
_add("flow", 1e-3 / 60, 0.0, "l/min", "L/min")
_add("flow", 1e-3 / 3600, 0.0, "l/h", "L/h")
# angle (rad)
_add("angle", 1.0, 0.0, "rad")
_add("angle", 3.141592653589793 / 180, 0.0, "deg", "°")
# dimensionless ratio
_add("ratio", 1.0, 0.0, "1")
_add("ratio", 1e-2, 0.0, "%")
_add("ratio", 1e-3, 0.0, "‰")
_add("ratio", 1e-6, 0.0, "ppm")


def known(symbol: str) -> bool:
    return symbol.strip() in _UNITS


def converter(source: str, sink: str):
    """(factor, offset) so that `sink_value = source_value * factor + offset`.

    Raises ValueError for unknown symbols or units of different dimensions.
    """
    a, b = source.strip(), sink.strip()
    if a == b:
        return 1.0, 0.0
    for s in (a, b):
        if s not in _UNITS:
            raise ValueError(f"unknown unit {s!r}; supported: {', '.join(sorted(_UNITS))}")
    da, fa, oa = _UNITS[a]
    db, fb, ob = _UNITS[b]
    if da != db:
        raise ValueError(f"cannot convert {a!r} ({da}) to {b!r} ({db})")
    # sink = ((v * fa + oa) - ob) / fb
    return fa / fb, (oa - ob) / fb
