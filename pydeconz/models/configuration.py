"""Connection settings for a deCONZ gateway."""

from dataclasses import dataclass, field

from aiohttp import ClientSession


@dataclass
class ConnectionConfiguration:
    """Borrowed HTTP session and connection details for one gateway."""

    session: ClientSession
    host: str
    port: int
    api_key: str | None = field(default=None, repr=False)
