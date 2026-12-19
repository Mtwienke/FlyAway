"""Loopback-only bridge from OrbStack to the dedicated macOS Chrome profile."""
import argparse
import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from playwright.async_api import BrowserContext, Error as BrowserError

from .browser import (
    DEFAULT_PROFILE, BrowserUnavailable, BrowserWindow, guard_navigation, open_browser, search, search_in_window,
)
from .browser_provider import BrowserRequest
from .connectivity import Connectivity, check_google
from .models import Outcome, SearchResponse

TOKEN_FILE = DEFAULT_PROFILE.parent / "browser.env"
PORT = 8765
logger = logging.getLogger("uvicorn.error")


async def new_guarded_tab(context: BrowserContext) -> BrowserWindow:
    window = BrowserWindow(await context.new_page(), interactive=False)
    try:
        await guard_navigation(window)
    except BaseException:
        with suppress(BrowserError):
            await window.page.close()
        raise
    return window


@asynccontextmanager
async def open_tabs(profile: Path, headed: bool, tabs: int):
    # Publish a session only once every tab is guarded. If setup fails,
    # open_browser releases Chrome, the Playwright driver and the profile lock.
    async with open_browser(profile, 20, headed=headed) as first:
        windows = [first]
        for _ in range(1, tabs):
            windows.append(await new_guarded_tab(first.page.context))
        yield windows


class BrowserPool:
    def __init__(
        self, windows: list[BrowserWindow], *, relaunch: Callable[[], Awaitable[list[BrowserWindow]]] | None = None,
    ):
        self.windows = windows
        self.relaunch = relaunch
        self.tabs: asyncio.Queue[int] = asyncio.Queue()
        for index in range(len(windows)):
            self.tabs.put_nowait(index)
        self.repair_lock = asyncio.Lock()
        self.idle = asyncio.Event()
        self.idle.set()
        self._restriction: SearchResponse | None = None
        self.active = 0
        self.peak = 0

    @property
    def connected(self) -> bool:
        context = self.windows[0].page.context
        browser = context.browser
        return not context.is_closed() and (browser is None or browser.is_connected())

    @property
    def restriction(self) -> SearchResponse | None:
        if self._restriction:
            return self._restriction
        for window in self.windows:
            if window.rejected:
                return SearchResponse([], Outcome.BLOCKED, error=window.rejected, request_sent=False)
        return None

    async def prepare(self, timeout: float) -> SearchResponse | None:
        """Recover the dedicated session without replaying any in-flight search."""
        restarting = False
        try:
            async with asyncio.timeout(timeout), self.repair_lock:
                if self.relaunch and not self.restriction and not self.connected:
                    # A lookup from the old session may still report a restriction.
                    # Let it finish before replacing its windows or releasing the lock.
                    await self.idle.wait()
                    if not self.restriction:
                        restarting = True
                        self.windows = await self.relaunch()
                        logger.info(json.dumps({"event": "browser_relaunched", "tabs": len(self.windows)}))
                for slot, window in enumerate(self.windows):
                    if self.restriction:
                        break
                    if window.page.is_closed():
                        self.windows[slot] = await new_guarded_tab(window.page.context)
                        logger.info(json.dumps({"event": "browser_tab_replaced", "tab": slot + 1}))
        except (BrowserError, BrowserUnavailable, OSError) as exc:
            if not self.restriction:
                reason = "Could not relaunch Chrome" if restarting else "Could not restore guarded Chrome tabs"
                logger.warning(json.dumps({
                    "event": "browser_repair_failed", "reason": reason, "type": type(exc).__name__,
                }))
                return SearchResponse([], Outcome.FAILED, error=reason, request_sent=False)
        if restriction := self.restriction:
            return replace(restriction, raw=None, request_sent=False)
        return None

    async def lookup(self, request: BrowserRequest) -> SearchResponse:
        deadline = asyncio.get_running_loop().time() + request.timeout
        try:
            async with asyncio.timeout_at(deadline):
                slot = await self.tabs.get()
        except TimeoutError:
            return SearchResponse([], Outcome.FAILED, error="No browser tab became available", request_sent=False)
        try:
            if problem := await self.prepare(deadline - asyncio.get_running_loop().time()):
                return problem
            self.idle.clear()
            self.active += 1
            self.peak = max(self.peak, self.active)
            try:
                logger.info(json.dumps({
                    "event": "browser_tab_started", "tab": slot + 1, "in_flight": self.active,
                    "origin": request.query.origin, "destination": request.query.destination,
                    "day": str(request.query.day),
                }))
                result = await search_in_window(self.windows[slot], request.query, deadline)
                if result.outcome == Outcome.BLOCKED:
                    self._restriction = result
                return result
            finally:
                self.active -= 1
                if not self.active:
                    self.idle.set()
        finally:
            self.tabs.task_done()
            self.tabs.put_nowait(slot)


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
        async with AsyncExitStack() as session:
            async def launch():
                # The old Playwright owner holds the exclusive profile lock even
                # after Chrome exits. Dispose it before opening the same profile.
                with suppress(BrowserError):
                    await session.aclose()
                return await session.enter_async_context(open_tabs(profile, headed, tabs))

            app.state.pool = BrowserPool(await launch(), relaunch=launch)
            yield

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    auth = HTTPBearer(auto_error=False)

    def authenticate(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(auth)]):
        if not credentials or not secrets.compare_digest(credentials.credentials.encode(), token.encode()):
            raise HTTPException(401, "Chrome bridge authentication failed")

    @app.get("/health", dependencies=[Depends(authenticate)])
    async def health():
        pool = app.state.pool
        connected = pool.connected if pool else None
        opened = sum(not w.page.is_closed() for w in pool.windows) if connected else 0
        status = "blocked" if pool and pool.restriction else "ok" if opened == tabs else "degraded"
        return {
            "status": status, "browser_connected": connected, "open_tabs": opened,
            "browser_mode": "headed" if headed else "headless",
            "reusable_tabs": tabs, "peak_in_flight": pool.peak if pool else None,
        }

    @app.post("/connectivity", dependencies=[Depends(authenticate)])
    async def connectivity() -> Connectivity:
        pool = app.state.pool
        # Allow a cold launch while staying inside the worker's nine-second timeout.
        try:
            async with asyncio.timeout(8):
                if pool and (problem := await pool.prepare(6)):
                    return Connectivity(
                        status="blocked" if problem.outcome == Outcome.BLOCKED else "offline",
                        reason=problem.error or "Browser unavailable", retry_after=problem.retry_after or 0,
                    )
                return await check_google()
        except TimeoutError:
            return Connectivity(status="offline", reason="Chrome connectivity check timed out")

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
