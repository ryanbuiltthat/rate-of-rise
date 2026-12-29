# Creek node — radar sensor and power reference

The SEN0676 register map and the node's power/solar/cold-weather analysis. Both outlived the
ESP32-C6 node this file was originally written for: the radar and the battery are unchanged,
only the MCU and the radio link were replaced.

**Wiring, build, flash, OTA and bench test are not here** — `firmware/README.md` is the
authority for all of those, for both the Moteino M0 node and the ESP32-C3 gateway.

> **The register map below is transcribed from the DFRobot datasheet**, not verified against
> hardware. `firmware/README.md` has the bench-test procedure; step 2 there is the Modbus
> check that confirms it.

## SEN0676 Modbus registers

From the datasheet (`SEN0676_..._datasheet_V1.0.pdf`). Modbus RTU, 8N1, CRC16 (poly
`A001`), read `0x03`, write single `0x06`, default slave address `1`, default baud 115200.

| Register | Access | Meaning | Unit |
|---|---|---|---|
| `0x0001` | R | "Empty height" — distance from radar face to water surface | mm, filtered |
| `0x0003` | R | Water level = installation height − distance | mm, filtered |
| `0x0005` | R/W | Installation height (radar → channel bottom) | **cm** |
| `0x03F4` | R/W | Device address | `0x01`–`0xFD` |
| `0x03F6` | R/W | Baud rate ÷ 100 (`0x60` = 9600) | — |
| `0x07D4` | R/W | Max range, default `0x0A` | m |

**The firmware reads `0x0001`, not the ready-made water level in `0x0003`.** Three reasons:

1. `0x0003` is derived from the installation height in `0x0005`, which is stored in
   **centimetres** — that would quantise a ±5 mm sensor to 1 cm, throwing away most of the
   precision the SEN0676 was bought for.
2. Keeping the conversion off the sensor means the datum is a Home Assistant number,
   re-settable if the pole is ever moved, with no reflash and nothing written to the
   sensor's flash.
3. `0x0001` is the raw distance reading. **When distance declines, water is rising** 
   (sensor face is getting closer to water surface). If depth ever looks wrong,
   `sensor.creek_gateway_sensor_distance` shows what the sensor actually returned,
   making it easy to distinguish sensor failure from level changes.

The default 10 m range (`0x07D4`) needs no change: mounted 43.5 in up, the distance to water
runs from ~0.15 m (bank full) to ~1.1 m (dry bed) — the whole span sits in the near field.

## The datum

`number.creek_gateway_installation_height` is the distance in **mm** from the radar face down
to the creekbed. Depth is then `installation_height − distance`, published by the gateway as
`sensor.creek_gateway_stage` (ft, what `app/tiers.py` thresholds against) and
`sensor.creek_gateway_creek_depth` (in, the readable one).

Surveyed 2026-09-12 at **1105 mm (43.5 in)**. Bank top at the sensor location was re-measured
2026-09-14 at 44.25 in above the creekbed — higher than the earlier ~37.5 in eyeball estimate
— which puts the sensor face ~0.75 in *below* bank top, not ~6 in above it. A short pole
extension to raise the install height is planned this week; installation height is unchanged
for now. The number is `restore_value: true`, so it survives reboots and reflashes; if the
pole height ever changes, re-measure face-to-bed and set the number — nothing else needs to
change.

Because the datum is the bed rather than a low-water surface, depth reads as true water depth
and reads ~0 when the creek is dry, not negative.

## Power budget

Worked per the EE skill's §4.1 method, sized for the **early-spring to mid-December**
flood season rather than year-round.

