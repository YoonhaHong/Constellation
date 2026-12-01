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
AstroPixHitmap -g astropix --satellite AstroPixV3Astep.Nine --lane 1 --chip 0
```

For a source checkout, run the Python module
`constellation.satellites.AstroPixV3Astep.view_hitmap` with the same arguments.
Use a terminal tall enough to display all 35 rows. The viewer uses one-based
FPGA lane IDs, so YAML lane index 0 appears as lane 1. Chip IDs are zero-based.

The viewer shows the latest valid FPGA timestamp of the selected chip, row and
column hit counts, and the cumulative map of matched pixels. Counts reset for
each run. It updates about once per second during RUN and retains the last
snapshot at stop. With no new valid hit, the raw FPGA timestamp stays at the
last observed value and can wrap at 32 bits.

Each A-STEP packet contains a row or a column. The live 2D map pairs hits on the
same ASIC, once per pair, using the defaults from the offline summary (ASIC
timestamp difference less than 2 and ToT difference below 10% of column ToT).
The online pairing searches a bounded recent window, so the 2D map is an
estimate. The row and column totals show the individual accepted packets.

The standard Constellation Monitor can also display the scalar CMDP metrics:

```sh
Monitor -g astropix --metrics ASTROPIX_BYTES ASTROPIX_HITS ASTROPIX_HIT_RATE ASTROPIX_FPGA_TS
```
