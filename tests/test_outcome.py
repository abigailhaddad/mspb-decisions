"""Operative-sentence reading, on sentences copied from published MSPB orders (dockets named in each case)."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import outcome as O

FOOT = ("1 A nonprecedential order is one that the Board has determined does not add significantly to the body of MSPB case "
        "law. Parties may cite nonprecedential orders, but such orders have no precedential value. In contrast, a "
        "precedential decision issued as an Opinion and Order has been identified by the Board as significant, and such "
        "decisions serve as precedent.")


def test_denied_and_affirmed():  # DC-1221-22-0615-W-1
    d = O.disposition("FINAL ORDER ¶1 Therefore, we DENY the petition for review and AFFIRM the initial decision, which is now the Board’s final decision.")
    assert d == {"petition": "denied", "initial_decision": ["affirmed"]}


def test_denied_then_modified_affirmance():  # SF-0752-20-0364-I-1
    d = O.disposition("Therefore, we DENY the petition for review. Except as expressly MODIFIED to find that the appellant did not "
                      "establish jurisdiction, we AFFIRM the initial decision.")
    assert d == {"petition": "denied", "initial_decision": ["affirmed"]}


def test_granted_vacated_remanded():
    d = O.disposition("For the reasons discussed below, we GRANT the appellant’s petition for review, VACATE the initial decision, and REMAND the case.")
    assert d == {"petition": "granted", "initial_decision": ["vacated", "remanded"]}


def test_dismissed_as_untimely():  # PH-0752-23-0082-I-1
    d = O.disposition("For the reasons set forth below, the appellant’s petition for review is DISMISSED as untimely filed without good cause shown.")
    assert d == {"petition": "dismissed", "initial_decision": []}


def test_footnote_inside_the_sentence_is_cut():  # the PDF text puts the footnote between "petition for" and "review"
    d = O.disposition("For the reasons discussed below, we GRANT the appellant’s petition for " + FOOT + " review, VACATE the initial decision.")
    assert d["petition"] == "granted"


def test_no_operative_sentence():
    assert O.disposition("The Board lacks a quorum. Nothing else.") == {"petition": "", "initial_decision": []}
    assert O.disposition(None) == {"petition": "", "initial_decision": []}


def test_lowercase_grant_in_the_boilerplate_is_not_read():
    assert O.disposition("Generally, we grant petitions such as this one only when the initial decision contains erroneous findings.")["petition"] == ""
