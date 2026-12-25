"""Connector: instantiate a protocol client (chosen by config.protocol) plus an
MQTT publisher, then stream each datapoint's value to its local topic.

The per-protocol reading lives in the connector_components clients (Modbus, S7,
OPC UA, ADS, HTTP, MQTT); this module is just the wiring. Each client exposes an async
`subscribe(datapoints, on_value, interval)` that polls its own `read` under the
hood (or, for MQTT, listens) and calls `on_value(dp, value)` for every sample — here that publishes to
the gateway's local MQTT broker on the datapoint's local topic; the Mosquitto
bridge forwards it to the edge server (UNS).

Adding a protocol = adding a client + one case in `_make_client`.
"""

import asyncio
import json
import logging
import time

from .config_model import ConnectorConfig
from .connector_components.models import (
    ADSClientConfig, HTTPClientConfig, ModbusTCPClientConfig, MQTTSourceConfig, OPCUAClientConfig, S7ClientConfig,
)
from .connector_components.mapping import MappingEngine
from .connector_components.mqtt_pub_class import MqttPublisher
from .connector_components.s7_client_class import S7Client

# Modbus and OPC UA clients are imported defensively so an in-progress /
# incompatible client module can't take down the whole adapter — S7 still works.
# A clear error is raised in _make_client only if one of those protocols is
# actually requested.
try:
    from .connector_components.modbus_async_tcp_client_class import AsyncModbusClient
except Exception:  # noqa: BLE001 - tolerate an in-progress client module
    AsyncModbusClient = None

try:
    from .connector_components.opc_ua_client import AsyncOPCUAClient
except Exception:  # noqa: BLE001 - tolerate an in-progress client module
    AsyncOPCUAClient = None

log = logging.getLogger("connector")

# Structured markers the gateway-agent greps out of `docker logs` to report a
# connector's live connection state back to the UI. Keep these strings stable.
MARK_CONNECTED = "CONNECTED"
MARK_FAILED = "CONNECT_FAILED"


async def _maybe_await(result):
    """Await `result` if it's a coroutine (async clients), else return it as-is
    (sync clients like S7's blocking connect())."""
    if asyncio.iscoroutine(result):
        return await result
    return result


def _classify_connect_error(e: Exception) -> tuple[str, str]:
    """Map a raw connect exception to a short, user-facing reason + detail.

    The reason is what the wizard shows ("timeout", "connection refused", …);
    the detail is the full message, kept for the Logs tab.
    """
    detail = str(e) or e.__class__.__name__
    s = detail.lower()
    if "timed out" in s or "timeout" in s:
        return "timeout", detail
    if "refused" in s:
        return "connection refused", detail
    if any(t in s for t in ("unreachable", "no route", "name or service", "resolve", "getaddrinfo")):
        return "host unreachable", detail
    return "failed to connect", detail


