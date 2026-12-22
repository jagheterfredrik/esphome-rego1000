ESPHome component for Rego 1000 heat pump controller, found in:
* IVT Greenline HE/HC/HA
* IVT Premiumline A Plus
* IVT Premiumline EQ
* IVT Premiumline HQ

### Features
* Poll any variable from heat pump (temperature sensors, timers, PID control values..)
* Read any passive data on the heat pump CAN bus (used for i.e. compressor on/off state)
* Set indoor setpoint using the Home assistant climate integration
* Act as an IVT indoor sensor using the tempeature from a home assistant integrated temperature sensor
* Set any heat pump variable, e.g. hysterisis, admin access, hot water eco/comfort mode

### Installation
Make changes to secrets (including `web_username` and `web_password`) and CAN bus pins in rego1000.yaml, then install it on the ESP32 using
```bash
esphome run rego1000-<version>.yaml
```

### Connection
![Connection overview](connection_overview.jpg)
![Connection](connection.jpg)

<table>
  <tr>
    <th>Colour</th>
    <th>Function</th>
    <th>Pint No.</th>
  </tr>
  <tr>
    <td>Black</td>
    <td>Ground</td>
    <td>35</td>
  </tr>
  <tr>
    <td>Green</td>
    <td>can L</td>
    <td>36</td>
  </tr>
  <tr>
    <td>Yellow</td>
    <td>can H</td>
    <td>37</td>
  </tr>
  <tr>
    <td>Red</td>
    <td>+12v</td>
    <td>38</td>
  </tr>
</table>

### Heating curve
The heating curve of the heat pump's own circuit can be read and adjusted from Home Assistant,
see [heating-curve.yaml](heating-curve.yaml) (include it as a package) and the dashboard card
[heating-curve-card.yaml](heating-curve-card.yaml) (needs plotly-graph-card).

How the Rego 1000 stores the curve (verified on v3.6 against the display and `HEATING_CURVE_VALUE`):
* The curve has `HEATING_CURVE_NO_OF_POINTS` points, every 5 °C from the dimensioning outdoor
  temperature (`HEATING_CURVE_RIGHT_X_LOCAL`) up to +20 °C: 11 with -30 °C, 12 with -35 °C
  (seen on v1.12.1).
* A straight base line runs from `HEATING_CURVE_LEFT_Y_LOCAL` at +20 °C to `HEATING_CURVE_RIGHT_Y_LOCAL`
  at the dimensioning temperature.
* Each point is the base line **plus an offset** `HEATING_CURVE_Y1_LOCAL` ... `HEATING_CURVE_Y12_LOCAL`
  (Y1 = coldest point, the last one = +20 °C). The fine-tuned points on the display are these offsets.
* The pump interpolates linearly between the points using the attenuated outdoor temperature
  (`GT2_ATTENUATED_TEMP`). `HEATING_SETPOINT` is the curve value plus the room sensor influence.
* **Use the `*_LOCAL` variables.** The `*_GLOBAL` variants (and `HEATING_CURVE_Y*_GLOBAL`) belong to
  extra mixing circuits; writing them does not change the pump's own curve. Writing `*_LOCAL` works
  without admin access.

The package exposes each point's offset as a number (`Heating curve offset KK`), set exactly as on
the display, and the resulting supply temperature (base line + offset) as a read-only sensor
(`Heating curve KK`). Changing the left/right ends moves every point; the offsets stay.

To tune the curve, watch `Room sensor contribution` (setpoint minus curve value) over a few days.
If it is consistently positive at a given outdoor temperature the curve is too low there, if
consistently negative too high. Adjust the nearest points by about half the daily average and
wait a couple of days between changes.

### Additional heat (electric heater)
`additional-heat.yaml` is a package that shows and limits the electric heater from Home Assistant:
```yaml
packages:
  additional_heat: !include additional-heat.yaml
```
What we found on an IVT Greenline HE E9 (Rego 1000 v3.6, 3 + 6 kW heater = 3 / 6 / 9 kW steps), checked against
a P1 electricity meter:
* The `0x3C` additional heat broadcast is the reliable on/off signal: consumption rose by exactly the allowed
  step (3 kW, ~1 kW per phase) while it was on. `TILLSKOTT_UTSIGNAL_UT` stayed at 0 % the whole time, and
  `HW_ADDITIONAL_RELAY_x`/`TRIAC_x` always read 0.
