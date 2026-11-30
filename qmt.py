#!/usr/bin/env python
"""Run the QMT CLI shipped with the standalone skill."""

import runpy
from pathlib import Path


if __name__ == "__main__":
    skill_cli = Path(__file__).resolve().parent / ".agents/skills/xtquant-big-convert/scripts/qmt.py"
    runpy.run_path(str(skill_cli), run_name="__main__")
