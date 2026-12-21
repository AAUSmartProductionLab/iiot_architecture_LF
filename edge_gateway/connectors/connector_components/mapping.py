"""Interface mapping runtime: what the gateway does between reading and publishing.

The Protocol Interface Mapping Configuration (PIMC, docs/interface-mapping.md) is
compiled by the orchestrator into the connector's `mappings`. Each mapping follows
AIMC 2.0 (IDTA 02027): N sources (datapoints read from the source interface, keyed
by SourceId), an optional Lua transformation `aimc_main(sources)`, and M sinks
(values published on the MQTT interface, keyed by SinkId). Without Lua, a sink takes
the source with the same id. Each sink can add a declarative value transform:

    value -> cast-in -> scale/offset -> unit conversion -> round -> cast -> deadband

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

# Lua globals removed before a transformation script is loaded: scripts compute
# values from their inputs and nothing else (no files, processes or modules).
_LUA_BLOCKED = ("os", "io", "require", "dofile", "loadfile", "load", "loadstring",
                "package", "debug", "collectgarbage", "module")


class TransformError(ValueError):
    pass


def compile_transform(t: dict | None):
    """Return a function value -> value for one sink's declarative transform.

    Validation happens here (unknown units, impossible casts), so a mapping that
    compiles is safe to run.
    """
    t = t or {}
    scale = t.get("scale")
    offset = t.get("offset")
    src_unit, sink_unit = t.get("source_unit"), t.get("sink_unit")
    cast = t.get("cast")
    digits = t.get("round")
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
    numeric = scale is not None or offset is not None or (factor, shift) != (1.0, 0.0) or digits is not None

    def apply(value):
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
            if digits is not None:
                v = round(v, digits)
        if cast == "number":
            v = float(v)
        elif cast == "integer":
            v = int(round(v)) if isinstance(v, float) else int(v)
        elif cast == "boolean":
            v = v.strip().lower() in ("1", "true", "on", "yes") if isinstance(v, str) else bool(v)
        elif cast == "string":
            v = str(v)
        return v

    return apply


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
        self.last = None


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


def _changed(sink: _Sink, value) -> bool:
    if sink.last is None:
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
                    v = sink.apply(raw)
                except (TransformError, TypeError, ValueError) as e:
                    log.error("MAPPING_ERROR mapping=%s sink=%s detail=%s", m.id, sink.sink_id, e)
                    continue
                if isinstance(v, float) and not math.isfinite(v):
                    continue  # NaN/inf are not JSON; skip rather than publish garbage
                if not _changed(sink, v):
                    continue
                sink.last = v
                payload = {"value": v, "ts": ts} if sink.payload == "value-ts" else v
                out.append((sink.topic, payload))
        return out
