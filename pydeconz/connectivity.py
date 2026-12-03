"""HTTP transport for the deCONZ API."""

import logging
from typing import Any

import aiohttp

from .errors import (
    CheckedResponseError,
    RequestError,
    ResponseError,
    _raise_on_checked_error,
)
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
        *,
        checked: bool = False,
    ) -> Any:
        """Send a request and decode its JSON response."""
        LOGGER.debug(
            "Sending %s request to %s:%s", method, self.config.host, self.config.port
        )

        try:
            async with self.config.session.request(method, url, json=json) as res:
                if res.content_type != "application/json":
                    if checked:
                        raise CheckedResponseError(
                            res.status, None, "invalid content type"
                        )
                    raise ResponseError(f"Invalid content type: {res.content_type}")

                try:
                    response = await res.json()
                except ValueError:
                    if not checked:
                        raise
                    raise CheckedResponseError(
                        res.status, None, "invalid JSON"
                    ) from None

                LOGGER.debug("Received HTTP response with status %s", res.status)
                if checked:
                    _raise_on_checked_error(res.status, response)
                return response

        except aiohttp.client_exceptions.ClientError as err:
            raise RequestError(
                f"Error requesting data from {self.config.host}: {type(err).__name__}"
            ) from None
