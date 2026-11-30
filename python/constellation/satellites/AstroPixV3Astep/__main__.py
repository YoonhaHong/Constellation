"""
SPDX-FileCopyrightText: 2024 DESY and the Constellation authors
SPDX-License-Identifier: EUPL-1.2

Provides the entry point for the AstroPixV3Astep Satellite
"""

from constellation.core import __version__
from constellation.core.logging import setup_cli_logging
from constellation.core.satellite import SatelliteArgumentParser

from .AstroPixV3Astep import AstroPixV3Astep


def main(args=None):
    """AstroPix v3 detector Satellite for A-STEP firmware and software"""

    # Get a dict of the parsed arguments
    parser = SatelliteArgumentParser(description=main.__doc__, version=__version__)
    args = vars(parser.parse_args(args))

    # Set up logging
    setup_cli_logging(args.pop("level"))

    # Start satellite with remaining args
    s = AstroPixV3Astep(**args)
    s.run_satellite()


if __name__ == "__main__":
    main()