class Connector:
    def __init__(self, config: ConnectorConfig):
        self.config = config
        self.client = self._make_client()
        self.publisher = MqttPublisher(
            config.mqtt.broker_host,
            config.mqtt.broker_port,
            client_id=config.device_key,
        )
        # Report-by-exception: only publish when a value actually changes.
        self._last_values: dict[str, float | int | str | None] = {}
        # Interface mapping (PIMC): sources -> transform -> sinks. None = identity.
        self.mapping = MappingEngine([m.model_dump() for m in config.mappings]) if config.mappings else None

    def _make_client(self):
        c = self.config
        if c.protocol == "modbus-tcp":
            if AsyncModbusClient is None:
                raise ValueError("modbus-tcp adapter unavailable (client integration in progress)")
            return AsyncModbusClient(
                ModbusTCPClientConfig(**c.connection.model_dump())
            )
        if c.protocol == "opcua":
            if AsyncOPCUAClient is None:
                raise ValueError("opcua adapter unavailable (client integration in progress)")
            return AsyncOPCUAClient(
                OPCUAClientConfig(**c.connection.model_dump())
            )
        if c.protocol == "s7":
            return S7Client(
                S7ClientConfig(**c.connection.model_dump())
            )
        # Imported on use, so a missing library only affects its own protocol.
        if c.protocol == "ads":
            from .connector_components.ads_client_class import ADSClient
            return ADSClient(ADSClientConfig(**c.connection.model_dump()))
        if c.protocol == "http":
            from .connector_components.http_client_class import HTTPClient
            return HTTPClient(HTTPClientConfig(**c.connection.model_dump()))
        if c.protocol == "mqtt":
            from .connector_components.mqtt_source_class import MQTTSourceClient
            return MQTTSourceClient(MQTTSourceConfig(**c.connection.model_dump()))
        raise ValueError(f"unsupported protocol: {c.protocol}")

    def _publish(self, dp: dict, value):
        now = time.time()
        if self.mapping is not None:
            for topic, payload in self.mapping.on_value(dp.get("name"), value, now):
                if not self._send(topic, payload):
                    self.mapping.forget(topic)
            return
        topic = dp.get("local_topic") or f"devices/{dp.get('name')}"
        # Report-by-exception: skip when value hasn't changed.
        if topic in self._last_values and self._last_values[topic] == value:
            return
        self._last_values[topic] = value
        if not self._send(topic, {"value": value, "ts": now}):
            # Forget the value so it is re-sent once the broker is back.
            self._last_values.pop(topic, None)

    def _send(self, topic: str, payload) -> bool:
        # default=str: protocol libraries can return non-JSON types (OPC UA
        # datetimes, LocalizedText, ...); stringify them rather than fail.
        body = json.dumps(payload, default=str)
        # Publish JSON {value, ts} straight to the datapoint topic — the shape the
        # server ingestor expects (it json.loads the payload and reads `value`/`ts`,
        # resolving the device via the AID topic map). We go through the publisher's
        # underlying paho client because MqttPublisher.publish() fans a *dict* out to
        # per-key subtopics, which doesn't match that UNS/AID contract.
        if not self.publisher.connected:
            # paho reconnects in the background; drop (and say so) meanwhile.
            log.warning("MQTT not connected; dropped %s", topic)
            return False
        info = self.publisher.client.publish(topic, body, qos=self.publisher.qos)
        info.wait_for_publish()
        return True

    async def run(self):
        """Connect the protocol client + MQTT publisher, then stream values.

        Connect is retried (rather than crash-looping the container) so the
        connection state stays observable: each attempt logs a CONNECTED or
        CONNECT_FAILED marker the gateway-agent reads back for the UI. subscribe()
        polls each datapoint and the _publish callback forwards it to the broker;
        a mid-stream failure drops back to the reconnect loop.
        """
        self.publisher.connect()
        # by_alias keeps wire names (e.g. Modbus "register") in the address dicts
        # the protocol clients read from.
        datapoints = [dp.model_dump(by_alias=True) for dp in self.config.datapoints]
        backoff = max(self.config.interval, 2.0)
        try:
            while True:
                try:
                    await _maybe_await(self.client.connect())
                except Exception as e:  # noqa: BLE001 - report + retry any connect failure
                    reason, detail = _classify_connect_error(e)
                    log.error("%s reason=%s detail=%s", MARK_FAILED, reason, detail)
                    await asyncio.sleep(backoff)
                    continue
                log.info("%s protocol=%s datapoints=%d", MARK_CONNECTED, self.config.protocol, len(datapoints))
                try:
                    await self.client.subscribe(datapoints, self._publish, self.config.interval)
                except Exception as e:  # noqa: BLE001 - lost connection mid-stream; reconnect
                    log.error("STREAM_ERROR detail=%s", e)
                    await _maybe_await(self.client.disconnect())
                    await asyncio.sleep(backoff)
        finally:
            await _maybe_await(self.client.disconnect())
            self.publisher.disconnect()
