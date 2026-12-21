import asyncio
from enum import Enum
import logging
from typing import Optional

from aiohttp import (
    ClientConnectionError,
    ClientError,
    ClientResponse,
    ClientSession,
    ServerTimeoutError,
)

from innova_controls.constants import CMD_STATUS, CONNECTION_TIMEOUT

_LOGGER = logging.getLogger(__name__)

RETRY_ATTEMPTS = 2
RETRY_DELAY = 2


class NetWorkFunctions:
    _attempts = RETRY_ATTEMPTS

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

    async def _request(self, method: str, url: str, **kwargs) -> ClientResponse:
        """Send a request, retrying on connection errors and timeouts.

        The body is read before returning so callers can use json()/text()
        without another network round trip.
        """
        for attempt in range(1, self._attempts + 1):
            try:
                r = await self._http_session.request(
                    method,
                    url,
                    headers=self._headers,
                    timeout=CONNECTION_TIMEOUT,
                    **kwargs,
                )
                await r.read()
                return r
            except (ClientConnectionError, asyncio.TimeoutError) as e:
                if attempt == self._attempts:
                    raise
                _LOGGER.debug(
                    "Request to %s failed (%s), retrying in %ss", url, e, RETRY_DELAY
                )
                await asyncio.sleep(RETRY_DELAY)

    async def send_command(self, command, data=None, json=None) -> bool:
        cmd_url = f"{self._api_url}/{command}"
        try:
            r = await self._request("POST", cmd_url, data=data, json=json)

            if r.status == 200:
                result = await r.json(content_type=r.content_type)
                if result["success"]:
                    return True
            return False
        except ServerTimeoutError:
            return False
        except ClientConnectionError:
            return False
        except Exception as e:
            _LOGGER.error("Error while sending command %s: %s", cmd_url, e)
            return False

    async def get_status(self) -> dict:
        status_url = f"{self._api_url}/{CMD_STATUS}"
        try:
            r = await self._request("GET", status_url)
            data: dict = await r.json(content_type=r.content_type)
            if data and data["success"] and "RESULT" in data:
                return data
            else:
                _LOGGER.error(
                    "Error contacting the unit with response %s", await r.text()
                )
                return None
        except Exception as e:
            _LOGGER.error("Error getting status %s: %s", status_url, e)
            return None


class Acknowledgement(Enum):
    """What the response says, independently of the actual device state."""

    ACKNOWLEDGED = "acknowledged"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class VerifiedTransport(NetWorkFunctions):
    """Use strict replies and let the caller decide when a retry is safe."""

    _attempts = 1

    async def send_command(self, command, data=None, json=None) -> bool:
        """Keep the original boolean interface for existing callers."""
        result = await self.post_command(command, data=data, json=json)
        return result is Acknowledgement.ACKNOWLEDGED

    async def post_command(self, command, data=None, json=None) -> Acknowledgement:
        """Return the acknowledgement independently of the observed status."""
        try:
            response = await self._request(
                "POST",
                f"{self._api_url}/{command}",
                data=data,
                json=json,
            )
            if response.status != 200:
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
        """Return a successful status response or None."""
        try:
            response = await self._request("GET", f"{self._api_url}/{CMD_STATUS}")
            if response.status != 200:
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
