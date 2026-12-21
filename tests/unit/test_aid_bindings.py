"""AID protocol bindings: S7 extension, Modbus/OPC UA terms, MQTT object schema, AID import."""

import json

import pytest
from basyx.aas.adapter import json as aas_json

from connectors.config_model import parse_connector
from ingestor.aid_parser import parse_aid
from orchestrator.aas import bindings
from orchestrator.aas.aid_import import connector_from_aid
from orchestrator.aas.bindings import BindingError, parse_s7_address
from orchestrator.registration_service import RegistrationService

MQTT = {"broker_host": "gw", "broker_port": 1883, "uns_prefix": "uns/aau/lab",
        "public_broker_url": "mqtt://10.0.0.1:1883"}


def aid_json(connector):
    submodels, _ = RegistrationService()._build_device("GW1", connector, MQTT)
    aid = next(s for s in submodels if s.id_short == "AssetInterfacesDescription")
    return json.loads(json.dumps(aid, cls=aas_json.AASToJsonEncoder))


def iface(aid, id_short):
    return next(i for i in aid["submodelElements"] if i["idShort"] == id_short)


def walk(e):
    yield e
    for c in e.get("value") or [] if isinstance(e.get("value"), list) else []:
        yield from walk(c)


def sem(e):
    keys = (e.get("semanticId") or {}).get("keys") or []
    return keys[0]["value"] if keys else None


S7_CELL = {
    "device_key": "cell", "protocol": "s7", "interval": 0.5,
    "connection": {"host": "10.0.0.5", "rack": 0, "slot": 1},
    "datapoints": [
        {"name": "torque", "datatype": "real", "unit": "Nm", "local_topic": "devices/cell/torque",
         "address": {"area": "DB", "db_number": 1, "start": 0}},
        {"name": "screw_count", "datatype": "dint", "unit": "pcs", "local_topic": "devices/cell/screw_count",
         "address": {"area": "DB", "db_number": 1, "start": 8}},
        {"name": "done", "datatype": "bool", "unit": "", "local_topic": "devices/cell/done",
         "address": {"area": "DB", "db_number": 2, "start": 12, "bit": 3}},
        {"name": "speed_sp", "datatype": "int", "unit": "rpm", "local_topic": "devices/cell/speed_sp",
         "address": {"area": "MK", "start": 10}},
        {"name": "estop", "datatype": "bool", "unit": "", "local_topic": "devices/cell/estop",
         "address": {"area": "PE", "start": 0, "bit": 3}},
        {"name": "lamp", "datatype": "usint", "unit": "", "local_topic": "devices/cell/lamp",
         "address": {"area": "PA", "start": 4}},
        {"name": "energy", "datatype": "lreal", "unit": "kWh", "local_topic": "devices/cell/energy",
         "address": {"area": "DB", "db_number": 1, "start": 16}},
        {"name": "batch", "datatype": "bytes", "unit": "", "local_topic": "devices/cell/batch",
         "address": {"area": "DB", "db_number": 1, "start": 24, "size": 8}},
    ],
}


# --- S7 binding ------------------------------------------------------------------

def test_s7_interface_uses_s7v_vocabulary_with_semantic_ids():
    s7 = iface(aid_json(S7_CELL), "InterfaceS7")
    supplemental = [k["value"] for r in s7["supplementalSemanticIds"] for k in r["keys"]]
    assert supplemental == ["https://smart-production.aau.dk/idta/AssetInterfacesDescription/S7/1/0",
                            "https://www.w3.org/2019/wot/td"]
    terms = [e for e in walk(s7) if e.get("idShort", "").startswith("s7v_")]
    assert terms and all(sem(e) == bindings.S7_NS + e["idShort"][4:] for e in terms)
    endpoint = {e["idShort"]: e.get("value") for e in iface_child(s7, "EndpointMetadata")["value"]}
    assert endpoint["base"] == "s7://10.0.0.5:102/0,1/"
    assert endpoint["s7v_controller"] == "ANY"
    assert "securityDefinitions" in endpoint and "security" in endpoint


def iface_child(e, id_short):
    return next(c for c in e["value"] if c["idShort"] == id_short)


def s7_forms(aid):
    props = iface_child(iface_child(iface(aid, "InterfaceS7"), "InteractionMetadata"), "properties")
    return {p["idShort"]: {f["idShort"]: f["value"] for f in iface_child(p, "forms")["value"]}
            for p in props["value"]}, {p["idShort"]: iface_child(p, "type")["value"] for p in props["value"]}


