# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Jerard Ventures LLC
"""Source-checkout entry point for the fact consolidator.

The consolidator lives in the package (contextpulse_core.probe_consolidator) so
the installed Windows build carries it: ContextPulseCLI.exe -m
contextpulse_core.probe_consolidator --hours 6. This file keeps the old script
path working for scheduled tasks that already name it (run_probe_consolidator.cmd).
"""

from __future__ import annotations

import sys

from contextpulse_core.probe_consolidator import main

if __name__ == "__main__":
    sys.exit(main())
