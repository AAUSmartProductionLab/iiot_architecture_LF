"""Live values in the AAS: OperationalData, the AIMC that fills it, and the ingestor that runs it."""

import base64
import json

import httpx
import pytest
from basyx.aas.adapter import json as aas_json

from ingestor.aimc import AIMC, LiveValues, parse_aimc, xs_value
from orchestrator.registration_service import RegistrationService

MQTT = {"broker_host": "gw", "broker_port": 1883, "uns_prefix": "uns/lab", "public_broker_url": "mqtt://10.0.0.1:1883"}


def connector(live=True):
    def dp(name, datatype, start):
        return {"name": name, "datatype": datatype, "unit": "", "local_topic": f"devices/cell/{name}",
                "address": {"area": "DB", "db_number": 1, "start": start}}
    return {"device_key": "cell", "protocol": "s7", "connection": {"host": "10.0.0.5"}, "live_values": live,
            "datapoints": [dp("oil temp", "real", 0), dp("count", "dint", 4), dp("ok", "bool", 8)]}


def submodels(c):
    built, shell = RegistrationService()._build_device("GW1", c, MQTT)
    return {s.id_short: json.loads(json.dumps(s, cls=aas_json.AASToJsonEncoder)) for s in built}, shell


class Server:
    """Stands in for the AAS server and records what is written."""

    def __init__(self):
        self.writes, self.status = [], 204
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        if self.status is None:
            raise httpx.ConnectError("down")
        _, _, enc, _, path, _ = request.url.path.split("/")
        self.writes.append((base64.urlsafe_b64decode(enc).decode(), path, json.loads(request.content)))
        return httpx.Response(self.status)


@pytest.fixture
def running():
    sms, _ = submodels(connector())
    live = LiveValues("http://aas", 0)
    live.configure(sms["AssetInterfacesMappingConfiguration"])
    device = parse_aimc(sms["AssetInterfacesMappingConfiguration"])[0]["sources"]["oil temp"][0]
    return live, Server(), device, sms["OperationalData"]["id"]


def test_live_values_are_opt_in():
    sms, shell = submodels(connector(live=False))
    assert "OperationalData" not in sms and "AssetInterfacesMappingConfiguration" not in sms
    sms, with_live = submodels(connector())
    assert len(with_live.submodel) == len(shell.submodel) + 2
    types = {p["idShort"]: p["valueType"] for p in sms["OperationalData"]["submodelElements"]}
    assert types == {"oil_temp": "xs:double", "count": "xs:long", "ok": "xs:boolean"}


def test_aimc_references_resolve():
    sms, _ = submodels(connector())
    aimc = sms["AssetInterfacesMappingConfiguration"]
    assert aimc["semanticId"]["keys"][0]["value"] == AIMC
    by_id = {s["id"]: s for s in sms.values()}
    for configuration in aimc["submodelElements"][0]["value"]:
        for entry_list in configuration["value"]:
            reference = entry_list["value"][0]["value"][0]["value"]
            node = by_id[reference["keys"][0]["value"]]
            for key in reference["keys"][1:]:
                node = next(e for e in node.get("submodelElements") or node["value"] if e["idShort"] == key["value"])
                assert node["modelType"] == key["type"]


def test_values_are_written_and_coalesced(running):
    live, server, device, sink = running
    live.on_message(device, "oil_temp", {"value": 20.0, "ts": 1})
    live.on_message(device, "oil_temp", {"value": 21.5, "ts": 2})
    live.on_message(device, "ok", {"value": True, "ts": 2})
    live.on_message("other", "ok", {"value": False, "ts": 2})
    assert live.flush(server.client) == 2
    assert server.writes == [(sink, "oil_temp", "21.5"), (sink, "ok", "true")]
    assert live.flush(server.client) == 0


def test_an_unreachable_server_keeps_the_newest_values(running):
    live, server, device, sink = running
    server.status = None
    live.on_message(device, "count", {"value": 1, "ts": 1})
    live.on_message(device, "ok", {"value": True, "ts": 1})
    assert live.flush(server.client) == 0
    live.on_message(device, "count", {"value": 2, "ts": 2})
    server.status = 204
    assert live.flush(server.client) == 2
    assert sorted(server.writes) == [(sink, "count", "2"), (sink, "ok", "true")]


def test_a_rejected_value_does_not_block_and_replacement_restores(running):
    live, server, device, sink = running
    server.status = 500
    live.on_message(device, "count", {"value": 1, "ts": 1})
    live.flush(server.client)
    assert live.flush(server.client) == 0 and len(server.writes) == 1  # not retried
    server.status = 204
    live.restore(sink)  # the submodel was registered again without values
    assert live.flush(server.client) == 1 and server.writes[-1] == (sink, "count", "1")
    live.remove(sink)
    live.restore(sink)
    assert live.flush(server.client) == 0


def test_removing_the_aimc_stops_writing(running):
    live, server, device, _ = running
    sms, _ = submodels(connector())
    live.remove(sms["AssetInterfacesMappingConfiguration"]["id"])
    live.on_message(device, "count", {"value": 1, "ts": 1})
    assert live.flush(server.client) == 0


def test_lua_transformation_with_two_sources():
    aid, sink = "https://x/ids/sm/cell/AssetInterfacesDescription", "urn:sink"

    def entry(kind, name, keys):
        return {"idShort": None, "value": [
            {"idShort": kind, "value": {"keys": [{"value": k} for k in keys]}}, {"idShort": f"{kind}Id", "value": name}]}
    path = ["InterfaceMQTT", "InteractionMetadata", "properties"]
    script = "function aimc_main(s) return { p = s.u * s.i } end"
    submodel = {"id": "urn:aimc", "semanticId": {"keys": [{"value": AIMC}]}, "submodelElements": [
        {"idShort": "MappingConfigurations", "value": [{"value": [
            {"idShort": "Sources", "value": [entry("Source", "u", [aid, *path, "u"]), entry("Source", "i", [aid, *path, "i"])]},
            {"idShort": "Sinks", "value": [entry("Sink", "p", [sink, "Data", "0", "power"])]},
            {"idShort": "Transformation", "value": base64.b64encode(script.encode()).decode()}]}]}]}
    device = parse_aimc(submodel)[0]["sources"]["u"][0]
    live, server = LiveValues("http://aas", 0), Server()
    live.configure(submodel)
    live.on_message(device, "u", 230)  # a bare JSON value
    assert live.flush(server.client) == 0  # waits for the second source
    live.on_message(device, "i", {"value": 2, "ts": 1})
    assert live.flush(server.client) == 1 and server.writes[0] == (sink, "Data[0].power", "460")


def test_value_forms():
    assert [xs_value(v) for v in (True, 3.0, 3.25, 7, "a")] == ["true", "3", "3.25", "7", "a"]