def test_s7_href_uses_draft_address_syntax():
    forms, types = s7_forms(aid_json(S7_CELL))
    assert forms["torque"]["href"] == "./%25DB1.DBD0:REAL"
    assert forms["screw_count"]["href"] == "./%25DB1.DBD8:DINT"
    assert forms["done"]["href"] == "./%25DB2.DBX12.3:BOOL"
    assert forms["speed_sp"]["href"] == "./%25MW10:INT"
    assert forms["estop"]["href"] == "./%25IX0.3:BOOL"
    assert forms["lamp"]["href"] == "./%25QB4:USINT"
    assert forms["energy"]["href"] == "./%25DB1.DBB16:LREAL"
    assert forms["batch"]["href"] == "./%25DB1.DBB24:BYTE(8)"
    assert forms["torque"]["s7v_type"] == "REAL"
    assert forms["torque"]["s7v_pollingTime"] == "500"
    assert "s7v_dbNumber" not in forms["speed_sp"] and "s7v_bitOffset" not in forms["torque"]
    # The AID `type` is the WoT/JSON-schema type, the S7 type is in s7v_type.
    assert types == {"torque": "number", "screw_count": "integer", "done": "boolean", "speed_sp": "integer",
                     "estop": "boolean", "lamp": "integer", "energy": "number", "batch": "string"}


@pytest.mark.parametrize("text, expected", [
    ("%DB1.DBD20:REAL", {"area": "DB", "dbNumber": 1, "byteOffset": 20, "type": "REAL"}),
    ("%DB1.DBX0.3:BOOL", {"area": "DB", "dbNumber": 1, "byteOffset": 0, "bitOffset": 3, "type": "BOOL"}),
    ("%I0.3:BOOL", {"area": "I", "byteOffset": 0, "bitOffset": 3, "type": "BOOL"}),
    ("%E0.3:BOOL", {"area": "I", "byteOffset": 0, "bitOffset": 3, "type": "BOOL"}),
    ("%MW10:INT", {"area": "M", "byteOffset": 10, "type": "INT"}),
    ("%DB1.DBB100:STRING(20)", {"area": "DB", "dbNumber": 1, "byteOffset": 100, "type": "STRING", "length": 20}),
])
def test_parse_s7_address(text, expected):
    assert parse_s7_address(text) == expected


def test_s7_round_trip_aid_to_connector():
    aid = aid_json(S7_CELL)
    cfg = connector_from_aid(aid, "cell")
    assert cfg["protocol"] == "s7" and cfg["interval"] == 0.5
    assert cfg["connection"] == {"host": "10.0.0.5", "rack": 0, "slot": 1}
    want = {dp["name"]: dp for dp in S7_CELL["datapoints"]}
    for dp in cfg["datapoints"]:
        src = want[dp["name"]]
        assert dp["datatype"] == src["datatype"] and dp["unit"] == src["unit"]
        a, b = dp["address"], src["address"]
        assert (a["area"], a["start"], a["bit"]) == (b["area"], b["start"], b.get("bit", 0))
        assert a["db_number"] == (b.get("db_number", 1) if b["area"] == "DB" else 0)
        assert a["size"] == b.get("size", 0)
    # The gateway accepts it as is.
    parse_connector({**cfg, "device_key": "cell"})
    # And regenerating the AID from the imported connector gives the same forms.
    again = aid_json({**cfg, "device_key": "cell"})
    assert s7_forms(again) == s7_forms(aid)


def handwritten_s7_aid(forms, base="s7://192.168.0.10/0,1/", endpoint_extra=()):
    """A minimal AID as a machine builder might write it: only the S7 interface."""
    def prop(k, v, vt="xs:string"):
        return {"idShort": k, "modelType": "Property", "valueType": vt, "value": v}
    props = [{"idShort": name, "modelType": "SubmodelElementCollection", "value": [
        prop("type", "number"), prop("unit", "Cel"),
        {"idShort": "forms", "modelType": "SubmodelElementCollection",
         "value": [prop(k, v) for k, v in f.items()]}]} for name, f in forms.items()]
    return {"idShort": "AssetInterfacesDescription", "modelType": "Submodel", "submodelElements": [{
        "idShort": "InterfaceS7", "modelType": "SubmodelElementCollection",
        "supplementalSemanticIds": [{"type": "ExternalReference", "keys": [
            {"type": "GlobalReference", "value": "https://smart-production.aau.dk/idta/AssetInterfacesDescription/S7/1/0"}]}],
        "value": [
            {"idShort": "EndpointMetadata", "modelType": "SubmodelElementCollection",
             "value": [prop("base", base), *[prop(k, v) for k, v in endpoint_extra]]},
            {"idShort": "InteractionMetadata", "modelType": "SubmodelElementCollection", "value": [
                {"idShort": "properties", "modelType": "SubmodelElementCollection", "value": props}]},
        ]}]}


