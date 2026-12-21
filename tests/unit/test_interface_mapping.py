"""Protocol Interface Mapping Configuration: gateway runtime, submodel, import, ingestor lineage."""

import json

import pytest
from basyx.aas.adapter import json as aas_json
from pydantic import ValidationError

from connectors.config_model import parse_connector
from connectors.connector_class import Connector
from connectors.connector_components import units
from connectors.connector_components.mapping import MappingEngine, TransformError, compile_transform
from ingestor import main as ingestor
from ingestor.aid_parser import parse_aid
from ingestor.mapping_parser import parse_pimc
from orchestrator.aas.bindings import BindingError
from orchestrator.aas.interface_mapping import AIMC, PIMC, identity_mappings, mappings_from_pimc
from orchestrator.registration_service import RegistrationService

MQTT = {"broker_host": "gw", "broker_port": 1883, "uns_prefix": "uns/aau/lab",
        "public_broker_url": "mqtt://10.0.0.1:1883"}

LUA_SUM = """
function aimc_main(sources)
  return { load = (sources["left"] + sources["right"]) / 2 }
end
"""

# A screwing cell: raw S7 counts are scaled to Nm, a Fahrenheit sensor is converted
# to Celsius, one source fans out to two sinks, and two motor loads are averaged in Lua.
CELL = {
    "device_key": "cell", "protocol": "s7", "interval": 0.5,
    "connection": {"host": "10.0.0.5", "rack": 0, "slot": 1},
    "datapoints": [
        {"name": "torque_raw", "datatype": "int", "unit": "", "local_topic": "devices/cell/torque_raw",
         "address": {"area": "DB", "db_number": 1, "start": 0}},
        {"name": "oil_temp", "datatype": "real", "unit": "°F", "local_topic": "devices/cell/oil_temp",
         "address": {"area": "DB", "db_number": 1, "start": 2}},
        {"name": "load_left", "datatype": "real", "unit": "%", "local_topic": "devices/cell/load_left",
         "address": {"area": "DB", "db_number": 1, "start": 6}},
        {"name": "load_right", "datatype": "real", "unit": "%", "local_topic": "devices/cell/load_right",
         "address": {"area": "DB", "db_number": 1, "start": 10}},
    ],
    "mappings": [
        {"id": "torque", "sources": {"torque": "torque_raw"},
         "sinks": [{"sink_id": "torque", "name": "torque", "local_topic": "devices/cell/torque", "unit": "Nm",
                    "transform": {"scale": 0.01, "round": 2, "deadband": 0.05}}]},
        {"id": "oil_temp", "sources": {"oil_temp": "oil_temp"},
         "sinks": [{"sink_id": "oil_temp", "name": "oil_temp_c", "local_topic": "devices/cell/oil_temp_c",
                    "unit": "°C", "transform": {"source_unit": "°F", "sink_unit": "°C", "round": 1}}]},
        {"id": "oil_hot", "sources": {"oil_temp": "oil_temp"},
         "sinks": [{"sink_id": "oil_temp", "name": "oil_temp_raw", "local_topic": "devices/cell/oil_temp_raw",
                    "payload": "value"}]},
        {"id": "load", "sources": {"left": "load_left", "right": "load_right"}, "transformation": LUA_SUM,
         "sinks": [{"sink_id": "load", "name": "motor_load", "local_topic": "devices/cell/motor_load",
                    "unit": "%", "transform": {"cast": "integer"}}]},
    ],
}


def to_json(sm):
    return json.loads(json.dumps(sm, cls=aas_json.AASToJsonEncoder))


def device_submodels(connector):
    submodels, shell = RegistrationService()._build_device("GW1", connector, MQTT)
    return {s.id_short: to_json(s) for s in submodels}, shell


def child(e, id_short):
    return next((c for c in e.get("value") or e.get("submodelElements") or [] if c.get("idShort") == id_short), None)


def prop(e, id_short):
    c = child(e, id_short)
    return c.get("value") if c else None


def sem(e):
    return ((e.get("semanticId") or {}).get("keys") or [{}])[0].get("value")


def resolve(submodel, keys):
    assert keys[0]["type"] == "Submodel" and keys[0]["value"] == submodel["id"]
    node = submodel
    for k in keys[1:]:
        node = child(node, k["value"])
        assert node is not None, k
    return node


