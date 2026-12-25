"""ADS, HTTP and MQTT devices end to end on the gateway.

For each protocol the device AAS is generated, its source interface is imported back
into a connector (as POST /api/provision/from-aid does), and the real adapter loop reads
a local device: the pyads test server, a small HTTP server, or a device that publishes
through a mosquitto broker (skipped without `mosquitto`). The adapter's own MQTT
publisher is replaced by a list.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from basyx.aas.adapter import json as aas_json

from connectors.config_model import parse_connector
from connectors.connector_class import Connector
from orchestrator.aas.aid_import import connector_from_aid
from orchestrator.registration_service import RegistrationService


def through_the_aas(connector: dict) -> dict:
    sms, _ = RegistrationService()._build_device("GW1", connector, {"uns_prefix": "uns", "broker_host": "", "broker_port": ""})
    aid = next(s for s in sms if s.id_short == "AssetInterfacesDescription")
    return {**connector_from_aid(json.loads(json.dumps(aid, cls=aas_json.AASToJsonEncoder)), "m1"), "device_key": "m1"}


def read(config: dict, seconds: float = 1.0, during=None) -> dict[str, list]:
    conn = Connector(parse_connector(config))
    sent: dict[str, list] = {}
    conn._send = lambda topic, payload: sent.setdefault(topic.rpartition("/")[2], []).append(payload["value"]) or True

    async def run():
        await conn.client.connect()
        datapoints = [d.model_dump(by_alias=True) for d in conn.config.datapoints]
        reading = asyncio.create_task(conn.client.subscribe(datapoints, conn._publish, 0.1))
        try:
            await asyncio.sleep(seconds / 2)
            if during:
                await asyncio.to_thread(during)
            await asyncio.wait({reading}, timeout=seconds / 2)
            if reading.done():
                reading.result()  # raises what ended it
        finally:
            reading.cancel()
            await conn.client.disconnect()

    asyncio.run(run())
    return sent


def dp(name, datatype, address):
    return {"name": name, "datatype": datatype, "unit": "", "local_topic": f"devices/m1/{name}", "address": address}


def test_ads():
    pytest.importorskip("pyads")
    from pyads import constants
    from pyads.testserver import AdsTestServer, AdvancedHandler, PLCVariable

    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", 48898))
        except OSError:
            pytest.skip("the ADS port 48898 is in use")
    force = PLCVariable("MAIN.force", struct.pack("<f", 12.5), ads_type=constants.ADST_REAL32, symbol_type="REAL")
    count = PLCVariable("GVL.count", struct.pack("<i", -4711), ads_type=constants.ADST_INT32, symbol_type="DINT")
    handler = AdvancedHandler()
    handler.add_variable(force)
    handler.add_variable(count)
    server = AdsTestServer(handler=handler, logging=False)
    server.start()
    time.sleep(0.3)
    try:
        sent = read(through_the_aas({
            "device_key": "m1", "protocol": "ads",
            "connection": {"host": "127.0.0.1", "ams_net_id": "127.0.0.1.1.1", "ams_port": 851},
            "datapoints": [dp("force", "real", {"symbol": "MAIN.force"}), dp("count", "dint", {"symbol": "GVL.count"}),
                           dp("raw", "dint", {"index_group": count.index_group, "index_offset": count.index_offset})],
        }))
    finally:
        server.stop()
        server.join()
    assert sent["force"][-1] == 12.5 and sent["count"][-1] == -4711 and sent["raw"][-1] == -4711


def test_http_reads_a_shared_resource_once_per_cycle():
    requests = []

    class Device(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = {"/api/status": b'{"meters": [{"power": 41}], "relay": {"on": true}}', "/raw?unit=C": b"21.5"}.get(self.path)
            self.send_response(200 if body else 404)
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Device)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        sent = read(through_the_aas({
            "device_key": "m1", "protocol": "http", "connection": {"base_url": f"http://127.0.0.1:{server.server_port}"},
            "datapoints": [dp("power", "float64", {"path": "api/status", "value_path": "/meters/0/power"}),
                           dp("relay", "bool", {"path": "api/status", "value_path": "/relay/on"}),
                           dp("raw", "float64", {"path": "raw?unit=C", "value_path": ""}),
                           dp("gone", "float64", {"path": "missing", "value_path": ""})],
        }))
    finally:
        server.shutdown()
    assert sent["power"][-1] == 41.0 and sent["relay"][-1] is True and sent["raw"][-1] == 21.5
    assert "gone" not in sent
    assert abs(requests.count("/api/status") - requests.count("/raw?unit=C")) <= 1


@pytest.mark.skipif(shutil.which("mosquitto") is None, reason="mosquitto not installed")
def test_mqtt_device_that_publishes_itself():
    import paho.mqtt.publish as publish

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    broker = subprocess.Popen(["mosquitto", "-p", str(port)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.5)

    def device():
        publish.single("meter/7/state", json.dumps({"power": {"total": 230.5}, "on": False}), hostname="127.0.0.1", port=port)
        publish.single("meter/7/state", "not json {", hostname="127.0.0.1", port=port)
        publish.single("meter/7/temp", "21.5", hostname="127.0.0.1", port=port)

    config = through_the_aas({
        "device_key": "m1", "protocol": "mqtt", "connection": {"host": "127.0.0.1", "port": port},
        "datapoints": [dp("power", "float64", {"topic": "meter/7/state", "value_path": "/power/total", "qos": 1}),
                       dp("on", "bool", {"topic": "meter/7/state", "value_path": "/on"}),
                       dp("temp", "float64", {"topic": "meter/7/temp", "value_path": ""})]})
    try:
        assert read(config, during=device) == {"power": [230.5], "on": [False], "temp": [21.5]}
        with pytest.raises(ConnectionError):  # the adapter reconnects on this
            read(config, during=broker.terminate)
    finally:
        broker.terminate()
        broker.wait()
