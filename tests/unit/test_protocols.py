"""ADS, HTTP and MQTT sources: connector model, AID round trip, checks, value decoding and mapping steps."""

import json
import struct

import pytest
from basyx.aas.adapter import json as aas_json
from pydantic import ValidationError

from connectors.config_model import parse_connector
from connectors.connector_components.decoding import ads_decode, json_cast, json_select, parse_pointer
from connectors.connector_components.mapping import MappingEngine, TransformError, compile_transform
from orchestrator.aas.aid_import import check_aid, connector_from_aid
from orchestrator.aas.bindings import BindingError
from orchestrator.aas.interface_mapping import mappings_from_pimc
from orchestrator.aas.td_export import aid_to_tds
from orchestrator.aas.td_import import aid_from_td
from orchestrator.registration_service import RegistrationService

MQTT = {"broker_host": "gw", "broker_port": 1883, "uns_prefix": "uns/lab", "public_broker_url": "mqtt://10.0.0.1:1883"}
ECLASS = "0173-1#02-BAA120#008"


def dp(name, datatype, address, **extra):
    return {"name": name, "datatype": datatype, "unit": "", "local_topic": f"devices/m1/{name}", "address": address, **extra}


CONNECTORS = {
    "ads": {
        "protocol": "ads",
        "connection": {"host": "10.0.0.9", "ams_net_id": "5.1.2.3.1.1", "ams_port": 852},
        "datapoints": [dp("force", "real", {"symbol": "MAIN.fbPress.force"}, semantic_id=ECLASS),
                       dp("count", "udint", {"index_group": 0x4020, "index_offset": 4}),
                       dp("state", "string", {"symbol": "MAIN.state", "length": 20})],
    },
    "http": {
        "protocol": "http", "connection": {"base_url": "http://10.0.0.9:8080"},
        "datapoints": [dp("power", "float64", {"path": "api/status", "value_path": "/meters/0/power"}),
                       dp("relay", "bool", {"path": "api/status", "value_path": "/relay~1main/on"}),
                       dp("raw", "float64", {"path": "api/temperature?unit=C", "value_path": ""})],
    },
    "mqtt": {
        "protocol": "mqtt", "connection": {"host": "10.0.0.9", "port": 1884},
        "datapoints": [dp("temperature", "float64", {"topic": "sensors/7/state", "value_path": "/temp/value", "qos": 1}),
                       dp("humidity", "float64", {"topic": "sensors/7/humidity", "value_path": ""})],
    },
}


def device(protocol, **extra):
    return {"device_key": "m1", "interval": 0.5, **json.loads(json.dumps(CONNECTORS[protocol])), **extra}


def submodels(connector):
    built, _ = RegistrationService()._build_device("GW1", connector, MQTT)
    return {s.id_short: json.loads(json.dumps(s, cls=aas_json.AASToJsonEncoder)) for s in built}


def without_defaults(connector):
    """Validated form, so that defaults an import fills in do not count as differences."""
    c = parse_connector({"device_key": "m1", **connector}).model_dump(exclude={"device_key", "device_id", "interval"})
    return c["protocol"], c["connection"], {d["name"]: (d["address"], d["semantic_id"]) for d in c["datapoints"]}


@pytest.mark.parametrize("protocol", CONNECTORS)
def test_aid_round_trip(protocol):
    connector = device(protocol)
    aid = submodels(connector)["AssetInterfacesDescription"]
    imported = connector_from_aid(aid, "m1")
    assert without_defaults(imported) == without_defaults(connector)
    report = check_aid(aid)
    assert report["usable"] and all(i["issues"] == [] for i in report["interfaces"])


@pytest.mark.parametrize("protocol", CONNECTORS)
def test_thing_description_round_trip(protocol):
    connector = device(protocol)
    aid = submodels(connector)["AssetInterfacesDescription"]
    tds = aid_to_tds(aid, "urn:m1")
    td = next(t for name, t in tds.items() if name != "InterfaceMQTT")
    imported = connector_from_aid(aid_from_td(td), "m1")
    assert without_defaults(imported) == without_defaults(connector)


@pytest.mark.parametrize("protocol", CONNECTORS)
def test_mapping_round_trip(protocol):
    source = CONNECTORS[protocol]["datapoints"][0]["name"]
    transform = {"scale": 2.0, "min": 0.0, "max": 100.0, "out_of_range": "clamp", "window": 5.0, "aggregate": "mean",
                 "heartbeat": 60.0}
    mappings = [{"id": "a", "sources": {"a": source}, "sinks": [
        {"sink_id": "a", "name": "out", "local_topic": "devices/m1/out", "unit": "N", "semantic_id": ECLASS,
         "transform": transform}]}]
    sms = submodels(device(protocol, mappings=mappings))
    back = mappings_from_pimc(sms["ProtocolInterfaceMappingConfiguration"], sms["AssetInterfacesDescription"], "m1")
    sink = parse_connector({"device_key": "m1", **back}).mappings[0].sinks[0]
    assert sink.transform.model_dump(exclude_none=True) == transform
    assert sink.semantic_id == ECLASS and list(back["mappings"][0]["sources"].values()) == [source]