**This budget is the retired ESP32-C6 WiFi node's.** It was assumed to be pessimistic for
the Moteino M0 + RFM69HW that replaced it, and it is, by a factor of ~45. **The installed
node draws ~1.7 mA** (measured 2026-09-25, open question #17), which is what its firmware
predicts. Getting there took a wiring fault found and fixed: until 2026-09-23 the radar
ran 24/7 at 35 mA, and the pack's overnight slope was first read as ~60 mA.

| | |
|---|---|
| SEN0676 | 30 mA (datasheet); **35.09 mA measured** on its boost's input rail |
| ~~ESP32-C6~~ *(retired)* | ~45 mA, WiFi up with `power_save_mode: LIGHT` — **estimate** |
| **Average, as sized** | **~80 mA** → **1.92 Ah/day = 7.1 Wh/day** at 3.7 V |
| Moteino M0 + RFM69HW *(installed)* | **~1.7 mA** (1–2.5 mA) → ~40 mAh/day — **measured, see below** |
| *…same, radar rail stuck on (to 2026-09-23)* | *~36 mA — the fault #17 found* |

*The rest of this section is the investigation as it stood before #17 was resolved.*

**The ~60 mA is itself a surprise and probably a fault, not a budget.** Adding up what the
firmware actually does — radar 35 mA for ~0.6 s, MCU ~11 mA, RFM69 RX for the OTA window,
all inside a ~2.3 s wake once every 60 s, with `LowPower.standby()` at ~6 µA in between —
comes to **1–2 mA**, not 60. A ~30× gap that large is not a modelling error; something is
drawing current continuously that should not be. The likeliest candidates, in order:

1. **The radar rail never actually switches.** `SENSOR_EN_PIN` is driven correctly in
   firmware, but if the U1V11F5's SHDN is not wired (or is wired to a rail that holds it
   high) the SEN0676 runs 24/7 at ~35 mA. This single fault would explain most of the gap,
   and it is the first thing to check with a meter. **Confirmed 2026-09-23:** the SHDN wire
   was on the wrong header pin. Moved to `~4` (PA08, the pin `SENSOR_EN_PIN 4` drives), the
   rail switches -- and the 500 ms settle turned out to be too short for a cold radar, which
   read 0. The node now polls until the reading settles (`main.cpp`, "Radar warm-up").
2. **`LowPower.standby()` is not being entered**, leaving the SAMD21 spinning at ~12 mA.
3. **Quiescent draw of the two boosts plus the charger and protection board**, which is
   budgeted at nothing anywhere in this file and never verified. (As built there is one
   boost and no protection board; see "As-built power wiring".)

*Resolved 2026-09-25: (1) was the whole of it. (2) is ruled out, and (3) is at most
~1 mA. The sizing conclusions below were worked at 80 mA and hold with a wide margin at
~1.7 mA.*

### Measuring average draw without a shunt

There is no current sensor on the pack and no plan to add one. The node reports
`battery_mv` and nothing else about power, so average current has to come out of the pack
voltage — which works, but only in a specific window and only up to a calibration.

**Use the dark hours, not the day.** During daylight the A5 divider does not read the cell
at all (see the warning below), and the bq24074 terminates charge once the pack is full, so
irradiance and delivered charge decouple entirely. At night, with no input, the pack is
purely discharging into the load and the BATFET puts the actual cell on the divider. Gate
the window on `sensor.outside_weather_station_solar_rad` ≈ 0.

**Fit a slope, do not difference two endpoints.** `readBatteryMv()` takes a single 10-bit
sample, so the quantum is 2 × 3.3 / 1023 = **6.45 mV** at the pack — visible directly in the
history as steps of 3.961, 3.967, 3.974, 3.980 V. A whole night's drop is only ~19 counts,
so a dusk-minus-dawn difference is mostly quantisation. A least-squares fit over the night's
reports is a completely different proposition, because real noise dithers the samples across
the quantum and averages down as √n:

```text
2026-09-19 23:30 → 2026-09-20 11:00 UTC, n = 265
slope       = -10.87 ± 0.08 mV/h        (1σ — 0.7 %)
drop        = 124.8 mV over 11.48 h     (4.097 → 3.972 V)
residual sd = 4.34 mV                   (0.67 LSB)
```

Outdoor temperature moved only 62 → 58 °F across that window, so thermal drift in the
divider and the cell's own OCV is not contributing meaningfully. **The voltage half of this
measurement is excellent.**

**The calibration is the whole error budget.** Converting mV/h to mA needs
`K = C_pack / (dV/dSOC)`, and the pack's OCV curve is not known for these cells. At
4.10 → 3.97 V a 1S cell is roughly 92 → 80 % SOC, i.e. ~10.8 mV per 1 % SOC, giving ~1.0 %/h
and **~60 mA on the 6 Ah pack**. Plausible curves for salvaged 18650s span 6–20 mV/%, which
is the **40–80 mA band** in the table above. That band, not the voltage fit, is why the
figure is quoted to one significant figure.

**Voltage slope alone can never give an absolute current.** The relation
`slope_i · K = I_idle + N_i · q` is scale-invariant: multiply `K`, `I_idle` and `q` together
by any λ and every equation still holds. Running more nights at more cadences adds equations
and unknowns at the same rate and never breaks the tie. **One absolute anchor is required.**

