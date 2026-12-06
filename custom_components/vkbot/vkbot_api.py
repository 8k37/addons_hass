"""VK Bot API client (aiohttp)."""
from __future__ import annotations

import asyncio
import logging

import aiohttp

from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)


class VKBotApiError(Exception):
    """Raised when the addon API is unreachable or returns an error."""


class VKBotApiClient:
    """Small async client for the VK Bot addon HTTP API."""

    def __init__(self, hass, url: str, token: str | None = None) -> None:
        self._hass = hass
        self._url = url.rstrip("/")
        self._token = token or None

    async def async_get_stats(self) -> dict:
        """Return {'counters': {...}, 'queue': {...}} from /api/stats."""
        return await self._request("/api/stats")

    async def async_send(self, peer: str, text: str, photo=None, video=None) -> dict:
        """Send a message (optionally with media URL) via /api/send."""
        payload = {"peer": str(peer), "text": text}
        if photo:
            payload["photo"] = photo
        if video:
            payload["video"] = video
        return await self._request("/api/send", method="post", json=payload)

    def _headers(self) -> dict | None:
        """Auth headers for the addon API (api_token protection)."""
        return {"X-Api-Token": self._token} if self._token else None

    async def _request(self, path: str, method: str = "get", json=None) -> dict:
        session = async_get_clientsession(self._hass)
        try:
            async with session.request(
                method.upper(),
                self._url + path,
                json=json,
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status != 200:
                    raise VKBotApiError(f"HTTP {resp.status}: {body}")
                return body
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise VKBotApiError(f"request to {self._url}{path} failed: {err}") from err