def test_import_href_only_and_explicit_only_forms():
    aid = handwritten_s7_aid({
        "FillLevel": {"href": "./%25DB1.DBD20:REAL", "s7v_pollingTime": "1000"},
        "TankTemperature": {"href": "TankTemperature", "s7v_area": "DB", "s7v_dbNumber": "12",
                            "s7v_byteOffset": "4", "s7v_type": "INT"},
    }, endpoint_extra=[("s7v_controller", "S7_1500")])
    cfg = connector_from_aid(aid, "tank")
    assert cfg["connection"] == {"host": "192.168.0.10", "rack": 0, "slot": 1, "controller": "S7_1500"}
    a, b = cfg["datapoints"]
    assert (a["datatype"], a["address"]["db_number"], a["address"]["start"]) == ("real", 1, 20)
    assert (b["datatype"], b["address"]["db_number"], b["address"]["start"]) == ("int", 12, 4)
    assert cfg["interval"] == 1.0
    parse_connector({**cfg, "device_key": "tank"})


@pytest.mark.parametrize("forms, reason", [
    ({"href": "./%25DB1.DBD20:REAL", "s7v_area": "DB", "s7v_dbNumber": "1", "s7v_byteOffset": "24",
      "s7v_type": "s7v:REAL"}, "different locations"),
    ({"href": "x", "s7v_area": "DB", "s7v_byteOffset": "0", "s7v_type": "s7v:REAL"}, "dbNumber is required"),
    ({"href": "x", "s7v_area": "M", "s7v_byteOffset": "0", "s7v_type": "s7v:BOOL"}, "bitOffset is required"),
    ({"href": "x"}, "neither an address"),
    ({"href": "./%25T0:S5TIME"}, "not an S7 address|not supported"),
])
def test_import_rejects_invalid_s7_forms(forms, reason):
    with pytest.raises(BindingError, match=reason):
        connector_from_aid(handwritten_s7_aid({"p": forms}), "d")


def test_s7_port_survives_round_trip():
    cfg = connector_from_aid(handwritten_s7_aid({"p": {"href": "./%25MW0:INT"}}, base="s7://plc:10102/0,2/"), "d")
    assert cfg["connection"] == {"host": "plc", "port": 10102, "rack": 0, "slot": 2}
    assert parse_connector({**cfg, "device_key": "d"}).connection.port == 10102


# --- Modbus and OPC UA ------------------------------------------------------------

def test_modbus_uses_standard_modv_terms_and_round_trips():
    connector = {
        "device_key": "meter", "protocol": "modbus-tcp", "interval": 2.0,
        "connection": {"host": "10.0.0.7", "port": 502, "unit_id": 3},
        "datapoints": [
            {"name": "power", "datatype": "float32", "unit": "kW", "local_topic": "devices/meter/power",
             "address": {"register": 4, "register_type": "holding", "word_order": "little"}},
            {"name": "alarm", "datatype": "bool", "unit": "", "local_topic": "devices/meter/alarm",
             "address": {"register": 0, "register_type": "discrete"}},
        ],
    }
    aid = aid_json(connector)
    mb = iface(aid, "InterfaceModbusTcp")
    endpoint = {e["idShort"]: e.get("value") for e in iface_child(mb, "EndpointMetadata")["value"]}
    assert endpoint["base"] == "modbus+tcp://10.0.0.7:502/3/"
    power = iface_child(iface_child(iface_child(mb, "InteractionMetadata"), "properties"), "power")
    forms = {f["idShort"]: f["value"] for f in iface_child(power, "forms")["value"]}
    assert forms["href"] == "4?quantity=2"
    assert forms["modv_function"] == "readHoldingRegisters" and forms["modv_type"] == "xs:float"
    assert forms["modv_mostSignificantWord"] == "false"
    cfg = connector_from_aid(aid, "meter")
    assert cfg["connection"] == connector["connection"]
    assert [(d["datatype"], d["address"]) for d in cfg["datapoints"]] == [
        ("float32", {"register": 4, "register_type": "holding", "word_order": "little"}),
        ("bool", {"register": 0, "register_type": "discrete", "word_order": "big"}),
    ]
    parse_connector({**cfg, "device_key": "meter"})


def test_opcua_href_and_semantic_id_follow_idta_02017():
    connector = {
        "device_key": "festo", "protocol": "opcua",
        "connection": {"endpoint_url": "opc.tcp://10.0.0.8:4840"},
        "datapoints": [{"name": "rfid", "datatype": "int32", "unit": "", "local_topic": "devices/festo/rfid",
                        "address": {"node_id": "ns=4;s=|var|CECC-LK.Application.Flexstation_globalVariables.Carrier#ID"}}],
    }
    aid = aid_json(connector)
    ua = iface(aid, "InterfaceOpcua")
    assert ua["supplementalSemanticIds"][0]["keys"][0]["value"] == "http://opcfoundation.org/UA/WoT-Binding/"
    prop = iface_child(iface_child(iface_child(ua, "InteractionMetadata"), "properties"), "rfid")
    href = next(f["value"] for f in iface_child(prop, "forms")["value"] if f["idShort"] == "href")
    assert href == "/?id=ns=4;s=|var|CECC-LK.Application.Flexstation_globalVariables.Carrier%23ID"
    cfg = connector_from_aid(aid, "festo")
    assert cfg["datapoints"][0]["address"] == connector["datapoints"][0]["address"]
    assert cfg["datapoints"][0]["datatype"] == "int32"


