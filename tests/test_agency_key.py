"""agency_key: spellings of one name give one key; different agencies do not."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from agency_key import agency_key as k, keys_by_name


def test_postal_service_spellings():   # all four appear in the 2026-12-12 mirror
    assert len({k(x) for x in ["United States Postal Service", "U.S. Postal Service", "US Postal Service", "Us Postal Service"]}) == 1


def test_navy_army_spellings():
    assert k("Department of the Navy") == k("Department of Navy") == k("Dept. of the Navy") == k("DEPARTMENT OF NAVY")
    assert k("Department of the Army") == k("Dept of Army")


def test_ampersand():
    assert k("Department of Housing & Urban Development") == k("Department of Housing and Urban Development")


def test_different_agencies_stay_apart():
    assert k("Department of the Army") != k("Department of Defense")
    assert k("Department of the Navy") != k("Department of the Air Force")
    assert k("Office of Personnel Management") != k("Office of Management and Budget")


def test_blank_and_none():
    assert k(None) == "" and k("") == "" and k("(blank)") == "blank"


def test_keys_by_name_lists_only_merged_groups():
    g = keys_by_name(["Department of the Navy", "Department of Navy", "Department of Defense"])
    assert g == {"department of navy": ["Department of Navy", "Department of the Navy"]}
