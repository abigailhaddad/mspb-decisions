"""What the Board did, read from the capitalised verbs of its operative sentences. No model.

MSPB writes the operative sentence of an order with capitals ("we DENY the petition for review and AFFIRM the
initial decision"), so a few regular expressions read it. `disposition(text)` returns
    {"petition": "denied" | "granted" | "dismissed" | "",
     "initial_decision": [subset of "affirmed", "vacated", "reversed", "remanded"]}
`petition` is "" when no such sentence is found (about one nonprecedential order in five on the 2026-12-12
snapshot: stay orders, lack-of-quorum orders, requests for review under 5 U.S.C. 7121, some settlements).
The text is the PDF's text layer, which interleaves footnote text with the sentence it interrupts, so the footnote
every nonprecedential order carries is cut out first.
"""
import re

_VERB = r"(?:DENY|DENIED|GRANT|GRANTED|DISMISS|DISMISSED|VACATE|VACATED|REMAND|REMANDED|AFFIRM|AFFIRMED|REVERSE|REVERSED|FORWARD)"
_OP = re.compile(r"\b(?:we|is|are|hereby)\s+(?:(?:hereby|now|therefore)\s+)?%s\b" % _VERB)
_FN_START = "A nonprecedential order is one that the Board has determined"
_FN_END = "serve as precedent"
_PFR = r"petitions? for review"
_PARTY = r"(?:(?:appellant|agency|petitioner|Director)s?[’']s?\s+)?"


def drop_footnote(text):
    out = text or ""
    i = out.find(_FN_START)
    while i != -1:
        j = out.find(_FN_END, i)
        if j == -1 or j - i > 1200:
            break
        end = j + len(_FN_END)
        if out[end:end + 1] == ".":
            end += 1
        head = re.sub(r"\s\d{1,2}\s*$", " ", out[:i])   # the footnote's own number, just before it
        out = head + " " + out[end:]
        i = out.find(_FN_START)
    return out


def operative_sentences(text, limit=60000):
    t = " ".join(drop_footnote((text or "")[:limit]).split())
    return [x.strip() for x in re.split(r"(?<=[.;])\s+", t) if _OP.search(x)]


def petition(sentences):
    s = " ".join(sentences)
    for label, verb, passive in (("denied", "DENY", "DENIED"), ("dismissed", "DISMISS", "DISMISSED"),
                                 ("granted", "GRANT", "GRANTED")):
        if re.search(r"\bwe %s the %s%s\b|\b%s (?:is|are) %s\b" % (verb, _PARTY, _PFR, _PFR, passive), s):
            return label
    return ""


def initial_decision(sentences):
    s = " ".join(sentences)
    return [w for w, rx in (("affirmed", r"AFFIRM(?:ED)?"), ("vacated", r"VACATE(?:D)?"),
                            ("reversed", r"REVERSE(?:D)?"), ("remanded", r"REMAND(?:ED)?")) if re.search(r"\b%s\b" % rx, s)]


def disposition(text):
    sents = operative_sentences(text)
    return {"petition": petition(sents), "initial_decision": initial_decision(sents)}
