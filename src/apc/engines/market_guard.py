"""Market guard: the challenge's markets are Saudi Arabia (KSA) and global customers.

In the first staging trial (D-043) agents read the market code "SA" as South Africa and recorded
South-Africa-only opportunities (SARS tax returns, B-BBEE, matric exams). This guard refuses to
record or select an opportunity whose title or description is clearly about South Africa, and
tells the agent why, so it picks a Saudi or global market instead (D-045).
"""
from __future__ import annotations

import re

_MARKERS = [
    r"south[\s-]+africa\w*", r"\bRSA\b", r"\bZAR\b", r"\bSARS\b", r"\bB-?BBEE\b", r"\bIRP6\b", r"\bVAT201\b",
    r"\bEMP201\b", r"\bmatric\b", r"\bQSEs?\b", r"\bEMEs?\b", r"\bjohannesburg\b", r"\bcape town\b", r"\bdurban\b",
    r"\bpretoria\b", r"\bgauteng\b", r"\bR\d{2,}(?:[.,]\d+)?\b",
]
_PATTERN = re.compile("|".join(_MARKERS), re.IGNORECASE)

REFUSAL = ("Refused: this opportunity targets South Africa. In this challenge \"SA\" means Saudi Arabia (KSA); "
           "your markets are Saudi Arabia and global customers only. Choose a Saudi or global opportunity instead.")


def off_market(*texts: str | None) -> str | None:
    """Return the first South-Africa marker found in the texts, or None."""
    for t in texts:
        if t:
            m = _PATTERN.search(t)
            if m:
                return m.group(0)
    return None
