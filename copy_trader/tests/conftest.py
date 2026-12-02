import sys
from pathlib import Path

# Lets `pytest` from the repo root (as CI runs it) import copytrader without installing it.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
