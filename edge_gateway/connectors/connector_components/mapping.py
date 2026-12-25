"""Interface mapping runtime: what the gateway does between reading and publishing.

The Protocol Interface Mapping Configuration (PIMC, docs/interface-mapping.md) is
compiled by the orchestrator into the connector's `mappings`. Each mapping follows
AIMC 2.0 (IDTA 02027): N sources (datapoints read from the source interface, keyed
by SourceId), an optional Lua transformation `aimc_main(sources)`, and M sinks
(values published on the MQTT interface, keyed by SinkId). Without Lua, a sink takes
the source with the same id. Each sink can add a declarative value transform:

    value -> scale/offset -> unit conversion -> valid range -> window aggregate
          -> round -> value map -> cast -> deadband / heartbeat

and a payload format (`value-ts` = {"value", "ts"}, the shape the AID's MQTT
interface describes; `value` = the bare JSON value).

Connectors without `mappings` are unaffected (identity: every datapoint is
published on its own topic).
"""

from __future__ import annotations

import logging
import math

from . import units

log = logging.getLogger("mapping")

CASTS = ("number", "integer", "boolean", "string")
PAYLOADS = ("value-ts", "value")
OUT_OF_RANGE = ("drop", "clamp")
AGGREGATES = ("mean", "min", "max", "sum", "count", "last")

# Lua globals removed before a transformation script is loaded: scripts compute
# values from their inputs and nothing else (no files, processes or modules).
_LUA_BLOCKED = ("os", "io", "require", "dofile", "loadfile", "load", "loadstring",
                "package", "debug", "collectgarbage", "module")


class TransformError(ValueError):
    pass


