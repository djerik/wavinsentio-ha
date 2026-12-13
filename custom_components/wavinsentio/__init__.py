"""Wavin Sentio integration for Home Assistant."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
import operator
import time
from typing import Any

from homeassistant import config_entries, core
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from wavinsentio.wavinsentio import (
    Device,
    HCMode,
    Room,
    StandbyMode,
    UnauthorizedException,
    VacationMode,
    WavinSentio,
    WavinSentioException,
)

from .const import CONF_DEVICE_NAME, DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = ["binary_sensor", "climate", "sensor", "switch", "datetime", "select"]

# The cloud keeps answering with the previous configuration for a while after a
# change. Wait this many seconds before reading a change back.
CONFIRM_DELAY = 15
# Keep showing a sent value for at most this many seconds while the cloud still
# reports the old one.
PENDING_TIMEOUT = 90
# Vacation length used when no future end date is set. The Sentio app and the
# wavinsentio library use the same default.
DEFAULT_VACATION_LENGTH = timedelta(days=30)


async def async_setup_entry(hass: core.HomeAssistant, entry: config_entries.ConfigEntry) -> bool:
    """Set up Wavin Sentio from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    try:
        api = await hass.async_add_executor_job(
            WavinSentio, entry.data[CONF_EMAIL], entry.data[CONF_PASSWORD]
        )
    except UnauthorizedException as err:
        raise ConfigEntryAuthFailed(err) from err
    except WavinSentioException as err:
        raise ConfigEntryNotReady(err) from err

    coordinator = WavinSentioDataCoordinator(hass, api, entry.data[CONF_DEVICE_NAME])
    hass.data[DOMAIN]["coordinator" + entry.data[CONF_DEVICE_NAME]] = coordinator

    await coordinator.async_config_entry_first_refresh()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: config_entries.ConfigEntry) -> bool:
    """Unloading a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN].pop("coordinator" + entry.data[CONF_DEVICE_NAME], None)
        if coordinator is not None:
            coordinator.cancel_confirm()
    return unload_ok


async def async_setup(hass: core.HomeAssistant, config: dict) -> bool:
    """Set up the Wavin Sentio component."""
    # @TODO: Add setup code.
    return True


@dataclass(frozen=True)
class _Field:
    """A setting of the device that can be changed from Home Assistant."""

    name: str
    read: Callable[[Device], Any]
    write: Callable[[Device, Any], None]
    matches: Callable[[Any, Any], bool]


@dataclass
class _PendingChange:
    """A value sent to the cloud that the cloud has not reported back yet."""

    field: _Field
    value: Any
    deadline: float


def _field(name: str, owner: Callable[[Device], Any], attr: str, matches=operator.eq) -> _Field:
    """Describe the attribute `attr` of the object `owner` returns for a device."""

    def read(device: Device) -> Any:
        obj = owner(device)
        return None if obj is None else getattr(obj, attr)

    def write(device: Device, value: Any) -> None:
        obj = owner(device)
        if obj is not None:
            setattr(obj, attr, value)

    return _Field(name, read, write, matches)


def _find_room(device: Device, room_id) -> Room | None:
    for room in device.lastConfig.sentio.rooms:
        if room.id == room_id:
            return room
    return None


def _same_temperature(reported, sent) -> bool:
    return reported is not None and abs(reported - sent) < 0.05


def _same_time(reported, sent) -> bool:
    # The cloud does not necessarily keep the exact precision that was sent.
    return reported is not None and abs(reported - sent) < timedelta(minutes=1)


def _sentio(device: Device):
    return device.lastConfig.sentio


def _vacation_settings(device: Device):
    return device.lastConfig.sentio.vacationSettings


STANDBY = _field("standby mode", _sentio, "standbyMode")
HC_MODE = _field("heating/cooling mode", _sentio, "hcMode")
VACATION = _field("vacation mode", _vacation_settings, "vacationMode")
VACATION_UNTIL = _field("vacation end", _vacation_settings, "vacationModeUntil", _same_time)


def _room_setpoint(room_id) -> _Field:
    return _field(
        f"room {room_id} setpoint",
        lambda device: _find_room(device, room_id),
        "setpointTemperature",
        _same_temperature,
    )


def _room_vacation(room_id) -> _Field:
    return _field(
        f"room {room_id} vacation mode",
        lambda device: _find_room(device, room_id),
        "vacationMode",
    )


def _clear_placeholder_vacation_until(device: Device, started: datetime, finished: datetime) -> None:
    """Set the vacation end date to None when the controller has none.

    In that case the wavinsentio library reports "now + 30 days", which changes
    on every poll and hides that the controller has no end date stored.
    """
    settings = device.lastConfig.sentio.vacationSettings
    until = settings.vacationModeUntil
    margin = timedelta(seconds=1)
    if (
        until is not None
        and started + DEFAULT_VACATION_LENGTH - margin
        <= until
        <= finished + DEFAULT_VACATION_LENGTH + margin
    ):
        settings.vacationModeUntil = None


class WavinSentioDataCoordinator(DataUpdateCoordinator):
    """Get and update the latest data."""

    def __init__(self, hass: core.HomeAssistant, api: WavinSentio, device_name) -> None:
        """Initialize the WavinSentioDataCoordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="WavinSentioData",
            update_interval=timedelta(seconds=120),
        )
        self.api = api
        self.device_name = device_name
        self._device = None
        self._pending: dict[str, _PendingChange] = {}
        self._unsub_confirm: CALLBACK_TYPE | None = None

    async def _async_update_data(self) -> Device:
        started = dt_util.utcnow()
        try:
            device = await self.hass.async_add_executor_job(
                self.api.get_device, self.device_name
            )
        except UnauthorizedException as ex:
            raise ConfigEntryAuthFailed(ex) from ex
        except (WavinSentioException, KeyError, ValueError) as ex:
            raise UpdateFailed(f"Problems calling Wavin Sentio: {ex}") from ex
        # The cloud occasionally answers without the device configuration. Treat
        # that as a failed update instead of exposing an empty device.
        if not device.lastConfig.sentio.rooms:
            raise UpdateFailed("Wavin Sentio returned no configuration for the device")
        _clear_placeholder_vacation_until(device, started, dt_util.utcnow())
        self._apply_pending(device)
        self._device = device
        return device

    def _apply_pending(self, device: Device) -> None:
        """Keep sent values the cloud does not report yet."""
        now = time.monotonic()
        for key, change in list(self._pending.items()):
            reported = change.field.read(device)
            if change.field.matches(reported, change.value):
                _LOGGER.debug("Wavin Sentio confirmed %s = %s", key, change.value)
                del self._pending[key]
            elif now >= change.deadline:
                _LOGGER.warning(
                    "Wavin Sentio did not confirm %s = %s within %s seconds, it reports %s",
                    key, change.value, PENDING_TIMEOUT, reported,
                )
                del self._pending[key]
            else:
                _LOGGER.debug(
                    "Wavin Sentio still reports %s = %s, keeping the sent value %s",
                    key, reported, change.value,
                )
                change.field.write(device, change.value)
        if self._pending:
            self._schedule_confirm()

    @callback
    def _schedule_confirm(self) -> None:
        """Read the device again once the cloud has had time to apply changes."""
        self.cancel_confirm()
        self._unsub_confirm = async_call_later(self.hass, CONFIRM_DELAY, self._async_confirm)

    async def _async_confirm(self, _now) -> None:
        self._unsub_confirm = None
        await self.async_request_refresh()

    @callback
    def cancel_confirm(self) -> None:
        """Cancel a scheduled read-back."""
        if self._unsub_confirm is not None:
            self._unsub_confirm()
            self._unsub_confirm = None

    async def _async_send(self, func, *args):
        """Send a change to the Wavin cloud and report a failure to the user."""
        try:
            return await self.hass.async_add_executor_job(func, *args)
        except WavinSentioException as ex:
            raise HomeAssistantError(f"Wavin Sentio did not accept the change: {ex}") from ex

    async def _async_change(self, field: _Field, value, func, *args) -> None:
        """Send a change and show it right away.

        Reading the device straight after a change returns the old
        configuration, so the sent value is kept until the cloud reports it.
        """
        await self._async_send(func, *args)
        _LOGGER.debug("Sent %s = %s to Wavin Sentio", field.name, value)
        self._pending[field.name] = _PendingChange(field, value, time.monotonic() + PENDING_TIMEOUT)
        if self._device is not None:
            field.write(self._device, value)
            self.async_set_updated_data(self._device)
        self._schedule_confirm()

    def get_device(self) -> Device:
        """Return the current device."""
        return self._device

    def get_rooms(self):
        """Return all rooms for the current device."""
        return self.get_device().lastConfig.sentio.rooms

    def get_room(self, id) -> Room:
        """Return the room with the specified id, or None if not found."""
        return _find_room(self.get_device(), id)

    async def set_new_temperature(self, room_id, temperature):
        """Set a new temperature for the specified room."""
        await self._async_change(
            _room_setpoint(room_id), temperature,
            self.api.set_temperature, self.device_name, room_id, temperature,
        )

    def set_new_profile(self, code, profile):
        """Set a new profile for the specified code."""
        _LOGGER.debug("Setting profile: %s", profile)
        return self._async_send(self.api.set_profile, code, profile)

    async def turn_on_standby(self):
        """Turn on standby mode for the device."""
        await self._set_standby(StandbyMode.STANDBY_MODE_ON)

    async def turn_off_standby(self):
        """Turn off standby mode for the device."""
        await self._set_standby(StandbyMode.STANDBY_MODE_OFF)

    async def _set_standby(self, mode: StandbyMode):
        await self._async_change(STANDBY, mode, self.api.set_standby_mode, self.device_name, mode)

    async def set_hc_mode(self, hc_mode: HCMode):
        """Set the heating/cooling mode for the device."""
        await self._async_change(HC_MODE, hc_mode, self.api.set_HC_mode, self.device_name, hc_mode.value)

    async def turn_on_vacation_mode_device(self):
        """Turn on vacation mode for the device and all its rooms.

        The controller needs a future end date, so one is sent first when the
        device has none.
        """
        until = self.get_device().lastConfig.sentio.vacationSettings.vacationModeUntil
        if until is None or until <= dt_util.utcnow():
            await self.set_vacation_mode_until(dt_util.utcnow() + DEFAULT_VACATION_LENGTH)
        await self._set_vacation_mode(VacationMode.VACATION_MODE_ON)

    async def turn_off_vacation_mode_device(self):
        """Turn off vacation mode for the device and all its rooms."""
        await self._set_vacation_mode(VacationMode.VACATION_MODE_OFF)

    async def _set_vacation_mode(self, mode: VacationMode):
        await self._async_change(VACATION, mode, self.api.set_vacation_mode, self.device_name, mode)
        # The controller does not move the rooms into or out of vacation by
        # itself; the Sentio app changes every room as well.
        failed = []
        for room in list(self.get_rooms()):
            if room.vacationMode == mode:
                continue
            try:
                await self._set_vacation_mode_room(room.id, mode)
            except HomeAssistantError as ex:
                _LOGGER.error("Could not change vacation mode of room %s: %s", room.titlePersonalized, ex)
                failed.append(room.titlePersonalized)
        if failed:
            raise HomeAssistantError(
                f"Wavin Sentio did not change vacation mode for: {', '.join(failed)}"
            )

    async def turn_on_vacation_mode_room(self, room_id):
        """Turn on vacation mode for the room."""
        await self._set_vacation_mode_room(room_id, VacationMode.VACATION_MODE_ON)

    async def turn_off_vacation_mode_room(self, room_id):
        """Turn off vacation mode for the room."""
        await self._set_vacation_mode_room(room_id, VacationMode.VACATION_MODE_OFF)

    async def _set_vacation_mode_room(self, room_id, mode: VacationMode):
        await self._async_change(
            _room_vacation(room_id), mode,
            self.api.set_vacation_mode_room, self.device_name, room_id, mode,
        )

    async def set_vacation_mode_until(self, value: datetime):
        """Set the vacation end date."""
        # The library formats the date as UTC with a trailing Z.
        value = dt_util.as_utc(value).replace(microsecond=0)
        await self._async_change(
            VACATION_UNTIL, value, self.api.set_vacation_mode_until, self.device_name, value
        )