# --- units and transforms ---------------------------------------------------------

@pytest.mark.parametrize("src,dst,value,expected", [
    ("°F", "°C", 212.0, 100.0), ("K", "°C", 273.15, 0.0), ("bar", "kPa", 2.5, 250.0),
    ("kWh", "MJ", 1.0, 3.6), ("rpm", "Hz", 120.0, 2.0), ("mm", "in", 25.4, 1.0), ("%", "1", 50.0, 0.5),
])
def test_unit_conversion(src, dst, value, expected):
    f, o = units.converter(src, dst)
    assert value * f + o == pytest.approx(expected)


def test_unit_conversion_rejects_unknown_and_mismatched_units():
    with pytest.raises(ValueError, match="unknown unit"):
        units.converter("furlong", "m")
    with pytest.raises(ValueError, match="cannot convert"):
        units.converter("bar", "°C")


def test_transform_order_scale_offset_units_round_cast():
    # 4-20 mA style: raw 0..27648 counts -> 0..100 °F -> °C, rounded, as number
    t = compile_transform({"scale": 100 / 27648, "offset": 0, "source_unit": "°F", "sink_unit": "°C",
                           "round": 1, "cast": "number"})
    assert t(27648) == pytest.approx(37.8)
    assert compile_transform({"cast": "integer"})(41.6) == 42
    assert compile_transform({"cast": "boolean"})("on") is True
    assert compile_transform({"cast": "string"})(3) == "3"
    assert compile_transform(None)("anything") == "anything"
    with pytest.raises(TransformError):
        compile_transform({"source_unit": "°F"})
    with pytest.raises(TransformError):
        compile_transform({"scale": 2})("text")


# --- gateway: connector model and engine -------------------------------------------

def test_connector_with_mappings_validates():
    c = parse_connector(CELL)
    assert [m.id for m in c.mappings] == ["torque", "oil_temp", "oil_hot", "load"]


@pytest.mark.parametrize("change,reason", [
    (lambda c: c["mappings"][0].update(sources={"torque": "nope"}), "unknown source datapoints"),
    (lambda c: c["mappings"][0]["sinks"][0].update(sink_id="other"), "no source with the same id"),
    (lambda c: c["mappings"][2]["sinks"][0].update(local_topic="devices/cell/torque"), "used twice"),
    (lambda c: c["mappings"][1]["sinks"][0]["transform"].update(sink_unit="bar"), "cannot convert"),
    (lambda c: c["mappings"][3].update(transformation="function aimc_main(s) return {"), "does not load"),
    (lambda c: c["mappings"][3].update(transformation="x = 1"), "must define function aimc_main"),
    (lambda c: c["mappings"][0]["sinks"][0]["transform"].update(gain=2), "Extra inputs"),
])
def test_connector_rejects_bad_mappings(change, reason):
    cfg = json.loads(json.dumps(CELL))
    change(cfg)
    with pytest.raises(ValidationError, match=reason):
        parse_connector(cfg)


def engine():
    return MappingEngine([m.model_dump() for m in parse_connector(CELL).mappings])


def test_engine_scales_converts_and_fans_out():
    e = engine()
    assert e.on_value("torque_raw", 1234, 10.0) == [("devices/cell/torque", {"value": 12.34, "ts": 10.0})]
    out = dict(e.on_value("oil_temp", 212.0, 11.0))
    assert out == {"devices/cell/oil_temp_c": {"value": 100.0, "ts": 11.0},
                   "devices/cell/oil_temp_raw": 212.0}  # payload "value": bare JSON value


def test_engine_deadband_and_report_by_exception():
    e = engine()
    assert e.on_value("torque_raw", 1000, 1.0)            # 10.00 Nm
    assert e.on_value("torque_raw", 1004, 2.0) == []      # 10.04: inside the 0.05 deadband
    assert e.on_value("torque_raw", 1010, 3.0)            # 10.10: outside
    assert dict(e.on_value("oil_temp", 50.0, 4.0))
    assert e.on_value("oil_temp", 50.0, 5.0) == []        # unchanged
    e.forget("devices/cell/oil_temp_c")                   # a dropped publication is re-sent
    assert [t for t, _ in e.on_value("oil_temp", 50.0, 6.0)] == ["devices/cell/oil_temp_c"]