# --- MQTT interface -----------------------------------------------------------------

def test_mqtt_datapoint_is_object_schema_matching_the_payload():
    aid = aid_json(S7_CELL)
    mqtt = iface(aid, "InterfaceMQTT")
    torque = iface_child(iface_child(iface_child(mqtt, "InteractionMetadata"), "properties"), "torque")
    assert iface_child(torque, "type")["value"] == "object"
    assert iface_child(torque, "observable")["value"] == "true"
    nested = {p["idShort"]: {e["idShort"]: e["value"] for e in p["value"]}
              for p in iface_child(torque, "properties")["value"]}
    assert nested["value"]["type"] == "number" and nested["value"]["unit"] == "Nm"
    assert nested["ts"] == {"title": nested["ts"]["title"], "type": "number", "unit": "s"}
    forms = {f["idShort"]: f["value"] for f in iface_child(torque, "forms")["value"]}
    assert forms == {"href": "uns/aau/lab/devices/cell/torque", "contentType": "application/json",
                     "mqv_controlPacket": "subscribe"}
    # The ingestor still gets device, topic, datatype and unit from it.
    rows = {r["datapoint"]: r for r in parse_aid(aid)}
    assert rows["torque"]["unit"] == "Nm" and rows["torque"]["datatype"] == "number"
    assert rows["done"]["unit"] == "" and rows["done"]["datatype"] == "boolean"
    # The MQTT interface is not mistaken for a source the gateway should read.
    assert connector_from_aid(aid, "cell")["protocol"] == "s7"


# --- API ------------------------------------------------------------------------------

def test_provision_from_aid_endpoint(monkeypatch):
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
    aid = aid_json(S7_CELL)

    r = client.post("/api/provision/from-aid", json={"gateway_id": "gw", "device_id": "cell2", "aid": aid,
                                                     "dry_run": True})
    assert r.status_code == 200 and r.json()["connector"]["protocol"] == "s7" and not sent

    r = client.post("/api/provision/from-aid", json={"gateway_id": "gw", "device_id": "cell2", "aid": aid,
                                                     "manufacturer": "KUKA"})
    assert r.status_code == 200
    (cfg,) = sent
    assert cfg["device_id"] == "cell2" and cfg["manufacturer"] == "KUKA" and len(cfg["datapoints"]) == 8
    assert cfg["datapoints"][0]["local_topic"] == "devices/cell2/torque"

    r = client.post("/api/provision/from-aid", json={"gateway_id": "gw", "device_id": "x",
                                                     "aid": {"idShort": "Nameplate"}})
    assert r.status_code == 422


# --- Thing Description export (IDTA 02017 Annex D) -------------------------------

def test_s7_aid_maps_to_a_wot_thing_description():
    import os

    from orchestrator.aas.td_export import aid_to_tds

    tds = aid_to_tds(aid_json(S7_CELL), "urn:aau:cell")
    td = tds["InterfaceS7"]
    assert td["@context"] == ["https://www.w3.org/2022/wot/td/v1.1", {"s7v": bindings.S7_NS}]
    assert td["base"] == "s7://10.0.0.5:102/0,1/" and td["s7v:controller"] == "ANY"
    form = td["properties"]["done"]["forms"][0]
    assert form["href"] == "./%25DB2.DBX12.3:BOOL"
    assert (form["s7v:dbNumber"], form["s7v:byteOffset"], form["s7v:bitOffset"]) == (2, 12, 3)
    mqtt = tds["InterfaceMQTT"]["properties"]["torque"]
    assert mqtt["type"] == "object" and mqtt["properties"]["value"]["unit"] == "Nm"

    # Optional: validate against the W3C TD 1.1 JSON schema
    # (w3c/wot-thing-description, tag REC1.1, validation/td-json-schema-validation.json).
    schema_path = os.getenv("TD_SCHEMA")
    if schema_path:
        jsonschema = pytest.importorskip("jsonschema")
        schema = json.load(open(schema_path, encoding="utf-8"))
        for t in tds.values():
            jsonschema.validate(t, schema)


def test_import_accepts_the_earlier_s7_interface_iri():
    aid = handwritten_s7_aid({"p": {"href": "./%25MW0:INT"}})
    aid["submodelElements"][0]["supplementalSemanticIds"][0]["keys"][0]["value"] = "https://www.w3.org/2026/wot/s7comm"
    assert connector_from_aid(aid, "d")["protocol"] == "s7"
