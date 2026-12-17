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
Make changes to secrets and CAN bus pins in rego1000.yaml, then install it on the ESP32 using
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
  cause was `ADDITIONAL_BLOCK_HIGH_T2_TEMP` (max outdoor temperature for additional heat, 0.1 °C) set to -0.5 °C,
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
* **Clock**: `DATE_YEAR/MONTH/DAY/DAY_OF_WEEK/HOUR/MIN` are writable. The controller clock can drift a lot
  (ours was 9.5 h behind), which shifts every timed program, so syncing it daily from Home Assistant is worth it.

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

Writes go straight to the controller, and some variables start actions rather than store a value
(see `RESET_LARMINFO` above), so check what a variable does before writing it.

### Dumping the variable table
Variable indexes differ between firmware versions, so each version has a `rego1000-<version>-variables.txt` list and
a `rego1000-<version>.yaml` with one substitution per variable. To make them for your version, add the dump button
to your config (the logger level must be `INFO` or more verbose, and `web_server:` must be enabled):

```yaml
button:
  - platform: rego1000
    name: Dump variable table
    # Optional: bytes per read request and the pause between them (defaults shown)
    # chunk_size: 0x800
    # chunk_delay: 100ms
```

Flash it, then run the sniffer tool's `dump` command with your Rego's firmware version:

```sh
python3 tools/cansniff.py dump <device IP> --version 3.14.0
```

It follows the device's log through the web server, presses the button, checks that the dump is complete and writes
both files to the repository. A new version also needs `--suffix`, the last three hex digits of the CAN IDs the
controller broadcasts its outputs on (`270` on v3.x, `260` on v1.12.1). `--from-log` parses a saved
`esphome logs` output instead of a device.

How the dump works: the button first sends an RTR to `0x01FD7FE0` (index `0x7F5`), the request the Husdata H1
interface uses to read a Rego 800's table. A Rego 1000 answers it with the table size and record count only
(v1.12.1: 58370 bytes, 1412 records). The button then reads the table in chunks: it sets a read pointer and length
on `0x01FD3FE0` and sends an RTR to `0x01FDBFE0` for each chunk. Husdata reads 20000 bytes at a time; the button
reads 2048 and pauses 100 ms between chunks, because the controller streams each chunk as fast as the bus allows and
long bursts seemed to upset it. Data arrives on index `0x7F6`, the last frame on
`0x7F7`. Each record is an 18-byte header (index, 7 unknown bytes, max, min, name length) and the zero-terminated
name. A full dump takes about 8 seconds.

While a dump runs, the other `rego1000` entities stop polling, so their values in Home Assistant pause until it
ends; broadcast values keep updating. To avoid dropping frames, the dump parses in RAM, turns logging down to WARN
until the last frame arrives, and raises the `esp32_can` receive queue to 256 frames unless you set `rx_queue_len`
yourself. It then logs a summary under the `rego.dump` tag, followed by the variable list a few lines at a time and
a `DUMP RESULT` line. The summary includes the TWAI driver's `rx_missed` and `rx_overrun` counts for the dump, so
`dropped: ... none` confirms that no frames were lost.
