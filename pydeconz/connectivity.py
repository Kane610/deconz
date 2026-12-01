"""HTTP transport for the deCONZ API."""

import logging
from typing import Any

import aiohttp

from .errors import RequestError, ResponseError
from .models.configuration import ConnectionConfiguration

LOGGER = logging.getLogger(__name__)


class Connectivity:
    """Send HTTP requests using caller-owned connection settings."""

    def __init__(self, config: ConnectionConfiguration) -> None:
        """Store the gateway connection settings."""
        self.config = config

    async def request(
        self,
        method: str,
        url: str,
        json: dict[str, Any] | None = None,
    ) -> Any:
        """Send a request and decode its JSON response."""
        LOGGER.debug(
            "Sending %s request to %s:%s", method, self.config.host, self.config.port
        )

        try:
            async with self.config.session.request(method, url, json=json) as res:
                if res.content_type != "application/json":
                    raise ResponseError(f"Invalid content type: {res.content_type}")

                response = await res.json()
                LOGGER.debug("Received HTTP response with status %s", res.status)
                return response

        except aiohttp.client_exceptions.ClientError as err:
            raise RequestError(
                f"Error requesting data from {self.config.host}: {type(err).__name__}"
            ) from None
