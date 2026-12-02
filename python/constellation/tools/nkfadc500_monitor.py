"""
SPDX-FileCopyrightText: 2026 DESY and the Constellation authors
SPDX-License-Identifier: EUPL-1.2
"""

import argparse
import logging
import time

import numpy as np
import zmq

from constellation.core import __version__

LOG = logging.getLogger(__name__)

CHANNELS = 4
HEADER_BYTES = 32
ADC_VALUES = 4096
MAX_SAMPLES = 256 * 64
MAX_TIME_BINS = 512


class WaveformDensity:
    """Decode one module's interleaved stream and accumulate its waveform density."""

    def __init__(self) -> None:
        self.pending = b""
        self.counts: np.ndarray | None = None
        self.events = 0
        self.samples = 0

    def append(self, block: bytes) -> None:
        data = self.pending + block
        if len(data) < HEADER_BYTES * CHANNELS:
            self.pending = data
            return

        channel_sizes = [int.from_bytes(data[ch:16:CHANNELS], "little") for ch in range(CHANNELS)]
        channel_size = channel_sizes[0]
        payload_bytes = channel_size - HEADER_BYTES
        if (
            any(size != channel_size for size in channel_sizes)
            or not 0 < payload_bytes <= MAX_SAMPLES * 2
            or payload_bytes % 8
        ):
            raise ValueError(f"invalid channel frame sizes {channel_sizes}")

        samples = payload_bytes // 2
        if self.samples and self.samples != samples:
            raise ValueError(f"sample count changed from {self.samples} to {samples}")

        frame_size = channel_size * CHANNELS
        frames, _ = divmod(len(data), frame_size)
        self.pending = data[frames * frame_size :]
        if not frames:
            return

        # Byte lanes are channel 1 through 4. ADC occupies the low 12 bits of each sample.
        raw = np.frombuffer(data, dtype=np.uint8, count=frames * frame_size).reshape(frames, channel_size, CHANNELS)
        if np.any(raw[:, :4, :] != raw[0, :4, :]):
            raise ValueError("channel frame size changed within a USB block")
        adc = raw[:, HEADER_BYTES::2, :].astype(np.uint16)
        adc |= (raw[:, HEADER_BYTES + 1 :: 2, :].astype(np.uint16) & 0x0F) << 8

        bin_width = (samples + MAX_TIME_BINS - 1) // MAX_TIME_BINS
        if self.counts is None:
            self.samples = samples
            self.counts = np.zeros((CHANNELS, (samples + bin_width - 1) // bin_width, ADC_VALUES), dtype=np.uint64)
        sample_bins = np.arange(samples) // bin_width
        for channel in range(CHANNELS):
            np.add.at(self.counts[channel], (sample_bins, adc[:, :, channel]), 1)
        self.events += frames


class WaveformMonitor:
    def __init__(self) -> None:
        self.sender = ""
        self.run = ""
        self.generation = 0
        self.sequence: int | None = None
        self.streams: dict[int, WaveformDensity] = {}
        self.disabled: set[int] = set()
        self.refresh = False

    def receive(self, frames: list[bytes]) -> None:
        # The satellite sends a text header, followed by a raw USB block for DATA.
        try:
            header = frames[0].decode().split(" ", 2)
            kind = header[0]
            if kind == "BOR" and len(header) == 3 and len(frames) == 1:
                _, self.sender, self.run = header
                self.generation += 1
                self.sequence = 0
                self.streams.clear()
                self.disabled.clear()
                self.refresh = True
                LOG.info("Receiving waveforms from %s for run %s", self.sender, self.run)
            elif kind == "EOR" and len(header) == 1 and len(frames) == 1:
                self.sequence = None
                self.refresh = True
                for module, density in self.streams.items():
                    if density.pending and module not in self.disabled:
                        LOG.warning("Module %s ended with %s unprocessed bytes", module, len(density.pending))
            elif kind == "DATA" and len(header) == 3 and len(frames) == 2:
                self.receive_data(int(header[1]), int(header[2]), frames[1])
            else:
                raise ValueError("unexpected message format")
        except ValueError as error:
            self.sequence = None
            LOG.warning("Invalid waveform feed message (%s). Waiting for the next run.", error)

    def receive_data(self, sequence: int, module: int, block: bytes) -> None:
        if self.sequence is None:
            return
        if sequence != self.sequence + 1:
            self.sequence = None
            LOG.warning("Waveform feed dropped records. Waiting for the next run.")
            return
        if not 1 <= module <= 254:
            raise ValueError(f"invalid module ID {module}")
        self.sequence = sequence
        if module in self.disabled:
            return
        if module not in self.streams:
            self.streams[module] = WaveformDensity()
        try:
            self.streams[module].append(block)
        except ValueError as error:
            self.disabled.add(module)
            LOG.warning("Module %s waveform decoding stopped for this run: %s", module, error)


def draw_waveforms(root, canvas, title: str, samples: int, events: int, counts: np.ndarray) -> list:
    canvas.Clear()
    canvas.SetTitle(title)
    canvas.Divide(CHANNELS, 1)
    active = np.flatnonzero(counts.any(axis=(0, 1)))
    low = min(300, int(active[0]))
    high = max(500, int(active[-1]))
    bins = counts.shape[1]
    bin_width = (samples + MAX_TIME_BINS - 1) // MAX_TIME_BINS
    time_edges = np.minimum(np.arange(bins + 1, dtype=np.float64) * bin_width, samples) * 2
    peak = max(2, int(counts.max()))
    histograms = []
    for channel in range(CHANNELS):
        pad = canvas.cd(channel + 1)
        pad.SetLogz()
        pad.SetRightMargin(0.17)
        hist = root.TH2D(
            f"{canvas.GetName()}_ch{channel + 1}",
            f"Channel {channel + 1} ({events:,} events);Time [ns];ADC;Entries",
            bins,
            time_edges,
            high - low + 1,
            low - 0.5,
            high + 0.5,
        )
        hist.SetDirectory(0)
        hist.SetStats(False)
        hist.SetMinimum(1)
        hist.SetMaximum(peak)
        # ROOT stores each ADC row with the x bins contiguous, including underflow and overflow.
        buffer = hist.GetArray()
        buffer.reshape((hist.GetNcells(),))
        cells = np.frombuffer(buffer, dtype=np.float64).reshape(high - low + 3, bins + 2)
        cells[1:-1, 1:-1] = counts[channel, :, low : high + 1].T
        hist.SetEntries(events)
        hist.Draw("COLZ")
        histograms.append(hist)
    canvas.Modified()
    canvas.Update()
    return histograms


def main(args=None) -> None:
    parser = argparse.ArgumentParser(description="Live NKFADC500 waveform overlap in ROOT")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--endpoint", default="tcp://127.0.0.1:5556", help="ZeroMQ waveform feed (default: %(default)s)")
    parser.add_argument(
        "--update-interval", type=int, default=5, help="Plot refresh interval in seconds (default: %(default)s)"
    )
    options = parser.parse_args(args)
    if options.update_interval < 1:
        parser.error("--update-interval must be at least one second")
    try:
        import ROOT
    except (ImportError, OSError) as error:
        parser.exit(2, f"Load your PyROOT environment before starting the monitor. ({error})\n")

    logging.basicConfig(level=logging.INFO)
    ROOT.PyConfig.IgnoreCommandLineOptions = True
    ROOT.PyConfig.StartGUIThread = False
    ROOT.gROOT.SetBatch(False)
    ROOT.gStyle.SetPalette(ROOT.kViridis)

    try:
        with zmq.Context() as context, context.socket(zmq.SUB) as subscriber:
            subscriber.setsockopt(zmq.SUBSCRIBE, b"")
            subscriber.setsockopt(zmq.RCVHWM, 16)
            subscriber.connect(options.endpoint)
            display(ROOT, subscriber, options.update_interval)
    except zmq.ZMQError as error:
        parser.exit(1, f"Waveform feed error: {error}\n")
    except KeyboardInterrupt:
        pass


def display(root, subscriber, update_interval: int) -> None:
    waiting_name = "nkfadc_waveforms"
    waiting = root.TCanvas(waiting_name, "NKFADC500 | Waiting for run data", 1600, 550)
    if waiting.IsBatch():
        waiting.Close()
        raise SystemExit("ROOT needs a graphical session or X11 forwarding.")
    waiting.Update()
    canvases = root.gROOT.GetListOfCanvases()
    monitor = WaveformMonitor()
    displays = {}
    published: dict[int, int] = {}
    generation = 0
    next_update = 0.0
    try:
        while True:
            root.gSystem.ProcessEvents()
            canvas_names = [waiting_name, *(name for name, _, _ in displays.values())]
            if not any(canvases.FindObject(name) for name in canvas_names):
                break
            if subscriber.poll(50):
                deadline = time.monotonic() + 0.05
                while time.monotonic() < deadline and subscriber.poll(0):
                    monitor.receive(subscriber.recv_multipart())
            now = time.monotonic()
            if not monitor.refresh and now < next_update:
                continue
            monitor.refresh = False
            next_update = now + update_interval
            if generation != monitor.generation:
                generation = monitor.generation
                published.clear()
                for name, _, _ in displays.values():
                    if canvas := canvases.FindObject(name):
                        canvas.Clear()
                        canvas.SetTitle(f"NKFADC500 | Run {monitor.run} | Waiting for data")
                        canvas.Update()
            for module, density in monitor.streams.items():
                if density.counts is None or published.get(module) == density.events:
                    continue
                if module in displays:
                    name, canvas, _ = displays[module]
                    if not canvases.FindObject(name):
                        continue
                elif waiting_name and (canvas := canvases.FindObject(waiting_name)):
                    name, waiting_name = waiting_name, ""
                else:
                    name = f"nkfadc_waveforms_{module}"
                    canvas = root.TCanvas(name, "", 1600, 550)
                title = f"{monitor.sender} | Module {module} | Run {monitor.run}"
                histograms = draw_waveforms(root, canvas, title, density.samples, density.events, density.counts)
                displays[module] = (name, canvas, histograms)
                published[module] = density.events
    finally:
        for name in [waiting_name, *(name for name, _, _ in displays.values())]:
            if canvas := canvases.FindObject(name):
                canvas.Close()


if __name__ == "__main__":
    main()
