"""
A Beckhoff ADS client (pyads) with a polling subscribe().

The PLC only answers AMS Net IDs it has a route for: add a route to this gateway in
TwinCAT (SYSTEM > Routes) with the gateway's IP address and local AMS Net ID.
"""

import asyncio
import ctypes
import logging
import socket

import pyads

from .decoding import ads_decode, ads_read_size
from .models import ADSClientConfig

logger = logging.getLogger(__name__)

# ADS errors that mean "the connection is gone" rather than "this variable is wrong":
# target port/machine not found, port not connected/disabled, timeout, port closed.
_LINK_ERRORS = {6, 7, 18, 19, 1861, 1864, 1792 + 0x48}
# Handles are invalid after a PLC download or online change: get new ones and retry.
_STALE_HANDLE = {1795, 1809}


def _own_ip(target: str) -> str:
    """The local address used to reach the PLC (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((target, 48898))
        return s.getsockname()[0]


class ADSClient:
    """Datapoints carry dp['address'] = {symbol} or {index_group, index_offset}, plus
    length for STRING/WSTRING; dp['datatype'] is the IEC 61131-3 type."""

    def __init__(self, config: ADSClientConfig):
        self.config = config
        self.connection: pyads.Connection | None = None
        self._handles: dict[str, int] = {}

    # ----------------------------
    # Connection / Disconnection
    # ----------------------------

    def _open(self):
        c = self.config
        if not pyads.utils.platform_is_windows():
            local = c.local_ams_net_id or f"{_own_ip(c.host)}.1.1"
            pyads.open_port()
            pyads.set_local_address(local)
            pyads.close_port()
        self._handles.clear()
        # pyads resolves host names only when the Net ID is given; address by IP.
        self.connection = pyads.Connection(c.target_net_id, c.ams_port, socket.gethostbyname(c.host))
        self.connection.open()
        self.connection.set_timeout(c.timeout * 1000)
        try:
            # open() does not talk to the PLC; a state read shows that the route works.
            self.connection.read_state()
        except pyads.ADSError as e:
            self._close()
            raise ConnectionError(
                f"no ADS answer from {c.target_net_id}:{c.ams_port} at {c.host} "
                f"(is there a route to this gateway in the PLC?): {e}") from e

    def _close(self):
        connection, self.connection = self.connection, None
        self._handles.clear()
        if connection is not None:
            try:
                connection.close()
            except pyads.ADSError as e:
                logger.warning(f"Closing the ADS connection failed: {e}")

    async def connect(self):
        await asyncio.to_thread(self._open)
        logger.info(f"Connected to ADS {self.config.target_net_id}:{self.config.ams_port}")

    async def disconnect(self):
        await asyncio.to_thread(self._close)

    # ----------------------------
    # Read
    # ----------------------------

    def _read_raw(self, address: dict, size: int) -> bytes:
        buffer = ctypes.c_ubyte * size
        symbol = address.get("symbol")
        if not symbol:
            return bytes(self.connection.read(address["index_group"], address["index_offset"], buffer))
        if symbol not in self._handles:
            self._handles[symbol] = self.connection.get_handle(symbol)
        return bytes(self.connection.read_by_name("", buffer, handle=self._handles[symbol]))

    def read_datapoint(self, dp: dict):
        """Read and decode one datapoint (blocking)."""
        if self.connection is None:
            raise ConnectionError("Not connected to the ADS device")
        address = dp.get("address") or {}
        size = ads_read_size(dp["datatype"], address.get("length") or 80)
        try:
            raw = self._read_raw(address, size)
        except pyads.ADSError as e:
            if e.err_code not in _STALE_HANDLE or address.get("symbol") not in self._handles:
                raise
            self._handles.pop(address["symbol"])
            raw = self._read_raw(address, size)
        return ads_decode(raw, dp["datatype"])

    # ----------------------------
    # Subscribe (poll loop)
    # ----------------------------

    async def subscribe(self, datapoints, on_value, interval=2.0):
        """Read every datapoint once per `interval` seconds and hand each value to
        on_value(dp, value). A lost connection is raised so the Connector reconnects;
        any other read error is logged and the datapoint is tried again next time."""
        while True:
            for dp in datapoints:
                try:
                    on_value(dp, await asyncio.to_thread(self.read_datapoint, dp))
                except pyads.ADSError as e:
                    if e.err_code in _LINK_ERRORS:
                        raise ConnectionError(f"ADS connection lost: {e}") from e
                    logger.error(f"ADS read failed for {dp.get('name')}: {e}")
            await asyncio.sleep(interval)