def test_engine_lua_waits_for_all_sources_then_combines_them():
    e = engine()
    assert e.on_value("load_left", 40.0, 1.0) == []      # right not read yet
    assert e.on_value("load_right", 45.0, 2.0) == [("devices/cell/motor_load", {"value": 42, "ts": 2.0})]
    assert e.on_value("load_left", 50.0, 3.0) == [("devices/cell/motor_load", {"value": 48, "ts": 3.0})]


def test_lua_has_no_access_to_files_or_processes():
    cfg = json.loads(json.dumps(CELL))
    cfg["mappings"][3]["transformation"] = (
        "function aimc_main(s) os.execute('touch /tmp/pwned') return {load = 1} end")
    e = MappingEngine([m.model_dump() for m in parse_connector(cfg).mappings])
    e.on_value("load_left", 1.0, 1.0)
    assert e.on_value("load_right", 1.0, 1.0) == []      # os is nil: the script errors, nothing is published


def test_connector_publishes_mapped_values(monkeypatch):
    conn = Connector(parse_connector(CELL))
    sent = []
    monkeypatch.setattr(conn, "_send", lambda topic, payload: sent.append((topic, payload)) or True)
    conn._publish({"name": "torque_raw", "local_topic": "devices/cell/torque_raw"}, 500)
    assert [t for t, _ in sent] == ["devices/cell/torque"] and sent[0][1]["value"] == 5.0


def test_connector_without_mappings_publishes_as_read(monkeypatch):
    cfg = {k: v for k, v in CELL.items() if k != "mappings"}
    conn = Connector(parse_connector(cfg))
    sent = []
    monkeypatch.setattr(conn, "_send", lambda topic, payload: sent.append((topic, payload)) or True)
    conn._publish({"name": "torque_raw", "local_topic": "devices/cell/torque_raw"}, 500)
    conn._publish({"name": "torque_raw", "local_topic": "devices/cell/torque_raw"}, 500)
    assert len(sent) == 1 and sent[0][0] == "devices/cell/torque_raw" and sent[0][1]["value"] == 500


# --- orchestrator: the submodel -------------------------------------------------------

def test_device_aas_has_a_mapping_submodel_that_follows_aimc_2():
    sms, shell = device_submodels(CELL)
    pimc = sms["ProtocolInterfaceMappingConfiguration"]
    assert sem(pimc) == PIMC + "Submodel"
    assert pimc["supplementalSemanticIds"][0]["keys"][0]["value"] == AIMC + "Submodel"
    assert pimc["id"] in {k["value"] for r in to_json(shell)["submodels"] for k in r["keys"]}
    (configs,) = pimc["submodelElements"]
    assert configs["modelType"] == "SubmodelElementList" and len(configs["value"]) == 4
    for c in configs["value"]:
        assert "idShort" not in c and sem(c) == AIMC + "MappingConfiguration"  # AASd-120
        for s in child(c, "Sources")["value"] + child(c, "Sinks")["value"]:
            assert "idShort" not in s
    lua = configs["value"][3]
    blob = child(lua, "Transformation")
    assert blob["contentType"] == "text/plain" and sem(blob) == AIMC + "MappingConfiguration/Transformation"
    assert prop(lua, "DefaultPollingInterval") == "0.5"
    torque_sink = child(configs["value"][0], "Sinks")["value"][0]
    tr = child(torque_sink, "ValueTransform")
    assert {e["idShort"]: e["value"] for e in tr["value"]} == {"Scale": "0.01", "Round": "2", "Deadband": "0.05"}
    assert prop(torque_sink, "PayloadFormat") == "value-ts"


def test_mapping_references_resolve_into_the_aid():
    sms, _ = device_submodels(CELL)
    aid, pimc = sms["AssetInterfacesDescription"], sms["ProtocolInterfaceMappingConfiguration"]
    configs = pimc["submodelElements"][0]["value"]
    for c in configs:
        assert resolve(aid, child(c, "SourceInterface")["value"]["keys"])["idShort"] == "InterfaceS7"
        assert resolve(aid, child(c, "SinkInterface")["value"]["keys"])["idShort"] == "InterfaceMQTT"
        assert child(c, "Executor")["value"]["keys"][0]["type"] == "AssetAdministrationShell"
        for s in child(c, "Sources")["value"]:
            assert prop(resolve(aid, child(s, "Source")["value"]["keys"]), "key") in {
                dp["name"] for dp in CELL["datapoints"]}
    sink_keys = [prop(resolve(aid, child(s, "Sink")["value"]["keys"]), "key")
                 for c in configs for s in child(c, "Sinks")["value"]]
    assert sink_keys == ["torque", "oil_temp_c", "oil_temp_raw", "motor_load"]


