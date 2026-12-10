"""Loopback-only bridge from OrbStack to the dedicated macOS Chrome profile."""
import argparse
import secrets
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .browser import DEFAULT_PROFILE, search
from .browser_provider import BrowserRequest
from .models import SearchResponse

TOKEN_FILE = DEFAULT_PROFILE.parent / "browser.env"
PORT = 8765


def create_bridge(token: str, profile: Path = DEFAULT_PROFILE, *, headed: bool = False) -> FastAPI:
    if not token:
        raise ValueError("A local browser bridge token is required")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    auth = HTTPBearer(auto_error=False)

    def authenticate(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(auth)]):
        if not credentials or not secrets.compare_digest(credentials.credentials.encode(), token.encode()):
            raise HTTPException(401, "Chrome bridge authentication failed")

    @app.get("/health", dependencies=[Depends(authenticate)])
    def health():
        return {"status": "ok", "browser_mode": "headed" if headed else "headless"}

    @app.post("/search", dependencies=[Depends(authenticate)])
    async def browser_search(request: BrowserRequest) -> SearchResponse:
        return await search(request.query, profile, request.timeout, headed=headed)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the local FlyAway Chrome bridge")
    parser.add_argument("--headed", action="store_true", help="Display Chrome without waiting for user interaction")
    parser.add_argument("--port", type=int, default=PORT)
    options = parser.parse_args()
    key, _, token = TOKEN_FILE.read_text().strip().partition("=")
    if key != "FLYAWAY_BROWSER_TOKEN":
        raise SystemExit(f"Invalid bridge token file: {TOKEN_FILE}")
    uvicorn.run(create_bridge(token, headed=options.headed), host="127.0.0.1", port=options.port)
