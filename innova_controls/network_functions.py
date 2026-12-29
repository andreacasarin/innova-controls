import asyncio
from collections.abc import Callable
from enum import Enum
import logging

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

    def __init__(
        self,
        session: ClientSession,
        host: str,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> None:
        super().__init__(session, host)
        self.cancelled = cancelled
        self.replies: list[Acknowledgement] = []

    async def _request_json(self, method: str, command: str, **kwargs) -> dict | None:
        try:
            url = f"{self._api_url}/{command}"
            response = await self._request(method, url, **kwargs)
            if response.status != 200:
                return None
            data = await response.json(content_type=response.content_type)
        except (ClientError, OSError, ValueError) as exc:
            _LOGGER.debug("%s response unavailable (%s)", method, type(exc).__name__)
            return None
        return data if isinstance(data, dict) else None

    async def get_status(self) -> dict | None:
        return await self._request_json("GET", CMD_STATUS)

    async def send_command(self, command, data=None, json=None) -> bool:
        """Check cancellation before each step of a compound command."""
        if self.cancelled():
            return False
        # A 307 or 308 could otherwise replay the POST before verification.
        result = await self._request_json(
            "POST", command, allow_redirects=False, data=data, json=json
        )
        success = result.get("success") if result else None
        if success is True:
            reply = Acknowledgement.ACKNOWLEDGED
        elif success is False:
            reply = Acknowledgement.REJECTED
        else:
            reply = Acknowledgement.UNKNOWN
        self.replies.append(reply)
        return success is True
