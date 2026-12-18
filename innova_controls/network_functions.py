"""Single-attempt HTTP operations for Innova devices."""

import asyncio
from enum import Enum
import logging
from typing import Optional

from aiohttp import ClientError, ClientSession

from innova_controls.constants import CMD_STATUS, CONNECTION_TIMEOUT

_LOGGER = logging.getLogger(__name__)


class Acknowledgement(Enum):
    """What the response says, independently of the actual device state."""

    ACKNOWLEDGED = "acknowledged"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class NetWorkFunctions:
    def __init__(
        self,
        http_session: ClientSession,
        host: str = None,
        serial: str = None,
        uid: str = None,
    ) -> None:

        self._http_session = http_session

        if host is not None:
            # Setup for local mode
            _LOGGER.debug("Setting up local mode")
            self._api_url = f"http://{host}/api/v/1"
            self._headers = None
        else:
            # Setup for cloud mode
            _LOGGER.debug("Setting up cloud mode")
            self._api_url = "http://innovaenergie.cloud/api/v/1"
            self._headers = {"X-serial": serial, "X-UID": uid}

    async def send_command(self, command, data=None, json=None) -> bool:
        """Keep the original boolean interface for existing callers."""
        result = await self.post_command(command, data=data, json=json)
        return result is Acknowledgement.ACKNOWLEDGED

    async def post_command(self, command, data=None, json=None) -> Acknowledgement:
        """Never replay an ambiguous POST at the transport layer."""
        try:
            response = await self._http_session.post(
                f"{self._api_url}/{command}",
                data=data,
                json=json,
                headers=self._headers,
                timeout=CONNECTION_TIMEOUT,
            )
            if response.status != 200:
                response.release()
                return Acknowledgement.UNKNOWN
            result = await response.json(content_type=response.content_type)
        except (ClientError, asyncio.TimeoutError, ValueError, OSError) as exc:
            _LOGGER.debug("Command response unavailable (%s)", type(exc).__name__)
            return Acknowledgement.UNKNOWN

        if isinstance(result, dict):
            if result.get("success") is True:
                return Acknowledgement.ACKNOWLEDGED
            if result.get("success") is False:
                return Acknowledgement.REJECTED
        return Acknowledgement.UNKNOWN

    async def get_status(self) -> Optional[dict]:
        """Read once. The caller owns retry timing and the overall deadline."""
        try:
            response = await self._http_session.get(
                f"{self._api_url}/{CMD_STATUS}",
                headers=self._headers,
                timeout=CONNECTION_TIMEOUT,
            )
            if response.status != 200:
                response.release()
                return None
            data = await response.json(content_type=response.content_type)
        except (ClientError, asyncio.TimeoutError, ValueError, OSError) as exc:
            _LOGGER.debug("Status response unavailable (%s)", type(exc).__name__)
            return None

        if (
            isinstance(data, dict)
            and data.get("success") is True
            and isinstance(data.get("RESULT"), dict)
        ):
            return data
        return None
