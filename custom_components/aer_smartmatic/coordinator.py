"""The Smart Matic's coordinator: when to read it, and its entities' updates.

Whether a status read is due is checked at each advertisement Home
Assistant passes on, and every minute while the device is heard. Home
Assistant passes on an advertisement only when its content changes, and the
Smart Matic's never does (just its name), so without the timer the regular
reads and the retries after a failure would never happen. A read is due when
none succeeded in the last 10 minutes, or the last exchange failed (with a
back-off after failures); the device code decides that, and does the
reading.

The coordinator also reads the status around each schedule's start and
end, so a run starting or ending shows without waiting for the next read,
and runs Update status (the action, the button and update_entity), sharing
one read when several ask at once.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_time, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import (
    UPDATED_LAST_JUST_NOW,
    UPDATED_LAST_JUST_NOW_FOR,
    UPDATED_LAST_STEPS,
    UPDATED_LAST_WITHIN,
)
from .godrej import SmartMatic
from .godrej.events import (
    DEVICE_CONNECT,
    DEVICE_DISCONNECT,
    DEVICE_REACHABILITY,
    DEVICE_SCHEDULES_UPDATE,
    DEVICE_STATUS_UPDATE,
)
from .godrej.schedule import next_change

_LOGGER = logging.getLogger(__name__)

# How often to check whether a read is due, between advertisements. The
# check itself sends nothing to the device.
POLL_CHECK_INTERVAL = timedelta(seconds=60)

# The device code's events; each updates the entities.
_EVENTS = (
    DEVICE_STATUS_UPDATE, DEVICE_REACHABILITY, DEVICE_SCHEDULES_UPDATE,
    DEVICE_CONNECT, DEVICE_DISCONNECT,
)


class SmartMaticCoordinator(ActiveBluetoothDataUpdateCoordinator[None]):
    """Reads one Smart Matic when due, and tells its entities of changes."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, instance: SmartMatic) -> None:
        super().__init__(
            hass,
            _LOGGER,
            address=instance.mac,
            mode=bluetooth.BluetoothScanningMode.PASSIVE,
            needs_poll_method=self._needs_poll,
            poll_method=self._poll,
            connectable=True,
        )
        self.config_entry = entry
        self.instance = instance
        self._update_now: asyncio.Task[None] | None = None
        self._next_change: CALLBACK_TYPE | None = None
        # The Updated last step entities last showed.
        self._shown_updated_last: str | None = None
        # The time of the last read someone asked for, for "Just now".
        self._asked_read_at: datetime | None = None

    # --- lifecycle

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Start following advertisements and the device's own events."""
        stop_bluetooth = super().async_start()
        for event in _EVENTS:
            self.instance.eventbus.add_listener(event, self._on_device_event)
        self.instance.eventbus.add_listener(DEVICE_SCHEDULES_UPDATE, self._on_schedules)
        self._plan_next_change()
        stop_checks = async_track_time_interval(
            self.hass, self._check_poll, POLL_CHECK_INTERVAL,
            name=f"Smart Matic {self.instance.mac} read check",
        )

        @callback
        def _stop() -> None:
            stop_bluetooth()
            stop_checks()
            for event in _EVENTS:
                self.instance.eventbus.remove_listener(event, self._on_device_event)
            self.instance.eventbus.remove_listener(DEVICE_SCHEDULES_UPDATE, self._on_schedules)
            self._cancel_next_change()
            if self._update_now is not None:
                self._update_now.cancel()

        return _stop

    def updated_last(self, now: datetime | None = None) -> str | None:
        """How recent the last status read is, as an Updated last step;
        None before the first read."""
        last = self.instance.last_update
        if last is None:
            return None
        age = ((now or dt_util.utcnow()) - last).total_seconds()
        for after, key in UPDATED_LAST_STEPS:
            if age > after:
                return key
        if last == self._asked_read_at and age <= UPDATED_LAST_JUST_NOW_FOR:
            return UPDATED_LAST_JUST_NOW
        return UPDATED_LAST_WITHIN

    async def _on_device_event(self, _data: object) -> None:
        # Entities update now, showing the current step.
        self._shown_updated_last = self.updated_last()
        self.async_update_listeners()

    async def _on_schedules(self, _data: object) -> None:
        # A new or changed list moves the next start or end.
        self._plan_next_change()

    # --- advertisements and background reads

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        # Not the base class's: entities don't need writing on every
        # advertisement (several a second); they follow the device's
        # events, including it being heard again.
        self._available = True
        self._last_service_info = service_info
        self.instance.set_advertising(True)
        if self.needs_poll(service_info):
            self._debounced_poll.async_schedule_call()

    @callback
    def _check_poll(self, _now: datetime) -> None:
        """Between advertisements: read if due, while the device is heard.

        Also moves Updated last on when the last read crosses a step, so
        it changes only then, or when a read succeeds after one.
        """
        updated_last = self.updated_last()
        if updated_last != self._shown_updated_last:
            self._shown_updated_last = updated_last
            self.async_update_listeners()
        info = self._last_service_info
        if info is not None and self.instance.heard and self.needs_poll(info):
            self._debounced_poll.async_schedule_call()

    @callback
    def _async_handle_unavailable(
        self, service_info: bluetooth.BluetoothServiceInfoBleak
    ) -> None:
        # No advertisements for a while: out of range or out of battery.
        super()._async_handle_unavailable(service_info)
        self.instance.set_advertising(False)

    def _needs_poll(
        self, _service_info: bluetooth.BluetoothServiceInfoBleak, _last_poll: float | None
    ) -> bool:
        return self.instance.needs_status_read()

    async def _poll(self, _service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        try:
            await self.instance.connect_if_needed()
        except Exception:  # noqa: BLE001 - logged, and backed off, by the device code
            return

    # --- Update status

    async def async_update_now(self) -> None:
        """Read the status and schedules now (Update status, update_entity).

        Callers at the same time share one read. Raises if the status
        can't be read; the schedules are read as a courtesy.
        """
        task = self._update_now
        if task is None or task.done():
            task = self.hass.async_create_task(self._read_now())
            self._update_now = task
        await asyncio.shield(task)

    async def _read_now(self) -> None:
        await self.instance.connect(purpose="update status")
        # The status it read (or shared) shows as Just now for a minute.
        self._asked_read_at = self.instance.last_update
        self._shown_updated_last = self.updated_last()
        self.async_update_listeners()
        await self.instance.read_schedules_quietly()

    # --- schedule starts and ends

    @callback
    def _plan_next_change(self) -> None:
        """Read the status after the next schedule start or end."""
        self._cancel_next_change()
        schedules = self.instance.schedules
        if not schedules:
            return
        upcoming = next_change(schedules, dt_util.now())
        if upcoming is None:
            return
        when, starting = upcoming
        _LOGGER.debug(
            "Next schedule %s on %s: %s", "start" if starting else "end",
            self.instance.mac, when.isoformat(timespec="minutes"),
        )

        @callback
        def _at_change(_now: datetime) -> None:
            self._next_change = None
            if self.instance.heard:
                self.instance.watch_schedule_change(starting=starting)
            self._plan_next_change()

        self._next_change = async_track_point_in_time(self.hass, _at_change, when)

    @callback
    def _cancel_next_change(self) -> None:
        if self._next_change is not None:
            self._next_change()
            self._next_change = None



def coordinator_for(entry: ConfigEntry) -> SmartMaticCoordinator | None:
    """The entry's coordinator, if it is loaded."""
    data = getattr(entry, "runtime_data", None)
    return data if isinstance(data, SmartMaticCoordinator) else None