def test_aid_mqtt_interface_and_ingestion_describe_the_sinks():
    sms, _ = device_submodels(CELL)
    rows = {r["datapoint"]: r for r in parse_aid(sms["AssetInterfacesDescription"])}
    assert set(rows) == {"torque", "oil_temp_c", "oil_temp_raw", "motor_load"}
    assert rows["torque"] == {"device": "GW1_cell", "datapoint": "torque", "datatype": "number", "unit": "Nm",
                              "uns_topic": "uns/aau/lab/devices/cell/torque"}
    assert rows["oil_temp_c"]["unit"] == "°C"
    assert rows["oil_temp_raw"]["unit"] == "°F" and rows["oil_temp_raw"]["datatype"] == "number"
    assert rows["motor_load"]["datatype"] == "integer"
    # The source interface still lists what is read, with the raw addresses.
    source = child(sms["AssetInterfacesDescription"], "InterfaceS7")
    props = child(child(source, "InteractionMetadata"), "properties")["value"]
    assert [p["idShort"] for p in props] == ["torque_raw", "oil_temp", "load_left", "load_right"]
    # The history links point at what is stored.
    segments = child(sms["TimeSeries"], "Segments")["value"]
    assert len(segments) == 4


def test_identity_mapping_when_the_connector_has_none():
    cfg = {k: v for k, v in CELL.items() if k != "mappings"}
    sms, _ = device_submodels(cfg)
    configs = sms["ProtocolInterfaceMappingConfiguration"]["submodelElements"][0]["value"]
    assert len(configs) == 4
    for c, dp in zip(configs, cfg["datapoints"]):
        (source,), (sink,) = child(c, "Sources")["value"], child(c, "Sinks")["value"]
        assert prop(source, "SourceId") == prop(sink, "SinkId") == dp["name"]
        assert child(sink, "ValueTransform") is None
    assert identity_mappings(cfg["datapoints"])[0]["sinks"][0]["local_topic"] == "devices/cell/torque_raw"


# --- import: PIMC + AID -> connector ---------------------------------------------------

def test_round_trip_pimc_to_connector():
    sms, _ = device_submodels(CELL)
    c = mappings_from_pimc(sms["ProtocolInterfaceMappingConfiguration"], sms["AssetInterfacesDescription"], "cell")
    parse_connector({**c, "device_key": "cell"})  # the gateway accepts it
    assert c["protocol"] == "s7" and c["interval"] == 0.5
    assert [dp["name"] for dp in c["datapoints"]] == ["torque_raw", "oil_temp", "load_left", "load_right"]
    assert c["datapoints"][0]["address"].items() >= CELL["datapoints"][0]["address"].items()
    got = [(m["sources"], [(s["sink_id"], s["name"], s["local_topic"], s["payload"], s.get("transform"))
                           for s in m["sinks"]], m.get("transformation")) for m in c["mappings"]]
    want = [(m["sources"], [(s["sink_id"], s["name"], s["local_topic"], s.get("payload", "value-ts"),
                             s.get("transform")) for s in m["sinks"]], m.get("transformation"))
            for m in CELL["mappings"]]
    assert got == want


def test_only_mapped_properties_are_read():
    sms, _ = device_submodels(CELL)
    pimc = sms["ProtocolInterfaceMappingConfiguration"]
    pimc["submodelElements"][0]["value"] = pimc["submodelElements"][0]["value"][:1]  # torque only
    c = mappings_from_pimc(pimc, sms["AssetInterfacesDescription"], "cell2")
    assert [dp["name"] for dp in c["datapoints"]] == ["torque_raw"]
    assert c["mappings"][0]["sinks"][0]["local_topic"] == "devices/cell2/torque"


