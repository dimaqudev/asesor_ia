"""Single place for on-disk layout. Features import paths from here, never from each other.

Two environment overrides let several git worktrees work in parallel (see tasks/plan.md):
  ASESORIA_CORPUS_DIR     raw + parsed corpus (gitignored), shared read-only across worktrees. Only the main
                          checkout writes it: rag.ingestion.download refuses to run while this override is set.
  ASESORIA_ARTIFACTS_DIR  indexes, Qdrant storage, caches. One per worktree, because embedded Qdrant locks its
                          storage folder and two processes cannot open it at the same time.
Versioned inputs (policies, client fixtures, configs, golden sets) always come from the worktree itself.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config"
DATA = ROOT / "data"
POLICIES = DATA / "policies"  # simulated internal policies (written by us, versioned in git)

CORPUS_OVERRIDE = os.environ.get("ASESORIA_CORPUS_DIR") or None
CORPUS = Path(CORPUS_OVERRIDE) if CORPUS_OVERRIDE else DATA
RAW = CORPUS / "raw"          # original files, named by content hash (source of truth)
PARSED = CORPUS / "parsed"    # canonical text per document (eval spans point here)

ARTIFACTS = Path(os.environ.get("ASESORIA_ARTIFACTS_DIR") or ROOT / "artifacts")
INDEXES = ARTIFACTS / "indexes"   # one folder per index version (chunks + manifest)
QDRANT = ARTIFACTS / "qdrant"     # Qdrant local storage, one collection per index version

GOLDEN = ROOT / "rag" / "golden"
EXPERIMENTS = ROOT / "rag" / "experiments"


def raw_file(raw_path: str) -> Path:
    """Resolve a manifest `raw_path` ("data/raw/<hash>.<ext>"). Raw files are content-addressed, so the file
    name alone locates them in whichever corpus directory is active."""
    return RAW / Path(raw_path).name
