"""
SPDX-FileCopyrightText: 2026 DESY and the Constellation authors
SPDX-License-Identifier: EUPL-1.2
"""

import json
from datetime import datetime
from typing import Any

from rich.live import Live
from rich.text import Text

from constellation.core.base import ConstellationArgumentParser
from constellation.core.listener import StandaloneListener
from constellation.core.logging import setup_cli_logging
from constellation.core.protocol.cmdp1 import Metric

from .monitoring import HITMAP_METRIC

LEVELS = " ▁▂▃▄▅▆▇█"


def render_hitmap(sender: str, layer: int, chip: int, snapshot: dict, received: datetime) -> Text:
    view = Text(f"{sender}   Run {snapshot['run_id']}   Lane {layer}   Chip {chip}\n", style="bold")
    selected = snapshot["chips"].get(f"{layer}:{chip}")
    if selected is None:
        view.append("This chip is absent from the current run configuration.")
        return view

    ts = selected["fpga_ts"]
    timestamp = f"{ts:,} ticks" if ts is not None else "waiting for hit"
    view.append(f"FPGA TS {timestamp}   CMDP update {received.astimezone():%H:%M:%S}\n")
    view.append(f"Run totals  {snapshot['bytes']:,} B   {snapshot['hits']:,} hits   {snapshot['hit_rate']:g} hits/s\n")
    rows, columns = selected["rows"], selected["columns"]
    pixels = {(row, column): count for row, column, count in selected["pixels"]}
    maximum = max(pixels.values(), default=1)
    column_maximum = max(max(columns), 1)
    view.append(f"Chip totals  {sum(rows):,} row   {sum(columns):,} column   {sum(pixels.values()):,} matched\n\n")
    view.append("    " + "".join(str(i // 10) if i % 10 == 0 else " " for i in range(len(columns))) + "\n")
    view.append("Col " + "".join(str(i % 10) for i in range(len(columns))) + "\n")
    view.append("    " + "".join(LEVELS[(8 * count + column_maximum - 1) // column_maximum] for count in columns) + "\n")
    for row, hits in enumerate(rows):
        view.append(f"{row:2d}  ")
        for column in range(len(columns)):
            count = pixels.get((row, column), 0)
            if count:
                view.append(LEVELS[(8 * count + maximum - 1) // maximum], style="cyan")
            else:
                view.append("·", style="dim")
        view.append(f"  {hits:,}\n")
    view.append("Top  column hits   Right  row hits   Map  matched pixels   Ctrl+C  exit", style="dim")
    return view


class AstroPixHitmapListener(StandaloneListener):
    def __init__(self, *, live: Live, satellite: str, layer: int, chip: int, **kwargs):
        self._live = live
        self._satellite = satellite.casefold()
        self._layer = layer
        self._chip = chip
        super().__init__(**kwargs)

    def receive_metric(self, sender: str, metric: Metric, timestamp: datetime, value: Any) -> None:
        if sender.casefold() == self._satellite and metric.name == HITMAP_METRIC:
            try:
                view = render_hitmap(sender, self._layer, self._chip, json.loads(value), timestamp)
            except (ValueError, KeyError, TypeError) as exc:
                self.log_cmdp_l.warning("Invalid AstroPix hitmap from %s: %s", sender, exc)
                return
            self._live.update(view, refresh=True)


def main(args=None) -> None:
    parser = ConstellationArgumentParser(description="Live AstroPix v3 hitmap and FPGA timestamp.")
    parser.add_argument("--satellite", default="AstroPixV3Astep.Nine", help="Canonical Satellite name.")
    parser.add_argument("--lane", type=int, choices=range(1, 4), default=1, help="FPGA lane number.")
    parser.add_argument("--chip", type=int, choices=range(32), default=0, help="ASIC chip ID.")
    options = vars(parser.parse_args(args))
    setup_cli_logging(options.pop("level"))
    layer = options.pop("lane")
    with Live(Text(f"Waiting for run data from {options['satellite']}"), auto_refresh=False, screen=True) as live:
        listener = AstroPixHitmapListener(live=live, layer=layer, **options)
        listener.set_topics([f"STAT/{HITMAP_METRIC}"])
        listener.run_listener()


if __name__ == "__main__":
    main()