def test_value_map_round_trip_and_enum_in_the_aid():
    mappings = [{"id": "s", "sources": {"s": "count"}, "sinks": [
        {"sink_id": "s", "name": "mode", "local_topic": "devices/m1/mode",
         "transform": {"value_map": {"0": "idle", "1": "running", "*": "unknown"}}}]}]
    sms = submodels(device("ads", mappings=mappings))
    back = mappings_from_pimc(sms["ProtocolInterfaceMappingConfiguration"], sms["AssetInterfacesDescription"], "m1")
    assert back["mappings"][0]["sinks"][0]["transform"]["value_map"] == {"0": "idle", "1": "running", "*": "unknown"}
    td = aid_to_tds(sms["AssetInterfacesDescription"], "urn:m1")["InterfaceMQTT"]
    assert set(td["properties"]["mode"]["properties"]["value"]["enum"]) == {"idle", "running", "unknown"}


def test_w3c_style_thing_description_with_absolute_forms():
    td = {
        "@context": ["https://www.w3.org/2022/wot/td/v1.1", {"ads": "https://www.w3.org/2026/wot/ads"}],
        "title": "Press", "security": ["none"], "securityDefinitions": {"none": {"scheme": "nosec"}},
        "properties": {"force": {"type": "number", "forms": [
            {"href": "ads://10.0.0.9/MAIN.force", "op": "readproperty", "ads:type": "ads:REAL"}]}},
    }
    connector = connector_from_aid(aid_from_td(td), "press")
    assert connector["protocol"] == "ads" and connector["connection"]["host"] == "10.0.0.9"
    assert connector["datapoints"][0]["address"]["symbol"] == "MAIN.force"
    assert connector["datapoints"][0]["datatype"].lower() == "real"


def test_security_is_reported_and_refused():
    td = {"base": "http://10.0.0.9/", "security": "basic_sc", "securityDefinitions": {"basic_sc": {"scheme": "basic"}},
          "properties": {"t": {"type": "number", "forms": [{"href": "t"}]}}}
    aid = aid_from_td(td)
    assert not check_aid(aid)["usable"]
    with pytest.raises(BindingError, match="basic"):
        connector_from_aid(aid, "x")


@pytest.mark.parametrize("protocol,change,reason", [
    ("ads", lambda c: c["datapoints"][0].update(address={}), "symbol"),
    ("ads", lambda c: c["connection"].update(ams_net_id="1.2.3"), "ams_net_id"),
    ("http", lambda c: c["connection"].update(base_url="ftp://x"), "base_url"),
    ("http", lambda c: c["datapoints"][0]["address"].update(value_path="power"), "value_path"),
    ("mqtt", lambda c: c["datapoints"][0]["address"].update(topic="sensors/#"), "topic"),
    ("mqtt", lambda c: c["datapoints"][0].update(local_topic="sensors/7/state"), "also published"),
])
def test_invalid_connectors_are_refused(protocol, change, reason):
    connector = device(protocol)
    change(connector)
    with pytest.raises(ValidationError, match=reason):
        parse_connector(connector)


def test_payload_decoding():
    assert parse_pointer("/a~1b/0/~0c") == ["a/b", "0", "~c"]
    assert json_select({"a": [{"v": 3}]}, ["a", "0", "v"]) == 3
    with pytest.raises((LookupError, ValueError, TypeError)):
        json_select({"a": 1}, ["b"])
    assert json_cast(3, "float64") == 3.0 and json_cast(True, "bool") is True
    assert ads_decode(struct.pack("<f", 12.5), "real") == 12.5
    assert ads_decode(b"run\0xx", "string") == "run"


# --- mapping steps ---------------------------------------------------------------------

def engine(transform):
    return MappingEngine([{"id": "m", "sources": {"v": "v"}, "sinks": [
        {"sink_id": "v", "name": "v", "local_topic": "t", "payload": "value", "transform": transform}]}])


def run(transform, samples):
    e = engine(transform)
    return [p for ts, v in samples for _, p in e.on_value("v", v, ts)]


def test_valid_range_drops_or_clamps():
    samples = [(0, 5), (1, 500), (2, -3), (3, 6)]
    assert run({"min": 0, "max": 100}, samples) == [5, 6]
    assert run({"min": 0, "max": 100, "out_of_range": "clamp"}, samples) == [5, 100, 0, 6]


@pytest.mark.parametrize("aggregate,expected", [
    ("mean", 2), ("min", 1), ("max", 3), ("sum", 6), ("count", 3), ("last", 3)])
def test_window_aggregates(aggregate, expected):
    assert run({"window": 3, "aggregate": aggregate}, [(0, 1), (1, 2), (2, 3), (3, 10)]) == [expected]


def test_value_map_and_heartbeat():
    assert run({"value_map": {"1": "on", "*": "?"}}, [(0, 1.0), (1, 7)]) == ["on", "?"]
    assert run({"value_map": {"true": 1, "false": 0}}, [(0, True), (1, False)]) == [1, 0]
    assert run({"value_map": {"1": "on"}}, [(0, 9), (1, 1)]) == ["on"]  # an unknown code is not published
    assert run({"deadband": 1, "heartbeat": 10}, [(0, 5), (5, 5), (10, 5), (11, 5.5), (12, 7)]) == [5, 5, 7]


@pytest.mark.parametrize("transform", [
    {"min": 2, "max": 1}, {"out_of_range": "clamp"}, {"window": 5}, {"aggregate": "mean"}, {"value_map": {}}])
def test_incomplete_transforms_are_refused(transform):
    with pytest.raises(TransformError):
        compile_transform(transform)
