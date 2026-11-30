"""One ResMed visit as a CHILD PROCESS (plain bleak, so the scanner is a real BlueZ discovery, not HA's wrapper).

Started by the integration's coordinator, one machine per run:
    python3 -u visit_child.py            (reads ONE json object from stdin, prints ONE json line on stdout)
stdin : {"address": "AA:BB:..", "client_id": "...", "master_pair_key": "<hex>"}   (the key never appears in argv or logs)
stdout: {"ok": true, "data": {version, identity, cellular, settings, metrics, summary(b64), last_upload, last_soundcheck},
         "timings": {step: seconds}}   or   {"ok": false, "stall": bool, "step": "...", "error": "..."}
stderr: one timestamped line per step (the coordinator relays them to the HA log). Never prints the key.
Exit codes: 0 ok, 3 Bluetooth stall (adapter power-cycled over D-Bus first), 2 any other error.

Why: the Intel 3165 adapter stops delivering received data during a normal read unless its radio is scanning
continuously for the whole session (scanner on: 20 of 20 short visits, off: 0 of about 20). Inside Home Assistant
`bleak.BleakScanner` is replaced by habluetooth's wrapper, which never starts a real discovery.
"""
import asyncio, base64, datetime as dt, json, os, signal, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)                          # custom_components/resmed_airsense (for resmed_air_ble)
sys.path.insert(0, "/config/custom_components/resmed_airsense")   # when run from a scratch folder
from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError
from resmed_air_ble import AirSenseClient, AirSenseError, AuthError, Credentials
from resmed_air_ble.logs import parse_cloud_uploads, parse_soundchecks
from resmed_air_ble.summary import last_night, parse_summary_spool

SUMMARY_DAYS = 14        # same as the integration's const.SUMMARY_DAYS
CALL_LIMIT = 25          # seconds for one request before it counts as a stall
FRAGMENT_WAIT = 30.0     # seconds without a spool fragment before it counts as a stall
VISIT_LIMIT = 120        # hard limit for the whole visit
T0 = time.monotonic()
TIMINGS: dict[str, float] = {}


class Stall(Exception):
    """Bluetooth did not answer: the adapter is probably jammed."""


def log(step: str, detail: str = "") -> None:
    print(f"{dt.datetime.now():%H:%M:%S.%f}"[:-3] + f" +{time.monotonic() - T0:5.1f}s {step} {detail}".rstrip(), file=sys.stderr, flush=True)


async def limited(coro, step: str, limit: float = CALL_LIMIT):
    t = time.monotonic()
    try:
        r = await asyncio.wait_for(coro, limit)
    except (TimeoutError, asyncio.TimeoutError) as e:
        raise Stall(f"{step}: no answer in {time.monotonic() - t:.0f}s") from e
    except AirSenseError as e:
        if "timeout" in str(e) or "stalled" in str(e):
            raise Stall(f"{step}: {e}") from e
        raise
    TIMINGS[step] = round(time.monotonic() - t, 2)
    log(step, f"ok {TIMINGS[step]}s")
    return r


async def power_cycle() -> None:
    """Clears a jammed adapter without root: BlueZ Adapter1.Powered false, then true, over the system D-Bus."""
    from dbus_fast import BusType, Variant
    from dbus_fast.aio import MessageBus
    log("adapter recovery", "power-cycling hci0 over D-Bus")
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        obj = bus.get_proxy_object("org.bluez", "/org/bluez/hci0", await bus.introspect("org.bluez", "/org/bluez/hci0"))
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        try:
            await props.call_set("org.bluez.Adapter1", "Powered", Variant("b", False))
            await asyncio.sleep(2)
        finally:
            await props.call_set("org.bluez.Adapter1", "Powered", Variant("b", True))
        for _ in range(20):
            if (await props.call_get("org.bluez.Adapter1", "Powered")).value:
                break
            await asyncio.sleep(1)
        else:
            raise RuntimeError("adapter did not come back powered within 20 s")
        await asyncio.sleep(2)
    finally:
        bus.disconnect()
    log("adapter recovery", "done, adapter powered again")


