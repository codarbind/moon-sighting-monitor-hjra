"""Deterministic candidate scoring. This is a filter, not final confirmation."""
import re
from moon_months import normalize

REQUIRED_PATTERNS = {
    "declare": re.compile(r"\bdeclar(?:e|es|ed|ing|ation)\b", re.I),
    "first": re.compile(r"\bfirst\b", re.I),
}

SUPPORTING_SCORES = {
    "tomorrow": (15, re.compile(r"\btomorrow\b", re.I)),
    "sultanate": (5, re.compile(r"\bsultanate\b", re.I)),
    "sultan": (4, re.compile(r"\bsultan\b", re.I)),
    "sighted": (5, re.compile(r"\bsight(?:ed|ing)?\b", re.I)),
    "crescent": (3, re.compile(r"\bcrescent\b", re.I)),
    "moon": (2, re.compile(r"\bmoon\b", re.I)),
    "hijri": (3, re.compile(r"\bhijr(?:i|ah)\b", re.I)),
    "day": (2, re.compile(r"\bday\b", re.I)),
}


def _find_expected_alias(text: str, expected_month: dict) -> str | None:
    normalized = normalize(text)
    aliases = sorted(set(expected_month["aliases"] + [expected_month["name"]]),
                     key=len, reverse=True)
    for alias in aliases:
        needle = normalize(alias)
        # Space boundaries avoid matching a short alias inside another word.
        if re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", normalized):
            return alias
    return None


def score_tweet(tweet: dict, expected_month: dict) -> dict:
    text = f'{tweet.get("title", "")} {tweet.get("text", "")}'
    normalized = normalize(text)

    missing = [name for name, pattern in REQUIRED_PATTERNS.items()
               if not pattern.search(normalized)]
    if missing:
        return {
            "eligible": False, "score": 0,
            "status": "NOT_A_CANDIDATE",
            "missing_required": missing,
            "matched_keywords": [],
            "expected_month_alias": None,
        }

    score = 20
    matched = ["declare", "first"]

    penalties = []
    if "?" in text:
        score -= 20
        penalties.append("question")
    for phrase in ("did not", "didn't", "denied", "not sighted", "no sighting",
                   "prediction", "predicted", "last year", "historical"):
        if phrase in normalized:
            score -= 15
            penalties.append(phrase)
    if re.search(r"\b(old|repost|archive)\b", normalized):
        score -= 10
        penalties.append("old_or_repost")

    for name, (weight, pattern) in SUPPORTING_SCORES.items():
        if pattern.search(normalized):
            score += weight
            matched.append(name)

    month_alias = _find_expected_alias(text, expected_month)
    if month_alias:
        score += 25
        matched.append(f"expected_month:{month_alias}")

    eligible = score >= 15 and not any(
        penalty in {"question", "did not", "didn't", "denied", "not sighted",
                    "no sighting", "old_or_repost"}
        for penalty in penalties
    )

    return {
        "eligible": eligible,
        "score": score,
        "penalties": penalties,
        "status": (
            "VERY_STRONG_CANDIDATE" if score >= 35 else
            "STRONG_CANDIDATE" if score >= 25 else
            "POSSIBLE_ANNOUNCEMENT" if score >= 15 else
            "NEEDS_REVIEW"
        ),
        "missing_required": [],
        "matched_keywords": matched,
        "expected_month_alias": month_alias,
    }
