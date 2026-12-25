"""
An HTTP(S) client that polls REST resources of a device and picks values out of the
JSON they return.
"""

import asyncio
import logging

import httpx

from .decoding import json_cast, json_select, parse_payload, parse_pointer
from .models import HTTPClientConfig

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs every request


class HTTPClient:
    """Datapoints carry dp['address'] = {path, value_path}: the resource relative to the
    base URL and a JSON Pointer into its response. Datapoints that share a resource are
    served from one request per cycle."""

    def __init__(self, config: HTTPClientConfig):
        self.config = config
        self.client: httpx.AsyncClient | None = None

    def _url(self, path: str) -> str:
        return f"{self.config.base_url.rstrip('/')}/{path.lstrip('/')}"

    async def connect(self):
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=self.config.timeout, verify=self.config.verify_tls,
                                            follow_redirects=True)
        try:
            # Any answer, also a 404 on the base URL, shows that the device is there.
            await self.client.get(self.config.base_url)
        except httpx.TimeoutException as e:
            raise ConnectionError(f"timeout connecting to {self.config.base_url}") from e
        except httpx.TransportError as e:
            raise ConnectionError(f"cannot reach {self.config.base_url}: {e}") from e

    async def disconnect(self):
        if self.client is not None:
            client, self.client = self.client, None
            await client.aclose()

    async def read(self, path: str):
        """GET one resource and parse its body."""
        if self.client is None:
            raise ConnectionError("HTTP client is not connected")
        try:
            response = await self.client.get(self._url(path))
        except httpx.TransportError as e:
            raise ConnectionError(f"HTTP request failed: {e or type(e).__name__}") from e
        response.raise_for_status()
        return parse_payload(response.content)

    async def subscribe(self, datapoints, on_value, interval=2.0):
        """GET every resource once per `interval` seconds. A device that stops answering
        is raised so the Connector reconnects; an HTTP error status or a payload without
        the expected value is logged."""
        resources: dict[str, list] = {}
        for dp in datapoints:
            address = dp["address"]
            resources.setdefault(address["path"], []).append((dp, parse_pointer(address.get("value_path", ""))))
        while True:
            for path, wanted in resources.items():
                try:
                    document = await self.read(path)
                except httpx.HTTPStatusError as e:
                    logger.error(f"HTTP {e.response.status_code} for {path}")
                    continue
                for dp, tokens in wanted:
                    try:
                        value = json_cast(json_select(document, tokens), dp["datatype"])
                    except (LookupError, ValueError, TypeError) as e:
                        logger.error(f"HTTP value {dp.get('name')} from {path}: {e}")
                        continue
                    on_value(dp, value)
            await asyncio.sleep(interval)