* `ADDITIONAL_EFFECT_LIMITATION_COMPRESSOR` (0.1 kW) caps the heater while the compressor runs. Ours was 9.0 kW;
  3.0 kW limits it to the first step. `ADDITIONAL_TOTAL_EFFECT_PATRON` is the installed power.
* `ADDITIONAL_BLOCKED` = 1 does not necessarily mean the menu setting `ADDITIONAL_USER_BLOCKED`. On our unit the
  cause was `ADDITIONAL_BLOCK_HIGH_T2_TEMP` (max outdoor temperature for additional heat, whole °C) set to -5 °C,
  shown by `ADDITIONAL_BLOCK_HIGH_T2` = 1. After raising it the heater started once `ADDITIONAL_DELAY_TIME`
  (minutes) had passed.
* `STATS_ELECTR_ADD_HEATING` / `STATS_ELECTR_ADD_DHW` count seconds.
* All settings in the package could be written without admin access.

Heater sizes and steps differ between models, so check `Additional heat max power` before choosing a limit.

### Hot water circulation, extra hot water and clock
The example config also shows how to control things that are normally set on the display:
* **DHW circulation**: `PUMP_DHW_ACTIVE` enables the circulation pump, `PUMP_DHW_PROGRAM1..4_START/STOP_TIME`
  are its daily programs. Times are stored in 15 minute slots (`0x30` = 12:00, `0x35` = 13:15) and `0xD0` means
  the program is off. The pump output itself is broadcast on `0x00044${REGO_CAN_SUFFIX}`.
* **Extra hot water / thermal disinfection**: `XDHW_TIME` starts extra hot water for N hours,
  `XDHW_WEEKPROGRAM_DAY` (0 = off, 1 = Monday ... 7 = Sunday) and `XDHW_WEEKPROGRAM_HOUR` schedule the weekly run,
  `XDHW_WEEKPROGRAM_WEEK` makes it run only every N weeks (stop temperature in `XDHW_WEEKPROGRAM_STOP_TEMP`, 0.1 °C). `ADDITIONAL_ALLOW_XDHW` must be on for the
  electric heater to help reach 60-65 °C; with it off our tank never got above ~47 °C.
* **Clock**: the controller clock can drift a lot (ours was 9.5 h behind), which shifts every timed program.
  The `sync_clock` action (`esphome.<device name>_sync_clock` in Home Assistant) sets it from Home Assistant's time.
  It reads the clock first, writes only if the clock is off by more than `threshold` (60 s) or has the wrong day of
  week, and logs what it did. There is no entity, so nothing is polled or recorded. Call it from an automation, e.g.
  every Sunday at 04:00, which also covers daylight saving time changes in the EU and the US:
  ```yaml
  triggers:
    - trigger: time
      at: "04:00:00"
      weekday: sun
  actions:
    - action: esphome.heatpump_logger_sync_clock
  ```
  If the clock ends up whole hours off, set `timezone:` under `time:`.
  The variables are one byte each: `DATE_YEAR` has two digits and `DATE_DAY_OF_WEEK` is 1 = Monday ... 7 = Sunday.
  On v1.12.1 `DATE_MIN` and `DATE_SEC` could be written without admin access.

Other output broadcasts seen on our unit (`0x000XX${REGO_CAN_SUFFIX}`, one byte, every ~20 s):
`0x28` heat carrier pump, `0x2C` heat fluid pump, `0x38` three-way valve, `0x3C` additional heat,
`0x44` DHW circulation pump, `0x48` compressor, `0x54` cold fluid pump; `0x30`, `0x34`, `0x40`, `0x4C` unknown.

### Alarm
`HW_SUMMARY_ALARM` is the controller's summary alarm output; the example config shows it as the
`Alarm` binary sensor. On our v1.12.1 unit it went to 1 within 10 s of the room temperature
disappearing (while the front LED blinked and the buzzer sounded) and back to 0 by itself when the
room temperature returned.

There is no variable with an alarm code or text, and the alarm/information logs stay inside the
controller (the display is part of it, so browsing the logs sends nothing on the bus). A full
variable scan before and during that room sensor alarm showed what else changes, which tells you
the cause:
* `GT5_STATUS` and `GT5_ANSLUTEN` (connected) 1 -> 0, `GT5_TEMP` -52.0: each `GTx_STATUS` is 1 while
  that sensor is OK, so a sensor alarm shows which sensor it is.
* `HW_ROOM_LED_MODE` 1 -> 4 (alarm LED blinking), `LARMSUMMER_DELAY_TIMER` counted down to 0 before
  the buzzer started (`BUZZER_*` variables set when it may sound).
