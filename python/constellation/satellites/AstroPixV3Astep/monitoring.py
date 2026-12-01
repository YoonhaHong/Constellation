"""
SPDX-FileCopyrightText: 2026 DESY and the Constellation authors
SPDX-License-Identifier: EUPL-1.2
"""

from collections import Counter

HITMAP_METRIC = "ASTROPIX_HITMAP"
FRAME_BYTES = 11
READOUT_BYTES = 4096
TOT_BINS = 84
TOT_MAX_US = 21
PAIR_SUM_TICKS_PER_US = 400  # 5 ns per ToT tick, divided by two for the mean


class ChipHits:
    def __init__(self, rows: int, columns: int, timestamp_diff: float, tot_diff_pct: float):
        self.rows = [0] * rows
        self.columns = [0] * columns
        self.pixels: Counter[tuple[int, int]] = Counter()
        self.tot_samples: list[float] = []
        self._readout: tuple[list[tuple[int, int, int]], list[tuple[int, int, int]]] = ([], [])
        self._timestamp_diff = timestamp_diff
        self._tot_diff_pct = tot_diff_pct
        self.fpga_ts: int | None = None

    def add(self, axis: int, location: int, timestamp: int, tot: int, fpga_ts: int) -> None:
        (self.columns if axis else self.rows)[location] += 1
        self.fpga_ts = fpga_ts
        if tot and location < 35 and (not axis or location >= 3):
            self._readout[axis].append((location, timestamp, tot))

    def _match_readout(self, pixels: Counter, samples: list[float]) -> None:
        rows = self._readout[0].copy()
        for column, column_ts, column_tot in self._readout[1]:
            for index, (row, row_ts, row_tot) in enumerate(rows):
                if (
                    abs(column_ts - row_ts) < self._timestamp_diff
                    and abs(column_tot - row_tot) * 100 < column_tot * self._tot_diff_pct
                ):
                    pixels[row, column] += 1
                    samples.append((column_tot + row_tot) / PAIR_SUM_TICKS_PER_US)
                    del rows[index]
                    break

    def finish_readout(self) -> None:
        self._match_readout(self.pixels, self.tot_samples)
        for hits in self._readout:
            hits.clear()

    def snapshot(self) -> dict:
        # Preview the current readout without committing pairs before all its rows arrive.
        pixels = self.pixels.copy()
        preview: list[float] = []
        self._match_readout(pixels, preview)
        return {
            "rows": self.rows,
            "columns": self.columns,
            "pixels": [[row, column, count] for (row, column), count in pixels.items()],
            "tot_samples": self.tot_samples,
            "tot_preview": preview,
            "fpga_ts": self.fpga_ts,
        }


class LiveHitMonitor:
    """Decode A-STEP hits and match columns to rows within each BIN readout block."""

    def __init__(self, geometry: list[tuple[int, int, int]], timestamp_diff: float = 2, tot_diff_pct: float = 10):
        self.chips = {
            (layer, chip): ChipHits(rows, columns, timestamp_diff, tot_diff_pct)
            for layer, (count, rows, columns) in enumerate(geometry, start=1)
            for chip in range(count)
        }
        self._pending = b""
        self.bytes_received = 0
        self.hits = 0
        self.fpga_ts: int | None = None

    def feed(self, chunk: bytes) -> None:
        offset = 0
        while offset < len(chunk):
            count = min(len(chunk) - offset, READOUT_BYTES - self.bytes_received % READOUT_BYTES)
            self._decode(chunk[offset:offset + count])
            self.bytes_received += count
            offset += count
            if self.bytes_received % READOUT_BYTES == 0:
                self.finish_readout()

    def finish_readout(self) -> None:
        for chip in self.chips.values():
            chip.finish_readout()

    def _decode(self, chunk: bytes) -> None:
        data = self._pending + chunk
        offset = 0
        while offset < len(data):
            length = data[offset]
            if length > 16:
                offset += 1
                continue
            end = offset + length + 1
            if end > len(data):
                break
            if length == FRAME_BYTES - 1 and (data[offset + 2] & 7) == 4:
                self._hit(data[offset + 1:end])
            offset = end
        self._pending = data[offset:]

    def _hit(self, hit: bytes) -> None:
        chip = self.chips.get((hit[0], hit[1] >> 3))
        if chip is None:
            return
        axis = hit[2] >> 7
        location = hit[2] & 63
        if location >= len(chip.columns if axis else chip.rows):
            return
        timestamp = hit[3]
        tot = ((hit[4] & 15) << 8) | hit[5]
        fpga_ts = int.from_bytes(hit[6:10], "big")
        chip.add(axis, location, timestamp, tot, fpga_ts)
        self.hits += 1
        self.fpga_ts = fpga_ts
