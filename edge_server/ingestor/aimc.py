"""Data Mapping Processor for AIMC 2.0 (IDTA 02027): live values into submodel elements.

Runs every Asset Interfaces Mapping Configuration in BaSyx whose sources are properties
of an AID's MQTT interface: when a value arrives on the property's topic, the sinks are
written with PATCH .../submodel-elements/<path>/$value. An optional Lua `Transformation`
(aimc_main) is run first, as AIMC 2.0 defines it.

Writing is decoupled from ingestion: values are queued, only the latest one per element
is kept, and a worker writes at most once per LIVE_VALUE_INTERVAL. A slow or absent AAS
server therefore never delays the database.
"""

from __future__ import annotations

import base64
import json
import logging
import threading
from urllib.parse import quote

import httpx

from .aid_parser import _device_from_id
from .mapping_parser import _child, _prop

log = logging.getLogger("aimc")

AIMC = "https://admin-shell.io/idta/AssetInterfacesMappingConfiguration/2/0/Submodel"
_LUA_BLOCKED = ("os", "io", "require", "dofile", "loadfile", "load", "loadstring", "package", "debug",
                "collectgarbage", "module")


def is_aimc(submodel: dict) -> bool:
    """An AIMC proper. A PIMC only has the AIMC IRI as supplementalSemanticId: the gateway runs it."""
    return any(k.get("value") == AIMC for k in ((submodel or {}).get("semanticId") or {}).get("keys") or [])


def _reference(sme: dict | None) -> list[str]:
    return [str(k.get("value", "")) for k in ((sme or {}).get("value") or {}).get("keys") or []]


def _element_path(keys: list[str]) -> str:
    """idShortPath of the AAS API: list elements are addressed by index, [n]."""
    path = ""
    for k in keys:
        path += f"[{k}]" if k.isdigit() else (f".{k}" if path else k)
    return path


def parse_aimc(submodel: dict) -> list[dict]:
    """[{sources: {id: (device, idShort, payload path)}, sinks: {id: (submodel id, path)}, lua}]"""
    if not is_aimc(submodel):
        return []
    out = []
    for config in (_child(submodel, "MappingConfigurations") or {}).get("value") or []:
        sources, sinks = {}, {}
        for s in (_child(config, "Sources") or {}).get("value") or []:
            keys = _reference(_child(s, "Source"))
            # <AID>/<InterfaceMQTT>/InteractionMetadata/properties/<property>[/properties/<member>...]
            if len(keys) < 5 or keys[1] != "InterfaceMQTT" or keys[2:4] != ["InteractionMetadata", "properties"]:
                sources = {}
                break
            sources[_prop(s, "SourceId")] = (_device_from_id(keys[0]), keys[4],
                                             tuple(k for k in keys[5:] if k != "properties"))
        for s in (_child(config, "Sinks") or {}).get("value") or []:
            keys = _reference(_child(s, "Sink"))
            if len(keys) > 1:
                sinks[_prop(s, "SinkId")] = (keys[0], _element_path(keys[1:]))
        script = (_child(config, "Transformation") or {}).get("value")
        if script:
            try:
                script = base64.b64decode(script, validate=True).decode("utf-8")
            except ValueError:
                pass  # stored as plain text
        if sources and sinks:
            out.append({"sources": sources, "sinks": sinks, "lua": script or None})
        else:
            log.info("AIMC %s: a configuration without a source on InterfaceMQTT is not run here", submodel.get("id"))
    return out


def _lua(script: str):
    from lupa import LuaRuntime

    lua = LuaRuntime(register_eval=False, unpack_returned_tuples=True)
    for name in _LUA_BLOCKED:
        lua.globals()[name] = None
    lua.execute(script)
    main = lua.globals()["aimc_main"]
    if main is None:
        raise ValueError("the Transformation does not define aimc_main(sources)")
    return lambda sources: {str(k): v for k, v in (main(lua.table_from(sources)) or {}).items()}


def _select(payload, path: tuple[str, ...]):
    """The part of a payload an AID property describes; {value, ts} without a path is its value."""
    if not path:
        return payload["value"] if isinstance(payload, dict) and "value" in payload else payload
    for key in path:
        payload = payload[key]
    return payload


