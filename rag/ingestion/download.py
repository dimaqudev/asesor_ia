"""Stage 1 of ingestion: fetch originals into data/raw/ (named by content hash) and write a lock manifest.

Originals are the source of truth: with them we can re-parse / re-chunk any time without re-downloading.

The manifest is a LOCK. A document already in it, whose raw file exists, is reused as is: re-running never pulls
a newer fact sheet or a newer filing behind your back (that would move the parsed text and break golden spans).
Only entries the lock does not cover yet are resolved and fetched. `--refresh` ignores the lock on purpose.

Run:  uv run python -m rag.ingestion.download [--refresh]
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import httpx
import yaml

from common.hashing import sha256_bytes
from common.paths import CONFIG, CORPUS_OVERRIDE, RAW, ROOT

DEFAULT_UA = "AsesorIA-research-bot admin@example.com"  # override with SEC_USER_AGENT


def _client(user_agent: str) -> httpx.Client:
    return httpx.Client(headers={"User-Agent": user_agent}, follow_redirects=True, timeout=60)


def _store(data: bytes, ext: str) -> tuple[str, str]:
    digest = sha256_bytes(data)
    path = RAW / f"{digest[:16]}{ext}"
    if not path.exists():
        path.write_bytes(data)
    return digest, str(path.relative_to(ROOT)).replace("\\", "/")


def _ext_from(url: str, content_type: str) -> str:
    if "pdf" in content_type or url.lower().endswith(".pdf"):
        return ".pdf"
    if url.lower().endswith(".md"):
        return ".md"
    return ".html"


def resolve_sec(client: httpx.Client, filing: dict) -> list[dict]:
    """Latest N filings per form for a company, from EDGAR's submissions API."""
    cik = int(filing["cik"])
    resp = client.get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    resp.raise_for_status()
    recent = resp.json()["filings"]["recent"]
    out = []
    for form, n in filing["forms"].items():
        picked = 0
        for i, f in enumerate(recent["form"]):
            if f != form or picked >= n:
                continue
            acc = recent["accessionNumber"][i]
            primary = recent["primaryDocument"][i]
            report_date = recent["reportDate"][i]
            out.append({
                "doc_id": f"{filing['ticker']}_{form}_{report_date}",
                "ticker": filing["ticker"],
                "company": filing["company"],
                "doc_type": form,
                "language": "en",
                "source": "SEC EDGAR",
                "period_end": report_date,
                "filing_date": recent["filingDate"][i],
                "accession": acc,
                "title": f"{filing['company']} Form {form} for the period ended {report_date}",
                "url": f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{primary}",
            })
            picked += 1
    return out


def load_lock() -> dict[str, dict]:
    path = RAW / "manifest.json"
    if not path.exists():
        return {}
    return {d["doc_id"]: d for d in json.loads(path.read_text(encoding="utf-8"))["documents"]}


def _locked(entry: dict | None) -> bool:
    return bool(entry) and (ROOT / entry["raw_path"]).exists()


def plan_remote(cfg: dict, lock: dict[str, dict], refresh: bool, resolve) -> tuple[list[dict], list[dict]]:
    """Split remote documents into (reused from the lock, to fetch). `resolve(filing)` lists a company's filings;
    it is only called for companies the lock does not cover, so locked companies cost zero requests."""
    reused, fetch = [], []
    for filing in cfg["sec"]["filings"]:
        mine = [d for d in lock.values() if d.get("ticker") == filing["ticker"] and d.get("source") == "SEC EDGAR"
                and d.get("doc_type") in filing["forms"]]
        if not refresh and mine and all(_locked(d) for d in mine):
            reused += mine
        else:
            fetch += resolve(filing)
    for meta in cfg["urls"]:
        entry = lock.get(meta["doc_id"])
        if not refresh and _locked(entry):
            reused.append(entry)
        else:
            fetch.append(dict(meta))
    return reused, fetch


def main(refresh: bool = False) -> None:
    if CORPUS_OVERRIDE:
        raise SystemExit("rag.ingestion.download writes the shared corpus: run it from the main checkout "
                         "without ASESORIA_CORPUS_DIR (see common/paths.py)")
    cfg = yaml.safe_load((CONFIG / "corpus.yaml").read_text(encoding="utf-8"))
    RAW.mkdir(parents=True, exist_ok=True)
    ua = os.environ.get(cfg["sec"]["user_agent_env"], DEFAULT_UA)
    lock = load_lock()
    docs: list[dict] = []

    with _client(ua) as client:
        def resolve(filing: dict) -> list[dict]:
            time.sleep(0.2)  # SEC fair-access: stay far below 10 req/s
            return resolve_sec(client, filing)

        reused, fetch = plan_remote(cfg, lock, refresh, resolve)
        for meta in reused:
            docs.append(meta)
            print(f"  {meta['doc_id']:<34} {'locked':>11}  {meta['raw_path']}")
        for meta in fetch:
            resp = client.get(meta["url"])
            resp.raise_for_status()
            ext = _ext_from(meta["url"], resp.headers.get("content-type", ""))
            digest, path = _store(resp.content, ext)
            docs.append({**meta, "sha256": digest, "raw_path": path, "bytes": len(resp.content)})
            print(f"  {meta['doc_id']:<34} {len(resp.content)/1024:>8.0f} KB  {path}")
            time.sleep(0.2)

    for meta in cfg["local"]:
        data = (ROOT / meta["path"]).read_bytes()
        digest, path = _store(data, Path(meta["path"]).suffix)
        docs.append({**meta, "sha256": digest, "raw_path": path, "bytes": len(data)})
        print(f"  {meta['doc_id']:<34} {len(data)/1024:>8.0f} KB  {path}")

    manifest = {"downloaded_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "documents": docs}
    (RAW / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{len(docs)} documents ({len(reused)} locked, {len(fetch)} fetched) -> {RAW / 'manifest.json'}")


if __name__ == "__main__":
    main(refresh="--refresh" in sys.argv[1:])
