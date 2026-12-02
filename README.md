# ResMed AirSense for Home Assistant: scheduled Bluetooth visits

[![Tests](https://github.com/carefulcomputer/hass-resmed-airsense/actions/workflows/tests.yml/badge.svg)](https://github.com/carefulcomputer/hass-resmed-airsense/actions/workflows/tests.yml)

A Home Assistant custom integration that reads a ResMed AirSense 11 CPAP directly over Bluetooth Low Energy.
There is no cloud and no myAir account involved. It turns last night's therapy results, the machine's settings and
its maintenance counters into normal Home Assistant entities you can chart, keep in history and automate on.

This is a fork of [maroliar/hass-resmed-airsense](https://github.com/maroliar/hass-resmed-airsense). All the
protocol work, decoding and entities come from that project. The fork changes **how the machine is read**:
instead of holding a Bluetooth connection open all day, it makes a few short scheduled visits. The reason and
the trade-offs are below.

> **Not a medical device and not affiliated with ResMed.** This is an independent interoperability project that
> only *reads* data the machine already exposes to its own companion app. It never changes settings, firmware or
> therapy. Do not rely on it for anything safety-critical or for treatment decisions.

## How it works now

The original integration keeps one Bluetooth link to the machine open and listens for pushed updates. On some
adapters (we hit it on an Intel 3165) that does not hold up. The adapter stops delivering received data unless its
radio scans continuously for the whole session, and long sessions stall even with a scanner running. Inside
Home Assistant the scan never really happens, because `bleak.BleakScanner` is replaced by a wrapper that never
starts a BlueZ discovery.

So this fork reads the machine in short visits, each run in its own process:

```mermaid
sequenceDiagram
    autonumber
    participant HA as Home Assistant<br/>(coordinator)
    participant C as visit_child.py<br/>(child process)
    participant BZ as BlueZ adapter
    participant M as AirSense 11

    Note over HA: Wakes at 00:30, 02:30, 06:30 and 08:30<br/>local time, and 60 s after a start or reload
    HA->>C: start, send address and pairing key on stdin
    C->>BZ: real BlueZ scan
    BZ-->>C: machine seen
    C->>M: connect, open session
    C->>BZ: keep scanner running
    loop identity, settings, meters, new summary days
        C->>M: read
        M-->>C: data
    end
    C->>M: close link
    C-->>HA: one JSON line with everything
    Note over HA: Merge new days into stored summary,<br/>update entities, save to store,<br/>set "Last successful visit"

    alt Bluetooth stall
        C->>BZ: power-cycle the adapter over D-Bus
        C-->>HA: stall error, retry at the next visit
    else Machine rejects the pairing
        C-->>HA: auth error
        Note over HA: After repeated rejections,<br/>start the re-pair flow
    else Visit runs too long
        HA->>C: SIGTERM, then SIGKILL after 8 s
        Note over C: Stops scanner and closes link on SIGTERM
    end
```

What each part does:

- **The coordinator** (`coordinator.py`) sleeps until the next scheduled time, then starts one visit. Only one
  machine is visited at a time. A failed visit never stops the schedule.
- **The child** (`visit_child.py`) is a separate Python process that uses plain `bleak`, so its scan is a real
  BlueZ discovery. It reads everything, prints one JSON line and exits. The pairing key goes in over stdin, so it
  never appears in a process list or a log. If the adapter jams, it power-cycles it over D-Bus without needing root.
- **Cleanup is graceful.** The child stops its scanner and closes the link on SIGTERM, with a timeout on each step,
  so a cancelled or overlong visit does not leave BlueZ holding a link or a discovery. The coordinator sends
  SIGTERM first and SIGKILL only after 8 seconds.
- **A rejected pairing is not silent.** If the machine refuses the saved pairing, for example because the phone
  app took the only slot, the visit is reported as an auth failure. After several in a row, the re-pair flow starts.
- **Only new days are read.** The coordinator asks for the days since the newest one it already stores (re-reading
  the last one in case it was unfinished, and never more than 14). The child returns just those, and the
  coordinator merges them into the stored summary, which keeps the newest 14 days. A visit is shorter, and the
  machine is busy for less time.
- **Staleness is visible.** The *Last successful visit* sensor shows when a visit was last applied. It survives
  restarts, so you can put it on a dashboard or alert when the data goes stale.

The old persistent-link code is still in `coordinator.py`, but it is not started.

### What you give up

- **No cloud-upload or SoundCheck sensors.** The *Last cloud upload*, *Cloud upload status* and *Last SoundCheck*
  entities were removed. Reading those two logs made each visit longer for little value.
- **No live values.** Nothing is pushed or streamed, so the machine state, the *Therapy* binary sensor, the
  *Connected* sensor, live pressure, leak, respiratory rate and the like do not update. The
  `resmed_airsense_therapy_stopped` event does not fire either.
- **Live alerts do not work, including the mask-off blueprint.** The blueprint reacts the moment the *Therapy*
  sensor turns off, and that change is only pushed over a persistent link. The blueprint file is still in the
  repository, but it will never trigger in this fork. Last night's mask on/off count is not affected, because it
  comes from the daily summary and is read at each visit.
- **Data is a few hours old at most.** Values refresh at the four daily visit times, which are set in
  `VISIT_TIMES` in `coordinator.py`. They are tuned to the night: shortly after midnight, 02:30, and two
  visits around waking. Change them to suit your own routine.
- **A local Bluetooth adapter is required.** The child talks to BlueZ directly, so it needs a Bluetooth adapter on
  the Home Assistant host, on Linux with BlueZ and D-Bus. An ESPHome Bluetooth proxy is not used.

## What you get

All of it is read-only and refreshed at each visit.

| Group | Entities |
|---|---|
| **Last night** | date and session list, usage hours, mask on/off count, AHI, apnea and hypopnea index, obstructive, central and unclassified apnea index, leak (median, 95th, max), pressure (median, 95th, max), respiratory rate, tidal volume, minute ventilation |
| **Therapy settings** | mode, min, max, set and start pressure, EPR, ramp, AutoSet comfort, SmartStart and SmartStop, mask and tube type, antibacterial filter, climate control, humidifier, heated tube, MaskSense |
| **Cellular** | cellular data mode, APN and cloud contact period |
| **Machine** | therapy, motor and machine run hours, last therapy, last service, settings last changed, replacement reminders (mask, tubing, filter, humidifier), language, time zone, firmware versions |
| **Health of the integration** | *Last successful visit* timestamp |

The device page shows model, serial number, firmware and hardware revision. Less common sensors are disabled by
default, so enable them on the device page if you want them. Last known values are kept across restarts.

Last-night values come from the machine's daily summary log, whose format is undocumented. The upstream project
matched every decoded field against the machine's own SD-card summary over 72 nights with no mismatches.

## One pairing at a time: Home Assistant or the phone app

The machine remembers **one Bluetooth pairing** (the code shown on its screen) and accepts **one connection** at a
time. Pairing Home Assistant replaces the myAir app's pairing, and pairing the app again replaces Home Assistant's.
Home Assistant then shows *Re-authentication required* and asks for a new screen code. Stopping the integration
does not give the app its pairing back.

**The myAir app keeps working for your nightly reports.** The machine uploads each night over its own cellular
modem and the app reads them from ResMed's cloud, so no Bluetooth is needed. What you lose in the app are its
Bluetooth-only features, such as the mask-fit test and changing comfort settings from the phone. If the app offers to
pair with the machine, decline it.

## Requirements

- Home Assistant on Linux with a local Bluetooth adapter (BlueZ) within range of the bedroom.
- An AirSense 11 AutoSet. The upstream project tested firmware SW04600.17.8.6.0. Other Air 11 machines such as the
  AirCurve 11 will likely work but are untested.

## Install

1. In HACS, open the menu, choose *Custom repositories*, and add
   `https://github.com/carefulcomputer/hass-resmed-airsense` with the category *Integration*. Then install it.
2. Restart Home Assistant.
3. The machine is usually discovered on its own. Otherwise go to *Settings → Devices & services → Add integration*
   and choose *ResMed AirSense*.
4. Put the machine in Bluetooth pairing mode, press **Submit**, and type the code shown on its screen.

The first visit runs about a minute after Home Assistant starts, so you can see right away whether it works.

## Troubleshooting

- **Bug reports:** attach the file from *Settings → Devices & services → ResMed AirSense → ⋮ → Download
  diagnostics*. Pairing keys and serial numbers are redacted. Add a debug log of `custom_components.resmed_airsense`.
  Check both for personal details before posting them.
- **Values look old:** check the *Last successful visit* sensor. If it is stale, look in the Home Assistant log for
  lines starting with `visit`. They say where a visit stopped, and whether the adapter had to be power-cycled.
- **Everything stops after pairing the phone app:** expected, because the machine keeps one pairing. Follow the
  *Re-authentication required* card with a new screen code.
- **The adapter keeps stalling:** if the log says the adapter recovery failed, the host's Bluetooth driver needs a
  reload or a reboot.

## Keeping up with upstream

This fork's `main` is upstream `main` plus our changes. To pull in what upstream has done, open
*Actions → Sync upstream → Run workflow* on this repository. It only runs when you start it. It merges upstream
`main` into `main` and pushes the result. If the merge conflicts, it leaves `main` alone and opens a pull request so
you can resolve the conflict by hand. If upstream ever edits files under `.github/workflows`, the default token
cannot push them, so add a personal access token with the `workflow` scope as the repository secret `SYNC_TOKEN`.

The same thing by hand:

```bash
git remote add upstream https://github.com/maroliar/hass-resmed-airsense.git
git fetch upstream
git merge upstream/main
```

## Protocol notes

Reverse-engineered from the official app for personal interoperability. The machine speaks BLE GATT service
`0xFD56` with ResMed's "FIG" framing (CRC-32 frames) and JSON-RPC. First pairing is an SRP-6a key exchange using
the on-screen code. Reconnections use an HMAC challenge and an AES-256-CBC session. The machine also serves its
internal logs, and the daily summary log is what the visits read. Details are in
[docs/PROTOCOL.md](docs/PROTOCOL.md). The protocol library in
`custom_components/resmed_airsense/resmed_air_ble/` has no Home Assistant dependencies.

## Development

```bash
pip install bleak cryptography pytest
pytest tests                          # protocol, SRP and a simulated device
pip install -r requirements_test.txt  # Linux only, Home Assistant does not run on Windows
pytest tests_ha                       # config flow and entities with Bluetooth mocked

# dev CLI (Linux with BlueZ), run from custom_components/resmed_airsense/
python -m resmed_air_ble pair    <MAC> creds.json
python -m resmed_air_ble monitor <MAC> creds.json 300
```

## Credits and license

Protocol decoding and the original integration are the work of Marcelo Oliveira de Araujo
([maroliar/hass-resmed-airsense](https://github.com/maroliar/hass-resmed-airsense)). MIT license, see
[LICENSE](LICENSE).
