"""Shared tie-break for local departure times."""

import re


TOP_FARES = 3
_TIME = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")


def departure_preference(departure):
    if not _TIME.fullmatch(departure or ""):
        return 3
    if departure < "10:00":
        return 1
    return 0 if departure < "18:00" else 2


def itinerary_time_key(*departures):
    return tuple(sorted(map(departure_preference, departures), reverse=True))


def first_listed_departure(text):
    return next((line.strip() for line in text.splitlines() if _TIME.fullmatch(line.strip())), "")
