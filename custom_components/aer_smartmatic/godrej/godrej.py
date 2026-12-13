from __future__ import annotations

import asyncio
import contextlib
import contextvars
import random
from dataclasses import dataclass
import logging
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import TYPE_CHECKING, Any, TypeVar
from datetime import datetime, timedelta, timezone
from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.service import BleakGATTService
from bleak_retry_connector import establish_connection

from homeassistant.components.bluetooth import (
    async_ble_device_from_address,
    async_last_service_info,
    async_scanner_by_source,
)
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

from . import cbor
from .const import (
    NEW_BATTERY_MIN,
    NEW_BATTERY_RISE,
    SETUP_SETTLE,
    CLOCK_CHECK_ATTEMPTS,
    CLOCK_CHECK_INTERVAL,
    CLOCK_CHECK_TIMEOUT,
    SAVE_FINISH_TIMEOUT,
    STATUS_TIMEOUT,
    PROBE_TIMEOUT,
    DETECT_TIMEOUT,
    ACK_TIMEOUT,
    BATTERY_CUTOFF_MV,
    BACKGROUND_PURPOSES,
    CONNECT_ATTEMPTS,
    CONNECT_TIMEOUT,
    SCHEDULE_START_READS,
    STUCK_AFTER,
    HEARD_RECENTLY,
    CLOCK_TOLERANCE,
    CLOCK_READ_TIMEOUT,
    CONNECT_RETRY_BACKOFF,
    MAIN_SVC,
    NOTIFY_CHAR,
    DEFAULT_COMMAND_CHAR,
    DEFAULT_REPLY_CHAR,
    COMMAND_CHAR_CANDIDATES,
    SPRAY_INTERVALS,
    DEFAULT_SPRAY_INTERVAL,
    ACTION_SETTLE,
    SCHEDULE_CHAR,
    SCHEDULE_REPLY_TIMEOUT,
    SCHEDULE_PAUSE,
)
from .schedule import (
    Schedule, ScheduleError, normalise_schedule_dict, validate as validate_schedules,
)
from .eventbus import EventBus
from .devicestatus import ACK_OK, STATUS_REPLY_MT, DeviceStatus
from .exception import (
    BatteryTooLow,
    CommandNotConfirmed,
    InvalidDeviceError,
    ConnectionError,
    DeviceBusy,
    NoClock,
    NotIdle,
    ScheduleRunning,
    SchedulesChanged,
    SchedulesNotStored,
)
from .events import (
    DEVICE_CONNECT,
    DEVICE_DISCONNECT,
    DEVICE_REACHABILITY,
    DEVICE_SCHEDULES_UPDATE,
    DEVICE_STATUS_UPDATE
)

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")

# When a user's request (a press, Identify, a save, Update status) must have
# the link by, counted from the request: it waits for its turn and the
# connection within CONNECT_TIMEOUT, or fails, as an answer should come
# quickly. Cleared once the link is up.
_link_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "link_deadline", default=None
)

# Seconds between the set-time message and the next one.
SET_TIME_PACING = 1.0

# Limits for reassembling frames split over several notifications.
_MAX_FRAME_LEN = 512
_FRAGMENT_TIMEOUT = 2.0

# Replies to commands (request mT + 50), for logging.
_ACK_LABELS = {
    152: "Clock set",
    164: "Clock read",
    154: "Spray command",
    155: "Refill reset",
    156: "Auto-spray stop",
    153: "Schedule upload",
    158: "Schedule removal",
    159: "Schedule read",
    163: "LED test",
}
# Message numbers (mN). The device copies a message's mN into its reply
# (refusals included; tested on fw 3.0.8-IN), so each message gets its own
# and replies are matched by it; a refusal's mT is just the previous
# reply's. Numbers come from 100-253, always encoded in two bytes (0x18 nn)
# like the reply types,
# and never 150-170: a reply carrying one of those is from a firmware that
# doesn't copy the number, which puts its reply type there instead.
_MN_FIRST, _MN_LAST = 100, 253
_MN_REPLY_TYPES = range(150, 171)
_MN_CHOICES = [n for n in range(_MN_FIRST, _MN_LAST + 1) if n not in _MN_REPLY_TYPES]


def with_mn(payload: bytes, mn: int) -> bytes:
    """``payload`` with its message number replaced by ``mn``.

    The messages built here carry their reply type as a placeholder,
    encoded as ``"mN": 0x18 nn``; ``mn`` takes the same two bytes.
    """
    key = _cbor_key("mN") + b"\x18"
    at = payload.find(key)
    if at < 0 or not 24 <= mn <= 255:
        raise ValueError(f"Can't number message {payload.hex()} with {mn}")
    at += len(key)
    return payload[:at] + bytes([mn]) + payload[at + 1:]


@dataclass
class _Waiter:
    """A message sent and awaiting its reply."""

    reply_mt: int
    label: str
    future: asyncio.Future[DeviceStatus]


def _cbor_uint(n: int) -> bytes:
    """Encode a non-negative int as a CBOR major-type-0 value."""
    if n < 24:
        return bytes([n])
    if n < 0x100:
        return bytes([0x18, n])
    if n < 0x10000:
        return bytes([0x19]) + n.to_bytes(2, "big")
    if n < 0x100000000:
        return bytes([0x1A]) + n.to_bytes(4, "big")
    return bytes([0x1B]) + n.to_bytes(8, "big")


def _cbor_int(n: int) -> bytes:
    """Encode a (possibly negative) int as CBOR."""
    if n >= 0:
        return _cbor_uint(n)
    head = _cbor_uint(-1 - n)
    return bytes([head[0] | 0x20]) + head[1:]


def _cbor_key(text: str) -> bytes:
    """Encode a short (<24 char) ASCII map key as a CBOR text string."""
    raw = text.encode("ascii")
    return bytes([0x60 | len(raw)]) + raw


def encode_message(**fields: int | bool) -> bytes:
    """Encode a device message as an indefinite-length CBOR map.

    Messages are indefinite-length maps (``BF … FF``), with the
    *response* message type as ``mN``. Values are ints, or
    bools (encoded as CBOR true/false).
    """
    out = bytearray([0xBF])  # indefinite-length map
    for key, value in fields.items():
        out += _cbor_key(key)
        if isinstance(value, bool):  # must precede the int check
            out += bytes([0xF5 if value else 0xF4])
        else:
            out += _cbor_int(value)
    out += bytes([0xFF])  # break
    return bytes(out)


def spray_now_msg(interval: int = 0) -> bytes:
    """Spray-now message. ``interval`` in minutes; 0 means "once, now",
    a positive value starts auto-spraying at that interval."""
    return encode_message(mT=104, mN=154, rI=interval)


# {"mT": 107, "mN": 157} -> bf626d54186b626d4e189dff
FETCH_STATUS_MSG = encode_message(mT=107, mN=157)
# {"mT": 104, "mN": 154, "rI": 0} -> bf626d541868626d4e189a62724900ff
SPRAY_NOW_MSG = spray_now_msg(0)
# {"mT": 106, "mN": 156, "sS": true} -> stop auto-spray
STOP_SPRAY_MSG = encode_message(mT=106, mN=156, sS=True)
# {"mT": 105, "mN": 155, "rR": true} -> mark the cartridge as refilled
RESET_REFILL_MSG = encode_message(mT=105, mN=155, rR=True)

# {"mT": 113, "mN": 163}: "test LED", lights all three interval lights.
# They stay lit until the next mode command; "auto off" clears them.
LED_TEST_MSG = encode_message(mT=113, mN=163)
# Seconds the lights stay on for Identify.
IDENTIFY_SECONDS = 3

REMOVE_SCHEDULES_MSG = encode_message(mT=108, mN=158)
RETRIEVE_SCHEDULES_MSG = encode_message(mT=109, mN=159)
# {"mT": 114, "mN": 164}: read the clock. The reply's tID is the device's
# local time in seconds; it knows no time zone, so read as UTC it gives
# the device's wall-clock time.
READ_CLOCK_MSG = encode_message(mT=114, mN=164)


def encode_schedules(schedules: list[Schedule]) -> bytes:
    """Build the ``mT=103`` set-schedules message.

    ``{mT, mN, S: [{s: <5 bytes>}, ...]}``, with Jackson's indefinite-length
    map and array markers.
    """
    out = bytearray([0xBF])
    out += _cbor_key("mT") + _cbor_uint(103)
    out += _cbor_key("mN") + _cbor_uint(153)
    out += _cbor_key("S") + bytes([0x9F])  # indefinite-length array
    for schedule in schedules:
        entry = schedule.to_bytes()
        out += bytes([0xBF]) + _cbor_key("s") + bytes([0x40 | len(entry)]) + entry
        out += bytes([0xFF])
    out += bytes([0xFF, 0xFF])  # end of array, end of map
    return bytes(out)


