"""Live values in the AAS: an OperationalData submodel and the AIMC that fills it.

The AAS of a device normally says where its data is, not what it is: values go through
MQTT into the database. Some AAS clients can only read submodels, so a connector can ask
for `live_values`. The device AAS then gets

* OperationalData, with one Property per published value, and
* an Asset Interfaces Mapping Configuration (AIMC 2.0, IDTA 02027) that maps each
  property of the AID's MQTT interface to its OperationalData property.

The ingestor is the AIMC's Data Mapping Processor (ingestor/aimc.py). Together with the
PIMC, the AAS describes the path from the source address to the submodel element.
"""

from __future__ import annotations

from basyx.aas import model

from . import ids
from .bindings import json_type
from .interface_mapping import AIMC, AIMC_LIST, MC, _ext

OPERATIONAL_DATA = "https://smart-production.aau.dk/idta/OperationalData/1/0/Submodel"
AIMC_ID_SHORT = "AssetInterfacesMappingConfiguration"
SUBMODELS = ("OperationalData", AIMC_ID_SHORT)

_VALUE_TYPES = {"number": model.datatypes.Double, "integer": model.datatypes.Long,
                "boolean": model.datatypes.Boolean, "string": model.datatypes.String}


def _value_type(dp: dict):
    kind = json_type(dp.get("datatype", ""))
    unsigned64 = str(dp.get("datatype", "")).lower() in ("uint64", "ulint", "lword")
    return model.datatypes.Integer if kind == "integer" and unsigned64 else _VALUE_TYPES[kind]


class OperationalDataBuilder:
    def build(self, system_id: str, published: list[dict]) -> list[model.Submodel]:
        return [self._operational_data(system_id, published), self._aimc(system_id, published)]

    def _operational_data(self, system_id: str, published: list[dict]) -> model.Submodel:
        properties = []
        for dp in published:
            text = f"{dp.get('description') or dp['name']}" + (f" [{dp['unit']}]" if dp.get("unit") else "")
            properties.append(model.Property(
                id_short=ids.id_short(dp["name"]), value_type=_value_type(dp),  # no value until one arrives
                description=model.MultiLanguageTextType({"en": text}),
                semantic_id=_ext(dp["semantic_id"]) if dp.get("semantic_id") else None))
        return model.Submodel(id_=ids.submodel_id(system_id, "OperationalData"), id_short="OperationalData",
                              kind=model.ModellingKind.INSTANCE, semantic_id=_ext(OPERATIONAL_DATA),
                              submodel_element=properties)

    def _aimc(self, system_id: str, published: list[dict]) -> model.Submodel:
        aid_id = ids.submodel_id(system_id, "AssetInterfacesDescription")
        data_id = ids.submodel_id(system_id, "OperationalData")
        smc = model.KeyTypes.SUBMODEL_ELEMENT_COLLECTION
        configurations = []
        for dp in published:
            element = ids.id_short(dp["name"])
            path = ["InterfaceMQTT", "InteractionMetadata", "properties", element]
            if dp.get("payload") != "value":
                path += ["properties", "value"]  # of the {value, ts} payload
            source = model.ModelReference(
                (model.Key(model.KeyTypes.SUBMODEL, aid_id), *(model.Key(smc, p) for p in path)),
                model.SubmodelElementCollection)
            sink = model.ModelReference((model.Key(model.KeyTypes.SUBMODEL, data_id),
                                         model.Key(model.KeyTypes.PROPERTY, element)), model.Property)
            configurations.append(model.SubmodelElementCollection(id_short=None, semantic_id=_ext(MC), value=[
                self._list("Source", source, dp["name"]), self._list("Sink", sink, dp["name"])]))
        return model.Submodel(
            id_=ids.submodel_id(system_id, AIMC_ID_SHORT), id_short=AIMC_ID_SHORT,
            kind=model.ModellingKind.INSTANCE, semantic_id=_ext(AIMC + "Submodel"),
            submodel_element=[model.SubmodelElementList(
                id_short="MappingConfigurations", type_value_list_element=model.SubmodelElementCollection,
                semantic_id_list_element=_ext(MC), order_relevant=False, semantic_id=_ext(AIMC_LIST),
                value=configurations)])

    @staticmethod
    def _list(kind: str, reference: model.ModelReference, identifier: str) -> model.SubmodelElementList:
        """Sources or Sinks with the one entry an unprocessed value needs."""
        iri = f"{MC}/{kind}"
        return model.SubmodelElementList(
            id_short=f"{kind}s", type_value_list_element=model.SubmodelElementCollection,
            semantic_id_list_element=_ext(iri), order_relevant=False, semantic_id=_ext(f"{iri}s"),
            value=[model.SubmodelElementCollection(id_short=None, semantic_id=_ext(iri), value=[
                model.ReferenceElement(id_short=kind, value=reference, semantic_id=_ext(f"{iri}/{kind}")),
                model.Property(id_short=f"{kind}Id", value_type=model.datatypes.String, value=identifier,
                               semantic_id=_ext(f"{iri}/{kind}Id"))])])
