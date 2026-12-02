"""AirSense data: short scheduled visits (a child process with a real BLE scan), values kept in memory and in the store.

The original persistent-link code (_run/_session) is still in this file but no longer started: the Intel 3165 adapter
stops delivering data on long sessions and on any session without a continuous scan."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime as dt
import json
import math
import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    AUTH_REJECTIONS_FOR_REAUTH,
    CONF_CLIENT_ID,
    CONF_MASTER_PAIR_KEY,
    DOMAIN,
    EVENT_IDS,
    EVENT_THERAPY_STOPPED,
    KEEPALIVE_INTERVAL,
    RECONNECT_BACKOFF,
    SETTING_EVENTS,
    SPOOL_ATTEMPTS,
    SETTINGS_INTERVAL,
    STREAM_IDS,
    STREAM_REPORT_MS,
    SUMMARY_DAYS,
    SUMMARY_INTERVAL,
    SUMMARY_RETRY,
)
from .resmed_air_ble import FG_THERAPY_STATES, AirSenseClient, AirSenseError, AuthError, Credentials
from .resmed_air_ble.logs import CloudUpload, parse_cloud_uploads, parse_soundchecks
from .resmed_air_ble.summary import DailySummary, _fields, last_night, parse_record, parse_summary_spool

_LOGGER = logging.getLogger(__name__)

VISIT_TIMES = ((0, 30), (2, 30), (6, 30), (8, 30))  # local time (hour, minute) of the daily visits
FIRST_VISIT_DELAY = 60  # s after start or reload, so a restart or a reload also tests a visit
VISIT_PROCESS_LIMIT = 180  # s, hard limit for one child process
_VISIT_LOCK = asyncio.Lock()  # one machine on the adapter at a time, shared by all entries


def _record_bytes(v: bytes) -> bytes:
    """One day record as it sits in a spool: field 2, length-delimited."""
    n, out = len(v), bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return b"\x12" + bytes(out) + v


@dataclass
class AirSenseData:
    events: dict[str, Any] = field(default_factory=dict)  # FGState, TestDriveState, RecoverableError, SystemError
    live: dict[str, float | None] = field(default_factory=dict)  # stream values while blowing
    settings: dict[str, Any] = field(default_factory=dict)  # SettingProfiles
    metrics: dict[str, Any] = field(default_factory=dict)  # MachineMetrics
    identity: dict[str, Any] = field(default_factory=dict)  # IdentificationProfiles
    version: dict[str, Any] = field(default_factory=dict)  # GetVersion
    cellular: dict[str, Any] = field(default_factory=dict)  # Get CellularModule (APN, data mode, cloud contact)
    days: list[DailySummary] = field(default_factory=list)
    last_upload: CloudUpload | None = None  # last cloud (myAir/AirView) upload session
    last_soundcheck: dt.datetime | None = None
    last_visit: dt.datetime | None = None  # when the last visit was applied (UTC)
    last_night: DailySummary | None = None

    @property
    def therapy_running(self) -> bool:
        return self.events.get("FGState") in FG_THERAPY_STATES


class AirSenseCoordinator:
    """Owns the connection task; entities read `data` and `connected`."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.address: str = entry.data[CONF_ADDRESS]
        self.creds = Credentials(entry.data[CONF_CLIENT_ID], bytes.fromhex(entry.data[CONF_MASTER_PAIR_KEY]))
        self.data = AirSenseData()
        self.connected = False
        self._listeners: list[Callable[[], None]] = []
        self._task: asyncio.Task | None = None
        self._seen = asyncio.Event()  # set when the device advertises
        self._wake = asyncio.Event()  # set by events that need a reaction in the session loop
        self._settings_dirty = False  # a setting changed on the machine; re-read SettingProfiles
        self._unsub_adv: CALLBACK_TYPE | None = None
        # last known non-live data, so sensors survive restarts and out-of-range periods
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self._summary_raw: str | None = None  # base64 of the last Summary spool
        self._auth_rejections = 0  # consecutive visits where the machine rejected the pairing

    # ---- lifecycle ----------------------------------------------------------------------

    async def async_start(self) -> None:
        self._task = self.entry.async_create_background_task(self.hass, self._visit_loop(), f"{DOMAIN} {self.address} visits")

    async def async_stop(self) -> None:
        if self._unsub_adv:
            self._unsub_adv()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def async_load(self) -> None:
        """Restore the last known data; call before the platforms are set up."""
        stored = await self._store.async_load() or {}
        for key in ("settings", "metrics", "identity", "version", "cellular"):
            setattr(self.data, key, stored.get(key) or {})
        if up := stored.get("last_upload"):
            self.data.last_upload = CloudUpload(
                start=dt.datetime.fromisoformat(up["start"]),
                end=dt.datetime.fromisoformat(up["end"]) if up.get("end") else None,
                http_statuses=up.get("http", []),
                items_sent=up.get("items", 0),
            )
        if sc := stored.get("last_soundcheck"):
            self.data.last_soundcheck = dt.datetime.fromisoformat(sc)
        if lv := stored.get("last_visit"):
            self.data.last_visit = dt.datetime.fromisoformat(lv)
        if summary := stored.get("summary"):
            self._summary_raw = summary
            with contextlib.suppress(ValueError, IndexError):
                self._set_days(parse_summary_spool(base64.b64decode(summary)))

    def _save(self, summary: bytes | None = None) -> None:
        if summary is not None:
            self._summary_raw = base64.b64encode(summary).decode()

        def data() -> dict[str, Any]:
            return {
                "settings": self.data.settings,
                "metrics": self.data.metrics,
                "identity": self.data.identity,
                "version": self.data.version,
                "cellular": self.data.cellular,
                "last_upload": {
                    "start": u.start.isoformat(),
                    "end": u.end.isoformat() if u.end else None,
                    "http": u.http_statuses,
                    "items": u.items_sent,
                } if (u := self.data.last_upload) else None,
                "last_soundcheck": self.data.last_soundcheck.isoformat() if self.data.last_soundcheck else None,
                "last_visit": self.data.last_visit.isoformat() if self.data.last_visit else None,
                "summary": self._summary_raw,
            }

        self._store.async_delay_save(data, 10)

    def _summary_days_needed(self) -> int:
        """Only the days we do not have yet: from the newest stored day (re-read, it may have been unfinished), at most SUMMARY_DAYS."""
        if not self.data.days:
            return SUMMARY_DAYS
        since = self.data.days[-1].day_start - dt.timedelta(days=1)
        return max(2, min(SUMMARY_DAYS, math.ceil((dt_util.utcnow() - since).total_seconds() / 86400)))

    def _merge_summary(self, new_raw: bytes) -> bytes:
        """Stored day records older than the newly read ones + the new records, newest SUMMARY_DAYS days only (raw protobuf, same format as one spool)."""
        def records(raw: bytes) -> list[tuple[dt.datetime, bytes]]:
            return [(parse_record(v).day_start, _record_bytes(v)) for k, v in _fields(raw) if k == 2 and isinstance(v, bytes)]
        new = records(new_raw)
        old = records(base64.b64decode(self._summary_raw)) if self._summary_raw else []
        first_new = min(t for t, _ in new)
        merged = sorted([r for r in old if r[0] < first_new] + new, key=lambda r: r[0])
        newest = merged[-1][0]
        return b"".join(b for t, b in merged if t > newest - dt.timedelta(days=SUMMARY_DAYS))

    def _set_days(self, days: list[DailySummary]) -> None:
        self.data.days = days
        self.data.last_night = last_night(days)

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(update)
        return lambda: self._listeners.remove(update)

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    @callback
    def _on_advertisement(self, _info: bluetooth.BluetoothServiceInfoBleak, _change: Any) -> None:
        self._seen.set()

    # ---- scheduled visits ----------------------------------------------------------------------

    def _seconds_to_next_visit(self) -> float:
        now = dt_util.now()
        slots = [now.replace(hour=h, minute=m, second=0, microsecond=0) + dt.timedelta(days=d)
                 for d in (0, 1) for h, m in VISIT_TIMES]
        now_utc = now.astimezone(dt.UTC)  # compare real instants: wall-clock arithmetic is an hour off around DST changes
        return (min(u for u in (slot.astimezone(dt.UTC) for slot in slots) if u > now_utc) - now_utc).total_seconds()

    async def _visit_loop(self) -> None:
        delay = FIRST_VISIT_DELAY
        while True:
            _LOGGER.info("%s: next visit in %.0f min", self.address, delay / 60)
            await asyncio.sleep(delay)
            await self._visit_once()
            delay = self._seconds_to_next_visit()

    async def _visit_once(self) -> None:
        """One visit: a child process scans, connects, reads everything and prints the result as one JSON line."""
        async with _VISIT_LOCK:
            started = time.monotonic()
            child = os.path.join(os.path.dirname(__file__), "visit_child.py")
            request = json.dumps({"address": self.address, "client_id": self.entry.data[CONF_CLIENT_ID],
                                  "master_pair_key": self.entry.data[CONF_MASTER_PAIR_KEY],
                                  "summary_days": self._summary_days_needed()}).encode()
            _LOGGER.info("%s: visit starting", self.address)
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-u", child,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    out, err = await asyncio.wait_for(proc.communicate(request), VISIT_PROCESS_LIMIT)
                except (TimeoutError, asyncio.TimeoutError):
                    await self._stop_child(proc)
                    _LOGGER.error("%s: visit killed, it did not finish in %s s", self.address, VISIT_PROCESS_LIMIT)
                    return
                except asyncio.CancelledError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()  # the child cleans up (scanner, link) on SIGTERM
                    raise
                lines = err.decode(errors="replace").splitlines()
                for line in lines:
                    _LOGGER.debug("%s: visit: %s", self.address, line)
                try:
                    result = json.loads(out.decode().strip().splitlines()[-1])
                except (ValueError, IndexError):
                    _LOGGER.error("%s: visit gave no result (exit code %s), last log lines: %s",
                                  self.address, proc.returncode, " | ".join(lines[-6:]))
                    return
                if result.get("auth"):
                    self._auth_rejections += 1
                    _LOGGER.error("%s: the machine rejected the pairing (%s of %s)", self.address,
                                  self._auth_rejections, AUTH_REJECTIONS_FOR_REAUTH)
                    if self._auth_rejections >= AUTH_REJECTIONS_FOR_REAUTH:
                        # another client (for example the phone app) paired and took the only slot
                        _LOGGER.warning("%s: credentials rejected, re-pairing needed", self.address)
                        self.entry.async_start_reauth(self.hass)
                    return
                if not result.get("ok"):
                    _LOGGER.error("%s: visit failed (%s): %s. Last log lines: %s", self.address,
                                  "Bluetooth stall, the adapter was power-cycled" if result.get("stall") else "error",
                                  result.get("error"), " | ".join(lines[-6:]))
                    return
                self._auth_rejections = 0
                self._apply_visit(result["data"])
                _LOGGER.info("%s: visit done in %.0f s, last night %s", self.address, time.monotonic() - started,
                             self.data.last_night.day_start.date() if self.data.last_night else "unknown")
            except asyncio.CancelledError:
                raise
            except Exception:  # a broken visit must never stop the schedule
                _LOGGER.exception("%s: visit crashed", self.address)

    async def _stop_child(self, proc: asyncio.subprocess.Process) -> None:
        """SIGTERM first so the child can stop its scanner and close the link, SIGKILL after 8 s."""
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 8)
        except (TimeoutError, asyncio.TimeoutError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()

    @callback
    def _apply_visit(self, d: dict[str, Any]) -> None:
        raw = self._merge_summary(base64.b64decode(d["summary"]))
        days = parse_summary_spool(raw)  # parse first: a bad result must not leave self.data half updated
        self.data.version = d["version"]
        self.data.identity = d["identity"]
        self.data.cellular = d["cellular"]
        self.data.settings = d["settings"]
        self.data.metrics = d["metrics"]
        self._set_days(days)
        product = self.data.identity.get("Product", {})
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id):
            registry.async_update_device(
                device.id,
                model=product.get("ProductName") or None,
                model_id=product.get("ProductCode") or None,
                serial_number=product.get("SerialNumber") or None,
                sw_version=self.data.identity.get("Software", {}).get("ApplicationIdentifier") or None,
                hw_version=self.data.identity.get("Hardware", {}).get("HardwareIdentifier") or None,
            )
        self.data.last_visit = dt_util.utcnow()
        self._save(raw)
        self._notify()

    # ---- connection loop -------------------------------------------------------------------

    async def _run(self) -> None:
        attempt = 0
        rejected = 0  # consecutive explicit rejections
        while True:
            try:
                await self._session()
                attempt = rejected = 0
            except AuthError as err:
                rejected += 1
                if rejected >= AUTH_REJECTIONS_FOR_REAUTH:
                    # another client (e.g. the phone app) paired and took the only slot
                    _LOGGER.warning("%s: credentials rejected (%s); re-pairing needed", self.address, err)
                    self._set_connected(False)
                    self.entry.async_start_reauth(self.hass)
                    return
                _LOGGER.debug("%s: credentials rejected once (%s); retrying before asking to re-pair",
                              self.address, err)
            except (AirSenseError, BleakError, TimeoutError) as err:
                _LOGGER.debug("%s: link lost: %s", self.address, err)
            self._set_connected(False)
            self._clear_live()
            delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
            attempt += 1
            # the device is silent on BLE while idle; wake up early when it advertises again
            self._seen.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._seen.wait(), delay if attempt < 3 else 600)

    async def _session(self) -> None:
        device = bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
        if device is None:
            raise AirSenseError("not in range of any connectable adapter/proxy")
        lost = asyncio.Event()
        ble = await establish_connection(
            BleakClientWithServiceCache,
            device,
            self.entry.title,
            disconnected_callback=lambda _c: self.hass.loop.call_soon_threadsafe(lost.set),
            ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            or device,
        )
        client = AirSenseClient(ble, self._on_event, self._on_notification)
        streaming = False
        try:
            await client.start()
            await client.open_session(self.creds)
            await client.subscribe(EVENT_IDS)
            self._set_connected(True)
            _LOGGER.debug("%s: session open", self.address)
            await self._refresh_identity(client)
            next_settings = next_summary = 0.0
            while not lost.is_set():
                now = time.monotonic()
                if self._settings_dirty:
                    self._settings_dirty = False
                    next_settings = now
                if now >= next_settings:
                    await self._refresh_settings(client)
                    next_settings = now + SETTINGS_INTERVAL
                if now >= next_summary:
                    ok = await self._refresh_summary(client)
                    await self._refresh_logs(client)
                    next_summary = now + (SUMMARY_INTERVAL if ok else SUMMARY_RETRY)
                want_stream = self.data.therapy_running
                if want_stream != streaming:
                    await self._set_stream(client, want_stream)
                    streaming = want_stream
                    if not want_stream:
                        self._clear_live()
                        # the day record is finalised when therapy stops
                        next_summary = now + 60
                        next_settings = now + 60
                self._wake.clear()
                waiters = [asyncio.ensure_future(e.wait()) for e in (lost, self._wake)]
                try:
                    done, _ = await asyncio.wait(waiters, timeout=KEEPALIVE_INTERVAL, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for w in waiters:
                        w.cancel()
                if not done:  # quiet period: keepalive also catches half-open links
                    self._update_event("FGState", (await client.get("FGState")).get("FGState"))
        finally:
            _LOGGER.debug("%s: session closed (disconnected=%s)", self.address, lost.is_set())
            await client.stop()
            with contextlib.suppress(Exception):
                await ble.disconnect()

    # ---- pulls ----------------------------------------------------------------------------

    async def _refresh_identity(self, client: AirSenseClient) -> None:
        with contextlib.suppress(AirSenseError):
            self.data.version = await client.call("GetVersion", None, "2.0") or {}
        with contextlib.suppress(AirSenseError):
            self.data.identity = (await client.get("IdentificationProfiles")).get("IdentificationProfiles", {})
        with contextlib.suppress(AirSenseError):
            self.data.cellular = (await client.get("CellularModule")).get("CellularModule", {})
        product = self.data.identity.get("Product", {})
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id):
            registry.async_update_device(
                device.id,
                model=product.get("ProductName") or None,
                model_id=product.get("ProductCode") or None,
                serial_number=product.get("SerialNumber") or None,
                sw_version=self.data.identity.get("Software", {}).get("ApplicationIdentifier") or None,
                hw_version=self.data.identity.get("Hardware", {}).get("HardwareIdentifier") or None,
            )
        self._notify()

    async def _refresh_settings(self, client: AirSenseClient) -> None:
        with contextlib.suppress(AirSenseError):
            self.data.settings = (await client.get("SettingProfiles")).get("SettingProfiles", {})
        with contextlib.suppress(AirSenseError):
            self.data.metrics = (await client.get("MachineMetrics")).get("MachineMetrics", {})
        self._save()
        self._notify()

    async def _spool(self, client: AirSenseClient, address: str, days: int) -> bytes:
        """Reads a spool, retrying right away: the proxy occasionally drops a notification."""
        since = dt.datetime.now(dt.UTC) - dt.timedelta(days=days)
        attempt = 1
        while True:
            try:
                return await client.spool(address, since)
            except AirSenseError as err:
                _LOGGER.debug("%s: %s spool attempt %d failed: %s", self.address, address, attempt, err)
                if attempt == SPOOL_ATTEMPTS:
                    raise
                attempt += 1

    async def _refresh_summary(self, client: AirSenseClient) -> bool:
        try:
            raw = await self._spool(client, "Summary", SUMMARY_DAYS)
            days = parse_summary_spool(raw)
        except (AirSenseError, ValueError, IndexError):
            return False
        if days:
            self._set_days(days)
            self._save(raw)
            self._notify()
        return True

    async def _refresh_logs(self, client: AirSenseClient) -> None:
        """Cloud upload + SoundCheck logs; best effort (a failure just keeps the previous values)."""
        try:
            if uploads := parse_cloud_uploads(await self._spool(client, "CellularActivityEvents", 7)):
                self.data.last_upload = uploads[-1]
            if checks := parse_soundchecks(await self._spool(client, "SoundcheckVector", 15)):
                self.data.last_soundcheck = checks[-1]
        except (AirSenseError, ValueError, IndexError) as err:
            _LOGGER.debug("%s: log spools failed: %s", self.address, err)
        self._save()
        self._notify()

    async def _set_stream(self, client: AirSenseClient, on: bool) -> None:
        params = {"dataIds": list(STREAM_IDS) if on else [], "sampleIntervalMs": STREAM_REPORT_MS,
                  "reportIntervalMs": STREAM_REPORT_MS}
        with contextlib.suppress(AirSenseError):
            await client.call("StartStream", params)

    # ---- pushes ----------------------------------------------------------------------------

    def _on_event(self, data_id: str, value: Any, _event: dict) -> None:
        self._update_event(data_id, value)

    def _on_notification(self, method: str, params: dict) -> None:
        if method != "StreamData":
            return
        for item in params.get("data", []):
            for key, values in item.items():
                vals = [v for v in values if v is not None]
                self.data.live[key] = round(sum(vals) / len(vals), 2) if vals else None
        self._notify()

    @callback
    def _update_event(self, data_id: str, value: Any) -> None:
        if value is None:
            return
        prev = self.data.events.get(data_id)
        if prev == value:
            return
        self.data.events[data_id] = value
        if data_id in SETTING_EVENTS and prev is not None:
            self._settings_dirty = True
            self._wake.set()
        if data_id == "FGState":
            self._wake.set()
            if prev in FG_THERAPY_STATES and value not in FG_THERAPY_STATES:
                self.hass.bus.async_fire(EVENT_THERAPY_STOPPED, {"address": self.address, "from": prev, "to": value})
        self._notify()

    @callback
    def _clear_live(self) -> None:
        if self.data.live:
            self.data.live = {}
            self._notify()

    @callback
    def _set_connected(self, connected: bool) -> None:
        if self.connected != connected:
            self.connected = connected
            self._notify()
