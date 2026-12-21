"""Interface mapping end to end on the gateway: snap7 PLC -> S7 client -> mapping -> MQTT payloads.

The device AAS (AID + PIMC) is generated, the PIMC is compiled back into a connector
(as POST /api/provision/from-aid with a mapping does), and the real adapter loop reads
a snap7 PLC simulator. The MQTT publisher is replaced by a list, so no broker is needed.
"""

from __future__ import annotations

import asyncio
import json
import socket
import struct
import time

import pytest
from basyx.aas.adapter import json as aas_json

snap7 = pytest.importorskip("snap7")
pytest.importorskip("lupa")
from snap7.server import Server  # noqa: E402
from snap7.type import SrvArea  # noqa: E402

from connectors.config_model import parse_connector  # noqa: E402
from connectors.connector_class import Connector  # noqa: E402
from orchestrator.aas.interface_mapping import mappings_from_pimc  # noqa: E402
from orchestrator.registration_service import RegistrationService  # noqa: E402


@pytest.fixture(scope="module")
def plc():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    db = bytearray(32)
    db[0:2] = struct.pack(">h", 1234)        # torque in 0.01 Nm counts
    db[2:6] = struct.pack(">f", 212.0)       # oil temperature in °F
    db[6:10] = struct.pack(">f", 40.0)       # left motor load %
    db[10:14] = struct.pack(">f", 45.0)      # right motor load %
    srv = Server()
    srv.register_area(SrvArea.DB, 1, db)
    srv.start(tcp_port=port)
    time.sleep(0.3)
    yield port
    srv.stop()
    srv.destroy()


def device_connector(port: int) -> dict:
    def dp(name, datatype, start, unit=""):
        return {"name": name, "datatype": datatype, "unit": unit, "local_topic": f"devices/cell/{name}",
                "address": {"area": "DB", "db_number": 1, "start": start}}
    return {
        "device_key": "cell", "protocol": "s7", "interval": 0.1,
        "connection": {"host": "127.0.0.1", "port": port, "rack": 0, "slot": 1},
        "datapoints": [dp("torque_raw", "int", 0), dp("oil_temp", "real", 2, "°F"),
                       dp("load_left", "real", 6, "%"), dp("load_right", "real", 10, "%")],
        "mappings": [
            {"id": "torque", "sources": {"torque": "torque_raw"},
             "sinks": [{"sink_id": "torque", "name": "torque", "local_topic": "devices/cell/torque",
                        "unit": "Nm", "transform": {"scale": 0.01, "round": 2}}]},
            {"id": "oil", "sources": {"oil": "oil_temp"},
             "sinks": [{"sink_id": "oil", "name": "oil_temp_c", "local_topic": "devices/cell/oil_temp_c",
                        "unit": "°C", "transform": {"source_unit": "°F", "sink_unit": "°C"}}]},
            {"id": "load", "sources": {"l": "load_left", "r": "load_right"},
             "transformation": "function aimc_main(s) return { load = (s.l + s.r) / 2 } end",
             "sinks": [{"sink_id": "load", "name": "motor_load", "local_topic": "devices/cell/motor_load",
                        "unit": "%", "payload": "value"}]},
        ],
    }


def test_mapping_from_the_aas_runs_on_the_plc(plc):
    sms, _ = RegistrationService()._build_device("GW1", device_connector(plc), {"uns_prefix": "uns",
                                                                               "broker_host": "", "broker_port": ""})
    doc = {s.id_short: json.loads(json.dumps(s, cls=aas_json.AASToJsonEncoder)) for s in sms}
    cfg = mappings_from_pimc(doc["ProtocolInterfaceMappingConfiguration"], doc["AssetInterfacesDescription"], "cell")
    conn = Connector(parse_connector({**cfg, "device_key": "cell"}))
    sent = {}
    conn._send = lambda topic, payload: sent.__setitem__(topic, payload) or True

    async def run():
        await conn.client.connect()
        datapoints = [d.model_dump(by_alias=True) for d in conn.config.datapoints]
        try:
            await asyncio.wait_for(conn.client.subscribe(datapoints, conn._publish, 0.1), timeout=1.5)
        except (TimeoutError, asyncio.TimeoutError):
            pass
        finally:
            await conn.client.disconnect()

    asyncio.run(run())
    assert sent["devices/cell/torque"]["value"] == 12.34
    assert sent["devices/cell/oil_temp_c"]["value"] == pytest.approx(100.0)
    assert sent["devices/cell/motor_load"] == 42.5
    assert set(sent) == {"devices/cell/torque", "devices/cell/oil_temp_c", "devices/cell/motor_load"}
