"""A spelling-only key for agency names, so the same agency written two ways in two boards' tables joins.

It does NOT decide who a component belongs to: "Department of the Army" and "Department of Defense" stay two keys, and two
offices with the same name stay one key only if the whole name matches (see `keys_by_name`, which a person should read before
the key is used for a join). Changes: case, "&" -> "and", "United States"/"U.S." -> dropped, "the" dropped, punctuation and
repeated spaces dropped, "Dept." -> "department".
"""
import re

_SUBS = [(r"&", " and "), (r"(?<!\w)u\.?\s?s\.?(?=\s)", " "), (r"\bunited states\b", " "), (r"\bdept\b\.?", "department"),
         (r"\bthe\b", " "), (r"[^a-z0-9 ]", " ")]


def agency_key(name):
    s = (name or "").lower()
    # "U.S. Postal Service" / "United States Postal Service" are one name; "US Army" is left alone (a different spelling, not a variant)
    for pat, rep in _SUBS:
        s = re.sub(pat, rep, s)
    return " ".join(s.split())


def keys_by_name(names):
    """{key: sorted distinct spellings} for the keys that more than one spelling maps to: the list to read before joining."""
    out = {}
    for n in set(x for x in names if isinstance(x, str) and x.strip()):
        out.setdefault(agency_key(n), set()).add(n.strip())
    return {k: sorted(v) for k, v in out.items() if len(v) > 1}