def xs_value(value) -> str:
    """Lexical form for the AAS API; whole numbers without decimals, valid for every numeric type."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return value if isinstance(value, str) else json.dumps(value)


class _Configuration:
    def __init__(self, spec: dict):
        self.sources, self.sinks = spec["sources"], spec["sinks"]
        self.transform = _lua(spec["lua"]) if spec["lua"] else None
        self.values: dict[str, object] = {}

    def evaluate(self) -> dict[tuple[str, str], object]:
        if len(self.values) < len(self.sources):
            return {}  # AIMC: evaluate once every source has a value
        results = self.transform(dict(self.values)) if self.transform else self.values
        return {target: results[sid] for sid, target in self.sinks.items() if results.get(sid) is not None}


class LiveValues:
    """Keeps the running configurations and writes their sinks to the AAS server."""

    def __init__(self, basyx_url: str, interval: float):
        self.base, self.interval = basyx_url.rstrip("/"), interval
        self._specs: dict[str, list[dict]] = {}  # AIMC submodel id -> parsed configurations
        self._running: dict[str, list[_Configuration]] = {}
        # (device, idShort of the MQTT property) -> [(configuration, SourceId, payload path)]
        self._index: dict[tuple[str, str], list[tuple[_Configuration, str, tuple]]] = {}
        self._lock = threading.Lock()
        self._pending: dict[tuple[str, str], object] = {}
        self._written: dict[tuple[str, str], object] = {}
        self._failing = False
        self._wake = threading.Event()

    # --- configuration (called on submodel events and by the backfill) ---

    def configure(self, submodel: dict) -> None:
        submodel_id = submodel.get("id", "")
        specs = parse_aimc(submodel)
        if self._specs.get(submodel_id) == specs:
            return
        running = []
        for spec in specs:
            try:
                running.append(_Configuration(spec))
            except Exception as e:  # noqa: BLE001 - a bad script must not stop ingestion
                log.error("AIMC %s: configuration not run: %s", submodel_id, e)
        self._specs[submodel_id], self._running[submodel_id] = specs, running
        self._reindex()
        log.info("AIMC %s: %d configuration(s) running", submodel_id, len(running))

    def remove(self, submodel_id: str) -> None:
        """An AIMC or a sink submodel was deleted."""
        if self._specs.pop(submodel_id, None) is not None:
            self._running.pop(submodel_id, None)
            self._reindex()
        with self._lock:
            for store in (self._pending, self._written):
                for target in [t for t in store if t[0] == submodel_id]:
                    del store[target]

    def restore(self, submodel_id: str) -> None:
        """A sink submodel was replaced (re-registration): its values are gone, write them again."""
        with self._lock:
            for target, value in self._written.items():
                if target[0] == submodel_id:
                    self._pending.setdefault(target, value)
        self._wake.set()

    def _reindex(self) -> None:
        index: dict = {}
        for configurations in self._running.values():
            for c in configurations:
                for sid, (device, element, path) in c.sources.items():
                    index.setdefault((device, element), []).append((c, sid, path))
        self._index = index

    # --- data ---

    def on_message(self, device: str | None, element: str, payload) -> None:
        for c, sid, path in self._index.get((device or "", element), ()):
            try:
                c.values[sid] = _select(payload, path)
                results = c.evaluate()
            except Exception as e:  # noqa: BLE001 - payload without the member, or a script error
                log.error("AIMC: %s/%s: %s", device, element, e)
                continue
            with self._lock:
                self._pending.update(results)
            self._wake.set()

    # --- writing ---

    def flush(self, client: httpx.Client) -> int:
        """Write everything that is pending. Values the server could not take are kept."""
        with self._lock:
            batch, self._pending = self._pending, {}
        written = 0
        for (submodel_id, path), value in batch.items():
            target = (submodel_id, path)
            enc = base64.urlsafe_b64encode(submodel_id.encode()).decode()
            try:
                r = client.patch(f"{self.base}/submodels/{enc}/submodel-elements/{quote(path)}/$value",
                                 json=xs_value(value))
                if r.is_success:
                    written += 1
                else:
                    # The element is not there (yet) or rejects the value: a retry would not
                    # help, and must not hold up the other elements.
                    log.warning("AIMC: %s/%s not written: HTTP %d", submodel_id, path, r.status_code)
                with self._lock:
                    self._written[target] = value  # also after a 404: restore() writes it once the submodel exists
                self._failing = False
            except httpx.HTTPError as e:
                if not self._failing:
                    log.warning("AIMC: AAS server not reachable, will retry: %s", e)
                self._failing = True
                with self._lock:
                    self._pending = {**dict(list(batch.items())[list(batch).index(target):]), **self._pending}
                break
        return written

    def run(self) -> None:
        """Worker loop (daemon thread)."""
        pause = threading.Event()
        with httpx.Client(timeout=5) as client:
            while True:
                self._wake.wait(timeout=5 if self._pending else None)
                self._wake.clear()
                try:
                    self.flush(client)
                except Exception:  # noqa: BLE001
                    log.exception("AIMC: writing live values failed")
                pause.wait(self.interval)  # coalesce what arrives meanwhile

    def start(self) -> None:
        threading.Thread(target=self.run, name="aimc", daemon=True).start()