def aimc_only(aid_id, prop_id_short, sink_target):
    """A plain AIMC 2.0 document, as the IDTA template has it (no PIMC elements)."""
    def ref(keys):
        return {"type": "ModelReference", "keys": [{"type": t, "value": v} for t, v in keys]}
    smc = "SubmodelElementCollection"
    return {
        "idShort": "AssetInterfacesMappingConfiguration", "modelType": "Submodel", "id": "urn:x:aimc",
        "semanticId": {"type": "ExternalReference",
                       "keys": [{"type": "GlobalReference", "value": AIMC + "Submodel"}]},
        "submodelElements": [{"idShort": "MappingConfigurations", "modelType": "SubmodelElementList", "value": [{
            "modelType": "SubmodelElementCollection", "value": [
                {"idShort": "DefaultPollingInterval", "modelType": "Property", "valueType": "xs:double",
                 "value": "0.25"},
                {"idShort": "Sources", "modelType": "SubmodelElementList", "value": [{
                    "modelType": "SubmodelElementCollection", "value": [
                        {"idShort": "Source", "modelType": "ReferenceElement", "value": ref(
                            [("Submodel", aid_id), (smc, "InterfaceS7"), (smc, "InteractionMetadata"),
                             (smc, "properties"), (smc, prop_id_short)])},
                        {"idShort": "SourceId", "modelType": "Property", "valueType": "xs:string", "value": "t"}]}]},
                {"idShort": "Sinks", "modelType": "SubmodelElementList", "value": [{
                    "modelType": "SubmodelElementCollection", "value": [
                        {"idShort": "Sink", "modelType": "ReferenceElement", "value": ref(sink_target)},
                        {"idShort": "SinkId", "modelType": "Property", "valueType": "xs:string", "value": "t"}]}]},
            ]}]}],
    }


def test_plain_aimc_2_document_is_accepted():
    sms, _ = device_submodels({k: v for k, v in CELL.items() if k != "mappings"})
    aid = sms["AssetInterfacesDescription"]
    doc = aimc_only(aid["id"], "oil_temp", [("Submodel", "urn:other:sm"), ("SubmodelElementCollection", "OilTemp")])
    c = mappings_from_pimc(doc, aid, "cell")
    assert c["interval"] == 0.25 and [dp["name"] for dp in c["datapoints"]] == ["oil_temp"]
    (m,) = c["mappings"]
    assert m["sources"] == {"t": "oil_temp"} and m["sinks"][0]["name"] == "OilTemp"
    assert m["sinks"][0]["local_topic"] == "devices/cell/OilTemp"


def test_import_errors_are_readable():
    sms, _ = device_submodels(CELL)
    aid = sms["AssetInterfacesDescription"]
    with pytest.raises(BindingError, match="not to the given AID"):
        mappings_from_pimc(aimc_only("urn:another:aid", "oil_temp", [("Submodel", "x")]), aid, "cell")
    with pytest.raises(BindingError, match="is not a property"):
        mappings_from_pimc(aimc_only(aid["id"], "missing", [("Submodel", "x")]), aid, "cell")
    with pytest.raises(BindingError, match="not a ProtocolInterfaceMappingConfiguration"):
        mappings_from_pimc({"idShort": "Nameplate"}, aid, "cell")