def map_key(value) -> str:
    """How a value is looked up in a value map: true/false, whole numbers without decimals."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def compile_transform(t: dict | None):
    """Return a function value -> value for one sink's declarative transform, for a
    single sample. None means: do not publish (outside the valid range).

    Validation happens here (unknown units, impossible casts), so a mapping that
    compiles is safe to run. The two halves are also available as `.before` and
    `.after`: a sink with a window aggregates between them.
    """
    t = t or {}
    scale = t.get("scale")
    offset = t.get("offset")
    src_unit, sink_unit = t.get("source_unit"), t.get("sink_unit")
    cast = t.get("cast")
    digits = t.get("round")
    low, high = t.get("min"), t.get("max")
    clamp = t.get("out_of_range") == "clamp"
    value_map = t.get("value_map")
    if low is not None and high is not None and low > high:
        raise TransformError(f"min {low} is above max {high}")
    if t.get("out_of_range") and low is None and high is None:
        raise TransformError("out_of_range needs min or max")
    if bool(t.get("window")) != bool(t.get("aggregate")):
        raise TransformError("aggregation needs both window and aggregate")
    if value_map is not None and not value_map:
        raise TransformError("value_map is empty")
    if cast is not None and cast not in CASTS:
        raise TransformError(f"cast must be one of {CASTS}, not {cast!r}")
    factor, shift = 1.0, 0.0
    if src_unit and sink_unit:
        try:
            factor, shift = units.converter(src_unit, sink_unit)
        except ValueError as e:
            raise TransformError(str(e)) from None
    elif bool(src_unit) != bool(sink_unit):
        raise TransformError("unit conversion needs both source_unit and sink_unit")
    numeric = scale is not None or offset is not None or (factor, shift) != (1.0, 0.0) \
        or low is not None or high is not None

    def before(value):
        v = value
        if numeric:
            if isinstance(v, bool):
                v = int(v)
            if not isinstance(v, (int, float)):
                raise TransformError(f"numeric transform on a non-numeric value {v!r}")
            if scale is not None:
                v = v * scale
            if offset is not None:
                v = v + offset
            if (factor, shift) != (1.0, 0.0):
                v = v * factor + shift
            if (low is not None and v < low) or (high is not None and v > high):
                if not clamp:
                    return None
                v = low if low is not None and v < low else high
        return v

    def after(value):
        v = value
        if digits is not None:
            if not isinstance(v, (int, float)):
                raise TransformError(f"cannot round a non-numeric value {v!r}")
            v = round(v, digits)
        if value_map is not None:
            key = map_key(v)
            if key not in value_map and "*" not in value_map:
                raise TransformError(f"value {v!r} is not in the value map")
            v = value_map.get(key, value_map.get("*"))
        if cast == "number":
            v = float(v)
        elif cast == "integer":
            v = int(round(v)) if isinstance(v, float) else int(v)
        elif cast == "boolean":
            v = v.strip().lower() in ("1", "true", "on", "yes") if isinstance(v, str) else bool(v)
        elif cast == "string":
            v = str(v)
        return v

    def apply(value):
        v = before(value)
        return None if v is None else after(v)

    apply.before, apply.after = before, after
    return apply


class Window:
    """Tumbling time window: collects samples, returns the aggregate of a window with the
    first sample after it. The window starts at its first sample."""

    def __init__(self, seconds: float, aggregate: str):
        self.seconds, self.aggregate = seconds, aggregate
        self._reset()

    def _reset(self):
        self.start = None
        self.count, self.sum, self.low, self.high, self.last, self.last_ts = 0, 0, None, None, None, None

    def add(self, value, ts: float) -> tuple[object, float] | None:
        """(aggregate, time of its last sample) when this sample closes a window."""
        numeric = self.aggregate not in ("count", "last")
        if numeric and not isinstance(value, (int, float)):
            raise TransformError(f"cannot aggregate a non-numeric value {value!r}")
        done = None
        if self.start is not None and not 0 <= ts - self.start < self.seconds:
            done = (self._result(), self.last_ts)
            self._reset()
        if self.start is None:
            self.start = ts
        self.count += 1
        if numeric:
            self.sum += value
            self.low = value if self.low is None else min(self.low, value)
            self.high = value if self.high is None else max(self.high, value)
        self.last, self.last_ts = value, ts
        return done

    def _result(self):
        return {"mean": self.sum / self.count, "min": self.low, "max": self.high, "sum": self.sum,
                "count": self.count, "last": self.last}[self.aggregate]


def lua_function(script: str):
    try:
        from lupa import LuaRuntime  # noqa: PLC0415 - optional dependency
    except ImportError:
        raise TransformError("Lua transformations need the 'lupa' package on the gateway adapter") from None
    lua = LuaRuntime(register_eval=False, unpack_returned_tuples=True)
    g = lua.globals()
    for name in _LUA_BLOCKED:
        g[name] = None
    try:
        lua.execute(script)
    except Exception as e:  # noqa: BLE001 - lupa raises LuaSyntaxError / LuaError
        raise TransformError(f"Lua transformation does not load: {e}") from None
    main = g["aimc_main"]
    if main is None:
        raise TransformError("Lua transformation must define function aimc_main(sources)")

    def run(sources: dict) -> dict:
        result = main(lua.table_from(sources))
        if result is None:
            return {}
        out = {}
        for k, v in result.items():
            out[str(k)] = dict(v.items()) if hasattr(v, "items") else v
        return out

    return run


class _Sink:
    def __init__(self, spec: dict):
        self.sink_id = spec["sink_id"]
        self.name = spec["name"]
        self.topic = spec["local_topic"]
        self.payload = spec.get("payload") or "value-ts"
        tr = spec.get("transform") or {}
        self.apply = compile_transform(tr)
        self.deadband = tr.get("deadband")
        self.heartbeat = tr.get("heartbeat")
        self.window = Window(tr["window"], tr["aggregate"]) if tr.get("window") else None
        self.last = None
        self.last_ts = None

    def value(self, raw, ts: float) -> tuple[object, float] | None:
        """(value to publish, its time), or None when this sample publishes nothing."""
        if self.window is None:
            v = self.apply(raw)
            return None if v is None else (v, ts)
        v = self.apply.before(raw)
        done = None if v is None else self.window.add(v, ts)
        return None if done is None else (self.apply.after(done[0]), done[1])


class _Mapping:
    def __init__(self, spec: dict):
        self.id = spec["id"]
        self.sources: dict[str, str] = dict(spec["sources"])  # SourceId -> datapoint name
        self.sinks = [_Sink(s) for s in spec["sinks"]]
        script = spec.get("transformation")
        self.lua = lua_function(script) if script else None
        self.values: dict[str, object] = {}

    def evaluate(self) -> dict:
        if self.lua:
            return self.lua(dict(self.values))
        return {s.sink_id: self.values[s.sink_id] for s in self.sinks if s.sink_id in self.values}


def _due(sink: _Sink, value, ts: float) -> bool:
    if sink.last is None:
        return True
    if sink.heartbeat and ts - sink.last_ts >= sink.heartbeat:
        return True
    prev = sink.last
    if sink.deadband and isinstance(value, (int, float)) and isinstance(prev, (int, float)) \
            and not isinstance(value, bool):
        return abs(value - prev) >= sink.deadband
    return value != prev


class MappingEngine:
    """Turns datapoint readings into (topic, payload) publications."""

    def __init__(self, mappings: list[dict]):
        self.mappings = [_Mapping(m) for m in mappings]
        self._by_datapoint: dict[str, list[tuple[_Mapping, str]]] = {}
        for m in self.mappings:
            for source_id, dp in m.sources.items():
                self._by_datapoint.setdefault(dp, []).append((m, source_id))

    def forget(self, topic: str) -> None:
        """Re-send a sink's next value (its last publication was dropped)."""
        for m in self.mappings:
            for s in m.sinks:
                if s.topic == topic:
                    s.last = None

    def on_value(self, datapoint: str, value, ts: float) -> list[tuple[str, object]]:
        out = []
        for m, source_id in self._by_datapoint.get(datapoint, []):
            m.values[source_id] = value
            if len(m.values) < len(m.sources):
                continue  # AIMC: evaluate once every input has a value
            try:
                results = m.evaluate()
            except Exception as e:  # noqa: BLE001 - a bad script must not stop the adapter
                log.error("MAPPING_ERROR mapping=%s detail=%s", m.id, e)
                continue
            for sink in m.sinks:
                if sink.sink_id not in results:
                    continue
                raw = results[sink.sink_id]
                if raw is None:
                    continue
                try:
                    result = sink.value(raw, ts)
                except (TransformError, TypeError, ValueError) as e:
                    log.error("MAPPING_ERROR mapping=%s sink=%s detail=%s", m.id, sink.sink_id, e)
                    continue
                if result is None:
                    continue
                v, at = result
                if isinstance(v, float) and not math.isfinite(v):
                    continue  # NaN/inf are not JSON; skip rather than publish garbage
                if not _due(sink, v, at):
                    continue
                sink.last, sink.last_ts = v, at
                payload = {"value": v, "ts": at} if sink.payload == "value-ts" else v
                out.append((sink.topic, payload))
        return out
