"""Checks on the model's answer, in code, before the user sees it (SPEC-advisor-agent):

  1. citations that do not exist in the session are removed, and logged;
  2. the disclaimer is always there;
  3. a turn that only searched documents and found no evidence answers with the exact sentence, never with the
     model's general knowledge;
  4. figures that appear in no tool output of the turn are noted in the trace (not blocked: they may be sums or
     restatements the model computed with the calculator in an earlier turn).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from advisor.context import CITE_RE, TurnContext

# Idoneidad §4: every recommendation carries this notice. It goes on every answer, recommendation or not.
DISCLAIMER = ("Aviso: esta información no constituye asesoría financiera personalizada ni garantiza resultados "
              "futuros.")
NO_INFO = "No tengo información suficiente en la base documental para responder."
DOC_TOOLS = {"buscar_conocimiento"}
NUMBER = re.compile(r"(?<![\w.])(\d{1,3}(?:[,.]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)(?![\w])")
IGNORED_NUMBERS = {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "12", "100"}


@dataclass
class Validated:
    reply: str
    citations: list[dict]
    warnings: list[str] = field(default_factory=list)
    insufficient: bool = False


def _canon(n: str) -> set[str]:
    """Spellings of a number as tools may print it: 1,234.5 · 1.234,5 · 1234.5 · 1234,5."""
    digits = n.replace(",", "").replace(".", "")
    out = {n, n.replace(",", ""), digits}
    if "," in n and "." not in n:
        out.add(n.replace(",", "."))
    if "." in n and "," in n:
        out.add(n.replace(".", "").replace(",", "."))
    return out


def unsupported_numbers(reply: str, outputs: list[str]) -> list[str]:
    haystack = "\n".join(outputs)
    plain = haystack.replace(",", "")
    missing = []
    for m in NUMBER.finditer(CITE_RE.sub("", reply)):
        n = m.group(1)
        if n in IGNORED_NUMBERS or re.fullmatch(r"20\d\d", n):
            continue
        if not any(v in haystack or v in plain for v in _canon(n)):
            missing.append(n)
    return sorted(set(missing))


def validate(reply: str, ctx: TurnContext) -> Validated:
    warnings: list[str] = []
    text = (reply or "").strip()

    only_docs = ctx.tools_used and set(ctx.tools_used) <= DOC_TOOLS
    if only_docs and ctx.doc_searches and not ctx.doc_evidence:
        return Validated(reply=f"{NO_INFO}\n\n{DISCLAIMER}", citations=[], insufficient=True,
                         warnings=["sin evidencia: se reemplazó la respuesta por la frase fija"])

    cited: list[dict] = []
    seen: set[str] = set()

    def keep(m: re.Match) -> str:
        cid = m.group(1)
        src = ctx.evidence.get(cid)
        if src is None:
            warnings.append(f"cita inexistente eliminada: [{cid}]")
            return ""
        if cid not in seen:
            seen.add(cid)
            cited.append({"id": cid, **{k: v for k, v in src.items() if k != "p"}})
        return m.group(0)

    text = CITE_RE.sub(keep, text)
    text = re.sub(r"[ \t]+([.,;:])", r"\1", text)
    text = re.sub(r"[ \t]{2,}", " ", text).strip()

    missing = unsupported_numbers(text, ctx.outputs)
    if missing and ctx.tools_used:
        warnings.append(f"cifras sin respaldo en las tools del turno: {', '.join(missing[:20])}")

    if DISCLAIMER not in text:
        text = f"{text}\n\n{DISCLAIMER}" if text else DISCLAIMER
    return Validated(reply=text, citations=cited, warnings=warnings)