* `RTU800B_CONNECTED` 6 -> 0 (room unit).

The other alarm flags (`COMPRESSOR_ALARM`, `ADDITIONAL_ALARM`, `HW_EL_VVB_ALARM`, ...) are named per cause
but were not seen set here. Clearing the information log, from the display or by writing
`RESET_LARMINFO`, made our v1.12.1 controller restart about 9 s later.

### Finding unknown variables (CAN sniffer)
Settings changed on the display are not sent over this CAN bus, but the controller answers polls for every
variable, so you can find a setting by reading all variables before and after changing it on the display.
`can-sniffer.yaml` and `tools/cansniff.py` (Python 3, standard library only) do this. The example config
includes the package (it needs `web_server:`). It adds a `CAN sniffer` switch (logs bus frames, off after
boot) and a `CAN command` text that sends a frame, both disabled by default in Home Assistant.
The script drives both over the web server:

```bash
# read every variable, change the setting on the display, read again, compare
python3 tools/cansniff.py scan heatpump-logger.local --vars rego1000-v3.14.0.yaml -o before.json
python3 tools/cansniff.py scan heatpump-logger.local --vars rego1000-v3.14.0.yaml -o after.json
python3 tools/cansniff.py diff before.json after.json --ignore 'TEMP|TIMER'

# read or write single variables (write reads first, shows the old value and asks)
python3 tools/cansniff.py read heatpump-logger.local HW_SUMMARY_ALARM --vars rego1000-v3.14.0.yaml
python3 tools/cansniff.py write heatpump-logger.local ROOM_DIAL_RANGE 3 --vars rego1000-v3.14.0.yaml

# record the bus: the first 2 minutes are the baseline, after that only new CAN IDs are shown
python3 tools/cansniff.py record heatpump-logger.local --vars rego1000-v3.14.0.yaml -o recordings/test.jsonl
python3 tools/cansniff.py report recordings/test.jsonl --vars rego1000-v3.14.0.yaml
```

If `web_server:` has `auth:` (it does in `rego1000.yaml`), add `--user <name>`; the password is asked for, or read from
the environment variable `CANSNIFF_PASSWORD`. Without `auth:` anyone on your network can change the heat pump's
settings and send any CAN frame, so set it, or leave the package out when you are not using it.

Writes go straight to the controller, and some variables start actions rather than store a value
(see `RESET_LARMINFO` above), so check what a variable does before writing it.

### Dumping the variable table
Variable indexes differ between firmware versions, so each version has a `rego1000-<version>-variables.txt` list and
a `rego1000-<version>.yaml` with one substitution per variable. To make them for your version, flash a config with
the CAN sniffer package (`rego1000.yaml` includes it) and `web_server:`, then run:

```sh
python3 tools/cansniff.py dump <device IP> --version 3.14.0
```

It reads the table through the sniffer, checks it and writes both files to the repository. A new version also needs
`--suffix`, the last three hex digits of the CAN IDs the controller broadcasts its outputs on (`270` on v3.x, `260`
on v1.12.1). `--raw table.bin` also saves the raw bytes, and `--from-raw table.bin` parses them again without the
device.

How it works: the tool first sends an RTR to `0x01FD7FE0` (index `0x7F5`). The controller answers it with the table size and record count only (v1.12.1: 58370
bytes, 1412 records). The tool then reads the table with the sniffer's `mem <ptr> <len>` command, 2048 bytes at a
time with a 0.2 s pause (`--chunk`, `--delay`; the controller accepts up to 20000 bytes at once, but long bursts seemed to
upset it). For each chunk the ESP sets the read pointer and length on `0x01FD3FE0` and sends an RTR to
`0x01FDBFE0`; the controller streams the bytes on index `0x7F6`, and the table's last frame on `0x7F7`. Each record
is an 18-byte header (index, 7 unknown bytes, max, min, name length) and the zero-terminated name.

The ESP keeps each chunk in RAM while it arrives, with logging turned down to WARN and the other `rego1000` entities'
polling paused, then logs it as hex lines with a final `MEM DONE` line that includes the CAN driver's dropped-frame
count. The tool checks every chunk (all bytes arrived, no dropped frames) and reads it again if not. The package raises
the `esp32_can` receive queue to 256 frames for these bursts.

`python3 tools/cansniff.py mem <device IP> <ptr> <len> -o out.bin` reads any range the same way, e.g. to look at
memory past the variable table.
