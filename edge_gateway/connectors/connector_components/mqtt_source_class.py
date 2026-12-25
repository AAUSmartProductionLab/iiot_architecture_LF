"""
An MQTT source: subscribes to the topics a device publishes itself (power meters,
sensor gateways, ...) and hands the values to the same pipeline as polled protocols.
"""

import asyncio
import logging
import uuid

import paho.mqtt.client as mqtt

from .decoding import json_cast, json_select, parse_payload, parse_pointer
from .models import MQTTSourceConfig

logger = logging.getLogger(__name__)


class MQTTSourceClient:
    """Datapoints carry dp['address'] = {topic, value_path, qos}: the device's topic and
    a JSON Pointer into its payload. Values arrive when the device publishes them, so
    the connector's polling interval does not apply."""

    def __init__(self, config: MQTTSourceConfig):
        self.config = config
        self.client: mqtt.Client | None = None
        self._events: asyncio.Queue | None = None

    async def connect(self):
        await self.disconnect()
        loop = asyncio.get_running_loop()
        events: asyncio.Queue = asyncio.Queue()
        connected = loop.create_future()

        def answer(reason_code):
            if not connected.done():
                connected.set_result(reason_code)

        # paho calls back on its own thread; hand everything to the event loop.
        def on_connect(_client, _userdata, _flags, reason_code, _properties):
            loop.call_soon_threadsafe(answer, reason_code)

        def on_disconnect(_client, _userdata, _flags, reason_code, _properties):
            loop.call_soon_threadsafe(events.put_nowait, ConnectionError(f"MQTT connection lost: {reason_code}"))

        def on_message(_client, _userdata, msg):
            loop.call_soon_threadsafe(events.put_nowait, (msg.topic, msg.payload))

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"iiot-source-{uuid.uuid4().hex[:12]}")
        client.on_connect, client.on_disconnect, client.on_message = on_connect, on_disconnect, on_message
        client.connect_timeout = self.config.timeout
        await asyncio.to_thread(client.connect, self.config.host, self.config.port)
        client.loop_start()
        self.client, self._events = client, events
        try:
            reason_code = await asyncio.wait_for(connected, self.config.timeout)
        except asyncio.TimeoutError:
            await self.disconnect()
            raise ConnectionError(f"timeout: no MQTT answer from {self.config.host}:{self.config.port}") from None
        if reason_code.is_failure:
            await self.disconnect()
            raise ConnectionError(f"MQTT broker refused the connection: {reason_code}")

    async def disconnect(self):
        if self.client is not None:
            client, self.client = self.client, None
            client.on_disconnect = None
            await asyncio.to_thread(client.disconnect)
            await asyncio.to_thread(client.loop_stop)

    async def subscribe(self, datapoints, on_value, interval=2.0):
        """Hand each received value to on_value(dp, value) until the connection is lost."""
        if self.client is None or self._events is None:
            raise ConnectionError("MQTT source is not connected")
        topics: dict[str, list] = {}
        qos: dict[str, int] = {}
        for dp in datapoints:
            address = dp["address"]
            topic = address["topic"]
            topics.setdefault(topic, []).append((dp, parse_pointer(address.get("value_path", ""))))
            qos[topic] = max(qos.get(topic, 0), int(address.get("qos") or 0))
        if topics:
            self.client.subscribe(list(qos.items()))
        while True:
            event = await self._events.get()
            if isinstance(event, Exception):
                raise event
            topic, raw = event
            document = parse_payload(raw)
            for dp, tokens in topics.get(topic, []):
                try:
                    value = json_cast(json_select(document, tokens), dp["datatype"])
                except (LookupError, ValueError, TypeError) as e:
                    logger.error(f"MQTT value {dp.get('name')} from {topic}: {e}")
                    continue
                on_value(dp, value)
