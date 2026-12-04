import pytest

from naukri_bot.locations import matches_preferred_location


@pytest.mark.parametrize("separator", [" or ", ", ", "/", " AND "])
@pytest.mark.parametrize("city", ["Bangalore", "Gurugram"])
def test_either_listed_city_can_match(separator: str, city: str) -> None:
    assert matches_preferred_location(f"Bengaluru{separator}Gurgaon", ["Kochi", city])


@pytest.mark.parametrize(("location", "preferred"), [
    ("Hybrid - Bangalore, Karnataka, India", [" Bengaluru "]),
    ("Gurugram (Haryana)", ["Gurgaon"]),
    ("Gurugram", ["Gurgaon/Gurugram"]),
    ("Gurgaon/Gurugram", ["Gurgaon/Gurugram"]),
    ("Bangalore", ["Bangalore / Bengaluru"]),
    ("Pune (Remote only)", ["Remote"]),
    ("Pune (100% Remote)", ["Remote"]),
    ("Pune - On-site", ["pune"]),
    ("Navi   Mumbai (Hybrid)", ["NAVI MUMBAI"]),
    ("Bengaluru", ["Bangalore, Karnataka, India"]),
    ("India", ["India"]),
    ("Remote India", ["Remote"]),
    ("Work from home", ["remote"]),
    ("", ["Unspecified"]),
    ("N/A", ["Unspecified"]),
    ("Unknown", ["Unknown"]),
])
def test_matches_explicit_preference(location: str, preferred: list[str]) -> None:
    assert matches_preferred_location(location, preferred)


@pytest.mark.parametrize(("location", "preferred"), [
    ("Greater Noida", ["Noida"]),
    ("Navi Mumbai", ["Mumbai"]),
    ("Mumbai", ["Navi Mumbai"]),
    ("Delhi NCR", ["Gurgaon", "Noida"]),
    ("Pune (travel to Mumbai or Delhi)", ["Delhi", "Mumbai"]),
    ("India", ["Bangalore"]),
    ("Remote India", ["Bengaluru, Karnataka, India"]),
    ("Remote", ["Hyderabad"]),
    ("Pune (Remote)", ["Pune"]),
    ("Pune (Remote only)", ["Pune"]),
    ("Pune (100% Remote)", ["Pune"]),
    ("Remote - Pune", ["Pune"]),
    ("Unknown", ["Pune"]),
    ("", ["Pune", " "]),
    ("Mumbai, Maharashtra, India", ["Pune, Maharashtra, India"]),
    ("Pune", []),
])
def test_rejects_without_a_listed_preference(location: str, preferred: list[str]) -> None:
    assert not matches_preferred_location(location, preferred)
