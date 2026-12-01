"""
SPDX-FileCopyrightText: 2026 DESY and the Constellation authors
SPDX-License-Identifier: EUPL-1.2
"""

from datetime import datetime
from queue import Empty, SimpleQueue

from constellation.core.logging import setup_cli_logging

from .monitoring import TOT_BINS, TOT_MAX_US
from .view_hitmap import AstroPixHitmapListener, hitmap_argument_parser

CHIP_COUNT = 9


class RootHitmap:
    """Two rows of flush ROOT pads, with one column for each ASIC."""

    def __init__(self, root, satellite: str, lane: int, *, log_z: bool = False, log_y: bool = False):
        self._root = root
        self.lane = lane
        self.log_z = log_z
        self.log_y = log_y
        self.canvas = root.TCanvas("astropix_hitmap", f"{satellite} | Layer {lane} | Waiting for run data", 1800, 650)
        self.map_pads = [self._make_pad(chip, top=True) for chip in range(CHIP_COUNT)]
        self.tot_pads = [self._make_pad(chip, top=False) for chip in range(CHIP_COUNT)]
        self.maps = [self._make_map(chip, 35, 35) for chip in range(CHIP_COUNT)]
        self.spectra = [self._make_spectrum(chip) for chip in range(CHIP_COUNT)]
        self._tot_committed = [spectrum.Clone(f"{spectrum.GetName()}_committed") for spectrum in self.spectra]
        for histogram in self._tot_committed:
            histogram.SetDirectory(0)
        self._run_id: str | None = None
        self.tot_status = [self._make_tot_status(chip) for chip in range(CHIP_COUNT)]
        self.canvas.Update()

    def _make_pad(self, chip: int, *, top: bool):
        self.canvas.cd()
        left, right = chip / CHIP_COUNT, (chip + 1) / CHIP_COUNT
        bottom, upper = (0.5, 1.0) if top else (0.0, 0.5)
        pad = self._root.TPad(f"{'map' if top else 'tot'}_{chip}", "", left, bottom, right, upper)
        pad.SetNumber(chip + (1 if top else CHIP_COUNT + 1))
        pad.SetBorderMode(0)
        pad.SetFrameBorderMode(0)
        pad.SetTopMargin(0.10 if top else 0.03)
        pad.SetBottomMargin(0.15)
        pad.SetLeftMargin(0.23 if chip == 0 else 0.08 if top else 0.17)
        pad.SetRightMargin(0.24 if top and chip == CHIP_COUNT - 1 else 0.035)
        pad.SetLogz(top and self.log_z)
        pad.SetLogy(not top and self.log_y)
        pad.Draw()
        return pad

    @staticmethod
    def _style_axes(histogram, *, first: bool) -> None:
        x_axis, y_axis = histogram.GetXaxis(), histogram.GetYaxis()
        x_axis.SetNdivisions(505)
        x_axis.SetLabelSize(0.045)
        x_axis.SetTitleSize(0.055)
        y_axis.SetNdivisions(505)
        y_axis.SetLabelSize(0.045 if first else 0)
        y_axis.SetTitleSize(0.055)

    def _make_map(self, chip: int, rows: int, columns: int):
        pad = self.map_pads[chip]
        pad.cd()
        pad.Clear()
        histogram = self._root.TH2D(
            f"astropix_lane_{self.lane}_chip_{chip}_map", f"Chip {chip} | 0 matched;col;{'row' if chip == 0 else ''}",
            columns, -0.5, columns - 0.5, rows, -0.5, rows - 0.5,
        )
        histogram.SetDirectory(0)
        histogram.SetStats(False)
        histogram.SetMinimum(0.5 if self.log_z else 0)
        histogram.SetMaximum(2)
        self._style_axes(histogram, first=chip == 0)
        histogram.GetZaxis().SetTitle("Hits")
        histogram.GetZaxis().SetLabelSize(0.045)
        histogram.GetZaxis().SetTitleSize(0.045)
        histogram.Draw("COLZ" if chip == CHIP_COUNT - 1 else "COL")
        return histogram

    def _make_spectrum(self, chip: int):
        self.tot_pads[chip].cd()
        histogram = self._root.TH1D(
            f"astropix_lane_{self.lane}_chip_{chip}_tot", f";ToT [#mus];{'Counts' if chip == 0 else ''}",
            TOT_BINS, 0, TOT_MAX_US,
        )
        histogram.SetDirectory(0)
        histogram.SetStats(False)
        histogram.SetLineColor(self._root.kBlue + 2)
        histogram.SetLineWidth(3)
        histogram.SetFillColor(self._root.kAzure - 9)
        histogram.SetFillStyle(1001)
        histogram.SetMinimum(0.5 if self.log_y else 0)
        histogram.SetMaximum(2)
        self._style_axes(histogram, first=True)
        histogram.Draw("HIST")
        return histogram

    def _make_tot_status(self, chip: int):
        self.tot_pads[chip].cd()
        status = self._root.TLatex(0.59, 0.55, "Waiting for data")
        status.SetNDC(True)
        status.SetTextAlign(22)
        status.SetTextSize(0.055)
        status.SetTextColor(self._root.kGray + 2)
        status.Draw()
        return status

    def update(self, sender: str, snapshot: dict, timestamp: datetime) -> None:
        run_id = snapshot["run_id"]
        if run_id != self._run_id:
            self._run_id = run_id
            for histogram in self._tot_committed:
                histogram.Reset("ICES")

        chips = [snapshot["chips"].get(f"{self.lane}:{chip}") for chip in range(CHIP_COUNT)]
        maps = [data["pixels"] if data else [] for data in chips]
        z_max = max(2, max((count for pixels in maps for _, _, count in pixels), default=0))

        for chip, data in enumerate(chips):
            histogram = self.maps[chip]
            if data is not None:
                rows, columns = len(data["rows"]), len(data["columns"])
                if (rows, columns) != (histogram.GetNbinsY(), histogram.GetNbinsX()):
                    histogram = self.maps[chip] = self._make_map(chip, rows, columns)
            histogram.Reset("ICES")
            histogram.SetMaximum(z_max)
            for row, column, count in maps[chip]:
                histogram.SetBinContent(column + 1, row + 1, count)
            matched = sum(count for _, _, count in maps[chip])
            histogram.SetEntries(matched)
            histogram.SetTitle(f"Chip {chip} | {matched:,} matched")

            spectrum = self.spectra[chip]
            spectrum.Reset("ICES")
            status = self.tot_status[chip]
            if data is not None and "tot_samples" in data:
                committed = self._tot_committed[chip]
                for value in data["tot_samples"]:
                    committed.Fill(value)
                spectrum.Add(committed)
                for value in data.get("tot_preview", ()):
                    spectrum.Fill(value)
                peak = spectrum.GetBinContent(spectrum.GetMaximumBin())
                spectrum.SetMaximum(max(2, peak * (2 if self.log_y else 1.15)))
                if spectrum.GetEntries():
                    status.SetTitle("")
                else:
                    status.SetTitle("Waiting for ToT" if matched else "No matched hits")
            else:
                spectrum.SetMaximum(2)
                status.SetTitle("ToT data unavailable" if data is not None else "Not configured")

            self.map_pads[chip].Modified()
            self.tot_pads[chip].Modified()

        self.canvas.SetTitle(
            f"{sender} | Layer {self.lane} | Run {snapshot['run_id']} | "
            f"{snapshot['hit_rate']:g} hits/s | {timestamp.astimezone():%H:%M:%S}"
        )
        self.canvas.Modified()
        self.canvas.Update()


