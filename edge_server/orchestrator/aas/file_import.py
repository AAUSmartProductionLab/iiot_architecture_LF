"""A file that describes a device -> connector, for the dashboard's import step.

Recognises, from the content:

* an AAS: an AASX package, an environment, or a single AID submodel (JSON). A PIMC (or
  AIMC 2.0) and a Nameplate next to the AID are used too, so a machine builder's AAS
  configures the reading, the mapping and the device's identity,
* a W3C WoT Thing Description,
* TIA Portal exports: the source of a data block, or a PLC tag table,
* a CSV with one datapoint per row.
"""

from __future__ import annotations

import io
import json
import re
import zipfile

from . import ids, plc_import
from .aid_import import _child, _children, _iris, connector_from_aid
from .bindings import BindingError
from .interface_mapping import AIMC, PIMC, mappings_from_pimc
from .td_import import aid_from_td

AID_IRI = "https://admin-shell.io/idta/AssetInterfacesDescription/"


def _semantics(submodel: dict) -> set[str]:
    return set(_iris([submodel.get("semanticId") or {}, *(submodel.get("supplementalSemanticIds") or [])]))


def _is_aid(submodel: dict) -> bool:
    return submodel.get("idShort") == "AssetInterfacesDescription" or \
        any(i.startswith(AID_IRI) for i in _semantics(submodel))


def _aasx_submodels(content: bytes) -> list[dict]:
    from basyx.aas import model
    from basyx.aas.adapter import aasx
    from basyx.aas.adapter import json as aas_json

    objects: model.DictObjectStore = model.DictObjectStore()
    try:
        with aasx.AASXReader(io.BytesIO(content)) as reader:
            reader.read_into(objects, aasx.DictSupplementaryFileContainer())
    except Exception as e:  # noqa: BLE001 - the SDK raises many types for a damaged package
        raise BindingError(f"not a readable AASX package: {e}") from None
    return [json.loads(json.dumps(o, cls=aas_json.AASToJsonEncoder)) for o in objects if isinstance(o, model.Submodel)]


def _text(element: dict | None) -> str:
    value = (element or {}).get("value")
    if isinstance(value, list):  # MultiLanguageProperty
        value = next((t.get("text") for t in value if t.get("language", "").startswith("en")),
                     value[0].get("text") if value else "")
    return str(value or "")


def _identity(submodels: list[dict]) -> dict:
    nameplate = next((s for s in submodels if "nameplate" in str(s.get("idShort", "")).lower()
                      and "software" not in str(s.get("idShort", "")).lower()), None)
    found = {
        "manufacturer": _text(_child(nameplate, "ManufacturerName")),
        "model": _text(_child(nameplate, "ManufacturerProductDesignation")),
        "serial_number": _text(_child(nameplate, "SerialNumber")),
    }
    return {k: v for k, v in found.items() if v}


def _from_submodels(submodels: list[dict], device_id: str, interface: str | None) -> tuple[dict, dict, list[str]]:
    aids = [s for s in submodels if _is_aid(s)]
    if not aids:
        raise BindingError("the AAS has no AssetInterfacesDescription submodel")
    if len(aids) > 1:
        raise BindingError("the file has several AssetInterfacesDescription submodels; import one asset at a time")
    aid = {**aids[0], "idShort": "AssetInterfacesDescription"}
    warnings = []
    connector = None
    # A PIMC describes this gateway step; an AIMC only when its sinks are interface properties.
    for mapping in sorted((s for s in submodels if _semantics(s) & {PIMC + "Submodel", AIMC + "Submodel"}),
                          key=lambda s: PIMC + "Submodel" not in _semantics(s)):
        if PIMC + "Submodel" not in _semantics(mapping) and not _publishes(mapping, aid):
            continue
        try:
            connector = mappings_from_pimc(mapping, aid, device_id)
        except BindingError as e:
            warnings.append(f"the interface mapping in the file is not used: {e}")
        break
    if connector is None:
        connector = connector_from_aid(aid, device_id, interface=interface)
    return connector, _identity(submodels), warnings


