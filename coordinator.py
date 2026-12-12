"""Shared Chilicon Cloud client and polling coordinator."""

from __future__ import annotations

from asyncio import Event
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from sys import float_info

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt

from .const import CHILICON_URL

_LOGGER = logging.getLogger(__name__)
UPDATE_INTERVAL = timedelta(minutes=15)
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=20, connect=10)


@dataclass(frozen=True)
class InverterReading:
    """Latest sample today, with power omitted when stale."""

    last_seen: datetime
    power: float | None


@dataclass(frozen=True)
class Production:
    """Validated production readings and the local poll completion time."""

    daily_energy: float
    power: float
    lifetime_energy: float
    polled_at: datetime
    installer: bool
    inverters: dict[int, InverterReading] | None

    @property
    def reporting(self) -> int | None:
        """Count fresh samples, including zero output."""
        if self.inverters is None:
            return None
        return sum(row.power is not None for row in self.inverters.values())


class CloudError(Exception):
    """A cloud request failed with a diagnostic safe to log."""


class SessionExpired(CloudError):
    """The update endpoint rejected the session."""


def _nonnegative(value: object, field: str) -> float:
    """Validate an API number without accepting booleans or numeric strings."""
    if type(value) in (int, float) and 0 <= value <= float_info.max:
        return float(value)
    raise CloudError(f"Invalid {field} in Chilicon response")


def _inverter_readings(readings: object, now: datetime) -> dict[int, InverterReading]:
    """Keep today’s newest sample per inverter and expire power after ten minutes."""
    if not isinstance(readings, list):
        raise CloudError("Invalid inverter history")
    # Chilicon encodes site-local wall time as seconds since January 1, 2000.
    epoch = datetime(2000, 1, 1)
    seconds = (now.replace(tzinfo=None) - epoch).total_seconds()
    midnight = (datetime.combine(now.date(), datetime.min.time()) - epoch).total_seconds()
    latest: dict[int, tuple[float, float]] = {}
    for row in readings:
        if not isinstance(row, list) or len(row) != 3:
            continue
        timestamp, watts, inverter = row
        if type(inverter) is not int or type(timestamp) not in (int, float):
            continue
        if not midnight <= timestamp <= seconds:
            continue
        if type(watts) not in (int, float) or not -float_info.max <= watts <= float_info.max:
            continue
        if inverter not in latest or timestamp >= latest[inverter][0]:
            latest[inverter] = (timestamp, max(0.0, watts))
    if readings and not latest:
        raise CloudError("No valid inverter rows")
    return {
        inverter: InverterReading(
            (epoch + timedelta(seconds=timestamp)).replace(tzinfo=now.tzinfo),
            watts if seconds - timestamp <= 600 else None,
        )
        for inverter, (timestamp, watts) in latest.items()
    }