def test_provision_from_aid_with_mapping(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from orchestrator import api

    sent = []

    async def fake_provision(rec, device_config):
        sent.append(device_config)
        return {"ok": True}

    monkeypatch.setattr(api.registry, "get", lambda gid: {"ip": "10.0.0.2", "port": 8000} if gid == "gw" else None)
    monkeypatch.setattr(api.registration_service, "provision_device", fake_provision)
    app = FastAPI()
    app.include_router(api.router)
    client = TestClient(app)
    sms, _ = device_submodels(CELL)
    body = {"gateway_id": "gw", "device_id": "cell", "aid": sms["AssetInterfacesDescription"],
            "mapping": sms["ProtocolInterfaceMappingConfiguration"]}
    r = client.post("/api/provision/from-aid", json=body)
    assert r.status_code == 200
    (cfg,) = sent
    assert len(cfg["mappings"]) == 4 and cfg["mappings"][3]["transformation"].strip().startswith("function")
    r = client.post("/api/provision/from-aid", json={**body, "mapping": {"idShort": "Nameplate"}})
    assert r.status_code == 422


# --- ingestor: lineage -----------------------------------------------------------------

def test_ingestor_reads_lineage_from_the_mapping():
    sms, _ = device_submodels(CELL)
    rows = {r["sink"]: r for r in parse_pimc(sms["ProtocolInterfaceMappingConfiguration"])}
    assert rows["torque"] == {"device": "GW1_cell", "sink": "torque", "sources": ["InterfaceS7/torque_raw"],
                              "transform": {"Scale": 0.01, "Round": 2, "Deadband": 0.05}, "lua": False,
                              "payload": "value-ts"}
    assert rows["motor_load"]["sources"] == ["InterfaceS7/load_left", "InterfaceS7/load_right"]
    assert rows["motor_load"]["lua"] is True
    assert rows["oil_temp_c"]["transform"] == {"SourceUnit": "°F", "SinkUnit": "°C", "Round": 1}
    assert parse_pimc(sms["AssetInterfacesDescription"]) == []


class FakeTimescale:
    def __init__(self):
        self.topics, self.lineage = {}, {}

    def upsert_topic(self, t):
        self.topics[t["topic"]] = {"device": t["device"], "datapoint": t["datapoint"]}

    def remove_device_topics(self, device, keep=None):
        return 0

    def device_topics(self, device):
        return {m["datapoint"]: t for t, m in self.topics.items() if m["device"] == device}

    def set_lineage(self, topic, lineage):
        self.lineage[topic] = lineage


@pytest.mark.parametrize("order", [("aid", "pimc"), ("pimc", "aid")])
def test_ingestor_applies_lineage_in_either_event_order(monkeypatch, order):
    fake = FakeTimescale()
    monkeypatch.setattr(ingestor, "ts", fake)
    monkeypatch.setattr(ingestor.config, "AUTO_MAPPING_ENABLED", True)
    monkeypatch.setattr(ingestor, "_signatures", {})
    monkeypatch.setattr(ingestor, "_lineage", {})
    sms, _ = device_submodels(CELL)
    events = {"aid": sms["AssetInterfacesDescription"], "pimc": sms["ProtocolInterfaceMappingConfiguration"]}
    for name in order:
        ingestor.apply_aid(events[name])
    assert set(fake.lineage) == {f"uns/aau/lab/devices/cell/{n}"
                                 for n in ("torque", "oil_temp_c", "oil_temp_raw", "motor_load")}
    assert fake.lineage["uns/aau/lab/devices/cell/torque"]["sources"] == ["InterfaceS7/torque_raw"]


# --- dashboard: what the mapping editor sends is what the gateway runs -------------------

def test_dashboard_mappings_validate_and_run_on_the_gateway(tmp_path):
    import os
    import shutil
    import subprocess
    from pathlib import Path

    web = Path(__file__).resolve().parents[2] / "web"
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    run = subprocess.run([node, "--test", "--experimental-strip-types", "tests/mapping.test.ts"], cwd=web,
                         env={**os.environ, "MAPPING_FIXTURE": str(tmp_path / "m.json")}, capture_output=True, text=True, timeout=60)
    if "strip-types" in run.stderr and "bad option" in run.stderr:
        pytest.skip("node too old for --experimental-strip-types")
    assert run.returncode == 0, run.stdout + run.stderr
    mappings = json.loads((tmp_path / "m.json").read_text(encoding="utf-8"))
    cfg = json.loads(json.dumps(CELL))
    cfg["datapoints"][2]["name"] = "load-left"
    cfg["mappings"] = mappings
    e = MappingEngine([m.model_dump() for m in parse_connector(cfg).mappings])
    assert e.on_value("torque_raw", 1234, 1.0) == [("devices/cell/torque", {"value": 12.34, "ts": 1.0})]
    assert dict(e.on_value("oil_temp", 212.0, 2.0)) == {"devices/cell/oil_temp_c": {"value": 100.0, "ts": 2.0},
                                                         "devices/cell/oil_raw": 212.0}
    e.on_value("load-left", 40.0, 3.0)
    # load_right is still published as read, and the computed value joins it.
    assert e.on_value("load_right", 45.0, 4.0) == [("devices/cell/load_right", {"value": 45.0, "ts": 4.0}),
                                                   ("devices/cell/motor_load", {"value": 42, "ts": 4.0})]
