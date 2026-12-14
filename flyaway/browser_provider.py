import httpx
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from .connectivity import Connectivity
from .fast_flights_provider import FastFlights
from .models import Outcome, Query, SearchResponse


class BrowserRequest(BaseModel):
    query: Query
    timeout: float = Field(gt=0, le=120)


BROWSER_RESULT = TypeAdapter(SearchResponse)


class FastFlightsPlaywright(FastFlights):
    identifier = "fast-flights-playwright"

    def __init__(self, bridge: str, token: str):
        self.bridge = bridge
        self.token = token

    def get_provider_capabilities(self) -> dict[str, object]:
        return {
            **super().get_provider_capabilities(),
            "transport": "Playwright with a dedicated local Chrome profile",
            "automatic_consent": False,
        }

    async def bridge_health(self):
        try:
            async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
                response = await client.get(f"{self.bridge.rstrip('/')}/health",
                                            headers={"Authorization": f"Bearer {self.token}"})
                response.raise_for_status()
            return "ready" if response.json().get("status") == "ok" else "unavailable"
        except (httpx.HTTPError, AttributeError, ValueError):
            return "unavailable"

    async def check_connectivity(self) -> Connectivity:
        # Probe from the same Mac as Chrome, rather than Docker's egress network.
        try:
            async with httpx.AsyncClient(timeout=9, trust_env=False) as client:
                response = await client.post(f"{self.bridge.rstrip('/')}/connectivity",
                                             headers={"Authorization": f"Bearer {self.token}"})
                response.raise_for_status()
            return Connectivity.model_validate_json(response.content)
        except (httpx.HTTPError, ValidationError):
            return Connectivity(status="offline", reason="Local Chrome connectivity check unavailable")

    async def search(self, query: Query, timeout: float) -> SearchResponse:
        body = BrowserRequest(query=query, timeout=timeout)
        try:
            async with httpx.AsyncClient(timeout=timeout + 3, trust_env=False) as client:
                response = await client.post(
                    f"{self.bridge.rstrip('/')}/search",
                    headers={"Authorization": f"Bearer {self.token}"},
                    json=body.model_dump(mode="json"),
                )
                response.raise_for_status()
            return BROWSER_RESULT.validate_json(response.content)
        except httpx.ConnectError:
            return SearchResponse([], Outcome.FAILED, error="Local Chrome bridge is unavailable", request_sent=False)
        except httpx.HTTPStatusError as error:
            status = error.response.status_code
            return SearchResponse(
                [], Outcome.FAILED, error=f"Local Chrome bridge returned HTTP {status}",
                request_sent=False if 400 <= status < 500 else None,
            )
        except (httpx.RequestError, ValidationError) as error:
            return SearchResponse(
                [], Outcome.FAILED, error=f"Local Chrome bridge error ({type(error).__name__})", request_sent=None,
            )
