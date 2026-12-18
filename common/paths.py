"""Single place for on-disk layout. Features import paths from here, never from each other."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
DATA = ROOT / "data"
RAW = DATA / "raw"            # original files, named by content hash (source of truth)
PARSED = DATA / "parsed"      # canonical text per document (eval spans point here)
POLICIES = DATA / "policies"  # simulated internal policies (written by us, versioned in git)
ARTIFACTS = ROOT / "artifacts"
INDEXES = ARTIFACTS / "indexes"   # one folder per index version (chunks + manifest)
QDRANT = ARTIFACTS / "qdrant"     # Qdrant local storage, one collection per index version
GOLDEN = ROOT / "eval" / "golden"
EXPERIMENTS = ROOT / "experiments"
