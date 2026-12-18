"""Stage 1 of ingestion: fetch originals into data/raw/ (named by content hash) and write a lock manifest.

Originals are the source of truth: with them we can re-parse / re-chunk any time without re-downloading.
Run:  uv run python -m ingestion.download
"""
from __future__ import annotations

import json
import os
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


def main() -> None:
    if CORPUS_OVERRIDE:
        raise SystemExit("ingestion.download writes the shared corpus: run it from the main checkout "
                         "without ASESORIA_CORPUS_DIR (see common/paths.py)")
    cfg = yaml.safe_load((CONFIG / "corpus.yaml").read_text(encoding="utf-8"))
    RAW.mkdir(parents=True, exist_ok=True)
    ua = os.environ.get(cfg["sec"]["user_agent_env"], DEFAULT_UA)
    docs: list[dict] = []

    with _client(ua) as client:
        remote = []
        for filing in cfg["sec"]["filings"]:
            remote += resolve_sec(client, filing)
            time.sleep(0.2)  # SEC fair-access: stay far below 10 req/s
        remote += [dict(d) for d in cfg["urls"]]

        for meta in remote:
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
    print(f"{len(docs)} documents -> {RAW / 'manifest.json'}")


if __name__ == "__main__":
    main()