class ChiliconCloud:
    """Access the cloud using a dedicated cookie session."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        installation_hash: str,
    ) -> None:
        self.session = session
        self.username = username
        self.password = password
        self.installation_hash = installation_hash
        self._authenticated = False
        self._installer = False

    async def _login(self) -> None:
        async with self.session.post(
            f"{CHILICON_URL}/login",
            data={
                "username": self.username,
                "password": self.password,
                "Login": "Login",
            },
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        ) as response:
            if response.status >= 500 or response.status == 429:
                raise CloudError(f"Chilicon login returned HTTP {response.status}")
            if response.status not in (301, 302, 303, 307, 308):
                raise CloudError(
                    f"Chilicon login returned HTTP {response.status} instead of a redirect"
                )
            location = response.headers.get("Location")
            if location not in (f"/installation/{self.installation_hash}", "/dashboard"):
                if not location:
                    destination = "missing Location header"
                elif location == "/login":
                    destination = "redirected back to login"
                else:
                    destination = "unexpected redirect destination"
                raise CloudError(
                    f"Chilicon login did not redirect to the configured installation "
                    f"(HTTP {response.status}, {destination})"
                )
        if location == "/dashboard":
            # Installer login lands on a dashboard where the site is selected.
            for path, page in (
                ("/dashboard", "dashboard"),
                (f"/installation/{self.installation_hash}", "installation"),
            ):
                async with self.session.get(
                    f"{CHILICON_URL}{path}",
                    allow_redirects=False,
                    timeout=REQUEST_TIMEOUT,
                ) as response:
                    if response.status != 200:
                        raise CloudError(
                            f"Chilicon Installer {page} returned HTTP {response.status}"
                        )
        self._installer = location == "/dashboard"
        self._authenticated = True

    async def _get_json(self, query: str) -> object:
        async with self.session.get(
            f"{CHILICON_URL}/ajax/{query}",
            headers={"Referer": f"{CHILICON_URL}/installation/{self.installation_hash}"},
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        ) as response:
            if (
                response.status in (400, 401, 403)
                or 300 <= response.status < 400
                or (response.status == 200 and response.content_type == "text/html")
            ):
                raise SessionExpired(
                    f"Chilicon update rejected the session (HTTP {response.status})"
                )
            if response.status != 200:
                raise CloudError(f"Chilicon update returned HTTP {response.status}")
            try:
                return await response.json()
            except (aiohttp.ContentTypeError, ValueError):
                raise CloudError("Chilicon update did not return valid JSON") from None

    async def _fetch(self, today: str) -> Production:
        payload = await self._get_json(f"fetchOwnerUpdate?today={today}")
        if not isinstance(payload, list) or len(payload) != 3:
            raise CloudError("Chilicon update did not return three production fields")
        day_data, lifetime, current = payload
        if not isinstance(day_data, list):
            raise CloudError("Invalid day_data in Chilicon response")

        # Each sample is average watts over 1/12 hour. The -1 sentinel and
        # negative readings contribute no generated energy.
        daily_energy = 0.0
        for index, sample in enumerate(day_data):
            if type(sample) in (int, float) and -float_info.max <= sample < 0:
                continue
            try:
                daily_energy += _nonnegative(sample, "day_data sample") / 12000
            except CloudError:
                raise CloudError(
                    f"Invalid day_data sample at index {index} in Chilicon response "
                    f"({type(sample).__name__})"
                ) from None

        power = _nonnegative(current, "current") * 1000
        lifetime_energy = _nonnegative(lifetime, "lifetime")
        readings = None
        if self._installer:
            try:
                readings = await self._get_json(
                    f"fetchData?selection=p_out_avg&lastDay={today}&timeSpan=1&aggregateView=none"
                )
            except (CloudError, aiohttp.ClientError, TimeoutError):
                _LOGGER.debug("Inverter readings unavailable, retaining owner power")

        polled_at = dt.now()
        if polled_at.date().isoformat() != today:
            raise CloudError("Chilicon update crossed midnight for the requested day")
        inverters = None
        if readings is not None:
            try:
                inverters = _inverter_readings(readings, polled_at)
                if power == 0:
                    power = _nonnegative(
                        sum(row.power or 0 for row in inverters.values()), "inverter power"
                    )
            except CloudError:
                _LOGGER.debug("Invalid inverter readings, retaining owner power")
        return Production(
            _nonnegative(daily_energy, "daily energy"),
            _nonnegative(power, "power"),
            lifetime_energy,
            polled_at,
            self._installer,
            inverters,
        )

    async def fetch_data(self) -> Production:
        """Fetch one snapshot, logging in again at most once per update."""
        try:
            if not self._authenticated:
                await self._login()
            try:
                return await self._fetch(dt.now().date().isoformat())
            except SessionExpired:
                self._authenticated = False
                _LOGGER.debug("Refreshing the Chilicon session after an update rejection")
                await self._login()
                try:
                    return await self._fetch(dt.now().date().isoformat())
                except SessionExpired:
                    self._authenticated = False
                    raise
        except (aiohttp.ClientError, TimeoutError) as err:
            # aiohttp exceptions may contain the request URL or headers.
            raise CloudError(
                f"Chilicon cloud communication failed ({type(err).__name__})"
            ) from None


class ChiliconCoordinator(DataUpdateCoordinator[Production]):
    """Coordinate all production entities for a YAML installation."""

    def __init__(self, hass: HomeAssistant, cloud: ChiliconCloud, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="Chilicon Cloud",
            update_interval=UPDATE_INTERVAL,
        )
        self._cloud = cloud
        self._poll_finished = Event()
        self._poll_finished.set()

    async def async_request_refresh(self) -> None:
        """Refresh immediately or join a poll already in progress."""
        if not self._poll_finished.is_set():
            await self._poll_finished.wait()
            return
        await self.async_refresh()

    async def _async_update_data(self) -> Production:
        self._poll_finished.clear()
        try:
            return await self._cloud.fetch_data()
        except CloudError as err:
            _LOGGER.debug("Chilicon poll failed: %s", err)
            raise UpdateFailed(str(err)) from err
        finally:
            self._poll_finished.set()
