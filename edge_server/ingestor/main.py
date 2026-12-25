"""
Event-driven TimescaleDB ingestion.

Subscribes once to the wildcard `uns/#` (covers all current + future device
topics, no broker restart) and to BaSyx submodel events. Device AID
create/update events (diff-gated) populate `topic_map`; delete events (and
datapoints dropped from an AID) remove their mappings. Data messages are looked
up and inserted into `measurements`. The AAS is the config source; telemetry only
flows into it for devices that have an AIMC (see aimc.py).
"""

import hashlib
import json
import logging
import time

import httpx
import paho.mqtt.client as mqtt

from . import config
from .aimc import LiveValues, is_aimc
from .aid_parser import _device_from_id, parse_aid
from .mapping_parser import ID_SHORT as PIMC, id_short, parse_pimc
from .timescale import Timescale

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("ingestor")

ts = Timescale(config.TS_DSN)
live = LiveValues(config.BASYX_URL, config.LIVE_VALUE_INTERVAL)
_signatures: dict[str, str] = {}  # device -> schema signature (diff-gate)
_lineage: dict[str, list[dict]] = {}  # device -> sinks of its interface mapping (PIMC)


def apply_lineage(device: str) -> int:
    """Record, per topic, the source properties and transform from the device's PIMC.

    The PIMC and the AID arrive as separate events in either order, so this runs
    after each of them; a sink whose topic is not known yet is applied later.
    """
    sinks = _lineage.get(device)
    if not sinks:
        return 0
    topics = {id_short(dp): topic for dp, topic in ts.device_topics(device).items()}
    n = 0
    for sink in sinks:
        topic = topics.get(sink["sink"])
        if topic:
            ts.set_lineage(topic, {k: sink[k] for k in ("sources", "transform", "lua", "payload")})
            n += 1
    return n


def apply_pimc(submodel: dict) -> None:
    sinks = parse_pimc(submodel)
    if not sinks:
        return
    device = sinks[0]["device"]
    if _lineage.get(device) == sinks:
        return
    _lineage[device] = sinks
    log.info("interface mapping: device=%s sinks=%d (lineage on %d topics)", device, len(sinks), apply_lineage(device))


def apply_aid(submodel: dict) -> None:
    if not config.AUTO_MAPPING_ENABLED:
        return
    if (submodel or {}).get("idShort") == PIMC:
        apply_pimc(submodel)
        return
    if is_aimc(submodel):
        live.configure(submodel)
        return
    points = parse_aid(submodel)
    if not points:
        return
    device = points[0]["device"]
    sig = hashlib.sha256(
        json.dumps(sorted((p["uns_topic"], p["datatype"], p["unit"]) for p in points)).encode()
    ).hexdigest()
    if _signatures.get(device) == sig:
        return  # no real change -> no churn
    for p in points:
        ts.upsert_topic({"topic": p["uns_topic"], **p})
    removed = ts.remove_device_topics(device, keep={p["uns_topic"] for p in points})
    _signatures[device] = sig  # Only mark applied after all database writes succeed.
    log.info("configured ingestion: device=%s datapoints=%d (removed %d)", device, len(points), removed)
    apply_lineage(device)


def remove_aid(submodel: dict) -> None:
    if (submodel or {}).get("idShort") == PIMC:
        _lineage.pop(_device_from_id(submodel.get("id", "")), None)
        return
    live.remove((submodel or {}).get("id", ""))
    if not submodel or submodel.get("idShort") != "AssetInterfacesDescription":
        return
    device = _device_from_id(submodel.get("id", ""))
    _signatures.pop(device, None)
    removed = ts.remove_device_topics(device)
    if removed:
        log.info("device AID deleted: device=%s, removed %d mapping(s)", device, removed)


def backfill() -> None:
    if not config.AUTO_MAPPING_ENABLED:
        return
    try:
        r = httpx.get(f"{config.BASYX_URL}/submodels", timeout=10)
        r.raise_for_status()
        for sm in r.json().get("result", []):
            apply_aid(sm)
    except Exception:
        log.exception("backfill failed")


def _sample(payload) -> tuple[object, float | None]:
    """Split a message into (value, timestamp).

    Adapters publish {"value": ..., "ts": <unix seconds>}; a device publishing
    natively may send a bare JSON value (e.g. 21.5) or an object without "value".
    """
    if isinstance(payload, dict) and "value" in payload:
        stamp = payload.get("ts")
        return payload["value"], stamp if isinstance(stamp, (int, float)) else None
    return payload, None


def on_message(client, userdata, msg) -> None:
    # Never let an exception escape: paho re-raises callback exceptions in its
    # network thread, which would silently stop all ingestion.
    try:
        if msg.topic.startswith("sm-repository/"):
            if not config.AUTO_MAPPING_ENABLED:
                return
            if "/submodelElements/" in msg.topic:
                return  # single elements, e.g. the live values written by aimc.py
            submodel = json.loads(msg.payload)
            if msg.topic.endswith("/deleted"):
                remove_aid(submodel)
            else:
                apply_aid(submodel)
                live.restore((submodel or {}).get("id", ""))
            return
        # data plane
        try:
            payload = json.loads(msg.payload)
        except ValueError:
            log.debug("skipping non-JSON message on %s", msg.topic)
            return
        value, stamp = _sample(payload)
        meta = ts.lookup(msg.topic) or {}
        ts.insert(msg.topic, value, meta.get("device"), meta.get("datapoint"), meta.get("unit"), stamp)
        if meta.get("datapoint"):
            live.on_message(meta.get("device"), id_short(meta["datapoint"]), payload)
    except Exception:
        log.exception("message handling failed: %s", msg.topic)


def on_connect(client, userdata, flags, reason_code, properties) -> None:
    if reason_code.is_failure:
        log.error("MQTT connect failed: %s", reason_code)
        return
    # (Re)subscribe on every connect so a broker restart doesn't end ingestion.
    if config.AUTO_MAPPING_ENABLED:
        client.subscribe(config.EVENT_TOPIC)
    client.subscribe(config.DATA_TOPIC)
    log.info("subscribed: %s, %s", config.EVENT_TOPIC, config.DATA_TOPIC)


def main() -> None:
    ts.connect()
    backfill()
    if config.AUTO_MAPPING_ENABLED:
        live.start()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="timescale-ingestor")
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(config.BROKER_HOST, config.BROKER_PORT)
    client.loop_start()

    while True:
        time.sleep(config.REFRESH_INTERVAL)
        backfill()  # periodic safety net


if __name__ == "__main__":
    main()
