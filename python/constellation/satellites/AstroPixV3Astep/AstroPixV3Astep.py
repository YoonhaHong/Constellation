"""
SPDX-FileCopyrightText: 2026 DESY and the Constellation authors
SPDX-License-Identifier: EUPL-1.2
"""

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from importlib.resources import as_file, files
from pathlib import Path

from constellation.core.configuration import Configuration
from constellation.core.satellite import Satellite

from .monitoring import HITMAP_METRIC, READOUT_BYTES, LiveHitMonitor

HV_UP = (0.5, 1.0, 1.5, 1.9, 2.05)
HV_DOWN = (1.9, 1.5, 1.0, 0.5, 0.0)


class AstroPixV3Astep(Satellite):
    """Operate an AstroPix v3 detector with A-STEP CMOD UART firmware."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._hardware_lock = threading.Lock()
        self._exiting = threading.Event()
        self._bias_needs_off = False
        self._bias_at_target = False
        self._injection_needs_off = False
        self.register_metric("ASTROPIX_BYTES", "B", "Raw bytes received in the current run.")
        self.register_metric("ASTROPIX_HITS", "hits", "Valid row and column hits in the current run.")
        self.register_metric("ASTROPIX_HIT_RATE", "hits/s", "Valid row and column hits per second.")
        self.register_metric("ASTROPIX_FPGA_TS", "ticks", "Raw FPGA timestamp of the latest valid hit.")
        self.register_metric(HITMAP_METRIC, "", "Per-chip row, column and matched pixel counts for the current run.")

    def do_initializing(self, config: Configuration) -> str:
        try:
            from drivers.astropix.decode import Decode
        except ImportError as exc:
            raise RuntimeError("Install the astep-cmod driver package into the Satellite's Python environment") from exc

        with self._hardware_lock:
            asyncio.run(self._shutdown())

        astep = config.get_section("astep")
        readout = config.get_section("readout")
        serial_port = astep.get_str("serial_port")
        yaml_names = readout.get_array("yaml", element_type=str)
        chip_counts = readout.get_array("chips_per_row", element_type=int)
        output = Path(readout.get_str("output_dir", "data")).expanduser().resolve()

        if not 1 <= len(yaml_names) <= 3 or len(yaml_names) != len(chip_counts):
            raise ValueError("Provide one YAML name and chip count for each of one to three lanes")

        presets = files("astep_configs")
        board = self._new_board(serial_port)
        configurations = []
        geometry = []
        for lane, (name, count) in enumerate(zip(yaml_names, chip_counts, strict=True)):
            if not 1 <= count <= 32:
                raise ValueError("Each lane must have between 1 and 32 chips")
            path = Path(name).expanduser()
            # A basename selects a packaged preset. An absolute path selects a custom file.
            if path.is_absolute():
                source = path
            elif path.name == name:
                source = presets.joinpath(f"{name}.yml")
            else:
                raise ValueError(f"Use a packaged YAML basename or an absolute file path, got {name!r}")
            if not source.is_file():
                raise FileNotFoundError(str(source))
            with as_file(source) as config_file:
                board.setupASIC(version=3, lane=lane, chipsPerLane=count, configFile=str(config_file))
            configurations.append((source, count))
            geometry.append((count, board.asics[lane].num_rows, board.asics[lane].num_cols))

        pixels = config.get_section("pixels", {})
        if set(pixels.get_keys()) - {"enable_pixel", "disable_pixel"}:
            raise ValueError("pixels accepts enable_pixel and disable_pixel")
        selections = {
            action: pixels.get_array(f"{action}_pixel", [], element_type=str)
            for action in ("enable", "disable")
        }
        if selections["enable"] == selections["disable"] == ["all"]:
            raise ValueError("Only one pixel setting can be all")

        self._pixel_operations: list[tuple[str, int, range, range, range]] = []
        for action, addresses in selections.items():
            if addresses == ["all"]:
                for layer, (count, rows, columns) in enumerate(geometry):
                    self._pixel_operations.append((action, layer, range(count), range(columns), range(rows)))
        for action, addresses in selections.items():
            if addresses == ["all"]:
                continue
            for address in addresses:
                try:
                    layer_id, chip, col, row = (int(value) for value in address.split(","))
                except ValueError as exc:
                    raise ValueError(f"pixels.{action}_pixel expects layer, chip, col, row, got {address!r}") from exc
                if not 1 <= layer_id <= len(geometry):
                    raise ValueError(f"pixels.{action}_pixel layer out of range in {address!r}")
                layer = layer_id - 1
                count, rows, columns = geometry[layer]
                if not (0 <= chip < count and 0 <= col < columns and 0 <= row < rows):
                    raise ValueError(f"pixels.{action}_pixel chip, col or row out of range in {address!r}")
                self._pixel_operations.append((action, layer, range(chip, chip + 1), range(col, col + 1),
                                               range(row, row + 1)))

        injection = config.get_section("injection", {})
        self._injection_pixel = None
        if injection.get_bool("enabled", False):
            lane = injection.get_int("lane", min_val=0, max_val=len(chip_counts) - 1)
            asic = board.asics[lane]
            chip = injection.get_int("chip", min_val=0, max_val=chip_counts[lane] - 1)
            row = injection.get_int("row", min_val=0, max_val=asic.num_rows - 1)
            column = injection.get_int("column", min_val=0, max_val=asic.num_cols - 1)
            self._injection_pixel = (lane, chip, row, column)
            self._injection_mv = (
                injection.get_int("voltage_mv", min_val=0, max_val=1800) if injection.has("voltage_mv") else None
            )
            self._injection_pattern = {
                "period": injection.get_int("period", 100, min_val=1, max_val=255),
                "clkdiv": injection.get_int("clock_divider", 300, min_val=1, max_val=65535),
                "initdelay": injection.get_int("initial_delay", 100, min_val=0, max_val=65535),
                "cycle": injection.get_int("cycle", 0, min_val=0, max_val=65535),
                "ppset": injection.get_int("pulses_per_set", 1, min_val=1, max_val=255),
            }
            self._configure_injection_pixel(board)
        self._configure_pixels(board)
        for lane, (count, _, _) in enumerate(geometry):
            for chip in range(count):
                board.asics[lane].getConfigBits(targetChip=chip)

        self._readout_size = readout.get_int("bytes_per_read", 0, min_val=0, max_val=4098)
        self._autoread = readout.get_bool("autoread", True)
        output.mkdir(parents=True, exist_ok=True)
        self._serial_port = serial_port
        self._output = output
        self._configurations = configurations
        self._geometry = geometry
        matching = config.get_section("matching", {})
        self._timestamp_diff = matching.get_num("timestamp_diff", 2, min_val=0, max_val=256)
        self._tot_diff_pct = matching.get_num("tot_diff_pct", 10, min_val=0, max_val=100)
        self._decoder = Decode()
        return f"A-STEP ready for {sum(chip_counts)} AstroPix chips"

    @staticmethod
    def _new_board(serial_port: str):
        # Load the CMOD register map explicitly so other installed FSPs do not affect this detector.
        from drivers.cmod import CMODBoard
        from fsp.astep24_3l_top import load_rfg

        board = CMODBoard(load_rfg()).selectUARTIO(serial_port)
        board.rfg.io.strict = True
        return board

    def do_launching(self) -> str:
        with self._hardware_lock:
            asyncio.run(self._launch())
        return "Bias ramped up and FPGA and ASICs configured"

    async def _launch(self) -> None:
        await self._shutdown()
        if self._exiting.is_set():
            raise RuntimeError("Satellite is shutting down")

        board = self._new_board(self._serial_port)
        try:
            await board.open()
            try:
                self._bias_needs_off = True
                self._bias_at_target = await self._ramp(board, HV_UP, self._exiting.is_set)
                if self._exiting.is_set():
                    raise RuntimeError("Satellite is shutting down")
                try:
                    await self._configure_board(board)
                except Exception:
                    board.rfg.resetCommands()
                    await board.disableLayersReadout(flush=True)
                    raise
            finally:
                await board.close()
        except Exception:
            await self._shutdown()
            raise

    def do_starting(self, run_identifier: str) -> str:
        try:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_identifier):
                raise ValueError("Run ID must begin with a letter or digit and use only ASCII letters, digits, _, . or -")
            run_directory = self._output / run_identifier
            run_directory.mkdir()
            self._prefix = run_directory / run_identifier
            self._live_run_id = run_identifier
        except Exception:
            self.do_landing()
            raise
        return f"Reserved output directory {run_directory}"

    def _stopping(self) -> bool:
        return self._exiting.is_set() or self.stop_requested()

    def do_run(self) -> str:
        handler = None
        try:
            handler = logging.FileHandler(self._prefix.with_name(f"{self._prefix.name}_run.log"))
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            self.log_satellite.addHandler(handler)
            with self._hardware_lock:
                asyncio.run(self._acquire(self._stopping))
            self._write_csv()
        except Exception:
            self.log_satellite.exception("AstroPix run failed")
            self.do_landing()
            raise
        finally:
            if handler is not None:
                self.log_satellite.removeHandler(handler)
                handler.close()
        return f"Acquisition finished with output prefix {self._prefix}"

    @staticmethod
    async def _set_bias(board, voltage: float) -> None:
        # The original CMOD script sends each DAC byte least-significant bit first.
        word = 0x3000 if voltage == 0 else int(voltage / 3.3 * 4096 - 1)
        command = bytearray(int(f"{byte:08b}"[::-1], 2) for byte in word.to_bytes(2, "big"))
        await board.houseKeeping.selectSPI(adc=False, dac=True)
        await board.houseKeeping.writeADCDACBytes(command)

    async def _ramp(self, board, voltages: tuple[float, ...], stopping: Callable[[], bool]) -> bool:
        for voltage in voltages:
            if stopping():
                return False
            self.log_satellite.info("Setting A-STEP bias DAC to %.2f V", voltage)
            await self._set_bias(board, voltage)
            await asyncio.sleep(1)
        return True

    async def _send_power_down(self, voltages: tuple[float, ...]) -> None:
        board = self._new_board(self._serial_port)
        await board.open()
        try:
            if voltages:
                await self._ramp(board, voltages, lambda: False)
            else:
                await self._set_bias(board, 0)
            self._bias_needs_off = False
        finally:
            await board.close()

    async def _power_down(self) -> None:
        if self._bias_needs_off:
            voltages = HV_DOWN if self._bias_at_target else ()
            self._bias_at_target = False
            try:
                await self._send_power_down(voltages)
            except Exception:
                self.log_satellite.exception("A-STEP bias shutdown failed, trying direct DAC Hi-Z")
                await self._send_power_down(())
                raise

    async def _shutdown(self) -> None:
        try:
            if self._injection_needs_off:
                board = self._new_board(self._serial_port)
                await board.open()
                try:
                    await self._stop_injection(board)
                finally:
                    await board.close()
        finally:
            await self._power_down()

    def _configure_pixels(self, board) -> None:
        for action, layer, chips, columns, rows in self._pixel_operations:
            asic = board.asics[layer]
            set_pixel = asic.enable_pixel if action == "enable" else asic.disable_pixel
            for chip in chips:
                for col in columns:
                    for row in rows:
                        set_pixel(chip, col, row)

    def _configure_injection_pixel(self, board) -> None:
        if self._injection_pixel is None:
            return
        lane, chip, row, column = self._injection_pixel
        asic = board.asics[lane]
        asic.enable_inj_col(chip, column)
        asic.enable_inj_row(chip, row)
        asic.enable_pixel(chip, column, row)
        if self._injection_mv is not None:
            vinj = asic.asic_config[f"config_{chip}"]["vdacs"]["vinj"]
            vinj[1] = min((1 << vinj[0]) - 1, int(self._injection_mv * (1 << vinj[0]) / 1800))

    async def _start_injection(self, board) -> None:
        injector = board.getInjector()
        injector.setPattern(**self._injection_pattern)
        self._injection_needs_off = True
        await board.ioSetInjectionToChip(enable=True, flush=True)
        await injector.start()
        self.log_satellite.info("Injection started for lane, chip, row, column %s", self._injection_pixel)

    async def _stop_injection(self, board) -> None:
        try:
            await board.getInjector().stop()
        finally:
            board.rfg.resetCommands()
            await board.ioSetInjectionToChip(enable=False, flush=True)
        self._injection_needs_off = False

    async def _configure_board(self, board) -> None:
        firmware_id = await board.readFirmwareID()
        self.log_satellite.info("Opened A-STEP FPGA, firmware ID %s", firmware_id)
        await board.setExternalClock(enable=False, ext_clock_is_differential=False, waitForClockChange=True)
        await board.enableSensorClocks(flush=True)
        await board.layersConfigFPGATimestampFrequency(targetFrequencyHz=40_000_000, flush=True)
        await board.layersConfigFPGATimestamp(enable=True, forced_value=False, use_divider=True, use_tlu=False, flush=True)
        await board.ioSetAstropixTSToFPGATS(True)
        self._injection_needs_off = True
        await self._stop_injection(board)
        await board.configureLayerSPIDivider(10, flush=True)
        await board.rfg.write_layers_cfg_nodata_continue(value=8, flush=True)

        for lane, (source, count) in enumerate(self._configurations):
            with as_file(source) as config_file:
                board.setupASIC(version=3, lane=lane, chipsPerLane=count, configFile=str(config_file))
        self._configure_injection_pixel(board)
        self._configure_pixels(board)
        for lane in range(3):
            await board.zeroLayerWrongLength(lane, flush=True)

        await board.disableLayersReadout(flush=True)
        await board.resetLayersFull()
        await board.layersSelectSPI(flush=True)
        for lane in range(len(self._configurations)):
            await board.writeRoutingFrame(lane=lane, firstChipID=0)
        await board.layersDeselectSPI(flush=True)

        for chip in range(max(count for _, count in self._configurations)):
            await board.layersSelectSPI(flush=True)
            for lane, (_, count) in enumerate(self._configurations):
                if chip < count:
                    await board.writeSPIAsicConfig(lane=lane, targetChip=chip)
            await board.layersDeselectSPI(flush=True)

    @staticmethod
    async def _flush_readout(board, lanes: range) -> None:
        await board.holdLayers(hold=False, flush=True)
        for lane in lanes:
            for _ in range(20):
                if await board.getLayerStatus(lane) & 1:
                    break
                await board.layersSelectSPI(flush=True)
                await board.writeSPIBytesToLane(lane=lane, bytes=[0] * 128)
                await board.layersDeselectSPI(flush=True)
        await board.holdLayers(hold=True, flush=True)
        size = await board.readoutGetBufferSize()
        if size:
            await board.readoutReadBytes(min(size, 4098))
        for lane in lanes:
            await board.resetLayerStatCounters(lane)

    async def _acquire(self, stopping: Callable[[], bool]) -> None:
        if stopping():
            return
        board = self._new_board(self._serial_port)
        await board.open()
        try:
            lanes = range(len(self._configurations))
            monitor = LiveHitMonitor(self._geometry, self._timestamp_diff, self._tot_diff_pct)
            await self._flush_readout(board, lanes)
            if stopping():
                return
            with self._prefix.with_name(f"{self._prefix.name}.bin").open("xb") as raw:
                await board.enableLayersReadout(lanes, autoread=self._autoread, flush=True)
                self.log_satellite.info("AstroPix readout enabled on %d SPI lanes", len(lanes))
                if self._injection_pixel is not None and not stopping():
                    await self._start_injection(board)
                last_update = time.monotonic()
                last_hits = 0
                try:
                    self._publish_live(monitor, 0.0)
                    while not stopping():
                        if not self._autoread:
                            for lane in lanes:
                                await board.writeSPIBytesToLane(lane=lane, bytes=bytearray(255))
                        size = await board.readoutGetBufferSize()
                        count = min(size, self._readout_size or 4098)
                        if count:
                            chunk = await board.readoutReadBytes(count)
                            raw.write(chunk)
                            monitor.feed(chunk)
                        now = time.monotonic()
                        if now - last_update >= 1:
                            rate = (monitor.hits - last_hits) / (now - last_update)
                            self._publish_live(monitor, rate)
                            last_update, last_hits = now, monitor.hits
                finally:
                    monitor.finish_readout()
                    self._publish_live(monitor, 0.0)
        finally:
            try:
                board.rfg.resetCommands()
                if self._injection_needs_off:
                    await self._stop_injection(board)
            finally:
                try:
                    board.rfg.resetCommands()
                    await board.disableLayersReadout(flush=True)
                finally:
                    await board.close()

    def _publish_live(self, monitor: LiveHitMonitor, rate: float) -> None:
        self.stat("ASTROPIX_BYTES", monitor.bytes_received)
        self.stat("ASTROPIX_HITS", monitor.hits)
        self.stat("ASTROPIX_HIT_RATE", round(rate, 1))
        if monitor.fpga_ts is not None:
            self.stat("ASTROPIX_FPGA_TS", monitor.fpga_ts)
        try:
            if self.should_stat(HITMAP_METRIC):
                snapshot = {
                    "run_id": self._live_run_id,
                    "bytes": monitor.bytes_received,
                    "hits": monitor.hits,
                    "hit_rate": round(rate, 1),
                    "chips": {f"{layer}:{chip}": hits.snapshot() for (layer, chip), hits in monitor.chips.items()},
                }
                self.stat(HITMAP_METRIC, json.dumps(snapshot, separators=(",", ":")))
        finally:
            for hits in monitor.chips.values():
                hits.tot_samples.clear()

    def _write_csv(self) -> None:
        binary = self._prefix.with_name(f"{self._prefix.name}.bin")
        if not binary.exists():
            return
        csv = self._prefix.with_name(f"{self._prefix.name}.csv")
        pending = b""
        rows = 0
        # Keep a partial hit for the next read so a CSV row can span a chunk boundary.
        with binary.open("rb") as raw:
            for index, chunk in enumerate(iter(lambda: raw.read(READOUT_BYTES), b"")):
                data = pending + chunk
                offset = 0
                while offset < len(data):
                    length = data[offset]
                    end = offset + (length + 1 if length <= 16 else 1)
                    if end > len(data):
                        break
                    offset = end
                pending = data[offset:]
                decoded = self._decoder.decode_readout(self.log_satellite, data[:offset], i=index, printer=False)
                if not decoded.empty:
                    decoded.index += rows
                    decoded.to_csv(csv, mode="a", header=rows == 0)
                    rows += len(decoded)
        if pending:
            self.log_satellite.warning("Discarded %d bytes from an incomplete final hit", len(pending))
        self.log_satellite.info("Decoded %d hits into CSV", rows)

    def do_landing(self) -> str:
        with self._hardware_lock:
            asyncio.run(self._shutdown())
        return "AstroPix landed"

    def fail_gracefully(self) -> str:
        return self.do_landing()

    def reentry(self) -> None:
        self._exiting.set()
        try:
            self.do_landing()
        finally:
            super().reentry()
