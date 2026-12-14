"""Loopback-only bridge from OrbStack to the dedicated macOS Chrome profile."""
import argparse
import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .browser import DEFAULT_PROFILE, BrowserWindow, guard_navigation, open_browser, search, search_in_window
from .browser_provider import BrowserRequest
from .connectivity import Connectivity, check_google
from .models import Outcome, SearchResponse

TOKEN_FILE = DEFAULT_PROFILE.parent / "browser.env"
PORT = 8765
logger = logging.getLogger("uvicorn.error")


class BrowserPool:
    def __init__(self, windows: list[BrowserWindow]):
        self.tabs: asyncio.Queue[tuple[int, BrowserWindow]] = asyncio.Queue()
        for index, window in enumerate(windows, start=1):
            self.tabs.put_nowait((index, window))
        self.restriction: SearchResponse | None = None
        self.active = 0
        self.peak = 0

    async def lookup(self, request: BrowserRequest) -> SearchResponse:
        deadline = asyncio.get_running_loop().time() + request.timeout
        try:
            async with asyncio.timeout_at(deadline):
                slot, window = await self.tabs.get()
        except TimeoutError:
            return SearchResponse([], Outcome.FAILED, error="No browser tab became available", request_sent=False)
        try:
            if self.restriction:
                # Another tab already found a restriction. No request was made for this query.
                return replace(self.restriction, raw=None, request_sent=False)
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                logger.info(json.dumps({
                    "event": "browser_tab_started", "tab": slot, "in_flight": self.active,
                    "origin": request.query.origin, "destination": request.query.destination,
                    "day": str(request.query.day),
                }))
                result = await search_in_window(window, request.query, deadline)
                if result.outcome == Outcome.BLOCKED:
                    self.restriction = result
                return result
            finally:
                self.active -= 1
        finally:
            self.tabs.task_done()
            self.tabs.put_nowait((slot, window))


def create_bridge(token: str, profile: Path = DEFAULT_PROFILE, *, headed: bool = False, tabs: int = 0) -> FastAPI:
    if not token:
        raise ValueError("A local browser bridge token is required")
    if not 0 <= tabs <= 5:
        raise ValueError("The bridge supports up to five reusable browser tabs")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.pool = None
        if tabs == 0:
            yield
            return
        async with open_browser(profile, 20, headed=headed) as first:
            windows = [first]
            for _ in range(1, tabs):
                window = BrowserWindow(await first.page.context.new_page(), interactive=False)
                await guard_navigation(window)
                windows.append(window)
            app.state.pool = BrowserPool(windows)
            yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    auth = HTTPBearer(auto_error=False)

    def authenticate(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(auth)]):
        if not credentials or not secrets.compare_digest(credentials.credentials.encode(), token.encode()):
            raise HTTPException(401, "Chrome bridge authentication failed")

    @app.get("/health", dependencies=[Depends(authenticate)])
    def health():
        pool = app.state.pool
        return {
            "status": "ok", "browser_mode": "headed" if headed else "headless",
            "reusable_tabs": tabs, "peak_in_flight": pool.peak if pool else None,
        }

    @app.post("/connectivity", dependencies=[Depends(authenticate)])
    async def connectivity() -> Connectivity:
        pool = app.state.pool
        if pool and pool.restriction:
            return Connectivity(status="blocked", reason=pool.restriction.error or "Browser access restricted",
                                retry_after=pool.restriction.retry_after or 0)
        return await check_google()

    @app.post("/search", dependencies=[Depends(authenticate)])
    async def browser_search(request: BrowserRequest) -> SearchResponse:
        if app.state.pool is not None:
            return await app.state.pool.lookup(request)
        return await search(request.query, profile, request.timeout, headed=headed)

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the local FlyAway Chrome bridge")
    parser.add_argument("--headed", action="store_true", help="Display Chrome without waiting for user interaction")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--tabs", type=int, choices=range(6), default=0, help="Reuse this many guarded Chrome tabs")
    options = parser.parse_args()
    key, _, token = TOKEN_FILE.read_text().strip().partition("=")
    if key != "FLYAWAY_BROWSER_TOKEN":
        raise SystemExit(f"Invalid bridge token file: {TOKEN_FILE}")
    uvicorn.run(create_bridge(token, headed=options.headed, tabs=options.tabs), host="127.0.0.1", port=options.port)
