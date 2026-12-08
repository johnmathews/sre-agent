"""The offline IP-to-country lookup behind the weekly email's "Outside home" line (``src/report/countries.py``).

The countries pinned here are what the locked ``iptocc`` release says (3.3.197, RIR data of 2026-11-26): the country a
Regional Internet Registry assigned the block to. They are well-known resolvers and registry servers whose
assignment has not moved in years. If a dependency update ever changes one, check the registry before changing the
test: the lookup, not the address, is what this pins.
"""

from unittest.mock import patch

import pytest

from src.report import countries as countries_mod
from src.report.countries import UNKNOWN, count_countries, country_name


class TestCountryName:
    @pytest.mark.parametrize(
        ("ip", "country"),
        [
            ("8.8.8.8", "United States"),  # Google Public DNS
            ("1.1.1.1", "Australia"),  # APNIC's research block, lent to Cloudflare
            ("193.0.6.139", "Netherlands"),  # RIPE NCC
            ("217.160.0.1", "Germany"),  # IONOS
            ("2001:4860:4860::8888", "United States"),  # Google Public DNS, IPv6
        ],
    )
    def test_known_public_addresses(self, ip: str, country: str) -> None:
        assert country_name(ip) == country

    @pytest.mark.parametrize(
        "ip",
        [
            "10.0.0.1",  # private
            "127.0.0.1",  # loopback
            "::1",
            "203.0.113.7",  # documentation (RFC 5737)
            "2001:db8::1",  # documentation (RFC 3849)
            "not-an-ip",
            "",
        ],
    )
    def test_private_reserved_and_malformed_are_unknown(self, ip: str) -> None:
        assert country_name(ip) == UNKNOWN == "unknown"

    def test_names_come_from_the_iso_3166_table(self) -> None:
        names = countries_mod.country_names()
        assert len(names) > 240
        assert (names["NL"], names["DE"], names["US"]) == ("Netherlands", "Germany", "United States")

    def test_a_code_without_a_name_is_shown_as_the_code(self) -> None:
        with patch.object(countries_mod, "country_code", return_value="QZ"):
            assert country_name("8.8.8.8") == "QZ"


class TestCountCountries:
    def test_distinct_addresses_by_country_most_first_unknown_last(self) -> None:
        ips = ["8.8.8.8", "9.9.9.9", "193.0.6.139", "203.0.113.7", "1.1.1.1"]
        assert count_countries(ips) == [("United States", 2), ("Australia", 1), ("Netherlands", 1), (UNKNOWN, 1)]

    def test_nothing(self) -> None:
        assert count_countries([]) == []