async def visit(req: dict) -> dict:
    addr = req["address"].upper()
    creds = Credentials.from_dict(req)
    log("start", addr)
    dev = await BleakScanner.find_device_by_address(addr, timeout=15)
    if not dev:
        raise Stall("machine not seen in 15 s")
    log("seen")
    cl = BleakClient(dev, timeout=20)
    scanner = BleakScanner()
    out: dict = {}
    try:
        try:
            await cl.connect()
        except (TimeoutError, asyncio.TimeoutError) as e:
            raise Stall("connect: no answer in 20 s") from e
        log("connected")
        c = AirSenseClient(cl)
        await limited(c.start(), "notifications on")
        await limited(c.open_session(creds), "session open")
        await scanner.start()
        log("scanner on")
        out["version"] = await limited(c.call("GetVersion", None, "2.0"), "GetVersion") or {}
        out["identity"] = (await limited(c.get("IdentificationProfiles"), "IdentificationProfiles")).get("IdentificationProfiles", {})
        out["cellular"] = (await limited(c.get("CellularModule"), "CellularModule")).get("CellularModule", {})
        out["settings"] = (await limited(c.get("SettingProfiles"), "SettingProfiles")).get("SettingProfiles", {})
        out["metrics"] = (await limited(c.get("MachineMetrics"), "MachineMetrics")).get("MachineMetrics", {})
        now = dt.datetime.now(dt.UTC)
        raw = await limited(c.spool("Summary", now - dt.timedelta(days=SUMMARY_DAYS), idle_timeout=FRAGMENT_WAIT), "spool Summary", FRAGMENT_WAIT + CALL_LIMIT)
        days = parse_summary_spool(raw)          # a parse error is a loud failure: nothing is returned as data
        if not days:
            raise RuntimeError("Summary spool is empty")
        n = last_night(days)
        out["summary"] = base64.b64encode(raw).decode()
        log("summary parsed", f"{len(raw)} bytes, {len(days)} days" + (f", last night {n.day_start:%Y-%m-%d} usage {n.usage_minutes} min" if n else ""))
        ups = parse_cloud_uploads(await limited(c.spool("CellularActivityEvents", now - dt.timedelta(days=7), idle_timeout=FRAGMENT_WAIT), "spool CellularActivityEvents", FRAGMENT_WAIT + CALL_LIMIT))
        if ups:
            u = ups[-1]
            out["last_upload"] = {"start": u.start.isoformat(), "end": u.end.isoformat() if u.end else None, "http": u.http_statuses, "items": u.items_sent}
        chk = parse_soundchecks(await limited(c.spool("SoundcheckVector", now - dt.timedelta(days=15), idle_timeout=FRAGMENT_WAIT), "spool SoundcheckVector", FRAGMENT_WAIT + CALL_LIMIT))
        if chk:
            out["last_soundcheck"] = chk[-1].isoformat()
        await c.stop()
    finally:
        try:
            await asyncio.wait_for(scanner.stop(), 10)
        except Exception as e:  # scanner never started, already stopped, or no answer in 10 s
            log("scanner stop", f"{type(e).__name__}: {e}")
        try:
            if cl.is_connected:
                await asyncio.wait_for(cl.disconnect(), 10)
        except Exception as e:  # a hung disconnect must not hold up the result
            log("disconnect", f"{type(e).__name__}: {e}")
        log("disconnected")
    return out


async def main() -> int:
    req = json.loads(sys.stdin.read())
    step = "visit"
    try:
        data = await asyncio.wait_for(visit(req), VISIT_LIMIT)
        print(json.dumps({"ok": True, "data": data, "timings": TIMINGS}), flush=True)
        return 0
    except (Stall, BleakError, TimeoutError, asyncio.TimeoutError) as e:
        log("FAILED", f"STALL {type(e).__name__}: {e}")
        try:
            await power_cycle()
        except Exception as pe:
            log("adapter recovery FAILED", f"{type(pe).__name__}: {pe} (a host driver reload is needed)")
        print(json.dumps({"ok": False, "stall": True, "error": f"{type(e).__name__}: {e}"}), flush=True)
        return 3
    except AuthError as e:  # the machine says the pairing is no longer valid (for example the phone app took the slot)
        log("FAILED", f"AUTH {e}")
        print(json.dumps({"ok": False, "stall": False, "auth": True, "error": f"{type(e).__name__}: {e}"}), flush=True)
        return 2
    except Exception as e:
        log("FAILED", f"ERROR {type(e).__name__}: {e}")
        print(json.dumps({"ok": False, "stall": False, "error": f"{type(e).__name__}: {e}"}), flush=True)
        return 2


async def runner() -> int:
    """SIGTERM from the coordinator cancels the visit, so the scanner is stopped and the link closed before exit."""
    task = asyncio.ensure_future(main())
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        return await task
    except asyncio.CancelledError:
        log("TERMINATED", "asked to stop by the coordinator, cleaned up")
        print(json.dumps({"ok": False, "stall": False, "error": "terminated"}), flush=True)
        return 2


sys.exit(asyncio.run(runner()))
