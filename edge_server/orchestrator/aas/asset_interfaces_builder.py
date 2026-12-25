"""
Asset Interfaces Description (IDTA 02017) submodel builder — minimal.

Interfaces are modelled W3C Thing Description style (Interface* collection with
EndpointMetadata + InteractionMetadata.properties, each affordance carrying
protocol-specific `forms`). All static documentation — never values.

  - Gateway AID -> the gateway's REST management interface (FastAPI endpoints).
  - Device  AID -> a generic source interface for whatever protocol the device
                   uses (Modbus, OPC UA, S7/snap7, USB, …) AND the MQTT interface
                   (the topic from which the published data can be read).

Protocols with a binding in `bindings.py` (Modbus TCP, OPC UA, HTTP, MQTT and the S7
and ADS extensions) get standard IDTA 02017 form terms with semanticIds, so the AID can configure an
adapter again (see `aid_import.py`). Other protocols fall back to rendering the
raw `connection` and `address` fields.
"""

import math
import re

from basyx.aas import model

from . import bindings, ids

AID = "https://admin-shell.io/idta/AssetInterfacesDescription/1/0/"
JSON_SCHEMA = "https://www.w3.org/2019/wot/json-schema#"
RDF_TYPE = "https://www.w3.org/1999/02/22-rdf-syntax-ns#type"

DEFAULT_REST_ENDPOINTS = [
    {"name": "manifest", "path": "/api/manifest", "method": "GET"},
    {"name": "health", "path": "/api/health", "method": "GET"},
    {"name": "configure", "path": "/api/configure", "method": "POST"},
    {"name": "connectors", "path": "/api/connectors", "method": "POST"},
]


