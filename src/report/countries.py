"""Which country a visitor's IP address is in, offline, for the weekly email's "Outside home" line.

The code comes from ``iptocc``: the country a Regional Internet Registry (RIPE NCC, ARIN, APNIC, LACNIC, AFRINIC)
assigned the address block to, from the registries' public delegation files, embedded in the package's wheel. No
account, no key, no file to download and no network call at runtime; the data is as fresh as the locked release
(iptocc publishes one a night, and Dependabot's weekly lockfile update brings it in). A registry's country is where
the block is registered, not where the device is: it agrees with commercial geolocation for about 95% of IPv4
addresses, and a cloud or mobile network can be registered in another country than its user.

The English name comes from ``tzdata``'s ``iso3166.tab`` (public domain, the IANA time zone database's table of
ISO 3166 codes), so a code reads "Netherlands", not "NL". A private, reserved, documentation or malformed address
has no registry country and reads ``UNKNOWN``.
"""

from collections import Counter
from collections.abc import Iterable
from functools import cache
from importlib.resources import files

from iptocc import country_code

UNKNOWN = "unknown"


@cache
def country_names() -> dict[str, str]:
    """ISO 3166 alpha-2 code to English name, from ``tzdata/zoneinfo/iso3166.tab``."""
    text = files("tzdata").joinpath("zoneinfo", "iso3166.tab").read_text(encoding="utf-8")
    names: dict[str, str] = {}
    for line in text.splitlines():
        if line and not line.startswith("#"):
            code, _, name = line.partition("\t")
            names[code] = name
    return names


def country_name(ip: str) -> str:
    """The country's name for ``ip``, its code when the table has no name, or ``UNKNOWN``."""
    code = country_code(ip.strip())
    if not code:
        return UNKNOWN
    return country_names().get(code, code)


def count_countries(ips: Iterable[str]) -> list[tuple[str, int]]:
    """Distinct addresses per country: most first, then by name, ``UNKNOWN`` last."""
    counts = Counter(country_name(ip) for ip in set(ips))
    return sorted(counts.items(), key=lambda item: (item[0] == UNKNOWN, -item[1], item[0]))
