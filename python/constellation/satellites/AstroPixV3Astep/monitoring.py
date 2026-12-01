"""
SPDX-FileCopyrightText: 2026 DESY and the Constellation authors
SPDX-License-Identifier: EUPL-1.2
"""

from collections import Counter, deque

HITMAP_METRIC = "ASTROPIX_HITMAP"
FRAME_BYTES = 11
PAIR_WINDOW_BYTES = 4096
MAX_PENDING_PER_AXIS = 32


class ChipHits:
    def __init__(self, rows: int, columns: int):
        self.rows = [0] * rows
        self.columns = [0] * columns
        self.pixels: Counter[tuple[int, int]] = Counter()
        self.pending = (deque(maxlen=MAX_PENDING_PER_AXIS), deque(maxlen=MAX_PENDING_PER_AXIS))
        self.fpga_ts: int | None = None

    def add(self, position: int, axis: int, location: int, timestamp: int, tot: int, fpga_ts: int) -> None:
        (self.columns if axis else self.rows)[location] += 1
        self.fpga_ts = fpga_ts
        if tot == 0:
            return

        opposite = self.pending[1 - axis]
        while opposite and position - opposite[0][0] > PAIR_WINDOW_BYTES:
            opposite.popleft()
        for index, (_, other_location, other_ts, other_tot) in enumerate(opposite):
            column_tot = tot if axis else other_tot
            if abs(timestamp - other_ts) < 2 and abs(tot - other_tot) * 100 < column_tot * 10:
                row, column = (other_location, location) if axis else (location, other_location)
                self.pixels[row, column] += 1
                del opposite[index]
                return
        self.pending[axis].append((position, location, timestamp, tot))

    def snapshot(self) -> dict:
        return {
            "rows": self.rows,
            "columns": self.columns,
            "pixels": [[row, column, count] for (row, column), count in self.pixels.items()],
            "fpga_ts": self.fpga_ts,
        }


class LiveHitMonitor:
    """Decode A-STEP v3 hit packets incrementally while preserving split frames."""

    def __init__(self, geometry: list[tuple[int, int, int]]):
        self.chips = {
            (layer, chip): ChipHits(rows, columns)
            for layer, (count, rows, columns) in enumerate(geometry, start=1)
            for chip in range(count)
        }
        self._pending = b""
        self.bytes_received = 0
        self.hits = 0
        self.fpga_ts: int | None = None

    def feed(self, chunk: bytes) -> None:
        start = self.bytes_received - len(self._pending)
        self.bytes_received += len(chunk)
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
                self._hit(start + offset, data[offset + 1:end])
            offset = end
        self._pending = data[offset:]

    def _hit(self, position: int, hit: bytes) -> None:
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
        chip.add(position, axis, location, timestamp, tot, fpga_ts)
        self.hits += 1
        self.fpga_ts = fpga_ts
