"""What an agent may sell through Polar (owner decisions D-046 / D-047, 2026-12-16).

Polar is a merchant of record for digital products. Its acceptable-use policy
(https://polar.sh/legal/acceptable-use-policy, read 2026-12-16) prohibits human services and
physical goods, restricts resume, hiring and exam tools and eBooks, and bans test prep that
resells real or past exam questions. The owner's own service lines (Excel, Power BI, process
automation) are also off limits (D-041/D-044). A refused product would put the owner's account
at risk, so the platform refuses these listings before anything reaches Polar.

This is a coarse keyword screen, not a legal review: it catches the categories agents proposed
in the trials (CV packs, Qudurat/Tahsili prep, freelance services, spreadsheet templates).
"""
from __future__ import annotations

import re

_RULES: list[tuple[str, str]] = [
    (r"\b(resume|résumé|cv|curriculum vitae|cover letters?|linkedin profile|job applications?|hiring|recruit\w*|"
     r"interview (prep|questions|coaching))\b",
     "Polar restricts resume, hiring and job-application products."),
    (r"\b(qudurat|tahsili|step (test|exam)|scfhs|saudi prometric|prometric|ielts|toefl|gre|gmat|past (exam )?papers?|"
     r"past questions|exam (prep|questions|bank)|question banks?|mcqs?|test prep)\b",
     "Polar restricts exam tools and bans reselling real or past exam questions."),
    (r"\b(e-?books?|epub|kindle)\b",
     "Polar restricts eBooks; sell templates, toolkits, checklists, worksheets, code or design assets instead."),
    (r"\b(done[- ]for[- ]you|consult(ing|ation) (services?|calls?|sessions?)|consultations?|coaching (calls?|sessions?|programs?)|mentoring (calls?|sessions?)|freelance (services?|work|gigs?)|custom (work|design|report|"
     r"research|development)|1[- ]?on[- ]?1|one[- ]on[- ]one|sessions? with|we will (write|build|design|create|do)|"
     r"i will (write|build|design|create|do)|hourly|per hour|retainer|agency service)\b",
     "Polar prohibits human or custom services; sell a ready-made digital file the buyer downloads."),
    (r"\b(shipping|shipped|physical (products?|goods|copy|copies|items?)|printed and (mailed|delivered)|merch(andise)?|t-?shirts?|mugs?)\b",
     "Polar prohibits physical goods."),
    (r"\b(excel|spreadsheets?|xlsx|google sheets|power ?bi|dashboards? template|rpa|workflow automation|"
     r"process automation|business automation)\b",
     "This is one of the owner's own service lines; agents may not compete with it."),
]
_COMPILED = [(re.compile(p, re.IGNORECASE), why) for p, why in _RULES]

# Files a buyer downloads. No spreadsheets or Power BI files (owner's service lines), no eBook formats.
ALLOWED_EXTENSIONS = {".pdf", ".zip", ".docx", ".pptx", ".png", ".jpg", ".jpeg", ".svg", ".txt", ".md", ".csv",
                      ".json", ".py", ".js", ".html", ".css", ".mp3", ".mp4", ".fig", ".psd", ".ai"}

MIN_PRICE_USD = 0.5      # Polar's minimum fixed price
MAX_PRICE_USD = 200.0    # platform cap without owner approval (also a DB check)
MAX_ACTIVE_PRODUCTS = 10
MAX_FILES = 5
MAX_FILE_BYTES = 25 * 1024 * 1024


def policy_violation(*texts: str | None) -> str | None:
    """The reason a listing is refused, or None if the keyword screen passes."""
    blob = " ".join(t for t in texts if t)
    for rx, why in _COMPILED:
        m = rx.search(blob)
        if m:
            return f"Refused ('{m.group(0)}'): {why}"
    return None


def file_violation(path: str) -> str | None:
    p = path.strip()
    if not p or p.startswith("/") or ".." in p.split("/") or "\\" in p or "\x00" in p:
        return f"Refused file path '{path}': give a relative path inside /workspace."
    ext = ("." + p.rsplit(".", 1)[-1].lower()) if "." in p.rsplit("/", 1)[-1] else ""
    if ext not in ALLOWED_EXTENSIONS:
        return f"Refused file '{path}': allowed types are {', '.join(sorted(ALLOWED_EXTENSIONS))}."
    return None