def _publishes(mapping: dict, aid: dict) -> bool:
    """True when the mapping's sinks are properties of the AID's interfaces."""
    for config in _children(_child(mapping, "MappingConfigurations")):
        for sink in _children(_child(config, "Sinks")):
            keys = ((_child(sink, "Sink") or {}).get("value") or {}).get("keys") or [{}]
            if keys[0].get("value") != aid.get("id"):
                return False
    return True


def _clean_names(datapoints: list[dict], device_id: str) -> None:
    """PLC names (`axis[1].pos`) as names that work in topics and idShorts (`axis_1_pos`)."""
    taken: set[str] = set()
    for dp in datapoints:
        base = re.sub(r"[^\w-]+", "_", dp["name"]).strip("_") or "value"
        name, n = base, 2
        while ids.id_short(name) in taken:
            name, n = f"{base}_{n}", n + 1
        taken.add(ids.id_short(name))
        if name != dp["name"]:
            dp.setdefault("description", dp["name"])
        dp["name"] = name
        dp["local_topic"] = f"devices/{device_id}/{name}"


def _json_document(content: bytes) -> dict | None:
    try:
        document = json.loads(plc_import.decode_text(content))
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


def import_file(content: bytes, device_id: str, *, interface: str | None = None, db_number: int | None = None,
                protocol: str | None = None) -> dict:
    """{format, connector, identity, warnings}. Raises BindingError with a readable reason.

    interface selects one interface of an AID or Thing Description that has several;
    db_number is needed for a data block source, which only has the block's name;
    protocol is for a CSV whose columns do not show it.
    """
    if not content.strip():
        raise BindingError("the file is empty")
    if content[:4] == b"PK\x03\x04":
        try:
            names = zipfile.ZipFile(io.BytesIO(content)).namelist()
        except zipfile.BadZipFile as e:
            raise BindingError(f"the file is damaged: {e}") from None
        if any(n.startswith("aasx/") or n.startswith("_rels/") for n in names) and not any(n.startswith("xl/") for n in names):
            connector, identity, warnings = _from_submodels(_aasx_submodels(content), device_id, interface)
            return {"format": "aasx", "connector": connector, "identity": identity, "warnings": warnings}

    document = _json_document(content)
    if document is not None:
        if "submodels" in document or "submodelElements" in document:
            submodels = document["submodels"] if "submodels" in document else [document]
            connector, identity, warnings = _from_submodels(submodels, device_id, interface)
            return {"format": "aas", "connector": connector, "identity": identity, "warnings": warnings}
        if "@context" in document or "properties" in document:
            connector = connector_from_aid(aid_from_td(document), device_id, interface=interface)
            return {"format": "td", "connector": connector, "identity": {}, "warnings": []}
        raise BindingError("the JSON file is neither an AAS nor a Thing Description")

    text = plc_import.decode_text(content)
    if re.search(r"^\s*DATA_BLOCK\b", text, re.I | re.M):
        kind, protocol = "s7-db", "s7"
        datapoints, warnings = plc_import.from_db_source(text, db_number)
    elif plc_import.is_tag_table(content):
        kind, protocol = "s7-tags", "s7"
        datapoints, warnings = plc_import.from_tag_table(content)
    else:
        kind, protocol = "csv", protocol or plc_import.csv_protocol(content)
        if not protocol:
            raise BindingError("the file format is not recognised")
        datapoints, warnings = plc_import.from_csv(content, protocol)
    if not datapoints:
        raise BindingError("the file has no datapoints that can be read" + (f" ({warnings[0]})" if warnings else ""))
    _clean_names(datapoints, device_id)
    # The connection stays empty: these files do not say where the controller is.
    return {"format": kind, "connector": {"device_id": device_id, "protocol": protocol, "connection": {},
                                          "datapoints": datapoints}, "identity": {}, "warnings": warnings}
