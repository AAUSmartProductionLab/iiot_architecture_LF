"""Files that describe a device -> connector: AAS packages, Thing Descriptions, PLC exports, CSV."""

import base64
import io
import json

import pytest
from basyx.aas import model
from basyx.aas.adapter import aasx
from basyx.aas.adapter import json as aas_json
from fastapi.testclient import TestClient
from openpyxl import Workbook

from connectors.config_model import parse_connector
from orchestrator.aas.bindings import BindingError
from orchestrator.aas.file_import import import_file
from orchestrator.aas.td_export import aid_to_tds
from orchestrator.api import router
from orchestrator.registration_service import RegistrationService

MQTT = {"broker_host": "gw", "broker_port": 1883, "uns_prefix": "uns/lab", "public_broker_url": "mqtt://10.0.0.1:1883"}
CONNECTOR = {
    "device_key": "cell", "protocol": "s7", "manufacturer": "ACME", "model": "Press 3", "serial_number": "SN-9",
    "connection": {"host": "10.0.0.5", "rack": 0, "slot": 1},
    "datapoints": [{"name": "torque_raw", "datatype": "int", "unit": "", "local_topic": "devices/cell/torque_raw",
                    "address": {"area": "DB", "db_number": 1, "start": 0}}],
    "mappings": [{"id": "torque", "sources": {"torque": "torque_raw"}, "sinks": [
        {"sink_id": "torque", "name": "torque", "local_topic": "devices/cell/torque", "unit": "Nm",
         "transform": {"scale": 0.01}}]}],
}

DB_SOURCE = """TYPE "Axis"
   STRUCT
      pos : Real;   // [mm] position
      ok : Bool;
   END_STRUCT;
END_TYPE

DATA_BLOCK "ScrewData"
{ S7_Optimized_Access := 'FALSE' }
VERSION : 0.1
   STRUCT
      torque : Real := 1.5;   // [Nm] Tightening torque
      a : Bool;
      b { ExternalWritable := 'False'} : Bool;
      c : Byte;
      d : Byte;
      cnt : DInt;
      name : String[5];
      after : Int;
      flags : Array[0..2] of Bool;
      temps : Array[1..2] of Int;   // [°C]
      "my axis" : "Axis";
      last : Word;
   END_STRUCT;
BEGIN
   torque := 1.0;
END_DATA_BLOCK
"""


def build():
    return RegistrationService()._build_device("GW1", CONNECTOR, MQTT)


def as_json(o):
    return json.loads(json.dumps(o, cls=aas_json.AASToJsonEncoder))


def validate(connector):
    """As the gateway does, which names the connector after its device."""
    return parse_connector({**connector, "device_key": connector["device_id"]})


def check_whole_device(result):
    connector = result["connector"]
    assert connector["protocol"] == "s7" and connector["connection"]["host"] == "10.0.0.5"
    assert connector["mappings"][0]["sinks"][0]["transform"]["scale"] == 0.01
    assert result["identity"] == {"manufacturer": "ACME", "model": "Press 3", "serial_number": "SN-9"}
    assert result["warnings"] == []
    validate(connector)


def test_aas_environment_with_mapping_and_nameplate():
    sms, _ = build()
    result = import_file(json.dumps({"submodels": [as_json(s) for s in sms]}).encode(), "cell2")
    assert result["format"] == "aas"
    check_whole_device(result)
    assert result["connector"]["mappings"][0]["sinks"][0]["local_topic"] == "devices/cell2/torque"


def test_aasx_package():
    sms, shell = build()
    store = model.DictObjectStore([*sms, shell])
    buffer = io.BytesIO()
    with aasx.AASXWriter(buffer) as writer:
        writer.write_aas(shell.id, store, aasx.DictSupplementaryFileContainer())
    result = import_file(buffer.getvalue(), "cell")
    assert result["format"] == "aasx"
    check_whole_device(result)


def test_single_aid_and_thing_description():
    sms, _ = build()
    aid = as_json(next(s for s in sms if s.id_short == "AssetInterfacesDescription"))
    assert import_file(json.dumps(aid).encode(), "x")["connector"]["datapoints"][0]["name"] == "torque_raw"
    td = next(t for n, t in aid_to_tds(aid, "urn:x").items() if n != "InterfaceMQTT")
    result = import_file(json.dumps(td).encode(), "x")
    assert result["format"] == "td" and result["connector"]["connection"]["host"] == "10.0.0.5"


