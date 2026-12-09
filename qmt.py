#!/usr/bin/env python
"""Run the standalone QMT CLI from the repository root."""

import runpy
from pathlib import Path


if __name__ == "__main__":
    cli = Path(__file__).resolve().parent / "src" / "datahub" / "providers" / "qmt_cli.py"
    runpy.run_path(str(cli), run_name="__main__")