def encode_set_time(now: datetime | None = None) -> bytes:
    """Build the ``mT=102`` set-time message: an indefinite-length CBOR map with the epoch (``eP``,
    always forced to a fixed 8-byte integer), the standard (non-DST) UTC
    offset in minutes negated (``tZ``), and the zone's DST savings in
    milliseconds (``tD``). ``mN`` is the response message type (152), same
    quirk as the fetch-status message.
    """
    now = now or dt_util.now()
    epoch = int(now.timestamp())

    utcoffset = now.utcoffset() or timedelta()
    dst = now.dst() or timedelta()
    raw_offset_minutes = int((utcoffset - dst).total_seconds() // 60)
    tz = raw_offset_minutes * -1

    tzinfo = now.tzinfo
    dst_savings_ms = 0
    if tzinfo is not None:
        year = now.year
        jan = datetime(year, 1, 1, tzinfo=tzinfo).dst() or timedelta()
        jul = datetime(year, 7, 1, tzinfo=tzinfo).dst() or timedelta()
        dst_savings_ms = int(max(jan, jul).total_seconds() * 1000)

    out = bytearray([0xBF])  # indefinite-length map
    out += _cbor_key("mT") + _cbor_uint(102)
    out += _cbor_key("mN") + _cbor_uint(152)
    out += _cbor_key("eP") + bytes([0x1B]) + epoch.to_bytes(8, "big")
    out += _cbor_key("tZ") + _cbor_int(tz)
    out += _cbor_key("tD") + _cbor_int(dst_savings_ms)
    out += bytes([0xFF])
    return bytes(out)


class SmartMatic:
    def __init__(
        self,
        hass: HomeAssistant,
        mac: str,
        *,
        command_char: str | None = None,
        reply_char: str | None = None,
        has_clock: bool = True,
    ) -> None:
        """``command_char``/``reply_char`` are the characteristics stored at
        setup (see detect_channels()); without them the defaults are used.
        ``has_clock``: found at setup; without a clock there are no
        schedules, and the clock is never read or set."""
        self.hass = hass
        self.mac = mac
        self.has_clock = has_clock
        # Setup's finding (detect_channels): whether the device keeps time.
        self.detected_clock: bool | None = None
        self.client: BleakClient | None = None
        self.device_status: DeviceStatus | None = None
        # The device's own schedules as last read back; None until read.
        self.schedules: list[Schedule] | None = None
        self.schedules_read_at: datetime | None = None
        self.eventbus = EventBus()

        self._connect_lock = asyncio.Lock()
        # Held for a whole schedule read-modify-write, so two edits cannot
        # read the same list and then overwrite each other.
        self._schedules_lock = asyncio.Lock()
        # The last schedule read failed: read them again after the next
        # successful status read.
        self._schedules_stale = False
        # The device's clock as last read on a new link, and its offset.
        self.device_time: datetime | None = None
        self.clock_offset: float | None = None
        self.clock_read_at: datetime | None = None
        self._clock_unreadable = False
        # When the clock was last checked (monotonic), and whether it should
        # be checked at the next chance anyway (see _clock_due).
        self._clock_checked_at: float | None = None
        self._clock_check_wanted = True
        # User requests waiting for their turn: a background clock check
        # gives way to them.
        self._user_waiting = 0
        self._clock_task: asyncio.Task[None] | None = None
        # When new batteries were last seen (see _note_new_batteries), and
        # the battery level from before a restart, until a status is read.
        self.batteries_replaced_at: datetime | None = None
        self.restored_battery_percent: int | None = None
        self._link_holds = 0  # operations keeping the link open
        self._queued = 0  # operations waiting for their turn
        # A read-back scheduled but not yet waiting for its turn.
        self._refresh_pending = False
        # A reply was missed: close the link when the operation ends, so a
        # late reply can't be taken for the answer to a later message.
        self._drop_link = False
        self._clock_just_set = False
        # Schedule saves run to their end even if the caller is cancelled.
        self._save_tasks: set[asyncio.Task[Any]] = set()
        # Watches in the middle of a read, which a newer watch lets finish.
        self._watch_reading: set[asyncio.Task[Any]] = set()
        # Not heard for a while: read the status again once it is heard.
        self._status_outdated = False
        self._command_owner: asyncio.Task[Any] | None = None
        self._stale_read: asyncio.Task[None] | None = None
        self._disconnect_task: asyncio.Task[None] | None = None
        self._retry_after: datetime | None = None
        self._poll_failures = 0

        self._command_char: str = command_char or DEFAULT_COMMAND_CHAR
        self._reply_char: str = reply_char or DEFAULT_REPLY_CHAR
        self._failure_logged = False
        self._subscribed = False
        self._subscribe_lock = asyncio.Lock()
        self._last_reply_char: str | None = None
        # Detection only: walk the whole service, subscribe to everything.
        self._detecting = False
        self._subscribe_all = False
        # Messages awaiting replies, by the message number (mN) they went
        # out with; the next number to hand out (from a random start, so
        # numbers differ from one run to the next); whether the device
        # copies our numbers back (see _waiter_for).
        self._waiters: dict[int, _Waiter] = {}
        self._mn_next = random.choice(_MN_CHOICES)
        self._echoes_mn = True
        # Setup: the number of each probe sent, and the characteristic it
        # went to, so a late reply is credited to its own probe.
        self._probe_sent: dict[int, str] = {}
        self._command_lock = asyncio.Lock()
        # The status read in progress, if any. It may be waiting for its
        # reply without holding the lock; other callers share its result.
        self._status_read: asyncio.Future[bool] | None = None
        # Loop time of the last failed connect, so queued commands give up
        # at once instead of each waiting out their own attempts.
        self._connect_failed_at: float | None = None
        # The one connection attempt in flight, shared by everyone waiting.
        self._link_task: asyncio.Task[BleakClient] | None = None
        self._link_waiters = 0
        self._start_watch: asyncio.Task[None] | None = None
        self._link_failures = 0  # in a row, while heard
        self._refresh_task: asyncio.Task[None] | None = None
        # Reachability: off only on real trouble, not on the normal
        # disconnect after each exchange.
        self.last_update: datetime | None = None
        self.reachable: bool | None = None
        self._advertising: bool | None = None
        self._last_exchange_ok: bool | None = None
        # uuid -> (partial frame, time of last fragment)
        self._rx_buffers: dict[str, tuple[bytearray, float]] = {}

    @property
    def command_char(self) -> str:
        return self._command_char

    @property
    def reply_char(self) -> str:
        return self._reply_char

    def set_advertising(self, seen: bool) -> None:
        """Report whether Home Assistant currently sees the device advertise."""
        heard_changed = self._set_heard(seen)
        self._update_reachable(force=heard_changed)

    def _set_exchange_ok(self, ok: bool) -> None:
        self._last_exchange_ok = ok
        heard_changed = self._set_heard(True) if ok else False  # it answered
        self._update_reachable(force=heard_changed)

    def _set_heard(self, seen: bool) -> bool:
        """Track whether the device is heard, logging each change once.

        Returns True when ``heard`` changed, so entities can be told even if
        Connection status stays the same (e.g. after a failed exchange)."""
        was_heard = self.heard
        if seen and self._advertising is False:
            _LOGGER.info("%s is heard again; its entities are available", self.mac)
        elif not seen and self._advertising is not False:
            _LOGGER.info("%s is no longer heard; its entities are unavailable", self.mac)
            # It may have changed while away (batteries out, its button):
            # read it again as soon as it is heard, and check its clock.
            self._status_outdated = True
            self._clock_check_wanted = True
        self._advertising = seen
        return self.heard != was_heard

    @property
    def heard(self) -> bool:
        """False once Home Assistant reports the device gone (no advertisements
        for a while), until it is heard again. Entities that read or control
        the device are unavailable while it is not heard."""
        return self._advertising is not False

    def _update_reachable(self, *, force: bool = False) -> None:
        if self._advertising is None and self._last_exchange_ok is None:
            value = None
        else:
            value = self._advertising is not False and self._last_exchange_ok is not False
        if value != self.reachable or force:
            self.reachable = value
            self.eventbus.send(DEVICE_REACHABILITY, self)

    @property
    def _write_char(self) -> str:
        return self._command_char

    async def connect(
        self, *, status_timeout: float = STATUS_TIMEOUT, purpose: str = "status poll"
    ) -> bool:
        """Open the BLE link and fetch a fresh device status.

        One operation (see _operation): a press meanwhile waits for it.
        Callers asking while a read is in progress share its result.
        """
        current = self._status_read
        # Not from inside an operation (Identify's check): a read queued
        # behind it would wait for it, and it for the read.
        in_operation = self._command_owner is asyncio.current_task()
        if current is not None and not current.done() and not in_operation:
            # e.g. Update status during a background read: share its result,
            # but someone waiting still gets an answer as quickly as usual.
            if purpose in BACKGROUND_PURPOSES:
                return await asyncio.shield(current)
            try:
                return await asyncio.wait_for(
                    asyncio.shield(current), CONNECT_TIMEOUT + status_timeout
                )
            except TimeoutError as e:
                raise ConnectionError(
                    f"Failed to connect to device: still connecting to {self.mac}"
                ) from e
        read = asyncio.get_running_loop().create_future()
        # Mark a failure as seen even if nobody else was waiting for it.
        read.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._status_read = read
        try:
            result = await self._connect_and_read(status_timeout, purpose)
        except asyncio.CancelledError:
            read.cancel()
            raise
        except BaseException as e:
            read.set_exception(e)
            # Someone asked (Update status): like a failed command, show it
            # in Connection status and let the background check retry.
            # A failed background read is counted in connect_if_needed.
            if isinstance(e, Exception) and purpose not in BACKGROUND_PURPOSES:
                self._set_exchange_ok(False)
            raise
        read.set_result(result)
        return result

    @property
    def _reading_status(self) -> bool:
        return self._status_read is not None and not self._status_read.done()

    async def _connect_and_read(self, status_timeout: float, purpose: str) -> bool:
        async with self._operation(user=purpose not in BACKGROUND_PURPOSES):
            try:
                async with self._connect_lock:
                    self._clock_just_set = False
                    await self._open_connection(purpose=purpose)
                    if purpose == "status poll":
                        # Background: a good moment for the clock, if due.
                        await self._sync_clock_if_due()
                if self._clock_just_set:
                    # Let the device take its new time before asking (as the
                    # app paces it); not needed when the clock was left alone.
                    await asyncio.sleep(SET_TIME_PACING)
                async with self._connect_lock:
                    _LOGGER.debug("Asking %s for its status", self.mac)
                    mn, waiter = await self._send_expecting(
                        FETCH_STATUS_MSG, STATUS_REPLY_MT, "Status request"
                    )
                await self._await_status_reply(mn, waiter, status_timeout)
            except BaseException:
                self._missed_reply()
                raise

        # Got a fresh status, clear any retry cooldown from earlier failures.
        self._retry_after = None
        self._poll_failures = 0
        return True

    async def read_schedules(self, *, user: bool = True) -> list[Schedule]:
        """Read the schedules stored on the device. ``user``: someone is
        waiting for them (see _operation)."""
        self._need_clock()
        _LOGGER.debug("Asking %s for its schedules", self.mac)
        try:
            reply = await self._write_action(
                RETRIEVE_SCHEDULES_MSG, 159, timeout=SCHEDULE_REPLY_TIMEOUT,
                refresh=False, user=user,
            )
            entries = []
            try:
                message = cbor.loads(reply.raw)
                for item in message.get("S") or []:
                    entries.append(Schedule.from_bytes(bytes(item["s"])))
            except (cbor.CBORError, KeyError, TypeError, ScheduleError) as e:
                raise ConnectionError(f"Unreadable schedule list from {self.mac}: {e}") from e
        except Exception:
            self._schedules_stale = True
            raise
        self._schedules_stale = False
        _LOGGER.debug(
            "Schedules on %s: %s", self.mac, "; ".join(map(str, entries)) or "none"
        )
        self.schedules = entries
        self.schedules_read_at = dt_util.utcnow()
        self.eventbus.send(DEVICE_SCHEDULES_UPDATE, self)
        return entries

    def _set_acknowledged(self, schedules: list[Schedule]) -> None:
        """The device acknowledged this list: show it until it is read."""
        self.schedules = list(schedules)
        self.eventbus.send(DEVICE_SCHEDULES_UPDATE, self)

    async def read_schedules_quietly(self) -> list[Schedule] | None:
        """read_schedules(), but log a failure instead of raising it.

        Reading the list is a courtesy: firmwares that never answer the
        retrieve message (109) must not fail the exchange it came with.
        Not limited in time like a user's request: it may wait its turn.
        A device with no clock has none to read.
        """
        if not self.has_clock:
            return None
        try:
            return await self.read_schedules(user=False)
        except Exception as e:
            _LOGGER.warning("Could not read the schedules of %s: %s", self.mac, e)
            _LOGGER.debug("Schedule read for %s failed", self.mac, exc_info=True)
            return None

    def _reread_schedules_if_stale(self) -> None:
        """After a successful status read: if the last schedule read
        failed, read the schedules again in the background."""
        if not self._schedules_stale or (self._stale_read and not self._stale_read.done()):
            return

        async def _read() -> None:
            async with self._schedules_lock:
                if self._schedules_stale:  # a save may have read them meanwhile
                    _LOGGER.debug("Reading the schedules of %s again: the last read failed", self.mac)
                    await self.read_schedules_quietly()

        self._stale_read = asyncio.get_running_loop().create_task(_read())

    async def set_schedules(
        self, schedules: list[Schedule], expected: list[dict[str, Any]] | None = None
    ) -> list[Schedule]:
        """Replace the device's schedules.

        "Remove all", a 3 s pause, then one upload with every schedule
        (skipped for an empty list), then a read-back so ``schedules``
        shows what the device actually holds.

        ``expected``: the list an edit started from, as the Schedules sensor
        shows it. If given, the device is read first and nothing is
        written when its list differs (changed elsewhere meanwhile).
        """
        self._need_clock()
        validate_schedules(schedules)

        async def _save() -> list[Schedule]:
            async with self._schedules_lock:
                return await self._set_schedules(schedules, expected)

        return await self._run_to_end(_save())

    async def _run_to_end(self, save: Coroutine[Any, Any, _T]) -> _T:
        """Run a schedule save to its end even if the caller is cancelled
        (a closed dialog, a timed-out action): stopped between "remove
        all" and the upload, it would leave the device with no schedules."""
        task = asyncio.get_running_loop().create_task(save)
        self._save_tasks.add(task)
        task.add_done_callback(self._save_done)
        return await asyncio.shield(task)

    def _save_done(self, task: asyncio.Task[Any]) -> None:
        self._save_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            # Seen by the caller, unless it stopped waiting.
            _LOGGER.debug("Schedule save on %s ended: %r", self.mac, task.exception())

    async def _set_schedules(
        self, schedules: list[Schedule], expected: list[dict[str, Any]] | None
    ) -> list[Schedule]:
        """set_schedules() with ``_schedules_lock`` already held. One
        operation (a press meanwhile waits, rather than widening the gap
        with no schedules), with the link open from the first read to the
        read-back."""
        async with self._operation(user=True):
            if self.has_clock:
                # Schedules run on the device's clock: check it first.
                async with self._connect_lock:
                    await self._ensure_connected(purpose="schedule save")
                    await self._ensure_subscribed()
                    await self._sync_clock_if_due(force=True)
            return await self._replace_schedules(schedules, expected)

    async def _replace_schedules(
        self, schedules: list[Schedule], expected: list[dict[str, Any]] | None
    ) -> list[Schedule]:
        if expected is not None:
            current = [normalise_schedule_dict(s.as_dict()) for s in await self.read_schedules()]
            if current != [normalise_schedule_dict(e) for e in expected]:
                raise SchedulesChanged(f"The schedules on {self.mac} changed")
        _LOGGER.debug(
            "Replacing the schedules on %s with: %s",
            self.mac, "; ".join(map(str, schedules)) or "none",
        )
        loop = asyncio.get_running_loop()
        removed_at = loop.time()
        await self._write_action(
            REMOVE_SCHEDULES_MSG, 158, timeout=SCHEDULE_REPLY_TIMEOUT, refresh=False
        )
        # Acknowledged: the device is empty now. ``schedules`` follows each
        # acknowledgement, so it is right even if the read-back below fails.
        self._set_acknowledged([])
        # Whatever goes wrong from here, also try to read the list back.
        done = False
        try:
            if schedules:
                await asyncio.sleep(max(0.0, SCHEDULE_PAUSE - (loop.time() - removed_at)))
                await self._write_action(
                    encode_schedules(schedules), 153, char=SCHEDULE_CHAR,
                    timeout=SCHEDULE_REPLY_TIMEOUT, refresh=False,
                )
                self._set_acknowledged(schedules)
            # Still read back: an acknowledgement doesn't prove the device
            # kept the list (it drops schedules over 144 sprays).
            stored = await self.read_schedules_quietly()
            done = True
        finally:
            if not done:
                await self.read_schedules_quietly()
            # "Remove all" interrupts a running schedule: read the status to
            # show that. A saved schedule covering the current time starts
            # again within about a minute, so watch for that too.
            self._schedule_refresh()
            if any(self._covers_now(s) for s in schedules):
                self._watch_schedule_start()
        if stored is None:
            # The device took the upload but will not list it back:
            # ``schedules`` keeps the acknowledged list.
            return schedules
        # Above 144 sprays the device acknowledges the upload but drops the
        # schedule, so check what it actually holds.
        if [s.to_bytes() for s in stored] != [s.to_bytes() for s in schedules]:
            raise SchedulesNotStored(
                f"{self.mac} holds {len(stored)} of the {len(schedules)} schedules sent"
            )
        return stored

    @staticmethod
    def _schedule_target(target: str | int) -> int:
        """Schedule number 1-10, "current" or "all" -> the device's code."""
        if target == "current":
            return 128
        if target == "all":
            return 255
        number = int(target)
        if not 1 <= number <= 10:
            raise ScheduleError("Pick a schedule number from 1 to 10, current or all")
        return number - 1

    async def stop_schedule(self, target: str | int) -> None:
        """Skip the rest of a schedule's run today (106 with its number).

        Tested on fw 3.0.8-IN: the run stops and manual control works
        again. The schedule runs as usual in its next window: the device
        clears the stop once its clock has been past the window's end for
        about 50 s (it checks its schedules every ~45-50 s).
        """
        self._need_clock()
        code = self._schedule_target(target)
        _LOGGER.debug("Sending stop schedule (%s, code %s) to %s", target, code, self.mac)
        await self._write_action(encode_message(mT=106, mN=156, sS=code), 156)

    @staticmethod
    def _covers_now(schedule: Schedule, now: datetime | None = None) -> bool:
        """The window holds ``now``, allowing a minute either side: the
        device checks its schedules only about every 45-50 s (the same
        allowance as running_schedule)."""
        now = now or dt_util.now()
        minute = now.weekday() * 24 * 60 + now.hour * 60 + now.minute
        return any(start - 1 <= minute <= end + 1 for start, end in schedule.windows())

    def _watch_schedule_start(self) -> None:
        """After a save: watch for a schedule covering now to start."""
        self.watch_schedule_change(starting=True)

    def watch_schedule_change(self, *, starting: bool) -> None:
        """Read the status at 30, 60 and 90 s from now, until it shows a
        schedule run (``starting``) or no schedule run.

        For a save covering the current time, and for each schedule's
        start and end (the device starts and stops a run at its next
        schedule check, within about a minute).
        A newer watch replaces this one. One in the middle of a read
        finishes the read first: cancelling it there would cut the
        exchange short.
        """
        if not self.has_clock:
            return  # no schedules run
        previous = self._start_watch
        if previous is not None and previous not in self._watch_reading:
            previous.cancel()

        async def _watch() -> None:
            me = asyncio.current_task()
            loop = asyncio.get_running_loop()
            began = loop.time()
            for index, at in enumerate(SCHEDULE_START_READS):
                await asyncio.sleep(max(0.0, at - (loop.time() - began)))
                if me is not None:
                    self._watch_reading.add(me)
                failed: Exception | None = None
                try:
                    async with self._operation(), self._connect_lock:
                        await self._ensure_connected(purpose="read-back")
                        await self._ensure_subscribed()
                        if index == 0:
                            # A schedule start or end: the clock matters now.
                            await self._sync_clock_if_due(force=True)
                        await self.get_device_status()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - the next read may work
                    failed = e
                finally:
                    if me is not None:
                        self._watch_reading.discard(me)
                if self._start_watch is not me:
                    return  # a newer watch took over
                if failed is not None:
                    _LOGGER.debug("Status read for a schedule change failed: %s", failed)
                    continue
                status = self.device_status
                running = status is not None and status.spray_source == "schedule"
                if running == starting:
                    _LOGGER.debug(
                        "%s %s a schedule run", self.mac, "started" if starting else "ended"
                    )
                    return

        self._start_watch = asyncio.get_running_loop().create_task(_watch())

    def running_schedule(self, now: datetime | None = None) -> int | None:
        """The number (1-based) of the schedule running now, if any.

        From the status (a schedule run, with its interval) and the last
        read list: the schedule with a window holding ``now``, including one
        that started yesterday and runs past midnight, allowing a minute past
        the end (the device checks its schedules about every 45-50 s).
        """
        status = self.device_status
        if not self.schedules or status is None or status.spray_source != "schedule":
            return None
        now = now or dt_util.now()
        minute = now.weekday() * 24 * 60 + now.hour * 60 + now.minute
        for number, schedule in enumerate(self.schedules, start=1):
            if schedule.interval == status.spray_interval and any(
                start <= minute <= end + 1 for start, end in schedule.windows()
            ):
                return number
        return None

    async def add_schedule(self, schedule: Schedule) -> list[Schedule]:
        self._need_clock()

        async def _save() -> list[Schedule]:
            # The read and the write it is based on belong together.
            async with self._schedules_lock:
                current = await self.read_schedules()
                wanted = [*current, schedule]
                validate_schedules(wanted)
                return await self._set_schedules(wanted, None)

        return await self._run_to_end(_save())

    async def remove_schedule(self, number: int) -> list[Schedule]:
        """Remove schedule ``number`` (1-based, as listed by ``schedules``)."""
        self._need_clock()

        async def _save() -> list[Schedule]:
            async with self._schedules_lock:
                current = await self.read_schedules()
                if not 1 <= number <= len(current):
                    raise ScheduleError(
                        f"There is no schedule {number}; the device has {len(current)}"
                    )
                wanted = current[:number - 1] + current[number:]
                validate_schedules(wanted)
                return await self._set_schedules(wanted, None)

        return await self._run_to_end(_save())

    def _need_clock(self) -> None:
        """Schedules need the device's clock: refuse them without one."""
        if not self.has_clock:
            raise NoClock(f"{self.mac} has no clock, so it can't keep schedules")

    async def _await_status_reply(self, mn: int, waiter: _Waiter, timeout: float) -> None:
        """Wait for the status reply, without holding the link lock."""
        _LOGGER.debug("Waiting for device status from %s...", self.mac)
        try:
            reply = await self._await_reply(mn, waiter, timeout)
        except asyncio.TimeoutError:
            raise ConnectionError(
                f"Timeout waiting for device status response from {self.mac}"
            ) from None
        if not reply.is_valid:
            raise ConnectionError(
                f"{self.mac} refused the status request (code {reply.acknowledgement})"
            )

    # --- message numbers

    def _next_mn(self) -> int:
        """A message number not awaiting a reply (see _MN_FIRST)."""
        for _ in range(len(_MN_CHOICES)):
            mn = self._mn_next
            index = _MN_CHOICES.index(mn)
            self._mn_next = _MN_CHOICES[(index + 1) % len(_MN_CHOICES)]
            if mn not in self._waiters and mn not in self._probe_sent:
                return mn
        raise RuntimeError(f"No free message number for {self.mac}")

    async def _send_expecting(
        self, payload: bytes, reply_mt: int, label: str, *, char: str | None = None
    ) -> tuple[int, _Waiter]:
        """Send ``payload`` under a number of its own, and register for its
        reply (await it with _await_reply)."""
        mn = self._next_mn()
        waiter = _Waiter(reply_mt, label, asyncio.get_running_loop().create_future())
        self._waiters[mn] = waiter
        message = with_mn(payload, mn)
        _LOGGER.debug(">> %s: %s (%s, mN %d)", char or self._write_char, message.hex(), label, mn)
        try:
            await self._write_message(message, char=char)
        except BaseException:
            self._forget(mn, waiter)
            raise
        return mn, waiter

    async def _await_reply(self, mn: int, waiter: _Waiter, timeout: float) -> DeviceStatus:
        """The reply to message ``mn``; TimeoutError if none came in time."""
        try:
            return await asyncio.wait_for(waiter.future, timeout)
        finally:
            self._forget(mn, waiter)

    def _forget(self, mn: int, waiter: _Waiter) -> None:
        if self._waiters.get(mn) is waiter:
            del self._waiters[mn]

    def _missed_reply(self) -> None:
        """A reply didn't come (or the wait was cut short). Only a device
        that doesn't copy message numbers needs its link closed: there, a
        late reply could pass for the answer to a later message."""
        if not self._echoes_mn:
            self._drop_link = True

    def _waiter_for(self, message: DeviceStatus) -> _Waiter | None:
        """The message awaiting this reply, matched by its number (mN).

        A reply carrying a reply type (150-170) instead of one of our
        numbers comes from a firmware that doesn't copy them: it is
        matched by type, and from then on (until a restart) so is every
        reply, with the link closed after a missed one.
        """
        mn = message.message_id
        if mn is None:
            return None
        waiter = self._waiters.get(mn)
        if waiter is not None:
            return waiter
        if mn not in _MN_REPLY_TYPES:
            return None
        for waiter in self._waiters.values():
            if waiter.reply_mt in (mn, message.message_type):
                if self._echoes_mn:
                    self._echoes_mn = False
                    _LOGGER.warning(
                        "%s doesn't copy message numbers into its replies (sent ours, "
                        "got %s back); matching replies by type, and closing the link "
                        "after any missed reply", self.mac, mn,
                    )
                return waiter
        return None

    async def _open_connection(
        self, *, subscribe: bool = True, settle: float = ACTION_SETTLE,
        max_attempts: int | None = None, purpose: str = "status poll",
    ) -> None:
        """Establish the BLE link and (by default) subscribe to notifications.

        The caller must hold ``self._connect_lock``. On any failure after
        the link is up, the connection is torn down before the exception
        propagates, so a failed attempt never leaves the device connected
        (which would drain its battery).
        """
        _LOGGER.debug("Trying to connect to device %s (%s)...", self.mac, purpose)

        if self.client and self.client.is_connected:
            _LOGGER.debug("Already connected to %s", self.mac)
            _link_deadline.set(None)  # linked in time (see _operation)
            if subscribe:
                await self._ensure_subscribed()
            return

        device = async_ble_device_from_address(
            self.hass, self.mac
        )
        if device is None:
            raise ConnectionError(
                f"Device {self.mac} is not currently available over Bluetooth"
            )

        wait: float | None = None if purpose in BACKGROUND_PURPOSES else CONNECT_TIMEOUT
        deadline = _link_deadline.get()
        if deadline is not None:
            # A user's request: what's left of its time (see _operation).
            wait = max(0.0, deadline - asyncio.get_running_loop().time())
        task = self._link(device, max_attempts)
        # Wait without the lock, so that a background read waiting for a
        # slow attempt doesn't hold up a press; the press joins the attempt.
        self._link_waiters += 1
        self._connect_lock.release()
        try:
            client = await asyncio.wait_for(asyncio.shield(task), wait)
        except Exception as e:
            self._connect_failed_at = asyncio.get_running_loop().time()
            if isinstance(e, TimeoutError) and wait is not None and not task.done():
                reason = f"no connection within {CONNECT_TIMEOUT:g} s"  # still trying
            elif isinstance(e, TimeoutError):
                reason = "the connection attempt timed out"
            else:
                reason = str(e) or type(e).__name__
            _LOGGER.debug("Failed to connect to %s (%s): %s", self.mac, purpose, reason)
            raise ConnectionError(f"Failed to connect to device: {reason}") from e
        finally:
            self._link_waiters -= 1
            await self._connect_lock.acquire()

        # Linked in time: later steps (a reconnect, say) aren't held to it.
        _link_deadline.set(None)
        if self.client is client and client.is_connected:
            # Another waiter took the link while this one waited for the lock.
            if subscribe:
                await self._ensure_subscribed()
            return
        self.client = client
        self._subscribed = False

        # From here on the BLE link is open. Any failure must disconnect
        # it, otherwise we stay connected indefinitely and drain the
        # device battery.
        try:
            await asyncio.sleep(settle)  # let the device settle after connecting

            if not client.is_connected:
                raise ConnectionError(
                    f"Device {self.mac} disconnected during service discovery"
                )

            _LOGGER.debug("Connected to %s", self.mac)

            services = client.services
            # Detection walks the table anyway: list it, for troubleshooting.
            if self._detecting and _LOGGER.isEnabledFor(logging.DEBUG):
                for service in services:
                    for char in service.characteristics:
                        _LOGGER.debug(
                            "%s: char %s props=%s",
                            self.mac, char.uuid, ",".join(char.properties)
                        )

            main_svc = services.get_service(MAIN_SVC)
            if main_svc is None:
                raise InvalidDeviceError("Device does not look right")

            self.eventbus.send(DEVICE_CONNECT, self)

            if subscribe:
                await self._ensure_subscribed()
        except BaseException:
            # Includes asyncio.CancelledError: if the caller's task is
            # cancelled mid-connect we still must not leak the BLE link.
            await self._cleanup_connection()
            raise

    def _link(self, device: Any, max_attempts: int | None) -> asyncio.Task[BleakClient]:
        """The connection attempt in flight, starting one if there is none.

        Callers wait on it (shielded) for as long as they can. The
        integration never cancels it: the library's own timeout ends it.
        """
        task = self._link_task
        if task is None or task.done():
            _LOGGER.debug("Connecting to %s...", self.mac)
            task = asyncio.get_running_loop().create_task(
                self._link_attempt(device, max_attempts)
            )
            task.add_done_callback(self._on_link_done)
            self._link_task = task
        else:
            _LOGGER.debug("Joining the connection attempt to %s in progress", self.mac)
        return task

    async def _link_attempt(self, device: Any, max_attempts: int | None) -> BleakClient:
        client: BleakClient = await establish_connection(
            BleakClient,
            device,
            self.mac,
            disconnected_callback=self._on_disconnect,
            max_attempts=max_attempts or CONNECT_ATTEMPTS,
        )
        return client

    def _on_link_done(self, task: asyncio.Task[BleakClient]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            _LOGGER.debug("Connection attempt to %s ended without a link: %r", self.mac, error)
            self._note_link_failure()
            return
        if self._link_failures >= STUCK_AFTER:
            _LOGGER.info("%s can be connected to again", self.mac)
        self._link_failures = 0
        # This runs before the waiters resume, so a waiter still counts. If
        # everyone has stopped waiting, nobody will use the link: close it.
        if self._link_waiters == 0:
            _LOGGER.debug("Connected to %s after everyone stopped waiting; closing", self.mac)
            asyncio.get_running_loop().create_task(task.result().disconnect())

    def _note_link_failure(self) -> None:
        """Count failed attempts while the device is heard; warn once."""
        info = async_last_service_info(self.hass, self.mac, connectable=True)
        seen = getattr(info, "time", None)
        if not self.heard or seen is None or time.monotonic() - seen > HEARD_RECENTLY:
            self._link_failures = 0
            return
        self._link_failures += 1
        if self._link_failures != STUCK_AFTER:
            return
        scanner = async_scanner_by_source(self.hass, info.source) if info else None
        via = getattr(scanner, "name", None) or (info.source if info else "the Bluetooth adapter")
        _LOGGER.warning(
            "%s is heard but can't be connected to (%d attempts in a row) through %s; "
            "if this continues, restart that adapter or proxy",
            self.mac, self._link_failures, via,
        )

    async def _subscribe_notifications(
        self, client: BleakClient, main_svc: BleakGATTService
    ) -> None:
        """Subscribe to every notify characteristic in the main service.

        The device is Nordic UART-style, but its firmware is inconsistent
        about *which* characteristic carries the 99-byte status frame and
        about whether a given one exposes the Client Characteristic Config
        descriptor (CCCD) that strict BLE stacks require - the ESPHome
        Bluetooth proxy (connection v3) refuses ``start_notify`` on a
        characteristic without one:

            Characteristic 6e400001-... does not have a characteristic
            client config descriptor.

        Normally subscribe to just the reply characteristic, looked up
        directly. When detection falls back to probing, subscribe to all of
        them and let ``_notification_handler`` pick the status frame out of
        whichever one actually delivers it.
        """
        if not self._subscribe_all:
            char = main_svc.get_characteristic(self._reply_char)
            notify_chars = [char] if char is not None else []
        else:
            notify_chars = [
                char for char in main_svc.characteristics
                if "notify" in char.properties or "indicate" in char.properties
            ]
            # Try the conventional Nordic UART TX characteristic first.
            notify_chars.sort(key=lambda c: c.uuid.lower() != NOTIFY_CHAR.lower())

        self._rx_buffers.clear()
        subscribed = 0
        for char in notify_chars:
            try:
                _LOGGER.debug("Subscribing to notifications on %s...", char.uuid)
                await client.start_notify(char, self._notification_handler)
                subscribed += 1
            except Exception as e:
                _LOGGER.debug(
                    "Failed start_notify on %s for %s: %s",
                    char.uuid, self.mac, e
                )
                if await self._raw_proxy_notify(client, char):
                    subscribed += 1

        if subscribed:
            _LOGGER.debug(
                "Subscribed to %d/%d notify characteristic(s) on %s",
                subscribed, len(notify_chars), self.mac
            )
        else:
            _LOGGER.warning(
                "Could not subscribe to any notify characteristic on %s; "
                "device status updates will not be received",
                self.mac
            )

    async def _ensure_subscribed(self) -> None:
        """Subscribe to notifications once per connection."""
        async with self._subscribe_lock:
            client = self.client
            if client is None or not client.is_connected:
                raise ConnectionError(f"Device {self.mac} is not connected over Bluetooth")
            if self._subscribed:
                return
            main_svc = client.services.get_service(MAIN_SVC)
            if main_svc is None:
                raise InvalidDeviceError("Device does not look right")
            await self._subscribe_notifications(client, main_svc)
            if self.client is not client or not client.is_connected:
                raise ConnectionError(f"Device {self.mac} disconnected during notification setup")
            self._subscribed = True

    async def _raw_proxy_notify(
        self, client: BleakClient, char: BleakGATTCharacteristic
    ) -> bool:
        """Subscribe via an ESPHome proxy without writing a CCCD.

        bleak-esphome's start_notify fails on characteristics without a
        CCCD (6e400001). Registering in ``_notify_cancels`` lets it clean
        up on disconnect. Uses bleak-esphome internals; returns False if
        they don't match.
        """
        backend = getattr(client, "_backend", None)
        api = getattr(backend, "_client", None)
        address = getattr(backend, "_address_as_int", None)
        cancels = getattr(backend, "_notify_cancels", None)
        if (
            api is None
            or address is None
            or not isinstance(cancels, dict)
            or not hasattr(api, "bluetooth_gatt_start_notify")
        ):
            _LOGGER.debug(
                "No ESPHome proxy backend for %s (%s), cannot raw-subscribe %s",
                self.mac, type(backend).__name__, char.uuid
            )
            return False
        if char.handle in cancels:
            return True

        uuid = char.uuid
        try:
            cancels[char.handle] = await api.bluetooth_gatt_start_notify(
                address,
                char.handle,
                lambda _handle, data: self._on_notification(uuid, data),
            )
        except Exception as e:
            _LOGGER.debug("Raw proxy notify on %s for %s failed: %s", uuid, self.mac, e)
            return False

        _LOGGER.debug("Raw proxy notify registered on %s for %s", uuid, self.mac)
        return True

    @property
    def retry_delay(self) -> float | None:
        """Seconds until the next background attempt is allowed, if backing off."""
        if self._retry_after is None:
            return None
        return max(0.0, (self._retry_after - datetime.now()).total_seconds())

    @property
    def _status_due(self) -> bool:
        """None within STATUS_READ_INTERVAL, the last exchange failed (so Connection
        status can recover), or the device was out of hearing meanwhile."""
        return self._status_outdated or not (
            self.device_status
            and self.device_status.is_valid
            and self._last_exchange_ok is not False
        )

    @property
    def _clock_due(self) -> bool:
        """Whether a background exchange should check the clock: not
        checked since Home Assistant started or the device was last
        heard again, or not within CLOCK_CHECK_INTERVAL."""
        if not self.has_clock:
            return False
        if self._clock_check_wanted or self._clock_checked_at is None:
            return True
        return time.monotonic() - self._clock_checked_at >= CLOCK_CHECK_INTERVAL

    def needs_status_read(self) -> bool:
        """Whether a background exchange is due (for the coordinator): a
        status read (see _status_due) or just a clock check (_clock_due);
        not while backing off or something is in progress."""
        if self._command_lock.locked() or self._reading_status:
            return False
        if self._retry_after is not None and datetime.now() < self._retry_after:
            return False
        return self._status_due or self._clock_due

    async def connect_if_needed(self) -> bool:
        status_due = self._status_due
        if not status_due and not self._clock_due:
            return False

        if self._retry_after is not None and datetime.now() < self._retry_after:
            _LOGGER.debug(
                "Skipping connect to %s, in retry cooldown until %s",
                self.mac, self._retry_after
            )
            return False

        if self._command_lock.locked() or self._reading_status:
            _LOGGER.debug(
                "Skipping connect to %s, an attempt is already in progress",
                self.mac
            )
            return False

        try:
            if status_due:
                _LOGGER.debug("Background status read for %s", self.mac)
                await self.connect()  # also checks the clock, if due
            else:
                # The status is recent: just the clock.
                await self.check_clock()
        except Exception as e:
            self._set_exchange_ok(False)
            backoff = CONNECT_RETRY_BACKOFF[
                min(self._poll_failures, len(CONNECT_RETRY_BACKOFF) - 1)
            ]
            self._poll_failures += 1
            self._retry_after = datetime.now() + timedelta(seconds=backoff)
            # Warn only on the first failure in a row.
            log = _LOGGER.debug if self._failure_logged else _LOGGER.warning
            log(
                "Could not %s %s (%s); retrying no sooner than %s",
                "get status from" if status_due else "check the clock of",
                self.mac, e, self._retry_after.strftime("%H:%M:%S")
            )
            self._failure_logged = True
            raise

        if self._failure_logged:
            _LOGGER.info("Status from %s is available again", self.mac)
            self._failure_logged = False
        self._reread_schedules_if_stale()
        return True

    async def detect_channels(
        self,
        *,
        timeout: float = DETECT_TIMEOUT,
        progress: Callable[[str, dict[str, Any], float], None] | None = None,
    ) -> tuple[str, str | None] | None:
        """Find the command and reply characteristics on a fresh link.

        Checks the defaults first, and only if they don't answer probes
        every writable characteristic with every notify one subscribed.
        Returns None if the device is reachable but never answers. The
        channels this instance uses are left unchanged. ``progress`` is
        called with (stage, details, fraction done) as detection proceeds.
        """
        report = progress or (lambda stage, details, fraction: None)
        report("connecting", {}, 0.0)
        self._cancel_refresh()
        # In the queue like any operation; it closes its own link.
        async with self._command_queue(), self._connect_lock:
            saved = self._command_char, self._reply_char
            await self._cleanup_connection()
            self._command_char, self._reply_char = DEFAULT_COMMAND_CHAR, DEFAULT_REPLY_CHAR
            self._last_reply_char = None
            self._detecting = True
            sent: dict[int, str] = {}
            try:
                await self._open_connection(settle=SETUP_SETTLE, purpose="setup check")
                loop = asyncio.get_running_loop()
                deadline = loop.time() + timeout

                report("checking_defaults", {}, 0.0)
                command = await self._probe(DEFAULT_COMMAND_CHAR, PROBE_TIMEOUT, sent)
                if command is None:
                    _LOGGER.info(
                        "Default channels of %s did not answer; probing", self.mac
                    )
                    self._subscribe_all = True
                    self._subscribed = False
                    await self._ensure_subscribed()
                    try:
                        command = await self._detect_command_char(
                            timeout=max(0.0, deadline - loop.time()),
                            progress=report,
                            sent=sent,
                        )
                    except ConnectionError as e:
                        _LOGGER.warning("Could not detect the command channel: %s", e)
                        return None

                _LOGGER.info(
                    "Command channel for %s is %s, replies on %s (firmware %s)",
                    self.mac, command, self._last_reply_char,
                    self.device_status.firmware_version if self.device_status else "?"
                )
                reply = self._last_reply_char
                report("checking_clock", {}, 1.0)
                try:
                    self.detected_clock = await self._check_clock(command)
                except ConnectionError as e:
                    _LOGGER.warning("Clock check on %s failed: %s", self.mac, e)
                    return None
                return command, reply
            finally:
                self._command_char, self._reply_char = saved
                self._detecting = self._subscribe_all = False
                self._probe_sent = {}
                await self._cleanup_connection()

    def _cancel_delayed_disconnect(self) -> None:
        task = self._disconnect_task
        self._disconnect_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _cancel_refresh(self) -> None:
        task = self._refresh_task
        self._refresh_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    async def shutdown(self) -> None:
        """Unloading: stop everything still running, then disconnect.

        Only here: the disconnect after each exchange must not stop
        a connection attempt in flight or the status reads after a save.
        """
        if self._link_task is not None and not self._link_task.done():
            self._link_task.cancel()
        if self._save_tasks:
            # Let a schedule save finish rather than leave the device empty.
            await asyncio.wait(self._save_tasks, timeout=SAVE_FINISH_TIMEOUT)
        if self._start_watch is not None:
            self._start_watch.cancel()
        for watch in self._watch_reading:
            watch.cancel()
        if self._stale_read is not None:
            self._stale_read.cancel()
        if self._clock_task is not None:
            self._clock_task.cancel()
        await self.disconnect()

    async def disconnect(self) -> bool:
        async with self._connect_lock:
            self._cancel_delayed_disconnect()
            self._cancel_refresh()
            return await self._disconnect()

    async def _disconnect(self) -> bool:
        if self.client and self.client.is_connected:
            _LOGGER.debug("Disconnecting from %s...", self.mac)
            await self.client.disconnect()
            return True
        
        _LOGGER.debug("%s already disconnected.", self.mac)
        return False

    async def _cleanup_connection(self) -> None:
        """Tear down a half-established connection after a failed attempt.

        Cancels any pending disconnect task and force-disconnects the BLE
        client so a failed connect() never leaves the device connected.
        """
        client = self.client
        self.client = None
        self._subscribed = False
        if client is not None:
            self.eventbus.send(DEVICE_DISCONNECT, self)

        self._cancel_delayed_disconnect()

        if client is None:
            return

        _LOGGER.debug("Closing connection to %s...", self.mac)
        try:
            await client.disconnect()
        except Exception as e:
            _LOGGER.debug("Error while cleaning up connection to %s: %s", self.mac, e)

    @contextlib.asynccontextmanager
    async def _operation(self, *, user: bool = False) -> AsyncIterator[None]:
        """Every exchange with the device runs in one of these.

        Operations run one at a time, each whole (a status read, a press
        with its checks, Identify, a schedule save), so nothing slips in
        between a check and the command it decides. The link stays open
        throughout. When the operation ends, however it ends, the link
        closes, unless another operation is waiting for its turn (the
        read-back after a command, a press), which then uses it. Re-entrant: the steps of an operation don't queue again.

        ``user``: someone is waiting for it, so it must get its turn and
        the link within CONNECT_TIMEOUT of the request, or fail (with a
        message to the user) rather than go out late.
        """
        deadline: float | None = None
        if user and self._command_owner is not asyncio.current_task():
            deadline = asyncio.get_running_loop().time() + CONNECT_TIMEOUT
        waiting = deadline is not None
        if waiting:
            self._user_waiting += 1  # a background clock check gives way
        try:
            async with self._command_queue(deadline), self._holding_link():
                if waiting:
                    self._user_waiting -= 1
                    waiting = False
                token = _link_deadline.set(deadline) if deadline is not None else None
                try:
                    yield
                finally:
                    if token is not None:
                        _link_deadline.reset(token)
        finally:
            if waiting:
                self._user_waiting -= 1

    @contextlib.asynccontextmanager
    async def _command_queue(self, deadline: float | None = None) -> AsyncIterator[None]:
        """One operation at a time (see _operation). Re-entrant: the steps
        of an operation already in the queue don't queue again. With a
        ``deadline``, gives up waiting for its turn then."""
        task = asyncio.current_task()
        if task is not None and self._command_owner is task:
            yield
            return
        self._queued += 1
        try:
            if deadline is None:
                await self._command_lock.acquire()
            else:
                remaining = max(0.0, deadline - asyncio.get_running_loop().time())
                try:
                    await asyncio.wait_for(self._command_lock.acquire(), remaining)
                except TimeoutError as e:
                    raise DeviceBusy(
                        f"{self.mac} is busy with another exchange "
                        f"(no turn within {CONNECT_TIMEOUT:g} s)"
                    ) from e
        except BaseException:
            # Gave up waiting: if the link was kept open for this, close it.
            self._queued -= 1
            await self.delayed_disconnect()
            raise
        self._queued -= 1
        self._command_owner = task
        try:
            yield
        finally:
            self._command_owner = None
            self._command_lock.release()

    @contextlib.asynccontextmanager
    async def _holding_link(self) -> AsyncIterator[None]:
        """Keep the link open until the operation ends; then close it, now
        if a reply was missed, or unless another operation is waiting."""
        self._link_holds += 1
        self._cancel_delayed_disconnect()
        try:
            yield
        finally:
            self._link_holds -= 1
            if not self._link_holds:
                if self._drop_link:
                    self._drop_link = False
                    await self._close_link()
                else:
                    await self.delayed_disconnect()

    async def _close_link(self) -> None:
        """Close the link now: a late reply to a message that went
        unanswered must not be taken for the reply to a later one."""
        if self.client is None:
            return
        _LOGGER.debug("Closing the link to %s: a reply didn't come", self.mac)
        async with self._connect_lock:
            await self._cleanup_connection()

    def _link_wanted(self) -> bool:
        """An operation holds the link, is waiting for its turn, or is
        about to: a read-back just scheduled may not have queued yet."""
        return bool(self._link_holds or self._queued or self._refresh_pending)

    async def delayed_disconnect(self) -> None:
        """Close the link once nothing wants it; an operation waiting for
        its turn uses it instead, and closes it after."""
        if self._link_wanted():
            return  # whoever wants it closes it after

        async def _delayed_disconnect() -> None:
            if not self.client or not self.client.is_connected:
                _LOGGER.debug("%s already disconnected, skipping delayed disconnect.", self.mac)
                return

            try:
                async with self._connect_lock:
                    if self._link_wanted():
                        return  # an operation started or queued meanwhile
                    if self._disconnect_task is asyncio.current_task():
                        self._disconnect_task = None
                    await self._disconnect()
            except Exception as e:
                _LOGGER.debug("Failed to disconnect. Error: %s", e)

        _LOGGER.debug("Nothing else waiting: disconnecting from %s", self.mac)
        loop = asyncio.get_running_loop()
        self._cancel_delayed_disconnect()
        self._disconnect_task = loop.create_task(_delayed_disconnect())

    async def check_clock(self) -> None:
        """Background: check the device's clock, the status being recent
        enough. Gives way to an action waiting for the link: the clock is
        then checked at the next chance after it (the device advertises
        again once its link closes)."""
        async with self._operation():
            if self._user_waiting:
                _LOGGER.debug("Clock check on %s gives way to an action", self.mac)
                return
            async with self._connect_lock:
                _LOGGER.debug("Background clock check for %s", self.mac)
                await self._ensure_connected(purpose="clock check")
                await self._ensure_subscribed()
                await self._sync_clock_if_due()

    def _note_new_batteries(self, before: DeviceStatus | None, after: DeviceStatus) -> None:
        """New batteries: the level rose by more than NEW_BATTERY_RISE points
        to at least NEW_BATTERY_MIN, against the last status read (or the
        level kept from before a restart, for a swap while Home Assistant
        was down). Noted in ``batteries_replaced_at``; they restart the
        device's clock, so it is checked straight away, as a background
        exchange after whatever is running."""
        was = before.battery_percent if before is not None else self.restored_battery_percent
        now = after.battery_percent
        if was is None or now is None or now < NEW_BATTERY_MIN or now - was <= NEW_BATTERY_RISE:
            return
        _LOGGER.info(
            "%s seems to have new batteries (%d%% -> %d%%); checking its clock",
            self.mac, was, now,
        )
        self.batteries_replaced_at = dt_util.utcnow()
        self._clock_check_wanted = True
        if not self.has_clock or (self._clock_task and not self._clock_task.done()):
            return

        async def _check() -> None:
            try:
                await self.check_clock()
            except Exception as e:  # noqa: BLE001 - the next background read retries
                _LOGGER.debug("Clock check after new batteries on %s failed: %s", self.mac, e)

        self._clock_task = asyncio.get_running_loop().create_task(_check())

    async def _sync_clock_if_due(self, *, force: bool = False) -> None:
        """Check the clock on the open link if it is due (see _clock_due),
        or ``force``d: schedule starts, ends and saves."""
        if not self.has_clock or not (force or self._clock_due):
            return
        await self._sync_clock()
        self._clock_checked_at = time.monotonic()
        self._clock_check_wanted = False

    async def _sync_clock(self) -> None:
        """Read the device's clock and set it only if it is more than
        CLOCK_TOLERANCE seconds off, or can't be read."""
        try:
            device_time = await self._read_clock()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 - the set below covers it
            _LOGGER.debug("Could not read the clock of %s: %s", self.mac, e)
            device_time = None
        now = dt_util.now().replace(tzinfo=None, microsecond=0)
        if device_time is not None:
            offset = (device_time - now).total_seconds()
            self.device_time = device_time
            self.clock_offset = offset
            self.clock_read_at = dt_util.utcnow()
            within = abs(offset) <= CLOCK_TOLERANCE
            _LOGGER.debug(
                "Clock of %s reads %s, %+.0f s from Home Assistant; %s",
                self.mac, device_time.isoformat(sep=" "), offset,
                f"not set (within {CLOCK_TOLERANCE} s)" if within
                else f"set to the current time {now.isoformat(sep=' ')}",
            )
            if within:
                return
        else:
            _LOGGER.debug(
                "Clock of %s couldn't be read; set to the current time %s",
                self.mac, now.isoformat(sep=" "),
            )
        await self._set_time(pace=False)
        self._clock_just_set = True

    async def _check_clock(self, char: str) -> bool:
        """Setup: whether the device keeps time and schedules.

        Without a writable schedule characteristic (SCHEDULE_CHAR) it
        has no schedules, and the clock isn't checked. Otherwise sets its
        clock (102 -> 152), then reads it back (114 -> 164). A refusal
        (not ack 200), or a clock that didn't take the time, means it has
        none. Each step gets CLOCK_CHECK_ATTEMPTS tries; no answer at all
        raises ConnectionError, failing setup like any other unanswered
        exchange.
        """
        if SCHEDULE_CHAR not in (self._writable_chars() or ()):
            _LOGGER.info(
                "%s has no writable schedule characteristic (%s): no clock, no schedules",
                self.mac, SCHEDULE_CHAR,
            )
            return False
        answer = await self._clock_message(char, encode_set_time, 152, "set the clock")
        if answer.acknowledgement != ACK_OK:
            _LOGGER.info("%s refused the clock setting: no clock, no schedules", self.mac)
            return False
        reply = await self._clock_message(char, READ_CLOCK_MSG, 164, "read the clock")
        seconds = cbor.loads(reply.raw).get("tID") if reply.acknowledgement == ACK_OK else None
        if not isinstance(seconds, int):
            _LOGGER.info("%s refused the clock read: no clock, no schedules", self.mac)
            return False
        device_time = datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None)
        now = dt_util.now().replace(tzinfo=None, microsecond=0)
        offset = (device_time - now).total_seconds()
        self.device_time, self.clock_offset = device_time, offset
        self.clock_read_at = dt_util.utcnow()
        if abs(offset) > CLOCK_TOLERANCE:
            _LOGGER.info(
                "%s reads %s just after being set (%+.0f s): no clock, no schedules",
                self.mac, device_time.isoformat(sep=" "), offset,
            )
            return False
        _LOGGER.info("%s keeps time (reads %+.0f s after setting)", self.mac, offset)
        return True

    async def _clock_message(
        self, char: str, payload: bytes | Callable[[], bytes], reply_mt: int, what: str
    ) -> DeviceStatus:
        """Send a clock message and return the device's answer, trying
        CLOCK_CHECK_ATTEMPTS times; raises ConnectionError if none came."""
        for attempt in range(1, CLOCK_CHECK_ATTEMPTS + 1):
            message = payload() if callable(payload) else payload
            mn, waiter = await self._send_expecting(
                message, reply_mt, f"{what}, try {attempt}", char=char
            )
            try:
                return await self._await_reply(mn, waiter, CLOCK_CHECK_TIMEOUT)
            except TimeoutError:
                _LOGGER.debug("%s didn't answer when asked to %s", self.mac, what)
        raise ConnectionError(
            f"{self.mac} didn't answer when asked to {what} ({CLOCK_CHECK_ATTEMPTS} tries)"
        )

    async def _read_clock(self) -> datetime | None:
        """The device's wall-clock time (114 -> 164), or None if it doesn't
        answer. A device that refuses the message isn't asked again (its
        clock is then set on each new link)."""
        if self._clock_unreadable:
            return None
        mn, waiter = await self._send_expecting(READ_CLOCK_MSG, 164, "Clock read")
        try:
            reply = await self._await_reply(mn, waiter, CLOCK_READ_TIMEOUT)
        except TimeoutError:
            _LOGGER.debug("%s didn't answer the clock read", self.mac)
            self._missed_reply()
            return None
        if reply.acknowledgement != ACK_OK:
            self._clock_unreadable = True
            return None
        seconds = cbor.loads(reply.raw).get("tID")
        if not isinstance(seconds, int):
            return None
        return datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None)

    async def _set_time(self, char: str | None = None, *, pace: bool = True) -> None:
        """Push the current time to the device.

        Sent on a new link when the clock is more than CLOCK_TOLERANCE
        seconds off or can't be read (see _sync_clock). Some devices (in particular ones that were
        never provisioned)
        do not emit a usable status frame until their clock has been set
        at least once. A failure here is logged but not fatal: the status
        read that follows is the real success criterion.
        """
        try:
            payload = encode_set_time()
        except Exception as e:  # pragma: no cover - defensive
            _LOGGER.warning("Could not build set-time message for %s: %s", self.mac, e)
            return

        char = char or self._write_char
        # Nothing waits for its reply (152); a number of its own keeps that
        # reply from matching anything else.
        payload = with_mn(payload, self._next_mn())
        _LOGGER.debug(">> %s: %s (set time)", char, payload.hex())
        try:
            await self._write_message(payload, char=char)
        except Exception as e:
            _LOGGER.debug("Failed to set time on %s: %s", self.mac, e)
            return

        if pace:
            # Match the app's pacing between messages.
            await asyncio.sleep(SET_TIME_PACING)

    async def get_device_status(self, *, timeout: float = STATUS_TIMEOUT) -> None:
        _LOGGER.debug("Getting device status from %s...", self.mac)

        if await self._request_status(self._write_char, timeout) is None:
            self._missed_reply()
            raise ConnectionError(
                f"Timeout waiting for device status response from {self.mac}"
            )

        # Got a fresh status, clear any retry cooldown from earlier failures.
        self._retry_after = None
        self._poll_failures = 0

    async def _request_status(
        self, char: str, timeout: float, *, probe: bool = False
    ) -> int | None:
        """Send a status request to ``char``; the mN of the status reply
        that answered it, or None if none did. ``probe``: recorded as a
        setup probe (see _probe)."""
        mn = self._next_mn()
        if probe:
            self._probe_sent[mn] = char
        waiter = _Waiter(STATUS_REPLY_MT, "Status request", asyncio.get_running_loop().create_future())
        self._waiters[mn] = waiter
        message = with_mn(FETCH_STATUS_MSG, mn)
        _LOGGER.debug(">> %s: %s (fetch status, mN %d)", char, message.hex(), mn)
        try:
            await self._write_message(message, char=char)
        except Exception as e:
            self._forget(mn, waiter)
            _LOGGER.debug("Write to %s on %s failed: %s", char, self.mac, e)
            return None

        _LOGGER.debug("Waiting for device status from %s...", self.mac)
        try:
            reply = await self._await_reply(mn, waiter, timeout)
        except asyncio.TimeoutError:
            return None
        return reply.message_id if reply.is_valid else None

    async def _probe(self, char: str, timeout: float, sent: dict[int, str]) -> str | None:
        """Probe ``char`` with a status request during setup.

        Returns the characteristic the reply belongs to: usually ``char``,
        but an earlier probe's if a late reply carries that probe's number
        (mN) back. A reply carrying a reply type instead (a firmware that
        doesn't copy numbers) is credited to ``char``.
        """
        self._probe_sent = sent
        reply_mn = await self._request_status(char, timeout, probe=True)
        if reply_mn is None:
            return None
        mn = next((n for n, c in reversed(sent.items()) if c == char), None)
        _LOGGER.debug(
            "Status reply to probe of %s: sent mN=%s, reply mN=%s", char, mn, reply_mn
        )
        if reply_mn in sent and sent[reply_mn] != char:
            _LOGGER.debug("Late reply: it answers the probe of %s", sent[reply_mn])
            return sent[reply_mn]
        return char

    def _writable_chars(self) -> list[str] | None:
        """The main service's writable characteristics; None if the
        service table can't be read."""
        main_svc = self.client.services.get_service(MAIN_SVC) if self.client else None
        if main_svc is None:
            return None
        return [
            char.uuid.lower() for char in main_svc.characteristics
            if "write" in char.properties or "write-without-response" in char.properties
        ]

    def _command_char_candidates(self) -> list[str]:
        """Every writable characteristic in the main service, known ones first."""
        writable = self._writable_chars()
        if writable is None:
            return list(COMMAND_CHAR_CANDIDATES)
        known = [uuid for uuid in COMMAND_CHAR_CANDIDATES if uuid in writable]
        return known + [uuid for uuid in writable if uuid not in known]

    async def _detect_command_char(
        self,
        *,
        timeout: float = DETECT_TIMEOUT,
        set_time_passes: tuple[bool, ...] = (False, True),
        progress: Callable[[str, dict[str, Any], float], None] = lambda *_: None,
        sent: dict[int, str] | None = None,
    ) -> str:
        """Send fetch-status to each candidate; keep the one that answers.

        A second pass sets the clock first, for units that stay silent
        until it is set.
        """
        candidates = self._command_char_candidates()
        sent = {} if sent is None else sent
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout

        attempts = len(candidates) * len(set_time_passes)
        attempt = 0
        for set_time_first in set_time_passes:
            for index, char in enumerate(candidates, start=1):
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                progress(
                    "probing_again" if set_time_first else "probing",
                    {"index": str(index), "total": str(len(candidates)), "channel": char[:8]},
                    attempt / attempts,
                )
                attempt += 1
                _LOGGER.debug(
                    "Probing %s as command channel for %s%s...",
                    char, self.mac, " (after set time)" if set_time_first else ""
                )
                if set_time_first:
                    await self._set_time(char)
                answered = await self._probe(char, min(PROBE_TIMEOUT, remaining), sent)
                if answered is not None:
                    return answered

        raise ConnectionError(
            f"No status reply from {self.mac} on any of {', '.join(candidates)}"
        )

    async def _write_action(
        self, payload: bytes, reply_mt: int, *, char: str | None = None,
        timeout: float = ACK_TIMEOUT, refresh: bool = True, user: bool = True,
    ) -> DeviceStatus:
        """Send a command and wait for the device to acknowledge it.

        Subscribes first (one quick call) so the acknowledgement, a reply of
        type ``reply_mt``, is caught. Raises CommandNotConfirmed if it
        doesn't arrive in time or isn't ack 200. Either way the status is
        read back afterwards, so the entities show what actually happened.

        Commands are sent one at a time: acks only carry the reply type,
        and Spray and Auto Spray share one, so overlapping commands could
        not be told apart. Each waits for its ack from its own write.
        ``user``: someone is waiting (see _operation); not for reads the
        integration makes by itself.
        """
        queued_at = asyncio.get_running_loop().time()
        # A read-back still to come is out of date once this is sent.
        self._cancel_refresh()
        async with self._operation(user=user):
            return await self._write_action_locked(
                payload, reply_mt, char=char, timeout=timeout,
                refresh=refresh, queued_at=queued_at,
            )

    async def _write_action_locked(
        self, payload: bytes, reply_mt: int, *, char: str | None = None,
        timeout: float = ACK_TIMEOUT, refresh: bool = True,
        queued_at: float | None = None,
    ) -> DeviceStatus:
        """Send one command, as a step of an operation already in the queue.

        For sequences such as Identify, which hold the queue across all
        of their commands so that nothing else can slip in between them.
        """
        loop = asyncio.get_running_loop()
        if queued_at is None:
            queued_at = loop.time()
        self._cancel_refresh()
        async with self._holding_link(), self._connect_lock:
            failed_at = self._connect_failed_at
            if failed_at is not None and failed_at >= queued_at:
                raise ConnectionError(
                    f"{self.mac} could not be reached for an earlier command"
                )
            return await self._send_command(
                payload, reply_mt, char=char, timeout=timeout, refresh=refresh
            )

    async def _send_command(
        self, payload: bytes, reply_mt: int, *, char: str | None = None,
        timeout: float = ACK_TIMEOUT, refresh: bool = True,
    ) -> DeviceStatus:
        try:
            await self._ensure_connected()
            await self._ensure_subscribed()
        except Exception:
            self._set_exchange_ok(False)
            raise

        label = _ACK_LABELS.get(reply_mt, f"Command {reply_mt - 50}")
        ack: int | None = None
        reply: DeviceStatus | None = None
        loop = asyncio.get_running_loop()
        try:
            mn, waiter = await self._send_expecting(payload, reply_mt, label, char=char)
            sent_at = loop.time()
            reply = await self._await_reply(mn, waiter, timeout)
            ack = reply.acknowledgement
            _LOGGER.debug("%s answered in %.2f s", label, loop.time() - sent_at)
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "%s was not acknowledged by %s within %s s",
                label, self.mac, timeout,
            )
            self._missed_reply()
        except asyncio.CancelledError:
            self._missed_reply()
            raise
        except Exception as e:
            _LOGGER.warning("%s could not be sent to %s: %s", label, self.mac, e)
            self._drop_link = True  # the link itself failed

        if refresh:
            self._schedule_refresh()
        if ack != ACK_OK or reply is None:
            raise CommandNotConfirmed(f"{label} not confirmed by {self.mac} (ack={ack})")
        return reply

    async def _write_message(self, payload: bytes, *, char: str | None = None) -> None:
        """Use a stable client reference and never retry an action write."""
        client = self.client
        if client is None or not client.is_connected:
            raise ConnectionError(f"Device {self.mac} is not connected over Bluetooth")
        try:
            await client.write_gatt_char(char or self._write_char, payload)
        except Exception as e:
            raise ConnectionError(
                f"Failed to send command to device {self.mac}: {e}"
            ) from e

    def _schedule_refresh(self) -> None:
        """Read the status back in the background after an action.

        The press returns once the command is acknowledged (or not);
        presses in quick succession share one read-back.
        """
        self._cancel_refresh()

        async def _refresh() -> None:
            try:
                async with self._operation(), self._connect_lock:
                    self._refresh_pending = False
                    _LOGGER.debug("Reading the status of %s back after the command", self.mac)
                    await self._ensure_connected(purpose="read-back")
                    await self._ensure_subscribed()
                    await self.get_device_status()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._set_exchange_ok(False)
                _LOGGER.warning(
                    "Status refresh after action on %s failed: %s", self.mac, e
                )
                return
            self._reread_schedules_if_stale()

        async def _refresh_then_clear() -> None:
            try:
                await _refresh()
            finally:
                self._refresh_pending = False

        # The command's operation, ending, keeps the link open for it.
        self._refresh_pending = True
        self._refresh_task = asyncio.get_running_loop().create_task(_refresh_then_clear())

    async def spray_now(self) -> None:
        """Spray once, now."""
        _LOGGER.debug("Sending spray now command to %s", self.mac)
        await self._write_action(SPRAY_NOW_MSG, 154)
        self._raise_if_battery_too_low()

    async def set_spray_interval(self, interval: int) -> None:
        """Start auto-spraying every ``interval`` minutes (10, 20 or 40)."""
        if interval not in SPRAY_INTERVALS:
            raise ValueError(
                f"Unsupported spray interval {interval}; "
                f"expected one of {SPRAY_INTERVALS}"
            )
        _LOGGER.debug("Sending auto spray every %s min command to %s", interval, self.mac)
        await self._write_action(spray_now_msg(interval), 154)
        self._raise_if_battery_too_low()

    def _raise_if_battery_too_low(self) -> None:
        """Below the cut-off the device acknowledges sprays but doesn't
        spray; judged from the latest status read."""
        status = self.device_status
        mv = status.battery_mv if status else None
        if mv is not None and mv < BATTERY_CUTOFF_MV:
            _LOGGER.warning(
                "Batteries of %s are at %s mV, below the %s mV the motor needs",
                self.mac, mv, BATTERY_CUTOFF_MV,
            )
            raise BatteryTooLow(f"Batteries of {self.mac} at {mv} mV")

    async def choose_auto(self, interval: int | None) -> bool:
        """Auto off (``interval`` None) or every ``interval`` minutes,
        judged on a status read just before, in the same queue step.

        Raises ScheduleRunning during a schedule run (the device ignores
        Auto then; Skip stops a run). Returns False, sending nothing, when
        it is already spraying at that interval (re-sending would restart
        it with an extra spray). If the status can't be read, the command
        is sent anyway.
        """
        self._cancel_refresh()  # it reads the status itself
        async with self._operation(user=True):
            try:
                async with self._connect_lock:
                    await self._ensure_connected(purpose="command")
                    await self._ensure_subscribed()
                    await self.get_device_status()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - judge on the last status
                _LOGGER.debug("Status check before Auto on %s failed: %s", self.mac, e)
            status = self.device_status
            if status is not None and status.spray_source == "schedule":
                raise ScheduleRunning(f"A schedule is running on {self.mac}")
            if (
                interval is not None and status is not None
                and status.is_spraying and status.spray_interval == interval
            ):
                _LOGGER.debug("Already spraying every %s min; nothing sent", interval)
                return False
            if interval is None:
                await self.stop_spray()
            else:
                await self.set_spray_interval(interval)
            return True

    async def stop_spray(self) -> None:
        """Stop auto-spraying."""
        _LOGGER.debug("Sending auto spray off command to %s", self.mac)
        await self._write_action(STOP_SPRAY_MSG, 156)

    async def set_auto_spray(self, enabled: bool, interval: int | None = None) -> None:
        """Turn auto-spray on (at ``interval`` or the default) or off."""
        if enabled:
            await self.set_spray_interval(interval or DEFAULT_SPRAY_INTERVAL)
        else:
            await self.stop_spray()

    async def identify(self) -> None:
        """Light all three interval lights for a few seconds.

        Only while idle: the lights stay on until a mode command, and the
        only one that clears them without side effects is "auto off" while
        already off (re-sending an interval restarts auto mode with a
        spray; "auto off" would stop auto mode or pause a schedule run).
        Reads a fresh status first to check.

        The whole sequence, from the status read that checks it is idle
        to clearing the lights, is one operation: a command pressed
        meanwhile (an interval, say) waits until it has finished. Otherwise one could slip in
        after the check, be started on the device, and then be stopped
        again by the "auto off" that clears the lights. That "auto off"
        is sent from a ``finally``, so the lights don't stay lit when the
        test isn't confirmed or the wait is cancelled.
        """
        self._cancel_refresh()  # it reads the status itself
        async with self._operation(user=True):
            await self.connect(purpose="identify")
            status = self.device_status
            if status is None or status.current_status is None or status.is_spraying:
                raise NotIdle(
                    f"{self.mac} is not idle",
                    schedule=bool(status and status.spray_source == "schedule"),
                )
            try:
                _LOGGER.debug("Sending LED test to %s", self.mac)
                await self._write_action_locked(LED_TEST_MSG, 163, refresh=False)
                await asyncio.sleep(IDENTIFY_SECONDS)
            finally:
                await self._clear_identify_lights()

    async def _clear_identify_lights(self) -> None:
        """Send "auto off" to clear the Identify lights, come what may.

        Shielded, so that a cancelled wait (on an HA shutdown, say) still
        clears them, and its own failures are logged rather than raised,
        to leave the reason Identify ended intact.
        """
        _LOGGER.debug("Sending auto spray off command to %s to clear the lights", self.mac)
        try:
            await asyncio.shield(self._write_action_locked(STOP_SPRAY_MSG, 156))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _LOGGER.warning("Could not clear the lights of %s: %s", self.mac, e)

    async def reset_refill(self) -> None:
        """Tell the device its cartridge has been refilled."""
        _LOGGER.debug("Sending refill reset command to %s", self.mac)
        await self._write_action(RESET_REFILL_MSG, 155)

    async def _ensure_connected(self, purpose: str = "command") -> None:
        """Make sure the BLE link is up, without requiring a status read.

        The caller must hold ``self._connect_lock``. This is the path used
        for actuating the device (button press): it
        must succeed whenever the device is reachable, even if status
        notifications are currently not coming back, and it ignores the
        polling retry cooldown.
        """
        # Don't let a disconnect timer from the last exchange drop the link
        # mid-command; the action schedules a new one.
        self._cancel_delayed_disconnect()
        # Subscribing first lets the action catch its acknowledgement.
        await self._open_connection(settle=ACTION_SETTLE, purpose=purpose)

    async def _notification_handler(
        self, sender: BleakGATTCharacteristic | int | str, data: bytearray
    ) -> None:
        self._on_notification(getattr(sender, "uuid", str(sender)), data)

    def _on_notification(self, uuid: str, data: bytes | bytearray) -> None:
        """Buffer fragments per characteristic until a CBOR item is complete."""
        _LOGGER.debug("<< %s (%d): %s", uuid, len(data), bytes(data).hex())

        now = time.monotonic()
        buf, last = self._rx_buffers.get(uuid, (bytearray(), now))
        if buf and now - last > _FRAGMENT_TIMEOUT:
            _LOGGER.debug("Dropping stale partial frame on %s: %s", uuid, buf.hex())
            buf = bytearray()
        buf.extend(data)

        try:
            _, end = cbor.decode(bytes(buf))
        except cbor.CBORIncompleteError:
            if len(buf) > _MAX_FRAME_LEN:
                _LOGGER.debug("Dropping oversized partial frame on %s", uuid)
                self._rx_buffers.pop(uuid, None)
            else:
                self._rx_buffers[uuid] = (buf, now)
            return
        except cbor.CBORError:
            # Not CBOR; DeviceStatus still tries the legacy layout.
            end = len(buf)

        self._rx_buffers.pop(uuid, None)
        self._handle_message(bytes(buf[:end]), uuid)

    def _handle_message(self, frame: bytes, uuid: str | None = None) -> None:
        """Hand a reply to the message awaiting it, matched by its number.

        A status reply nobody is waiting for is dropped: it answers a read
        that already gave up, and is older than what is shown. During
        setup, a late reply to an earlier probe answers the current one
        (see _probe). Any reply that isn't a full status is an
        acknowledgement: ack 200, or a refusal (any other code; its mT is
        just the previous reply's, so it's never used to match).
        """
        message = DeviceStatus(frame)
        waiter = self._waiter_for(message)
        mn = message.message_id

        if message.is_valid:
            if (waiter is None or waiter.reply_mt != STATUS_REPLY_MT) and (
                self._detecting and mn in self._probe_sent
            ):
                waiter = next(
                    (w for w in self._waiters.values() if w.reply_mt == STATUS_REPLY_MT), None
                )
            if waiter is None or waiter.reply_mt != STATUS_REPLY_MT:
                _LOGGER.debug(
                    "Status reply from %s that nothing asked for (mN %s): ignored, "
                    "as it is older than the last one", self.mac, mn,
                )
                return
            if uuid is not None:
                self._last_reply_char = uuid
            self._note_new_batteries(self.device_status, message)
            self.device_status = message
            self._status_outdated = False
            _LOGGER.debug("Status of %s: %s", self.mac, message.describe())
            self.last_update = dt_util.utcnow()
            self._set_exchange_ok(True)
            if not waiter.future.done():
                waiter.future.set_result(message)
            self.eventbus.send(DEVICE_STATUS_UPDATE, self.device_status)
            return

        reply_mt, ack = message.message_type, message.acknowledgement
        if waiter is None:
            known = None if reply_mt is None else _ACK_LABELS.get(reply_mt)
            if known is None:
                # Unknown to us: keep the raw bytes, they're the only clue.
                _LOGGER.debug(
                    "Ignoring message type %s from %s: %s", reply_mt, self.mac, message.raw.hex()
                )
            elif reply_mt != 152:  # nothing ever waits for the clock setting's reply
                _LOGGER.debug("%s (mN %s): nothing was waiting (it came late)", known, mn)
            return
        if ack != ACK_OK:
            _LOGGER.warning(
                "%s refused by %s (code %s, reply type %s)", waiter.label, self.mac, ack, reply_mt
            )
        elif reply_mt != waiter.reply_mt:
            _LOGGER.debug(
                "%s acknowledged by %s with reply type %s (expected %s)",
                waiter.label, self.mac, reply_mt, waiter.reply_mt,
            )
        else:
            _LOGGER.debug("%s acknowledged by %s", waiter.label, self.mac)
        if not waiter.future.done():
            waiter.future.set_result(message)

    def _on_disconnect(self, _client: BleakClient) -> None:
        # A late callback from an old link must not clear a newer client.
        if _client is not self.client:
            return
        self._cancel_delayed_disconnect()

        self.client = None
        self._subscribed = False
        self.eventbus.send(DEVICE_DISCONNECT, self)
