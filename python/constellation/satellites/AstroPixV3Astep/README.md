# AstroPixV3Astep

AstroPixV3Astep operates an AstroPix v3 detector with A-STEP CMOD UART firmware.
The Satellite controls bias, configures the FPGA and ASICs, and reads out data
using the installed A-STEP driver package.

## Installation

Install both Python packages into the same environment:

```sh
cd /home/kobic1/constellation
source .venv/bin/activate
python -m pip install /home/kobic1/astep-fw
python -m pip install meson-python meson ninja
python -m pip install --no-build-isolation --editable '.[cli]'
```

The A-STEP checkout is used to build the driver package. The installed package
provides the CMOD driver, register map and YAML presets.

## Running

```sh
SatelliteAstroPixV3Astep -g astropix -n Nine
```

Load [example.toml](example.toml) into a Controller or MissionControl in group
`astropix`. The example selects the installed nine-chip Module 7 preset for a
single SPI lane. Confirm the serial device and detector settings for the board.
For multiple lanes, list each YAML preset basename or absolute custom YAML
path in lane order with the corresponding chip count.

| Command | Action |
| --- | --- |
| `initialize` | Validate the readout configuration and load the ASIC settings for verification. |
| `launch` | Ramp up bias, configure the FPGA and ASICs, and enter ORBIT ready for acquisition. |
| `start` | Flush stale data, enable readout, and start injection if configured. |
| `stop` | Stop injection and readout and finalize the CSV. The bias and ASIC configuration stay active in ORBIT for subsequent runs. |
| `land` | Ramp bias down and return to INIT. |

An interruption or acquisition failure also triggers bias cleanup. A partial
ramp-up uses the direct DAC Hi-Z command. If the ramp-down fails, the Satellite
tries direct Hi-Z and reports the failure. These are DAC commands. The Satellite
cannot confirm the physical detector voltage.

Use a unique run ID for each run. The Satellite stores `<run_id>.bin`,
`<run_id>.csv` when there are decoded hits, and `<run_id>_run.log` in
`<output_dir>/<run_id>/`. Relative output directories resolve from the
Satellite process's working directory. Set an absolute `output_dir` if it will
start from different directories.

## Pixel selection

Use `enable_pixel` and `disable_pixel` under
`[AstroPixV3Astep.Nine.pixels]`. Each key accepts `"all"`, one address such
as `"1, 0, 7, 7"`, or a list of addresses. Addresses are in layer, chip,
column, row order. Layer starts at 1, while the other indices start at 0.

An `"all"` setting is applied before the individual addresses. If both
lists contain the same pixel, disable takes precedence. Explicit pixel
settings also override the injection pixel's comparator setting.
See [example.toml](example.toml) for both patterns.

## On-chip injection

Enable the `injection` section in [example.toml](example.toml) and set the target
pixel. `lane`, `chip`, `row`, and `column` are zero-based. The ASIC pixel and
optional `voltage_mv` override are written during `launch`. If `voltage_mv`
is omitted, the YAML value is used. The firmware pattern generator starts during
RUN and is stopped and disconnected from the chip when a run stops. Injection
data uses the same BIN and CSV output as normal acquisitions.

## Live monitoring

Open a second terminal in the same Constellation group:

```sh
# ROOT GUI showing hitmaps and ToT for chips 0 through 8
AstroPixHitmap -g astropix --satellite AstroPixV3Astep.Nine --lane 1 --log-z --log-y

# Terminal viewer showing a single ASIC
AstroPixHitmapCLI -g astropix --satellite AstroPixV3Astep.Nine --lane 1 --chip 0
```

The GUI requires PyROOT and a graphical session. From the source checkout,
run the GUI module `constellation.satellites.AstroPixV3Astep.view_hitmap_root`
or the CLI module `constellation.satellites.AstroPixV3Astep.view_hitmap` with
the same arguments. Both viewers use one-based FPGA layer IDs, so YAML lane
index 0 appears as layer 1. Chip IDs are zero-based.

The nine hitmaps fill the top row and show each chip's matched hit count.
Each chip's ToT spectrum sits directly below its map and scales independently
so weaker spectra remain visible. The pads share borders. The histogram axes retain compact
margins for labels and the shared color scale. The spectra have 84 bins over
0–21 µs and count the mean ToT of each matched pair. Use `--log-z` for a
logarithmic hitmap color scale and `--log-y` for a logarithmic ToT count axis.
Both scales are linear by default. The Satellite sends matched pairs' mean
ToT values in µs, and ROOT fills its 84-bin spectrum as batches arrive. Keep
the viewer open from the start of the run to collect the whole spectrum.
The active readout's preview is replaced on every update until it is committed.
The cumulative hitmap can still be viewed when joining a run late. If a panel
shows `ToT data unavailable`, restart the Satellite with the matching viewer
version after landing.

Matching follows the offline nine-chip summary within each 4096-byte readout
block used by BIN-to-CSV conversion. Split packets remain intact. For each column
hit in stream order, the first still-unmatched row of the same layer and chip
is used if the ASIC timestamp difference is strictly below `timestamp_diff`
(default 2) and the relative ToT difference is strictly below `tot_diff_pct`
(default 10%, relative to column ToT). Zero-ToT hits and columns 0–2
are skipped for matching. The partially filled block is previewed during RUN
and finalized at stop. Row and column totals in the CLI still count the
individual decoded packets.

The standard Constellation Monitor can also display the scalar CMDP metrics:

```sh
Monitor -g astropix --metrics ASTROPIX_BYTES ASTROPIX_HITS ASTROPIX_HIT_RATE ASTROPIX_FPGA_TS
```
