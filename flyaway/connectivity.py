"""A small network check, separate from a flight search or a browser navigation."""

import asyncio
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from .providers import retry_after_seconds


class Connectivity(BaseModel):
    status: Literal["online", "offline", "blocked"]
    reason: str = ""
    retry_after: int = 0


async def check_google() -> Connectivity:
    # No flight parameters, cookies, bridge credentials or redirect following.
    try:
        async with asyncio.timeout(6), httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.get("https://www.google.com/generate_204", follow_redirects=False)
    except (httpx.RequestError, TimeoutError):
        return Connectivity(status="offline", reason="Google connectivity check failed")
    if response.status_code == 204:
        return Connectivity(status="online")
    target = urlsplit(response.headers.get("location", ""))
    blocked = (response.status_code in {401, 403, 429, 451} or target.hostname == "consent.google.com"
               or target.path.startswith("/sorry"))
    return Connectivity(status="blocked" if blocked else "offline",
                        reason=f"Google connectivity check returned HTTP {response.status_code}",
                        retry_after=retry_after_seconds(response.headers.get("retry-after")) or 0)