**The anchor that needs no new hardware** is a deliberate pair of nights at different known
loads, because the unknown constant drain cancels out of a *difference*:

| | Night A | Night B |
|---|---|---|
| Cadence | 60 s (`REPORT_INTERVAL_S`) | 5 s (`FAST_REPORT_INTERVAL_S`) |
| OTA listen | 1500 ms | 300 ms |
| Wakes/hour | ~60 | ~720 |

`ΔI = K · Δslope`, where `ΔI` is computed from firmware timings and datasheet currents —
all quantities that are known well, unlike the mystery constant. Solve for `K`, then
`I_total = K · slope_A`. Expect ±15–25 %, which is far short of an INA226's ±1 % but ample
to settle 25 mA versus 60 mA, and ample to tell whether fixing the radar rail moved
anything. **`sensor.creek_gateway_creek_node_packets` exists to make `N_i` observable** —
see the note on why counting battery rows cannot do it.

A cleaner variant, if a node reflash is acceptable: hold `SENSOR_EN_PIN` high for one night.
That makes `ΔI` a single large well-known quantity (~35 mA pack-side) instead of a sum of
small ones, and it doubles as the test for fault #1 above — if pinning the radar on does not
change the slope, the rail was never switching.

**The anchor, as it actually arrived (2026-09-25).** The SHDN repair ran that cleaner
variant in reverse, and a meter measured the step: the radar rail drew **35.09 mA** while
on, and it had been on 24/7. Same clock window each night (01:56 → 10:22 UTC):

```text
before the fix (3 nights)  -10.55 / -10.79 / -10.68 ± 0.06 mV/h   pack 4.10 → 3.98 V
after  (2026-09-24/25)      -0.51 ± 0.06 mV/h   (-0.49 ± 0.21 with temperature)   4.19 V
ΔI = 35.09 − ~0.7 (warm-up share still drawn)  ≈ 34.4 mA  over  Δslope = 10.16 mV/h
K  ≈ 3.4 mA per mV/h   →   now ≈ 1.7 mA,   before ≈ 36 mA
```

K sits just below the OCV band's 3.7–7.4, so the 2026-09-19/20 "~60 mA" ran about 1.6×
high, as the band's caveat allowed. From here on, an overnight slope converts at
**~3.4 mA per mV/h**. It is only good near the voltages it was measured at: the two
states it compares sat at 4.0–4.1 V and 4.19 V. A slope creeping past ~1 mV/h on a quiet
night means something has started drawing again.

> **The battery sensor does not read the cell during daylight.** The Moteino M0's divider is
> on VIN, which sits on the charger's LOAD (OUT) rail, and with the panel up the bq24074
> regulates that rail to a fixed **4.4 V** above the cell. Sunny middays read 4.39–4.41 V
> (an earlier note recorded readings up to 4.83 V). Daytime values are not pack voltage and
> must not be used for state of charge, alerting, or any part of this calculation. Night
> values, with no input, are the real thing.
>
> The flip side is a free panel check: **a reading well below ~4.4 V in full sun means
> either the charger is not getting panel input, or voltage is being lost between the
> charger and the Moteino.** On 2026-10-05 it read 4.08 V at 762 W/m², and a meter showed
> the panel fine (6.3 V at the barrel jack, 4.3 V leaving the charger), so it was the
> second: the shared cable's drop (see "As-built power wiring").

### A 7 W panel covers the season

Assuming 0.75 derate (dirt, angle, temperature, non-STC light) → 5.25 W effective.

| Charger | Efficiency | Needs |
|---|---|---|
| Linear (bq24074-class, 6 V panel → 4 V cell) | ~67 % | **2.0 peak-sun-hours/day** |
| MPPT / buck | ~90 % | **1.5 peak-sun-hours/day** |

Approximate a mid-latitude site peak-sun-hours on a steep, winter-friendly tilt — **check
PVWatts for the actual site before committing**, since tree shading at a creekside pole
will matter more than any of this:

| | Mar | Apr–Aug | Sep | Oct | Nov | early Dec |
|---|---|---|---|---|---|---|
| PSH | 3.3 | 4.0–4.8 | 3.9 | 3.0 | 2.3 | 1.9 |
| Linear charger | ok | ok | ok | ok | ok | **short** |
| MPPT | ok | ok | ok | ok | ok | ok |