def main(args=None) -> None:
    parser = hitmap_argument_parser("Live ROOT hitmaps and ToT spectra for nine AstroPix chips on one layer.")
    parser.add_argument("--log-z", action="store_true", help="Use a logarithmic hit-count scale for hitmaps.")
    parser.add_argument("--log-y", action="store_true", help="Use a logarithmic count axis for ToT spectra.")
    options = vars(parser.parse_args(args))
    try:
        import ROOT
    except (ImportError, OSError) as exc:
        parser.exit(2, f"PyROOT is required. Load your ROOT environment and retry. ({exc})\n")
    ROOT.PyConfig.IgnoreCommandLineOptions = True
    ROOT.PyConfig.StartGUIThread = False
    ROOT.gStyle.SetPalette(ROOT.kViridis)
    display = RootHitmap(
        ROOT, options["satellite"], options.pop("lane"), log_z=options.pop("log_z"), log_y=options.pop("log_y")
    )
    if display.canvas.IsBatch():
        display.canvas.Close()
        parser.exit(2, "ROOT needs an interactive display. Start AstroPixHitmap in a graphical session.\n")

    setup_cli_logging(options.pop("level"))
    # CMDP callbacks run in a subscriber thread. Draw only from the GUI thread.
    # Each snapshot carries new ToT samples. Process them in order without dropping intermediate updates.
    snapshots: SimpleQueue[tuple[str, dict, datetime]] = SimpleQueue()

    def enqueue(sender: str, snapshot: dict, timestamp: datetime) -> None:
        snapshots.put((sender, snapshot, timestamp))

    listener = AstroPixHitmapListener(on_snapshot=enqueue, **options)
    canvases = ROOT.gROOT.GetListOfCanvases()
    canvas_name = display.canvas.GetName()
    try:
        while canvases.FindObject(canvas_name):
            try:
                callback, payload = listener.task_queue.get(timeout=0.05)
            except Empty:
                pass
            else:
                callback(*payload)
            ROOT.gSystem.ProcessEvents()
            if canvases.FindObject(canvas_name):
                try:
                    snapshot = snapshots.get_nowait()
                except Empty:
                    continue
                try:
                    display.update(*snapshot)
                except (KeyError, TypeError, ValueError) as exc:
                    listener.log_cmdp_l.warning("Invalid AstroPix hitmap received: %s", exc)
    except KeyboardInterrupt:
        pass
    finally:
        listener.reentry()
        listener.terminate()
        if canvases.FindObject(canvas_name):
            display.canvas.Close()


if __name__ == "__main__":
    main()
