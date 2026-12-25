"""Registration service — the single hub that turns inputs into AAS.

Inputs: a discovered gateway manifest + network info (register_gateway), or a Web
UI device config (provision_device, which forwards to the gateway then re-syncs).
The manifest's `configured_connectors` is the source of truth; register_gateway
idempotently rebuilds the gateway AAS (incl. topology) and each device's AAS.
"""

import logging

import httpx

from . import config
from .aas import ids
from .aas.aas_builder import AASBuilder
from .aas.asset_interfaces_builder import AssetInterfacesBuilder
from .aas.digital_nameplate_builder import DigitalNameplateBuilder
from .aas.element_factory import AASElementFactory
from .aas.hierarchical_structures_builder import HierarchicalStructuresBuilder
from .aas.interface_mapping import InterfaceMappingBuilder, published_points
from .aas.operational_data import SUBMODELS as LIVE_SUBMODELS, OperationalDataBuilder
from .aas.semantic_ids import SemanticIdFactory
from .aas.software_nameplate_builder import SoftwareNameplateBuilder
from .aas.time_series_builder import TimeSeriesBuilder
from .basyx_client import delete_shell_with_submodels, delete_submodel, upsert_shell, upsert_submodel

log = logging.getLogger("registration")


def _uns_topic(local_topic: str, uns_prefix: str) -> str:
    """Mirror the gateway's Mosquitto bridge remap exactly.

    The bridge forwards local `devices/#` to the remote prefix `<uns_prefix>/`,
    keeping the FULL local topic, so `devices/line1/temp` becomes
    `<uns_prefix>/devices/line1/temp` (the `devices/` segment is kept).
    """
    if not local_topic:
        return ""
    return f"{uns_prefix}/{local_topic}" if uns_prefix else local_topic