*(These needs are for the 80 mA the budget was sized against. At the installed node's
measured ~1.7 mA, about 0.15 Wh/day, the panel is oversized by roughly 45× outside storm
days.)*

So 7 W is comfortable March through November and marginal in the first half of December,
*only* on a linear charger. **The charger topology is worth more than another 2 W of
panel** — a linear charger burns the panel-to-cell voltage difference as heat, and at
6 V → 4 V that is a third of the harvest. An MPPT or buck charger removes the December
gap outright.

### Sub-freezing charging, and why the pack size is not the answer

**Lithium-ion must not be charged below 0 °C.** It plates metallic lithium on the anode:
permanent capacity loss, then internal shorts. A damage-and-safety limit, not a derating.
Use the charger's NTC input (the bq24074 has one — verify the Adafruit board exposes it
rather than tying it off) with a 10 kΩ thermistor bonded to a **cell body**, mid-pack, not
floating in enclosure air, which reads above freezing long before the cells do.
Discharging cold is fine to about −20 °C; only charging is prohibited.

So during a hard freeze the node runs on the pack alone. The obvious response is a huge
pack, and it is the wrong one.

**The problem is not the freeze, it is the recovery.** Surplus — what is left to refill a
depleted pack after the load is served — is nearly zero in late autumn:

| | Charger | Load | Surplus | Refill 6P from empty |
|---|---|---|---|---|
| Nov | linear | 80 mA | +0.9 Wh/day | **70 days** |
| early Dec | linear | 80 mA | **−0.5 Wh/day** | **never** |
| early Dec | MPPT | 80 mA | +1.9 Wh/day | 36 days |
| Nov | linear | **48 mA** | +3.8 Wh/day | 18 days |
| early Dec | MPPT | **48 mA** | +4.7 Wh/day | 14 days |

A node that goes flat in a December cold snap does not come back when the creek thaws. At
an 80 mA load on a linear charger it is still flat in January, still flat in February, and
only climbing out around March — **which is exactly when the season reopens, and when
ice-jam and rain-on-snow risk peak.** Rain on snow is the major regional flood driver per
spec §1, and an ice-jammed channel floods harder than an open one, so the tail of that
outage lands on the highest-risk weeks of the year rather than the emptiest.

**At the installed node's measured ~1.7 mA (#17) none of this arises.** Early-December
harvest on the linear charger is ~6.6 Wh/day (the −0.5 Wh/day row plus its 7.1 Wh/day
load), against a load of ~0.15 Wh/day. The as-built 6 Ah pack refills from empty in
about 4 days, and a full pack alone runs the node ~100+ days. What follows is the reasoning
at 80 mA, kept because it is why the radar is on a switched rail at all.

That is the real cost of dying in winter — not the frozen days, which genuinely do not
matter much, but the months of dead recovery afterwards. (The radar itself is not blind on
ice: it measures distance to whatever surface is there.)

**A bigger pack does not fix this.** It postpones the crossing and then takes proportionally
longer to refill on the same non-existent surplus. What fixes it is making the surplus
real:

