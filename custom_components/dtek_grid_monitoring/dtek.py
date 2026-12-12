"""DTEK shutdowns client and outage classification logic."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from .const import BLOCK_BACKOFF_MAX
from .const import BLOCK_BACKOFF_MIN
from .const import DTEK_AJAX_PATH
from .const import DTEK_METHOD_GET_HOME_NUM
from .const import EMERGENCY_SUB_TYPES
from .const import INFO_DEDUPE_WINDOW
from .const import OUTAGE_TYPE_PLANNED
from .const import REQUEST_TIMEOUT
from .const import SCHEDULED_SUB_TYPES
from .const import USER_AGENT

_LOGGER = logging.getLogger(__name__)

_CSRF_META_RE = re.compile(
    r'<meta\s+name="csrf-token"\s+content="([^"]+)"', re.IGNORECASE
)
_DTEK_DATE_RE = re.compile(r"^(\d{2}):(\d{2})\s+(\d{2})\.(\d{2})\.(\d{4})$")
_STREETS_RE = re.compile(r"DisconSchedule\.streets\s*=\s*(?=\{)")
_APOSTROPHES = str.maketrans(dict.fromkeys("’ʼ‘′`", "'"))
_BOT_PROTECTION_COOKIES = ("visid_incap_", "incap_ses_", "nlbi_")
_CSRF_REJECTED_STATUSES = (400, 419)
_BLOCKED_STATUS = 403
_INCIDENT_RE = re.compile(r"incident_id=([\w-]+)")
_EDET_RE = re.compile(r"edet=(\d+)")


class DtekError(Exception):
    """Raised when DTEK data cannot be retrieved."""


class DtekBlockedError(DtekError):
    """Raised while the DTEK site refuses this client (HTTP 403)."""


class _CsrfRejectedError(Exception):
    """Raised when DTEK rejects the CSRF token or session in use."""


class _BlockedResponseError(Exception):
    """Raised when DTEK answers HTTP 403."""


async def _blocked_error(resp: aiohttp.ClientResponse) -> _BlockedResponseError:
    """Describe a 403 answer with the bot protection details it carries."""
    try:
        body = await resp.text()
    except (aiohttp.ClientError, UnicodeDecodeError):
        body = ""
    details = [f"HTTP 403 on {resp.method} {resp.url}"]
    if edet := _EDET_RE.search(body):
        details.append(f"Imperva error {edet.group(1)}")
    if incident := _INCIDENT_RE.search(body):
        details.append(f"incident {incident.group(1)}")
    return _BlockedResponseError(", ".join(details))


@dataclass(frozen=True)
class _PageState:
    """Data taken from the shutdowns page, reused until DTEK rejects it."""

    csrf_token: str
    streets: dict[str, list[str]]


@dataclass
class BlockState:
    """Consecutive HTTP 403 answers and the wall-clock end of the pause."""

    strikes: int = 0
    blocked_until: float = 0.0

    def as_dict(self) -> dict[str, float]:
        """Return the state in a storable form."""
        return {"strikes": self.strikes, "blocked_until": self.blocked_until}

    @classmethod
    def from_dict(cls, data: Any) -> BlockState:
        """Restore a state saved with as_dict, ignoring malformed data."""
        if not isinstance(data, dict):
            return cls()
        try:
            blocked_until = min(
                float(data.get("blocked_until", 0)),
                time.time() + BLOCK_BACKOFF_MAX.total_seconds(),
            )
            return cls(int(data.get("strikes", 0)), blocked_until)
        except (TypeError, ValueError):
            return cls()


def parse_dtek_date(date_str: str | None) -> datetime | None:
    """Parse the DTEK date format into a naive Europe/Kyiv datetime."""
    if not date_str:
        return None
    match = _DTEK_DATE_RE.match(date_str)
    if not match:
        return None
    hours, minutes, day, month, year = match.groups()
    return datetime(int(year), int(month), int(day), int(hours), int(minutes))


def parse_streets(html: str) -> dict[str, list[str]]:
    """Extract the city to streets directory embedded in the shutdowns page."""
    match = _STREETS_RE.search(html)
    if not match:
        return {}
    try:
        streets, _ = json.JSONDecoder().raw_decode(html, match.end())
    except ValueError:
        return {}
    return streets if isinstance(streets, dict) else {}


def _address_key(value: str) -> str:
    """Reduce a name to a form ignoring apostrophe style, spacing and case."""
    return " ".join(value.translate(_APOSTROPHES).split()).casefold()


def _match_name(names: Any, value: str) -> str | None:
    """Find the DTEK spelling of a name, preferring an exact match."""
    if value in names:
        return value
    key = _address_key(value)
    return next(
        (n for n in names if isinstance(n, str) and _address_key(n) == key), None
    )


def resolve_address(
    streets: dict[str, list[str]], city: str, street: str
) -> tuple[str, str]:
    """Return the city and street spelled exactly as DTEK lists them."""
    dtek_city = _match_name(streets, city)
    if dtek_city is None:
        return city, street
    names = streets[dtek_city]
    dtek_street = _match_name(names, street) if isinstance(names, list) else None
    return dtek_city, street if dtek_street is None else dtek_street


def normalize_houses(house: str | None, houses: list[str] | None) -> list[str]:
    """Normalize house config into a clean list of house keys."""
    if houses:
        cleaned = [h.strip() for h in houses if h and h.strip()]
        if cleaned:
            return cleaned
    if house and house.strip():
        return [house.strip()]
    return []


def has_outage_data(entry: dict[str, Any] | None) -> bool:
    """Return True if the DTEK entry carries any outage information."""
    if not entry:
        return False
    return bool(
        entry.get("sub_type")
        or entry.get("start_date")
        or entry.get("end_date")
        or entry.get("type")
    )


def is_relevant_outage(entry: dict[str, Any] | None) -> bool:
    """Return True for scheduled, emergency or planned outages."""
    if not entry:
        return False

    outage_type = entry.get("type") or ""
    if outage_type == OUTAGE_TYPE_PLANNED:
        return True

    sub_type_lower = (entry.get("sub_type") or "").lower()
    is_scheduled = any(p.lower() in sub_type_lower for p in SCHEDULED_SUB_TYPES)
    is_emergency = any(e.lower() in sub_type_lower for e in EMERGENCY_SUB_TYPES)
    return is_scheduled or is_emergency


def resolve_outage(info: dict[str, Any] | None, houses: list[str]) -> str | None:
    """Resolve the best matching house key from candidates."""
    data = (info or {}).get("data")
    if not data:
        return None

    relevant = [
        h
        for h in houses
        if has_outage_data(data.get(h)) and is_relevant_outage(data.get(h))
    ]

    if not relevant:
        return None
    if len(relevant) == 1:
        return relevant[0]

    def _earlier(best_h: str, current_h: str) -> str:
        best_end = parse_dtek_date(data[best_h].get("end_date"))
        current_end = parse_dtek_date(data[current_h].get("end_date"))
        if best_end is None:
            return current_h
        if current_end is None:
            return best_h
        return current_h if current_end < best_end else best_h

    best = relevant[0]
    for candidate in relevant[1:]:
        best = _earlier(best, candidate)
    return best


def check_is_emergency(info: dict[str, Any] | None, house: str) -> bool:
    """Return True if the outage for a house is an emergency outage."""
    data = (info or {}).get("data")
    if not data:
        raise DtekError("Power outage info missing.")
    sub_type = (data.get(house) or {}).get("sub_type") or ""
    return any(e.lower() in sub_type.lower() for e in EMERGENCY_SUB_TYPES)


def check_is_scheduled(info: dict[str, Any] | None, house: str) -> bool:
    """Return True if the outage for a house is scheduled or planned."""
    data = (info or {}).get("data")
    if not data:
        raise DtekError("Power outage info missing.")
    entry = data.get(house) or {}
    if (entry.get("type") or "") == OUTAGE_TYPE_PLANNED:
        return True
    sub_type = entry.get("sub_type") or ""
    return any(p.lower() in sub_type.lower() for p in SCHEDULED_SUB_TYPES)


class DtekCookieJar(aiohttp.CookieJar):
    """Cookie jar that never sends the site's bot protection cookies back.

    Once the Incapsula visitor cookies are echoed, the site answers further
    requests with a JavaScript challenge (HTTP 403).
    """

    def filter_cookies(self, request_url: Any) -> Any:
        """Return the cookies for a request without bot protection cookies."""
        cookies = super().filter_cookies(request_url)
        for name in [n for n in cookies if n.startswith(_BOT_PROTECTION_COOKIES)]:
            del cookies[name]
        return cookies


class DtekClient:
    """Fetches outage information from the DTEK shutdowns site.

    Requests to DTEK are made strictly one at a time. The shutdowns page
    (CSRF token, session cookies, street directory) is loaded once and reused
    until DTEK rejects it. An answer for an address younger than max_age is
    served from memory. Each HTTP 403 starts a local pause that doubles with
    every consecutive 403; nothing is sent to DTEK until it ends.
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        block_state: BlockState | None = None,
        on_block_state_change: Callable[[BlockState], None] | None = None,
    ) -> None:
        """Initialize the client for a given shutdowns page URL."""
        self._session = session
        self._base_url = base_url.rstrip("/")
        parts = urlsplit(self._base_url)
        self._origin = f"{parts.scheme}://{parts.netloc}"
        self._ajax_url = f"{self._origin}{DTEK_AJAX_PATH}"
        self._page: _PageState | None = None
        self._lock = asyncio.Lock()
        self._info_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._block = block_state or BlockState()
        self._on_block_state_change = on_block_state_change

    @property
    def block_state(self) -> BlockState:
        """Return the current block state."""
        return self._block

    async def async_get_info(
        self,
        city: str,
        street: str,
        max_age: timedelta = INFO_DEDUPE_WINDOW,
    ) -> dict[str, Any]:
        """Fetch outage info for a city/street, reusing an answer up to max_age old."""
        key = (city, street)
        async with self._lock:
            cached = self._info_cache.get(key)
            if cached and time.monotonic() - cached[0] <= max_age.total_seconds():
                return cached[1]
            info = await self._async_fetch_info(city, street)
            self._info_cache[key] = (time.monotonic(), info)
            return info

    async def _async_fetch_info(self, city: str, street: str) -> dict[str, Any]:
        """Request outage info from DTEK, honoring the block pause."""
        self._raise_if_blocked()
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT.total_seconds()):
                reused = self._page is not None
                page = self._page or await self._async_load_page()
                try:
                    info = await self._async_post_get_home_num(page, city, street)
                except _CsrfRejectedError:
                    self._page = None
                    if not reused:
                        raise
                    _LOGGER.debug("DTEK rejected the saved session, reloading page")
                    page = await self._async_load_page()
                    info = await self._async_post_get_home_num(page, city, street)
        except _BlockedResponseError as err:
            self._register_block(str(err))
            raise DtekBlockedError(str(err)) from err
        except _CsrfRejectedError as err:
            raise DtekError("DTEK rejected a freshly loaded session.") from err
        except aiohttp.ClientError as err:
            raise DtekError(f"Getting info failed: {err}") from err
        except TimeoutError as err:
            raise DtekError("Getting info timed out.") from err
        self._clear_block()
        return info

    def _raise_if_blocked(self) -> None:
        """Refuse to contact DTEK while a block pause is running."""
        if self._block.blocked_until > time.time():
            resume = datetime.fromtimestamp(self._block.blocked_until)
            raise DtekBlockedError(
                f"DTEK blocks requests (HTTP 403, {self._block.strikes} in a row); "
                f"next attempt after {resume:%d.%m %H:%M}."
            )

    def _register_block(self, reason: str) -> None:
        """Start a pause after HTTP 403, doubling it for each consecutive one."""
        self._block.strikes += 1
        pause = min(
            BLOCK_BACKOFF_MIN * 2 ** (self._block.strikes - 1), BLOCK_BACKOFF_MAX
        )
        self._block.blocked_until = time.time() + pause.total_seconds()
        self._page = None
        _LOGGER.warning(
            "DTEK refused the request (%s); %s in a row, pausing requests for %s",
            reason,
            self._block.strikes,
            pause,
        )
        self._notify_block_state()

    def resume(self) -> None:
        """End the block pause now; the 403 counter is kept."""
        if self._block.blocked_until == 0:
            return
        _LOGGER.info("DTEK pause ended by request, the next update contacts DTEK")
        self._block.blocked_until = 0.0
        self._notify_block_state()

    def _clear_block(self) -> None:
        """Reset the 403 counter after a successful request."""
        if self._block.strikes == 0 and self._block.blocked_until == 0:
            return
        _LOGGER.info("DTEK accepts requests again")
        self._block = BlockState()
        self._notify_block_state()

    def _notify_block_state(self) -> None:
        """Report a block state change to the owner."""
        if self._on_block_state_change is not None:
            self._on_block_state_change(self._block)

    async def _async_load_page(self) -> _PageState:
        """Load the shutdowns page and keep its CSRF token and street list."""
        headers = {"User-Agent": USER_AGENT}
        async with self._session.get(self._base_url, headers=headers) as resp:
            if resp.status == _BLOCKED_STATUS:
                raise await _blocked_error(resp)
            resp.raise_for_status()
            html = await resp.text()
        match = _CSRF_META_RE.search(html)
        if not match:
            raise DtekError("CSRF token not found on the shutdowns page.")
        self._page = _PageState(match.group(1), parse_streets(html))
        return self._page

    async def _async_post_get_home_num(
        self, page: _PageState, city: str, street: str
    ) -> dict[str, Any]:
        """POST the getHomeNum request and return the parsed response."""
        city, street = resolve_address(page.streets, city, street)
        update_fact = datetime.now().strftime("%d.%m.%Y, %H:%M:%S")
        form = {
            "method": DTEK_METHOD_GET_HOME_NUM,
            "data[0][name]": "city",
            "data[0][value]": city,
            "data[1][name]": "street",
            "data[1][value]": street,
            "data[2][name]": "updateFact",
            "data[2][value]": update_fact,
        }
        headers = {
            "User-Agent": USER_AGENT,
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRF-Token": page.csrf_token,
            "Referer": self._base_url,
            "Origin": self._origin,
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }
        async with self._session.post(
            self._ajax_url, data=form, headers=headers
        ) as resp:
            if resp.status == _BLOCKED_STATUS:
                raise await _blocked_error(resp)
            if resp.status in _CSRF_REJECTED_STATUSES:
                raise _CsrfRejectedError
            resp.raise_for_status()
            try:
                info = await resp.json(content_type=None)
            except ValueError as err:
                raise _CsrfRejectedError from err

        if not isinstance(info, dict) or not info.get("result"):
            raise DtekError("DTEK returned no result for this address.")
        if "data" not in info:
            raise DtekError("DTEK response is missing outage data.")
        return info