class RegistrationService:
    def __init__(self) -> None:
        sf = SemanticIdFactory()
        ef = AASElementFactory
        self.nameplate = DigitalNameplateBuilder(sf, ef)
        self.software = SoftwareNameplateBuilder(sf, ef)
        self.aid = AssetInterfacesBuilder(sf, ef)
        self.hs = HierarchicalStructuresBuilder(sf, ef)
        self.shell = AASBuilder(sf, ef)
        self.timeseries = TimeSeriesBuilder(sf, ef)
        self.mapping = InterfaceMappingBuilder(sf, ef)
        self.live = OperationalDataBuilder()

    @staticmethod
    def _gateway_mqtt(manifest: dict) -> dict:
        m = manifest.get("mqtt", {})
        b = manifest.get("bridge", {})
        return {
            "broker_host": m.get("local_broker_host", ""),
            "broker_port": m.get("local_broker_port", ""),
            "base_topic": m.get("local_base_topic", ""),
            "uns_prefix": b.get("uns_prefix", ""),
            "public_broker_url": config.PUBLIC_MQTT_URL or (
                f"mqtt://{b['server_ip']}:1883" if b.get("server_ip") else ""),
        }

    def _enrich_datapoints(self, datapoints: list, mqtt: dict) -> list:
        out = []
        for dp in datapoints or []:
            dp = dict(dp)
            dp.setdefault(
                "uns_topic",
                _uns_topic(dp.get("local_topic", ""), mqtt["uns_prefix"]),
            )
            out.append(dp)
        return out

    def _build_device(self, gateway_serial: str, connector: dict, mqtt: dict):
        gsys = ids.gateway_system_id(gateway_serial)
        device_key = connector.get("device_key") or connector.get("device_id")
        dsys = ids.device_system_id(gateway_serial, device_key)
        datapoints = connector.get("datapoints", [])
        # What the gateway publishes: the datapoints as read, or the sinks of the
        # interface mapping (renamed, scaled, converted) when the connector has one.
        published = self._enrich_datapoints(published_points(connector), mqtt)

        # Optional real-world identity supplied via the Web UI / provision payload.
        serial_number = connector.get("serial_number") or device_key
        product_designation = (
            connector.get("model") or connector.get("device_id") or device_key
        )

        nameplate = self.nameplate.build(
            dsys,
            manufacturer=connector.get("manufacturer", "Unknown"),
            product_designation=product_designation,
            serial_number=serial_number,
        )
        aid = self.aid.build_device(
            dsys,
            datapoints=datapoints,
            published=published,
            mqtt=mqtt,
            protocol=connector.get("protocol", ""),
            connection=connector.get("connection", {}),
            interval=connector.get("interval"),
        )
        mapping = self.mapping.build(
            dsys,
            connector=connector,
            source_interface=self.aid.source_interface_id(connector.get("protocol", "")),
            executor_aas_id=ids.aas_id(gsys),
        )
        hs = self.hs.build_device(
            dsys,
            device_global_asset_id=ids.asset_id(dsys),
            gateway_system_id=gsys,
            gateway_global_asset_id=ids.asset_id(gsys),
        )
        submodels = [nameplate, aid, mapping, hs]
        submodel_names = ["Nameplate", "AssetInterfacesDescription", mapping.id_short, "HierarchicalStructures"]
        submodels.append(self.timeseries.build(dsys, datapoints=published, api_base=config.public_api_base()))
        submodel_names.append("TimeSeries")

        if connector.get("live_values"):
            submodels += self.live.build(dsys, published)
            submodel_names += LIVE_SUBMODELS

        # Software Nameplate only if the device actually reports SW/firmware.
        fw = connector.get("firmware_version")
        sw = connector.get("software_components")
        if self.software.has_content(fw, sw):
            submodels.append(
                self.software.build(dsys, firmware_version=fw, software_components=sw)
            )
            submodel_names.append("SoftwareNameplate")

        shell = self.shell.build(
            dsys,
            serial_number=serial_number,
            submodel_names=submodel_names,
            network=None,
        )
        return submodels, shell

    async def register_gateway(self, manifest: dict, network: dict | None = None) -> dict:
        """Build + upsert the gateway AAS and each connected device's AAS."""
        serial = manifest["serial_number"]
        gsys = ids.gateway_system_id(serial)
        mqtt = self._gateway_mqtt(manifest)
        connectors = manifest.get("configured_connectors", [])

        devices_for_hs = []
        device_objs = []
        for c in connectors:
            device_key = c.get("device_key") or c.get("device_id")
            dsys = ids.device_system_id(serial, device_key)
            devices_for_hs.append(
                {
                    "id_short": ids.id_short(device_key),
                    "global_asset_id": ids.asset_id(dsys),
                    "system_id": dsys,
                }
            )
            device_objs.append(self._build_device(serial, c, mqtt))

        nameplate = self.nameplate.build(
            gsys,
            manufacturer=manifest.get("manufacturer", ""),
            product_designation=manifest.get("hardware_model", ""),
            serial_number=serial,
        )
        software = self.software.build(
            gsys,
            firmware_version=manifest.get("firmware_version"),
            software_components=manifest.get("software_components"),
        )
        aid = self.aid.build_gateway(gsys, network=network or {})
        hs = self.hs.build_gateway(
            gsys, gateway_global_asset_id=ids.asset_id(gsys), devices=devices_for_hs
        )
        shell = self.shell.build(
            gsys,
            serial_number=serial,
            submodel_names=[
                "Nameplate",
                "SoftwareNameplate",
                "AssetInterfacesDescription",
                "HierarchicalStructures",
            ],
            network=network,
        )

        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT) as client:
            for sm in (nameplate, software, aid, hs):
                await upsert_submodel(client, sm)
            await upsert_shell(client, shell)
            for sms, dshell in device_objs:
                for sm in sms:
                    await upsert_submodel(client, sm)
                await upsert_shell(client, dshell)

        log.info("registered gateway serial=%s (%d devices)", serial, len(connectors))
        return {
            "gateway_aas_id": ids.aas_id(gsys),
            "device_aas_ids": [
                ids.aas_id(ids.device_system_id(serial, c.get("device_key") or c.get("device_id")))
                for c in connectors
            ],
        }

    async def provision_device(self, gateway_record: dict, device_config: dict) -> dict:
        """Forward a Web UI device config to the gateway, then re-sync the AAS.

        gateway_record: the in-memory registry record (ip/port/manifest/...).
        device_config:  simple shape {device_id, protocol, address, datapoints[]}.
        """
        ip, port = gateway_record.get("ip"), gateway_record.get("port")
        if not ip or not port:
            raise ValueError("gateway has no reachable address")

        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT) as client:
            r = await client.post(f"http://{ip}:{port}/api/connectors", json=device_config)
            r.raise_for_status()
            # Re-fetch the manifest so configured_connectors is authoritative.
            m = await client.get(f"http://{ip}:{port}/api/manifest")
            m.raise_for_status()
            manifest = m.json()

        network = {
            "ip": ip,
            "port": port,
            "hostname": gateway_record.get("hostname"),
            "gateway_id": gateway_record.get("gateway_id"),
        }
        result = await self.register_gateway(manifest, network)
        await self._drop_live_values(gateway_record, manifest)
        # Keep the registry's cached manifest in sync (so /api/devices is current).
        gateway_record["manifest"] = manifest
        gateway_record["device_count"] = len(manifest.get("configured_connectors", []))
        result["connector"] = r.json()
        return result

    async def _drop_live_values(self, gateway_record: dict, manifest: dict) -> None:
        """Delete the live-value submodels of devices that had `live_values` and no longer do:
        their shell no longer refers to them, but the ingestor would go on filling them."""
        def with_live_values(m: dict | None) -> set[str]:
            return {c.get("device_key") or c.get("device_id")
                    for c in (m or {}).get("configured_connectors", []) if c.get("live_values")}

        stale = with_live_values(gateway_record.get("manifest")) - with_live_values(manifest)
        if not stale:
            return
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT) as client:
            for device_key in stale:
                dsys = ids.device_system_id(manifest["serial_number"], device_key)
                for name in LIVE_SUBMODELS:
                    await delete_submodel(client, ids.submodel_id(dsys, name))

    async def deprovision_device(self, gateway_record: dict, device_key: str) -> dict:
        """Remove a connector from the gateway, delete its AAS, and re-sync.

        Forwards a DELETE to the gateway, deletes the device's shell + submodels
        from BaSyx, then rebuilds the gateway AAS (so topology drops the device)
        from the refreshed manifest.
        """
        ip, port = gateway_record.get("ip"), gateway_record.get("port")
        if not ip or not port:
            raise ValueError("gateway has no reachable address")
        serial = gateway_record.get("serial_number")

        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT) as client:
            r = await client.delete(f"http://{ip}:{port}/api/connectors/{device_key}")
            # A 404 is ambiguous: either the gateway already dropped this connector
            # (fine, idempotent), or the agent is too old to have the DELETE route
            # at all. Don't raise on it here — the manifest check below is the real
            # source of truth.
            if r.status_code != 404:
                r.raise_for_status()
            # Re-fetch the manifest so configured_connectors is authoritative.
            m = await client.get(f"http://{ip}:{port}/api/manifest")
            m.raise_for_status()
            manifest = m.json()

        # Verify the gateway actually removed it. If it's still in the manifest the
        # delete didn't take effect (e.g. an older agent without the DELETE route);
        # bail out *before* touching the AAS, otherwise the rebuild below would just
        # re-create the device we set out to delete.
        still_present = any(
            (c.get("device_key") or c.get("device_id")) == device_key
            for c in manifest.get("configured_connectors", [])
        )
        if still_present:
            raise ValueError(
                f"gateway still reports connector {device_key} after delete — the "
                "gateway agent is likely out of date (missing DELETE /api/connectors)"
            )

        # Drop the device's own AAS (shell + submodels). The gateway AAS is rebuilt
        # below from the now-shorter manifest, which also prunes the topology link.
        if serial:
            dsys = ids.device_system_id(serial, device_key)
            await delete_shell_with_submodels(ids.aas_id(dsys))

        network = {
            "ip": ip,
            "port": port,
            "hostname": gateway_record.get("hostname"),
            "gateway_id": gateway_record.get("gateway_id"),
        }
        await self.register_gateway(manifest, network)
        gateway_record["manifest"] = manifest
        gateway_record["device_count"] = len(manifest.get("configured_connectors", []))
        return {"device_key": device_key, "removed": True}


registration_service = RegistrationService()
