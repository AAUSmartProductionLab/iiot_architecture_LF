"""AID-driven S7 provisioning against a snap7 PLC simulator, end to end on the S7 side.

An AID with the S7 binding is decoded into a connector (as POST /api/provision/from-aid
does), the gateway validates it, and the real S7 client reads every datapoint from
a snap7 server. Each value must equal what the simulator holds at that address.

Runs on any free port (no root): the S7 binding carries the port in the s7:// base.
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
from snap7.server import Server  # noqa: E402
from snap7.type import SrvArea  # noqa: E402

from connectors.config_model import parse_connector  # noqa: E402
from connectors.connector_components.models import S7ClientConfig  # noqa: E402
from connectors.connector_components.s7_client_class import S7Client  # noqa: E402
from orchestrator.aas.aid_import import connector_from_aid  # noqa: E402
from orchestrator.registration_service import RegistrationService  # noqa: E402


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# name, datatype, area, db, start, bit, bytes written, expected value
POINTS = [
    ("torque", "real", "DB", 1, 0, 0, struct.pack(">f", 12.5), 12.5),
    ("screw_count", "dint", "DB", 1, 8, 0, struct.pack(">i", 4711), 4711),
    ("job_done", "bool", "DB", 1, 12, 3, bytes([0b00001000]), True),
    ("speed_sp", "int", "MK", 0, 10, 0, struct.pack(">h", -300), -300),
    ("estop", "bool", "PE", 0, 0, 3, bytes([0b00001000]), True),
    ("lamp", "usint", "PA", 0, 4, 0, bytes([7]), 7),
]


@pytest.fixture(scope="module")
def plc():
    port = free_port()
    areas = {"DB": bytearray(64), "MK": bytearray(64), "PE": bytearray(16), "PA": bytearray(16)}
    for _n, _t, area, _db, start, _bit, raw, _v in POINTS:
        areas[area][start:start + len(raw)] = raw
    srv = Server()
    srv.register_area(SrvArea.DB, 1, areas["DB"])
    srv.register_area(SrvArea.MK, 0, areas["MK"])
    srv.register_area(SrvArea.PE, 0, areas["PE"])
    srv.register_area(SrvArea.PA, 0, areas["PA"])
    srv.start(tcp_port=port)
    time.sleep(0.3)
    yield port
    srv.stop()
    srv.destroy()


def device_aid(port: int) -> dict:
    """The AID this system publishes for the device, as AAS JSON."""
    connector = {
        "device_key": "cell", "protocol": "s7", "interval": 0.5,
        "connection": {"host": "127.0.0.1", "port": port, "rack": 0, "slot": 1},
        "datapoints": [{"name": n, "datatype": t, "unit": "", "local_topic": f"devices/cell/{n}",
                        "address": {"area": a, "db_number": db, "start": s, "bit": b}}
                       for n, t, a, db, s, b, _raw, _v in POINTS],
    }
    sms, _ = RegistrationService()._build_device("GW1", connector, {"uns_prefix": "uns", "broker_host": "",
                                                                       "broker_port": ""})
    aid = next(s for s in sms if s.id_short == "AssetInterfacesDescription")
    return json.loads(json.dumps(aid, cls=aas_json.AASToJsonEncoder))


def test_connector_decoded_from_aid_reads_the_plc(plc):
    cfg = connector_from_aid(device_aid(plc), "cell_from_aid")
    connector = parse_connector({**cfg, "device_key": "cell_from_aid"})  # what the gateway accepts
    assert connector.connection.port == plc

    async def read_all():
        client = S7Client(S7ClientConfig(**connector.connection.model_dump()))
        await client.connect()
        try:
            out = {}
            for dp in (d.model_dump(by_alias=True) for d in connector.datapoints):
                result = await client.read(S7Client._request_for(dp))
                out[dp["name"]] = next(iter(result.values()))
            return out
        finally:
            await client.disconnect()

    values = asyncio.run(read_all())
    assert values == {n: v for n, *_rest, v in POINTS}