1. **Duty-cycle the radar on a switched 5 V rail.** ~80 mA → ~48 mA. This is the change
   that turns early December from a net drain into a genuine surplus, and it is worth more
   than any amount of pack. Needs a load switch, a GPIO, and a settle delay before the
   Modbus read (datasheet: 100 ms startup). **Implemented in firmware and, since
   2026-09-23, in the wiring.** `SENSOR_EN_PIN` (D4) is driven high, the radar is polled
   until its reading settles (`main.cpp`, "Radar warm-up"), and the pin goes low again,
   every cycle. Until 2026-09-23 the SHDN wire was on the wrong header pin, so the radar
   ran 24/7 (fault #1 above). With it fixed, the node's whole draw is ~1.7 mA (#17), far
   below even the ~48 mA this item projected.
2. **MPPT or buck charger** instead of linear. Recovers the third of the harvest a linear
   charger burns going 6 V → 4 V.
3. **Low-voltage protection on the pack — required either way.** Without a cutoff the node
   will drag cells into deep discharge and ruin them, which converts "node is down" into
   "pack is scrap, discovered in March." With one, going flat is survivable.
   *As-built: not fitted, by decision (see "Selected power parts"). At ~1.7 mA a full pack
   is ~100+ days, so the exposure is a long sunless stretch, and the "replace now" push at
   3.50 V is what covers it.*

### Selected power parts

Settled after working the budget; see open questions #11–12 for the reasoning.

| Role | Part | Why |
|---|---|---|
| Panel | 6 V, 7 W | Covers Mar–Nov; only early Dec is marginal |
| Charger | **[Adafruit Universal USB / DC / Solar Lithium Ion/Polymer charger](https://www.adafruit.com/product/4755) (bq24074)** — **deployed** | Linear charger (~67 % efficiency going 6 V → 4 V). At the measured ~1.7 mA load (#17) the third of the harvest it burns does not matter, so it stays; no MPPT upgrade. |
| Pack | **1S4P 18650, 1500 mAh/cell (6 Ah total, as-built)** | Compact and lightweight for pole mounting. At the measured ~1.7 mA, a full pack is **~100+ days** with no charging. A storm day in fast mode (radar rail held up, 35 mA) costs ~14 % of it per 24 h. |
| Pack protection | **None, as-built.** | No 1S protection board with a high enough current rating was on hand, and the owner has decided against adding one. The bq24074 does **not** stand in for it — see "What the bq24074 does and does not protect" below. |
| Radar rail | **Pololu U1V11F5** (5 V step-up, product 2562) | **True shutdown**: SHDN low disconnects the load rather than leaking input through, so it *is* the duty-cycle switch. <100 µA off, <1 mA running |
| MCU rail | **The Moteino M0's own regulator, fed on VIN** | The charger's LOAD output (≤ 4.4 V) goes to the Moteino's VIN/GND pins, inside its 3–6 V VIN range. |

The two rows above used to read "1S protection board, cell to B+/B−, loads to P+/P−" and
"Pololu U1V11F3 3.3 V step-up on the 3V3 pin". Both were the plan for the retired ESP32-C6
node and never described the Moteino as built. The C6 reasoning they carried (a 45 mA
devkit, where a boost on 3V3 saved ~27 mA over the devkit's LDO) does not apply at ~1.7 mA.

### As-built power wiring (since 2026-10-04)

```text
6 V panel ── KSD9700 (5 °C N/O) ── barrel jack ──► bq24074 IN
                                                    bq24074 BATT (JST-PH) ── 1S4P pack, no BMS
                                                    bq24074 LOAD (JST-PH) ── 2-wire cable down the pole arm
                                                                               │
                                              protoboard JST-PH ◄──────────────┘
                                                 ├── Pololu U1V11F5 5 V boost ── SEN0676 radar (SHDN = D4)
                                                 └── Moteino M0 VIN / GND
```

- **The Moteino is fed on its VIN/GND pins, not its JST battery connector.** On the M0 the
  two are the same rail (USB reaches it through a Schottky), and A5 reads that rail halved
  through two 1 MΩ resistors. Moving from the JST to VIN changed nothing about what A5
  measures.
- **The power split is at the node end now, and that shifts the battery reading.** Before
  the rework the boost ran from the charger's OUT pins and the Moteino from its LOAD
  connector, so the Moteino's own wire carried only its ~10 mA. Now one 2-wire cable carries
  everything: the input connector's leads are solid-core wire soldered straight to the
  Moteino's VIN/GND, with the boost soldered onto those wires. The Moteino therefore sees
  the charger's output minus the whole cable's drop at the combined current, and it reads
  the battery while the radar is powered (~60 mA). Measured 2026-10-05: 4.3 V leaving the
  charger, 4.08 V reported, about 0.2 V or ~3.5 Ω round trip. Consequences: every
  reading, day or night, sits ~0.2 V under the true value, so sunny middays read ~4.18 V
  instead of 4.40 and the pack-health check's "> 4.25 V means the charger had input" test
  stops firing; a radio transmit (~130 mA, ~190 mA with the radar up in fast mode) sags the
  Moteino's VIN further, which only matters once the pack is low.
- **What was wrong (9/27–10/1).** The node went silent five times between 2026-09-27 and
  10-01, always after dark, and twice came back on its own after strong sun. The owner's
  strongest explanation, from the site, is a bad connector on the power line to the Moteino
  that was shorting at the charger. The rework above replaced it. The remote evidence is
  consistent with it: with PR #46's watchdog in place, a hung processor would have come
  back reporting a watchdog reset within a minute, and the 10/1 outage never did.

### What the bq24074 does and does not protect

From TI's datasheet (SLUS810N):

| | |
|---|---|
| LOAD (OUT) with panel input | Regulated to a **fixed 4.4 V** |
| LOAD with no input (battery only) | Follows the cell, minus the BATFET drop |
| Undervoltage lockout, 3.2–3.4 V | **On the input only.** It does not disconnect the battery |
| Battery disconnect | **Not on the bq24074.** The SYSOFF disconnect exists only on the BQ24075/79 |
| Short on LOAD | Protected: off after 250 µs, retries every 60 ms until the short clears |
| Short on BATT or in the pack | **Nothing.** Only a BMS or a per-cell fuse would catch it |

Two consequences. With no BMS, nothing stops the node from running the pack to empty; the
only safeguard is the Home Assistant "replace now" push at a pre-dawn reading below 3.50 V
(see "Pack health" below). And the LOAD-side short protection is likely why the 9/27–10/1
connector fault cost an outage rather than a fire. The same fault on the battery side of
the charger would have had no current limit at all.

**Not a fit, checked and rejected:** Pololu U5Z6F12 / TI UCC33420 (product 5759). It is a
*galvanically isolated* 12 V step-up — 4.5–5.5 V input (a 1S pack never reaches it), ~50 %
efficiency by Pololu's own spec, and quiescent that rises to ~100 mA below its input range,
which is exactly where a Li-ion pack sits. The 820 V isolation is for breaking ground loops;
here the radar shares a ground with the node's MCU two inches away.

### Sub-freezing charge cutoff

**KSD9700 bimetallic thermal switch, 5 °C, normally-open**, in the **panel positive line**
upstream of the charger. Chosen over an NTC-plus-comparator because it draws nothing at
all and has no electronics to fail. (An earlier version of this note rejected a charger
with its own JEITA/NTC input because the CN3791, the charger first planned, appears not to
have one. The CN3791 was never installed. The deployed bq24074 does have an NTC input, and
the switch does the job instead.)

Switching the panel rather than the battery line leaves the discharge path untouched, so a
failed-open switch costs charging — visible as a declining battery in HA — rather than
killing the load.

5 °C rather than 0 °C is deliberate: it covers the lag between enclosure air and cell
temperature plus the switch's own tolerance.

**Bench-tested before wiring — two things, one of them safety-critical. Both passed:**

1. **Direction.** Standard KSD9700 N/O closes on *rising* temperature, so 5 °C N/O should
   be open below 5 °C and closed above. Budget sellers label low-temperature variants
   inconsistently, and inverted is worse than absent — a circuit that charges *only* when
   freezing. Multimeter on continuity, switch in the freezer: cold must read **open**;
   warming in the hand must **close** it with a click. **Confirmed correct** — the switch
   reads open cold and closes on warming.
2. **Reset differential.** Unpublished, and it runs 5–15 °C across KSD9700 parts. A 10 °C
   differential means a switch that closed at 5 °C stays closed down to −5 °C on the way
   back down — permitting exactly what it was installed to prevent. Same test: note the
   temperature it closes at while warming, and the temperature it opens at while cooling.
   If it opens below 0 °C, move to the 10 °C variant. **Confirmed acceptable** — no need
   for the 10 °C variant.

   Mitigating, so measure but do not panic: plating risk scales with charge *current*, and
   the window where the differential bites — cold, falling, low sun angle — is when the
   panel is delivering almost nothing anyway. Trickle below freezing is far gentler than
   bulk charging there.

**Mounting:** bond the flat metal face to a **cell body, mid-pack**, with thermal tape or
paste. Enclosure air reads above freezing hours before the cells do. The 5 A / 250 V rating
is vast against ~1.2 A at 7 V, and there is no DC arcing concern at that voltage.

### Chemistry: does another battery type solve the cold-charge problem?

| | Charges below 0 °C? | Verdict |
|---|---|---|
| Li-ion (18650) | **No** — lithium plating | Current plan; needs NTC cutoff |
| **LiPo (pouch)** | **No** — identical chemistry | **Same cell, different packaging.** "LiPo" is the pouch and polymer separator, not a different electrochemistry: same 3.7/4.2 V, same CC/CV profile, same 0 °C limit. For a pole in freeze-thaw the 18650's steel can is the more robust choice, and it is what the spot welder takes. (This is also why the existing "LiPoly" charger already charges 18650s correctly — the reason to replace it is linear-vs-MPPT, not chemistry.) |
| **LiFePO4** | **No** — same 0 °C limit | **Does not help.** The common assumption that LFP fixes this is wrong; it buys cycle life and safety, not cold charging |
| **NiMH** | Marginally — most datasheets also say 0–45 °C, some allow C/20 trickle lower | **Not worth it.** Tolerates trickle overcharge, which suits solar, but −ΔV termination is unreliable at solar currents, self-discharge is worse, and the cell stack voltage is awkward |
| **Lead-acid (AGM)** | **Yes** — to about −20 °C with temperature-compensated voltage | **Genuinely solves it**, with two catches below |

**Lead-acid's own winter trap:** a *discharged* lead-acid battery freezes. Electrolyte
freeze point tracks state of charge — −24 °C at the 50 % DoD floor, but **−8 °C when flat,
at which point the case splits.** So it still needs low-voltage disconnect, and its failure
mode is worse than Li-ion's: a ruined battery and spilled acid rather than a degraded pack.
It is also ~2.5 kg for *less* usable energy than the 18650s already on hand:

| Pack | Usable @ 0 °C | Days @ 80 mA | Days @ 48 mA |
|---|---|---|---|
| 18650 6P (18 Ah) | 67 Wh | 9.4 | 15.5 |
| SLA 12V 7Ah | 34 Wh | 4.7 | 7.8 |
| SLA 12V 12Ah | 58 Wh | 8.1 | 13.4 |

### The controller is the real trap, not the chemistry

Going lead-acid means adopting a 12 V charge controller, and at this scale their idle draw
is not a rounding error:

| Controller | Quiescent | Share of an 80 mA budget | Of a 48 mA budget |
|---|---|---|---|
| CN3791 1S Li MPPT module | ~0.5 mA | 0.6 % | 1.0 % |
| Genasun GV-4 | ~1 mA | 1.2 % | 2.1 % |
| Victron SmartSolar 75/10 | ~10 mA | **12.5 %** | **20.8 %** |
| EPEver Tracer AN | ~18 mA | **22.5 %** | **37.5 %** |

A good 12 V controller would eat a fifth of the power the whole exercise is trying to save.
**Also avoid PWM controllers**: with a nominal-12 V panel (Vmp ~18 V) clamped to a 13 V
battery they throw away ~28 %, which is the same mistake as the linear charger.

### Selected charger and deployment notes

**Deployed charger:** [Adafruit bq24074](https://www.adafruit.com/product/4755), a linear 
charger (~67 % efficiency 6 V → 4 V). It was selected against an assumed ~25 mA load on a
6 Ah pack, where the surplus was large enough that its efficiency loss (vs. MPPT's ~90 %)
did not matter. The ~60 mA measured on 2026-09-20 briefly put that in doubt. It was a
wiring fault, and the fixed node draws ~1.7 mA (#17), so the reasoning holds with even more
margin. The bq24074 stays: it is simple, robust and field-proven here.

**Other considerations:**

1. **One panel is enough.** 7 W is adequate for the season given the low load. The one 
   case that justifies two is *shading diversity* — a creekside pole under tree cover is 
   a partial-shade site, and shade moves across the day rather than scaling with area, so 
   two panels aimed differently (SE/SW) beat one larger panel aimed one way. Side by side 
   facing the same direction is strictly worse than a single panel of the same total area. 
   If paralleling: identical panels (one MPPT input finds one operating point, wrong for 
   both if mismatched), a Schottky blocking diode per panel (otherwise a shaded panel 
   loads the lit one), and check the board's sense-resistor charge limit against the 
   combined current.
   Decide this from data, not up front: the node reports battery voltage and level, so a
   couple of weeks of logs will show whether the site is shade-limited or area-limited.
2. **1S4P of 18650, 1500 mAh/cell (6 Ah) — as-built.** Lighter than an SLA of comparable
   usable energy on a guy-wired pole. (This bullet claimed 5800 mAh/cell — 23.2 Ah — until
   2026-09-20; commit `0b1eba3` corrected the pack to 1500 mAh/cell elsewhere in this file
   but missed this line and the charger note above. 5800 mAh is not a real 18650 capacity;
   the largest genuine cells are ~3500 mAh.)
3. **Low-voltage protection.** Recommended for either chemistry. Not fitted as-built; the
   bq24074 has no battery-side cutoff, so the HA "replace now" push is the only guard.
4. **Pick the 5 V boost with an enable pin.** That EN line *is* the radar load switch —
   duty-cycling then costs a GPIO and a 100 ms settle, with no separate MOSFET. Choose a
   boost with genuine shutdown (µA-level) rather than one that idles at mA.

### OTA over winter is a solved problem

The one real objection to pulling the pack in December is losing OTA. It costs nothing to
fix: **bring the node indoors with the pack.** On USB at a desk it can be reflashed directly
(`pio run -t upload`) and is available for bench work — and winter is when firmware iteration
would happen anyway, since there is nothing to measure on a frozen creek. Reinstall in
February with current firmware.

That makes the winter shutdown the cheap path and unattended winter operation an optional
upgrade, rather than the other way round.

### Pack sizing (1S × P, ~3000 mAh cells) — original planning table

With the load duty-cycled, **4P–6P is plenty** — the earlier 8P–10P recommendation was
compensating for a surplus problem that pack size cannot solve.

| Pack | Capacity | @ 20 °C | @ 0 °C, 80 mA | @ 0 °C, 48 mA |
|---|---|---|---|---|
| 4P | 12 Ah | 5.0 days | 3.8 days | 6.3 days |
| 6P | 18 Ah | 7.5 days | 5.6 days | 9.4 days |

**The zero-cost alternative:** given the season genuinely ends mid-December, a planned
winter shutdown is legitimate — pull the pack in December, charge it indoors, reinstall in
February. It sidesteps the recovery problem entirely and needs no new hardware. It only
works if it is deliberate, because the failure mode of *forgetting* is the March outage
above.

### As-built pack: 1S4P, 1500 mAh/cell (6 Ah)

The deployed pack is compact and lightweight for pole mounting — **6 Ah total, roughly 
22 Wh usable at 0 °C**. The Moteino M0 + RFM69HW draws **~1.7 mA average** at the 60 s
report cadence (measured 2026-09-25, method above), so the pack alone provides
**~100+ days** of runtime with no charging. Fast sampling during a rise holds the radar
rail up at 35 mA and costs ~14 % of the pack per 24 h, which is the budget that matters now.

**This section used to read "~60 mA, ~4 days"**, and before that "~25 mA, confirmed in field
operation, ~10 days", which was never measured. The 60 mA was a fault: a miswired SHDN kept
the radar on 24/7 until 2026-09-23 (open question #17).

Field operation 2026-09-19+ confirms the pack holds stable voltage through rainfall events
and solar cycling, and recovers fully each day at this time of year. It did so even with
the radar stuck on.

### Pack health in Home Assistant

`sensor.creek_node_pack_health` (`ha-packages/creek_node_health.yaml`) reads **healthy /
unhealthy / replace now** and is re-judged once a day at 04:30. The dark hours are the only
time the battery reading is the cell. It works from four things:

- the pre-dawn voltage;
- the overnight slope, converted to mA at the 3.4 mA per mV/h above and scaled by the pack
  capacity;
- whether the charger saw any input in the last day. A reading above 4.25 V can only be the
  charger's OUT rail;
- whether fast sampling ran overnight. If it did, the slope is skipped.

| Verdict | When |
| --- | --- |
| replace now | pre-dawn < 3.50 V, or > 4.25 V (charger overcharging). Pushes to the operator's phone |
| unhealthy | drain > 3× the quiet-day current, or < 3.90 V after a day with charge input, or no charge input and < 14 days of reserve |
| healthy | otherwise, including a pack that is only waiting out the cold cutoff |

A fast drain cannot tell a weak pack from a load that is not switching off, so it stops at
"unhealthy" and names the SHDN wire as the other suspect. When a different pack goes on the
pole, set `input_number.creek_node_pack_capacity_mah` from the UI. 0 reads as the as-built
6000 mAh.

### If you build the pack

- **Match and pre-balance cells** to within ~0.05 V before welding. In parallel a
  mismatched cell is charged by its neighbours through the nickel — spot-welding makes that
  uncontrolled current path permanent.
- **Fuse each cell** to the bus with a narrowed link, so one internal short does not have
  the others dumping into it.
- **Capacity-test salvaged cells.** A parallel pack is only as good as its worst member.

Deep sleep is still excluded. A flood-warning node asleep during the rise is not a
flood-warning node.

Tracked as open question #11.
