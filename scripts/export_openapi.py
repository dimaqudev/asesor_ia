"""Write docs/openapi.json, the versioned HTTP contract the evaluator relies on. A test compares it with the app.

  uv run python -m scripts.export_openapi
"""
from __future__ import annotations

import json

from api.main import app
from common.paths import ROOT

if __name__ == "__main__":
    path = ROOT / "docs" / "openapi.json"
    path.write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(path)