def test_data_block_source_offsets():
    result = import_file(DB_SOURCE.encode(), "cell", db_number=7)
    assert result["format"] == "s7-db" and result["connector"]["connection"] == {}
    found = {d["name"]: (d["datatype"], d["address"]["start"], d["address"]["bit"])
             for d in result["connector"]["datapoints"]}
    assert found == {
        "torque": ("real", 0, 0), "a": ("bool", 4, 0), "b": ("bool", 4, 1), "c": ("usint", 5, 0), "d": ("usint", 6, 0),
        "cnt": ("dint", 8, 0), "after": ("int", 20, 0),  # String[5] takes 7 bytes at 12
        "flags_0": ("bool", 22, 0), "flags_1": ("bool", 22, 1), "flags_2": ("bool", 22, 2),
        "temps_1": ("int", 24, 0), "temps_2": ("int", 26, 0),
        "my_axis_pos": ("real", 28, 0), "my_axis_ok": ("bool", 32, 0), "last": ("word", 34, 0)}
    first = result["connector"]["datapoints"][0]
    assert first["unit"] == "Nm" and first["description"] == "Tightening torque"
    assert "name (string)" in result["warnings"][0]


@pytest.mark.parametrize("text,db,reason", [
    (DB_SOURCE, None, "number of data block"),
    (DB_SOURCE.replace("'FALSE'", "'TRUE'"), 7, "optimised access"),
    (DB_SOURCE.replace('TYPE "Axis"', 'TYPE "Other"'), 7, "not in the file"),
    (DB_SOURCE.replace("0..2", "0..N"), 7, "array limits"),
])
def test_data_block_problems_are_explained(text, db, reason):
    with pytest.raises(BindingError, match=reason):
        import_file(text.encode(), "cell", db_number=db)


def test_tag_table_from_excel_and_csv():
    rows = [["Name", "Path", "Data Type", "Logical Address", "Comment"],
            ["Start", "Default tag table", "Bool", "%I0.3", "start button"],
            ["Level", "Default tag table", "Int", "%IW64", "[%] tank level"],
            ["Speed", "Default tag table", "Real", "%MD20", ""],
            ["Clock", "Default tag table", "Timer", "%T1", ""]]
    book = Workbook()
    for row in rows:
        book.active.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    for content in (buffer.getvalue(), "\n".join(";".join(r) for r in rows).encode("utf-16")):
        result = import_file(content, "plc")
        assert result["format"] == "s7-tags"
        assert [(d["name"], d["address"]["area"], d["address"]["start"], d["address"]["bit"], d["unit"])
                for d in result["connector"]["datapoints"]] == [
            ("Start", "PE", 0, 3, ""), ("Level", "PE", 64, 0, "%"), ("Speed", "MK", 20, 0, "")]
        assert "Clock" in result["warnings"][0]


def test_generic_csv_for_modbus():
    csv = b"name,datatype,unit,register,register_type,owner\nflow,float32,l/min,0x10,input,me\nstate,uint16,,4,holding,me\n"
    result = import_file(csv, "pump")
    assert result["connector"]["protocol"] == "modbus-tcp"
    assert result["connector"]["datapoints"][0]["address"] == {"register": 16, "register_type": "input"}
    assert "owner" in result["warnings"][0]
    result["connector"]["connection"] = {"host": "10.0.0.1"}
    validate(result["connector"])


@pytest.mark.parametrize("content", [b"", b"  ", b"hello", b"[1]", b"{}", b"PK\x03\x04 broken", b"\x00\xff\x00", b"a;b;c\n1;2;3"])
def test_other_files_are_refused_with_a_reason(content):
    with pytest.raises(BindingError):
        import_file(content, "x")


def client():
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_import_and_check_endpoints():
    c = client()
    prefix = router.prefix
    r = c.post(f"{prefix}/import", json={"device_id": "cell", "db_number": 7,
                                         "content_base64": base64.b64encode(DB_SOURCE.encode()).decode()})
    assert r.status_code == 200 and len(r.json()["connector"]["datapoints"]) == 15
    r = c.post(f"{prefix}/import", json={"device_id": "cell", "content_base64": base64.b64encode(b"hello").decode()})
    assert r.status_code == 422 and "cannot import" in r.json()["detail"]
    assert c.post(f"{prefix}/import", json={"device_id": "cell", "content_base64": "***"}).status_code == 422
    sms, _ = build()
    aid = as_json(next(s for s in sms if s.id_short == "AssetInterfacesDescription"))
    assert c.post(f"{prefix}/aid/check", json=aid).json()["usable"] is True
    assert c.post(f"{prefix}/aid/check", json={"idShort": "x"}).status_code == 422
