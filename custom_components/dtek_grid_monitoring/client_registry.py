"""DTEK clients shared by all entries and flows that use the same site."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from dataclasses import field
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .dtek import BlockState
from .dtek import DtekClient
from .dtek import DtekCookieJar

_STORAGE_VERSION = 1
_STORAGE_KEY = f"{DOMAIN}.block_state"
_DATA_KEY = f"{DOMAIN}_clients"


@dataclass
class _SharedClient:
    """One DTEK client and session with the owners using it."""

    client: DtekClient
    session: aiohttp.ClientSession
    owners: set[str] = field(default_factory=set)


@dataclass
class _Registry:
    """Shared clients by site, with the persisted block states."""

    store: Store[dict[str, Any]]
    saved: dict[str, Any]
    clients: dict[str, _SharedClient] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _site_key(base_url: str) -> str:
    """Normalize a shutdowns page URL into a registry key."""
    return base_url.strip().rstrip("/")


async def _async_get_registry(hass: HomeAssistant) -> _Registry:
    """Return the registry, loading the persisted block states once."""
    registry: _Registry | None = hass.data.get(_DATA_KEY)
    if registry is None:
        store: Store[dict[str, Any]] = Store(hass, _STORAGE_VERSION, _STORAGE_KEY)
        saved = await store.async_load() or {}
        registry = hass.data.setdefault(_DATA_KEY, _Registry(store, saved))
    return registry


async def async_acquire_client(
    hass: HomeAssistant, owner: str, base_url: str
) -> DtekClient:
    """Return the client shared for a site, creating it on first use."""
    registry = await _async_get_registry(hass)
    key = _site_key(base_url)
    async with registry.lock:
        shared = registry.clients.get(key)
        if shared is None:

            def _persist(state: BlockState) -> None:
                registry.saved[key] = state.as_dict()
                registry.store.async_delay_save(lambda: dict(registry.saved), 1)

            session = async_create_clientsession(hass, cookie_jar=DtekCookieJar())
            client = DtekClient(
                session,
                key,
                block_state=BlockState.from_dict(registry.saved.get(key)),
                on_block_state_change=_persist,
            )
            shared = _SharedClient(client, session)
            registry.clients[key] = shared
        shared.owners.add(owner)
        return shared.client


async def async_release_client(hass: HomeAssistant, owner: str, base_url: str) -> None:
    """Drop an owner from a shared client, closing it with the last owner."""
    registry: _Registry | None = hass.data.get(_DATA_KEY)
    if registry is None:
        return
    key = _site_key(base_url)
    async with registry.lock:
        shared = registry.clients.get(key)
        if shared is None:
            return
        shared.owners.discard(owner)
        if shared.owners:
            return
        del registry.clients[key]
    await shared.session.close()
