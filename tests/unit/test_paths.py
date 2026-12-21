"""Path overrides used by parallel git worktrees (see common/paths.py)."""
from __future__ import annotations

import importlib
from pathlib import Path

import common.paths as paths


def _reload(monkeypatch, **env):
    for var in ("ASESORIA_CORPUS_DIR", "ASESORIA_ARTIFACTS_DIR"):
        monkeypatch.delenv(var, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return importlib.reload(paths)


def test_defaults_live_in_the_repo(monkeypatch):
    p = _reload(monkeypatch)
    assert p.RAW == p.ROOT / "data" / "raw"
    assert p.QDRANT == p.ROOT / "artifacts" / "qdrant"
    assert p.CORPUS_OVERRIDE is None


def test_overrides_move_corpus_and_artifacts_but_not_versioned_inputs(monkeypatch, tmp_path):
    p = _reload(monkeypatch, ASESORIA_CORPUS_DIR=str(tmp_path / "corpus"),
                ASESORIA_ARTIFACTS_DIR=str(tmp_path / "art"))
    assert p.RAW == tmp_path / "corpus" / "raw"
    assert p.PARSED == tmp_path / "corpus" / "parsed"
    assert p.INDEXES == tmp_path / "art" / "indexes"
    assert p.POLICIES == p.ROOT / "data" / "policies"      # versioned: always from the worktree
    assert p.GOLDEN == p.ROOT / "rag" / "golden"


def test_raw_file_resolves_by_content_hash_name(monkeypatch, tmp_path):
    p = _reload(monkeypatch, ASESORIA_CORPUS_DIR=str(tmp_path))
    assert p.raw_file("data/raw/0503b975123eb7a5.pdf") == tmp_path / "raw" / "0503b975123eb7a5.pdf"


def teardown_module():
    importlib.reload(paths)  # leave the module as the rest of the suite expects


def test_download_refuses_to_write_a_redirected_corpus(monkeypatch, tmp_path):
    _reload(monkeypatch, ASESORIA_CORPUS_DIR=str(tmp_path))
    import rag.ingestion.download as download
    download = importlib.reload(download)
    try:
        download.main()
    except SystemExit as e:
        assert "main checkout" in str(e)
    else:
        raise AssertionError("download.main() must refuse while ASESORIA_CORPUS_DIR is set")
    finally:
        monkeypatch.delenv("ASESORIA_CORPUS_DIR")
        importlib.reload(paths)
        importlib.reload(download)
    assert Path(paths.RAW) == paths.ROOT / "data" / "raw"
