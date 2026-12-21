"""Test configuration for PulseCheck.

Ensures the `src/` layout is importable when running pytest from the repo root
without requiring an editable install.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
