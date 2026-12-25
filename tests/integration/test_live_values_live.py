"""Live values against a real BaSyx AAS environment.

Needs BASYX_TEST_URL pointing to a disposable server, for example

    docker run --rm -p 8081:8081 eclipsebasyx/aas-environment:2.0.0-SNAPSHOT
    BASYX_TEST_URL=http://localhost:8081 python -m pytest tests/integration/test_live_values_live.py
"""

import asyncio
import base64
import os

import httpx
import pytest

from ingestor.aimc import LiveValues, parse_aimc
from orchestrator import basyx_client
from orchestrator.registration_service import RegistrationService

URL = os.getenv("BASYX_TEST_URL")
pytestmark = pytest.mark.skipif(not URL, reason="BASYX_TEST_URL not set")

GATEWAY = "GW-LIVE-VALUES-TEST"


def dp(name, datatype):
    return {"name": name, "datatype": datatype, "unit": "", "local_topic": f"devices/m1/{name}",
            "address": {"symbol": f"MAIN.{name}"}}


CONNECTOR = {"device_key": "m1", "protocol": "ads", "connection": {"host": "10.0.0.5"}, "live_values": True,
             "datapoints": [dp("temperature", "real"), dp("count", "dint"), dp("ok", "bool"), dp("state", "string")]}


def test_values_reach_the_operational_data_submodel(monkeypatch):
    monkeypatch.setattr(basyx_client, "BASYX", URL.rstrip("/"))
    service = RegistrationService()
    manifest = {"serial_number": GATEWAY, "configured_connectors": [CONNECTOR]}
    registered = asyncio.run(service.register_gateway(manifest))
    gateway_aas, device_aas = registered["gateway_aas_id"], registered["device_aas_ids"][0]
    try:
        submodels = {s["idShort"]: s for s in httpx.get(f"{URL}/submodels?limit=500").json()["result"]
                     if GATEWAY in s["id"] and "m1" in s["id"]}
        aimc = submodels["AssetInterfacesMappingConfiguration"]
        sink = submodels["OperationalData"]["id"]
        live = LiveValues(URL, 0)
        live.configure(aimc)
        device = parse_aimc(aimc)[0]["sources"]["temperature"][0]

        def values():
            enc = base64.urlsafe_b64encode(sink.encode()).decode()
            r = httpx.get(f"{URL}/submodels/{enc}")
            return None if r.status_code == 404 else {e["idShort"]: e.get("value") for e in r.json()["submodelElements"]}

        for name, value in {"temperature": 21.5, "count": 7, "ok": True, "state": "run"}.items():
            live.on_message(device, name, {"value": value, "ts": 1})
        expected = {"temperature": "21.5", "count": "7", "ok": "true", "state": "run"}
        with httpx.Client(timeout=5) as client:
            assert live.flush(client) == 4
            assert values() == expected
            # Registering again replaces the submodel; the ingestor then restores the values.
            asyncio.run(service.register_gateway(manifest))
            live.restore(sink)
            live.flush(client)
            assert values() == expected
        # Switching live values off removes the submodel.
        off = {**manifest, "configured_connectors": [{**CONNECTOR, "live_values": False}]}
        asyncio.run(service.register_gateway(off))
        asyncio.run(service._drop_live_values({"manifest": manifest}, off))
        assert values() is None
    finally:
        for aas in (device_aas, gateway_aas):
            asyncio.run(basyx_client.delete_shell_with_submodels(aas))
