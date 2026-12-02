---
# SPDX-FileCopyrightText: 2026 DESY and the Constellation authors
# SPDX-License-Identifier: CC-BY-4.0 OR EUPL-1.2
title: "NKFADC500"
description: "Reads NKFADC500 waveforms over USB and controls the miniTCB V2 over TCP"
category: "Data Sources"
---

## Building

Install the Notice Korea C SDK and the libusb development package. The SDK directory must contain
`include/NoticeMINITCB_V2.h`, `include/NoticeNKFADC500.h`, `include/usb3com.h`, and the
`NoticeMINITCB_V2`, `usb3com`, and `nkusb` libraries under `lib/`. The Notice ROOT wrappers
forward to these C libraries. The satellite can link to the C libraries directly.

```sh
meson setup --reconfigure build -Dsatellite_nkfadc500=true -Dnkfadc500_sdk=/absolute/path/to/notice
meson compile -C build NKFADC500 SatelliteNKFADC500
```

For a fresh build directory, omit `--reconfigure`. Use SDK libraries built for the DAQ host OS
and architecture. For a Linux SDK distributed as shared libraries, add its `lib/` directory to
`LD_LIBRARY_PATH` on the satellite host if those libraries are outside the loader's search path.

## Operating

`beam_test.toml` contains the settings from the single-module beam test and a compatible
EudaqNativeWriter receiver. Start the receiver and the NKFADC500 satellite in the same group.
The satellite host needs USB access to each digitizer and TCP access to port 5000 on the miniTCB.

```sh
SatelliteEudaqNativeWriter -g beamtest -n Raw
SatelliteNKFADC500 -g beamtest -n BeamTest
```

Load the TOML in MissionControl, initialize, launch, and start a run. Use a numeric identifier
or a numeric suffix such as `beam_42`. The trailing number is written to the miniTCB's 16-bit
run-number register. The full run identifier appears in Constellation metadata.

INITIALIZE reads and validates the configuration. LAUNCH checks the configured module IDs against
the linked slots, applies the hardware settings, and performs pedestal measurement and DRAM alignment.
The digitizers are armed at start. The miniTCB starts sending triggers after the begin-of-run
record is sent. The controller ends acquisition with STOP. The satellite stops the triggers and drains available USB buffers
before closing the devices. If draining times out, the run is marked tainted and the satellite
requires LAND followed by LAUNCH before another run.

Each data record carries a single block of raw USB bytes with tags `module_id` and
`buffer_count_kib`. A block can contain several hardware events or a fragment of one. To
recover a module's legacy raw byte stream, concatenate its blocks in record order after
extracting them from the receiver's file. The receiver's EUDAQ2 file includes its own record
headers. The legacy `nkfadc500_decode` expects the extracted per-module stream.

## Configuration

The `minitcb` section accepts `ip_address` (default `192.168.0.2`), `coincidence_width_ns`
(`32`), `multiplicity_threshold` (`1`), `trigger_prescale` (`1`), and
`pedestal_interval_ms` (`1`). Trigger flags are `self_trigger` and `external_trigger`
(both `true`), plus `pedestal_trigger` and `software_trigger` (both `false`).

Each section under `modules` needs a unique USB and miniTCB module `id`. The optional module
parameters are `recording_length` (default `4`, in units of 128 ns), `trigger_lut` (`0x8888`),
and `local_trigger` (`true`). Configure one section for each linked module, up to four.
Use the `channels.channel_1` through `channels.channel_4` sections for channel overrides.

| Channel parameter | Default |
|-------------------|---------|
| `adc_mode` | `1` (filtered) |
| `coincidence_width_ns` | `32` |
| `adc_offset` | `500` |
| `delay_ns` | `0` |
| `deadtime_ns` | `20` |
| `pulse_count_interval_ns` | `32` |
| `pulse_count_threshold` | `1` |
| `positive_polarity` | `false` |
| `peak_sum_width_ns` | `2` |
| `pulse_width_threshold_ns` | `2` |
| `threshold` | `100` ADC counts |
| `trigger_mode` | `1` (pulse count) |

The `readout` section controls `poll_interval_ms` (default `1`),
`max_read_kib` (`256`), `drain_timeout_ms` (`1000`), and `monitor_port` (`0`).
A drain timeout of `0`
skips the final drain. The transmitter queue defaults to 128 records and can be set in
`_data.queue_size`. Load hardware configuration changes with INITIALIZE and apply them with LAUNCH.

## Waveform overlap monitor

Rebuild `SatelliteNKFADC500` and install the Python Constellation package from the repository root
with `python -m pip install .`. Set `monitor_port = 5556` in the satellite's `readout` section, as
in `beam_test.toml`. The satellite opens the feed on loopback at LAUNCH. A port of `0` disables
the feed.

Load PyROOT into the same Python environment. Run the standalone command on the readout host
from a graphical session or over X11 forwarding. Open it before START so it receives the
beginning-of-run message.

```sh
NKFADC500Monitor
```

The ROOT window displays the four channels of each module as live logarithmic density plots.
The monitor joins event fragments and accumulates ADC counts from the start of each run.
The display updates every five seconds by default (`--update-interval`) and refreshes when
the end-of-run message arrives after STOP drains the data. For a different port, pass
`--endpoint tcp://127.0.0.1:<port>`. The plot uses 2 ns samples, grouping adjacent samples
into at most 512 time bins for long recordings.

The feed is separate from CDTP and can run alongside the raw writer. If the viewer falls
behind and detects a gap, it keeps the counts accumulated so far and resumes on the next run.