def _pascal(text: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", str(text))
    return "".join(p[:1].upper() + p[1:] for p in parts if p) or "Generic"


def _protocol_base(protocol: str, conn: dict) -> str:
    """Best-effort connection URI for the protocol (documentation only)."""
    p = (protocol or "").lower()
    host = conn.get("host", "")
    if p.startswith("modbus"):
        return f"modbus+tcp://{host}:{conn.get('port', 502)}"
    if p.startswith("opc"):
        return conn.get("endpoint_url") or f"opc.tcp://{host}:{conn.get('port', 4840)}"
    if p in ("s7", "snap7"):
        return f"s7://{host}/{conn.get('rack', 0)}/{conn.get('slot', 1)}"
    if p == "usb":
        return f"usb://{conn.get('vendor_id', '')}:{conn.get('product_id', '')}"
    return f"{p}://{host}" if host else f"{p}://"


class AssetInterfacesBuilder:
    def __init__(self, semantic_factory, element_factory):
        self.sf = semantic_factory
        self.ef = element_factory

    def _ref(self, iri: str | None):
        return self.sf.create_external_reference(iri) if iri else None

    def _term(self, t: "bindings.Term"):
        return self.ef.create_property(t.key, t.value, semantic_id=self._ref(t.iri))

    def _endpoint(self, base: str, content_type: str, extra: dict | None = None,
                  terms: list | None = None):
        items = [
            self.ef.create_property("base", base, semantic_id=self._ref(bindings.TD_NS + "baseURI")),
            self.ef.create_property("contentType", content_type,
                                    semantic_id=self._ref(bindings.HCTL_NS + "forContentType")),
        ]
        items += [self._term(t) for t in terms or []]
        for k, v in (extra or {}).items():
            items.append(self.ef.create_property(ids.id_short(k), v))
        items += self._security()
        return self.ef.create_collection("EndpointMetadata", items,
                                         semantic_id=self._ref(AID + "EndpointMetadata"))

    def _security(self):
        """IDTA 02017: even without security, list a nosec_sc definition and select it."""
        ef = self.ef
        nosec = ef.create_collection("nosec_sc", [
            ef.create_property("scheme", "nosec", semantic_id=self._ref(bindings.TD_NS + "scheme")),
        ], semantic_id=self._ref("https://www.w3.org/2019/wot/security#NoSecurityScheme"))
        definitions = ef.create_collection("securityDefinitions", [nosec],
                                           semantic_id=self._ref(bindings.TD_NS + "definesSecurityScheme"))
        security = model.SubmodelElementList(
            id_short="security",
            type_value_list_element=model.ReferenceElement,
            semantic_id=self._ref(bindings.TD_NS + "hasSecurityConfiguration"),
            value=[model.ReferenceElement(id_short=None, value=model.ExternalReference(
                (model.Key(model.KeyTypes.GLOBAL_REFERENCE, "nosec_sc"),)))],
        )
        return [security, definitions]

    def _forms(self, items: list):
        terms = [t if isinstance(t, bindings.Term) else bindings.Term(ids.id_short(t[0]), t[1])
                 for t in items]
        return self.ef.create_collection(
            "forms",
            [self._term(t) for t in terms if t.value is not None],
            semantic_id=self._ref(bindings.TD_NS + "hasForm"),
        )

    def _type(self, wot_type: str):
        return self.ef.create_property("type", wot_type, semantic_id=self._ref(RDF_TYPE))

    def _value_schema(self, dp: dict, wot_type: str) -> list:
        """What a value means and which values it can have: unit, min_max, enum, valueSemantics."""
        out = []
        if dp.get("unit"):
            out.append(self.ef.create_property("unit", dp["unit"], semantic_id=self._ref("https://schema.org/unitCode")))
        low, high = dp.get("min"), dp.get("max")
        if (low is not None or high is not None) and wot_type in ("number", "integer"):
            whole = wot_type == "integer"
            out.append(model.Range(
                id_short="min_max", value_type=model.datatypes.Integer if whole else model.datatypes.Float,
                min=None if low is None else (math.ceil(low) if whole else model.datatypes.Float(low)),
                max=None if high is None else (math.floor(high) if whole else model.datatypes.Float(high)),
                semantic_id=self._ref(AID + "minMaxRange"),
                supplemental_semantic_id=[self._ref(JSON_SCHEMA + term) for term, v in
                                          (("minimum", low), ("maximum", high)) if v is not None]))
        if dp.get("enum"):
            out.append(model.SubmodelElementList(
                id_short="enum", type_value_list_element=model.Property, value_type_list_element=model.datatypes.String,
                semantic_id=self._ref(JSON_SCHEMA + "enum"),
                value=[model.Property(id_short=None, value_type=model.datatypes.String, value=str(v))
                       for v in dp["enum"]]))
        if dp.get("semantic_id"):
            out.append(self.ef.create_reference_element("valueSemantics", self._ref(dp["semantic_id"]),
                                                        semantic_id=self._ref(AID + "valueSemantics")))
        return out

    def _payload_schema(self, dp: dict, wot_type: str, path: list[str]) -> list:
        """Schema elements of a payload in which `path` (JSON Pointer tokens) leads to the
        datapoint: nested `properties` for object members, `items` for array elements.

        AID 1.2 describes all elements of an array alike; the `key` inside `items` says
        which element the datapoint is (an addition of this project)."""
        ef = self.ef
        if not path:
            return [self._type(wot_type), *self._value_schema(dp, wot_type)]
        token, rest = path[0], path[1:]
        inner = self._payload_schema(dp, wot_type, rest)
        if token.isdigit():
            key = ef.create_property("key", token, semantic_id=self._ref(AID + "key"))
            return [self._type("array"),
                    ef.create_collection("items", [key, *inner], semantic_id=self._ref(JSON_SCHEMA + "items"))]
        id_short = ids.id_short(token)
        if id_short != token:
            inner = [ef.create_property("key", token, semantic_id=self._ref(AID + "key")), *inner]
        member = ef.create_collection(id_short, inner, semantic_id=self._ref(JSON_SCHEMA + "propertyName"))
        return [self._type("object"),
                ef.create_collection("properties", [member], semantic_id=self._ref(JSON_SCHEMA + "properties"))]

    def _property_affordance(self, dp: dict, forms, wot_type: str | None = None, path: list[str] | None = None):
        ef = self.ef
        wot_type = wot_type or bindings.json_type(dp.get("datatype", ""))
        return ef.create_collection(
            ids.id_short(dp.get("name", "datapoint")),
            [
                ef.create_property("key", dp.get("name", ""), semantic_id=self._ref(AID + "key")),
                ef.create_property("title", dp.get("description") or dp.get("name", ""),
                                   semantic_id=self._ref(bindings.TD_NS + "title")),
                *self._payload_schema(dp, wot_type, path or []),
                ef.create_property("observable", True, semantic_id=self._ref(bindings.TD_NS + "isObservable")),
                forms,
            ],
            semantic_id=self._ref(AID + "PropertyDefinition"),
            supplemental_semantic_ids=[self._ref(bindings.TD_NS + "name")],
        )

    def _interface(self, id_short, title, base, content_type, endpoint_extra, props, proto_ref,
                   endpoint_terms=None):
        ef, sf = self.ef, self.sf
        properties = ef.create_collection(
            "properties", props, semantic_id=sf.WOT_PROPERTY_AFFORDANCE
        )
        interaction = ef.create_collection(
            "InteractionMetadata",
            [properties],
            semantic_id=sf.INTERACTION_METADATA,
            supplemental_semantic_ids=[sf.WOT_INTERACTION_AFFORDANCE],
        )
        supplemental = [sf.WOT_THING_DESCRIPTION]
        if proto_ref is not None:
            supplemental.insert(0, proto_ref)
        return ef.create_collection(
            id_short,
            [
                ef.create_property("title", title, semantic_id=self._ref(bindings.TD_NS + "title")),
                self._endpoint(base, content_type, endpoint_extra, endpoint_terms),
                interaction,
            ],
            semantic_id=sf.INTERFACE,
            supplemental_semantic_ids=supplemental,
        )

    # --- gateway: REST management interface ---------------------------------

    def build_gateway(
        self, system_id: str, *, network: dict, endpoints: list | None = None
    ) -> model.Submodel:
        sf, ef = self.sf, self.ef
        endpoints = endpoints or DEFAULT_REST_ENDPOINTS
        base = ""
        if network and network.get("ip"):
            base = f"http://{network['ip']}:{network.get('port', '')}"

        read_props, actions = [], []
        for ep in endpoints:
            affordance = ef.create_collection(
                ids.id_short(ep["name"]),
                [
                    ef.create_property("key", ep["name"]),
                    self._forms([("href", ep["path"]), ("htv_methodName", ep["method"])]),
                ],
                semantic_id=(
                    sf.WOT_PROPERTY_AFFORDANCE
                    if ep["method"] == "GET"
                    else sf.WOT_ACTION_AFFORDANCE
                ),
            )
            (read_props if ep["method"] == "GET" else actions).append(affordance)

        interaction_children = []
        if read_props:
            interaction_children.append(
                ef.create_collection(
                    "properties", read_props, semantic_id=sf.WOT_PROPERTY_AFFORDANCE
                )
            )
        if actions:
            interaction_children.append(
                ef.create_collection("actions", actions, semantic_id=sf.WOT_ACTION_AFFORDANCE)
            )
        interaction = ef.create_collection(
            "InteractionMetadata",
            interaction_children,
            semantic_id=sf.INTERACTION_METADATA,
            supplemental_semantic_ids=[sf.WOT_INTERACTION_AFFORDANCE],
        )
        rest_iface = ef.create_collection(
            "InterfaceHTTP",
            [
                ef.create_property("title", "Edge Gateway REST API"),
                self._endpoint(base, "application/json"),
                interaction,
            ],
            semantic_id=sf.INTERFACE,
            supplemental_semantic_ids=[sf.HTTP_PROTOCOL, sf.WOT_THING_DESCRIPTION],
        )
        return model.Submodel(
            id_=ids.submodel_id(system_id, "AssetInterfacesDescription"),
            id_short="AssetInterfacesDescription",
            kind=model.ModellingKind.INSTANCE,
            semantic_id=sf.ASSET_INTERFACES_DESCRIPTION,
            submodel_element=[rest_iface],
        )

    # --- device: generic source protocol + MQTT -----------------------------

    def _source_interface(
        self, protocol: str, connection: dict, datapoints: list, interval: float | None = None
    ):
        encoder = bindings.ENCODERS.get((protocol or "").lower())
        if encoder:
            enc = encoder(connection, datapoints, interval)
            props = [
                self._property_affordance(dp, self._forms(terms), wot_type, path)
                for dp, terms, wot_type, path in zip(datapoints, enc.forms, enc.json_types,
                                                     enc.value_paths or [[]] * len(datapoints))
            ]
            return self._interface(
                self.source_interface_id(protocol),
                f"Device source ({protocol})",
                enc.base,
                enc.content_type,
                None,
                props,
                self.sf.create_external_reference(bindings.PROTOCOL_IRIS[protocol.lower()]),
                enc.endpoint_terms,
            )
        # Fallback for protocols without a binding: render the raw fields.
        base = _protocol_base(protocol, connection)
        props = []
        for dp in datapoints:
            src = dp.get("address") or {}
            items = [("href", base)] + [(k, v) for k, v in src.items()]
            if interval:
                # Polling period in ms, cf. the pollingTime form field of the
                # IDTA 02017 Modbus binding (modv:pollingTime).
                items.append(("pollingTime", int(round(interval * 1000))))
            props.append(self._property_affordance(dp, self._forms(items)))
        return self._interface(
            self.source_interface_id(protocol),
            f"Device source ({protocol})",
            base,
            "application/octet-stream",
            connection,
            props,
            self.sf.protocol_semantic(protocol),
        )

    def _mqtt_interface(self, datapoints: list, mqtt: dict):
        # UNS topics exist at the central broker, not at the local Docker broker.
        base = mqtt.get("public_broker_url", "")
        props = []
        for dp in datapoints:
            topic = dp.get("uns_topic") or dp.get("local_topic") or ""
            forms = self._forms(
                [
                    bindings.Term("href", topic, bindings.HCTL_NS + "hasTarget"),
                    bindings.Term("contentType", "application/json", bindings.HCTL_NS + "forContentType"),
                    bindings.Term("mqv_controlPacket", "subscribe", "https://www.w3.org/2019/wot/mqtt#ControlPacket"),
                ]
            )
            props.append(self._mqtt_affordance(dp, forms))
        return self._interface(
            "InterfaceMQTT",
            "Device data (MQTT)",
            base,
            "application/json",
            None,
            props,
            self.sf.MQTT_PROTOCOL,
        )

    def _nested(self, name: str, wot_type: str, schema: list, title: str):
        """A nested {property_name} of an object-schema datapoint (IDTA 02017 section 2.17-2.19)."""
        ef = self.ef
        items = [
            ef.create_property("title", title, semantic_id=self._ref(bindings.TD_NS + "title")),
            self._type(wot_type),
            *schema,
        ]
        return ef.create_collection(name, items, semantic_id=self._ref(JSON_SCHEMA + "propertyName"))

    def _mqtt_affordance(self, dp: dict, forms):
        """The adapters publish {"value": <reading>, "ts": <unix seconds>}, so the MQTT
        datapoint is an object schema with two nested properties, not a bare scalar. A sink
        with payload "value" publishes the bare value, and is described as such."""
        ef = self.ef
        name = dp.get("name", "")
        wot_type = bindings.json_type(dp.get("datatype", ""))
        if dp.get("payload") == "value":
            return self._property_affordance(dp, forms, wot_type)
        nested = ef.create_collection("properties", [
            self._nested("value", wot_type, self._value_schema(dp, wot_type), dp.get("description") or name),
            self._nested("ts", "number", self._value_schema({"unit": "s"}, "number"), "Acquisition time at the gateway, seconds since the Unix epoch"),
        ], semantic_id=self._ref(JSON_SCHEMA + "properties"))
        return ef.create_collection(
            ids.id_short(name or "datapoint"),
            [
                ef.create_property("key", name, semantic_id=self._ref(AID + "key")),
                ef.create_property("title", dp.get("description") or name,
                                   semantic_id=self._ref(bindings.TD_NS + "title")),
                self._type("object"),
                ef.create_property("observable", True, semantic_id=self._ref(bindings.TD_NS + "isObservable")),
                forms,
                nested,
            ],
            semantic_id=self._ref(AID + "PropertyDefinition"),
            supplemental_semantic_ids=[self._ref(bindings.TD_NS + "name")],
        )

    @staticmethod
    def source_interface_id(protocol: str) -> str:
        """idShort of the device's source interface (referenced by the interface mapping)."""
        if (protocol or "").lower() == "mqtt":
            return "InterfaceMQTTSource"  # InterfaceMQTT is what the gateway publishes
        return f"Interface{_pascal(protocol)}"

    def build_device(
        self,
        system_id: str,
        *,
        datapoints: list,
        mqtt: dict,
        protocol: str,
        connection: dict,
        interval: float | None = None,
        published: list | None = None,
    ) -> model.Submodel:
        """datapoints: what the gateway reads (source interface). published: what it
        publishes (MQTT interface), the sinks of the interface mapping; defaults to the
        datapoints when the gateway publishes them as read."""
        interfaces = [
            self._source_interface(protocol, connection, datapoints, interval),
            self._mqtt_interface(datapoints if published is None else published, mqtt),
        ]
        return model.Submodel(
            id_=ids.submodel_id(system_id, "AssetInterfacesDescription"),
            id_short="AssetInterfacesDescription",
            kind=model.ModellingKind.INSTANCE,
            semantic_id=self.sf.ASSET_INTERFACES_DESCRIPTION,
            submodel_element=interfaces,
        )
