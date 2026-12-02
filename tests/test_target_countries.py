"""Prospects outside icp.geography's countries are never written for.

Startup and hiring searches don't filter by country, so companies from
markets the user never chose (and some where B2B cold email needs prior
consent) reached the Outbox. Where a company is based now comes from its
own site (a schema.org address, its legal form in the copyright line, a
country after "Address", a country-code domain); the Writer parks one based
elsewhere as out_of_area, the Scout skips it before spending lookups on it,
and the fit score is told the target countries. A non-local preset run from
a city no longer records that city as every hit's location.
"""

from types import SimpleNamespace

import pytest
import pytest_asyncio

from sellbird.agents.scout import Scout
from sellbird.agents.writer import OUT_OF_AREA_STATUS, Writer
from sellbird.collectors.discover import Business, DiscoveryQuery, _upsert
from sellbird.collectors.profile import ProfileCollector, country_name, site_country
from sellbird.config import ComplianceConfig
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.send_window import outside_targets, target_countries
from sellbird.state import StateManager


def icp_config(*geography, **extra):
    return SimpleNamespace(icp=SimpleNamespace(geography=list(geography), geo_coordinates={}), **extra)


# ── which countries the ICP targets ──

def test_target_countries_come_from_the_geography():
    cfg = icp_config("United States", "United Kingdom", "Dublin, Ireland", "United Arab Emirates", "Europe")
    assert target_countries(cfg) == {"US", "GB", "IE", "AE"}
    assert target_countries(icp_config()) == set()


def test_only_a_certain_country_outside_the_targets_rules_a_company_out():
    cfg = icp_config("United States", "United Kingdom")
    assert outside_targets(cfg, "Germany") == "DE"
    assert outside_targets(cfg, "Berlin, Germany") == "DE"
    assert outside_targets(cfg, "United Kingdom") == ""
    assert outside_targets(cfg, "") == ""            # unknown: never ruled out on a guess
    assert outside_targets(icp_config(), "Germany") == ""   # no geography: no check


# ── where a company says it is based ──

@pytest.mark.parametrize("domain, html, code", [
    ("acme.example", "<footer>© 2026 Acme GmbH. Made in Berlin.</footer>", "DE"),
    ("acme.example", "<footer>&copy; Acme B.V.</footer>", "NL"),
    ("acme.example", "<footer>Copyright 2026 Acme ApS</footer>", "DK"),
    ("acme.example", "<footer>Address: 1 Canal Street, 1012 AB Amsterdam, The Netherlands</footer>", "NL"),
    ("acme.example", '<script type="application/ld+json">{"address":{"addressCountry":"DK"}}</script>', "DK"),
    ("acme.example", '<script type="application/ld+json">{"addressCountry":{"@type":"Country","name":"Germany"}}</script>', "DE"),
    ("acme.de", "<p>Hello</p>", "DE"),
    ("acme.co.uk", "", "GB"),
])
def test_site_country_reads_what_the_company_says(domain, html, code):
    assert site_country(domain, html)[0] == code


@pytest.mark.parametrize("domain, html", [
    ("acme.example", "<p>Trusted by Lantern GmbH and Globex B.V.</p><footer>© 2026 Acme Inc</footer>"),
    ("acme.example", "<p>We serve clients in Germany, Denmark and the Netherlands.</p>"),
    ("acme.io", ""), ("acme.ai", ""), ("acme.do", ""), ("acme.example", ""),
])
def test_a_country_merely_mentioned_proves_nothing(domain, html):
    assert site_country(domain, html) == ("", "")


def test_country_names_read_back_as_the_same_country():
    from sellbird.send_window import country_for
    for code in ("GB", "US", "AE", "DE", "NL", "DK", "IE"):
        assert country_for(country_name(code)) == (code, True)


@pytest_asyncio.fixture
async def state(tmp_path):
    state = StateManager(str(tmp_path / "countries.db"))
    await state.init_db()
    return state


@pytest.mark.asyncio
async def test_profiling_saves_the_country_as_the_location_when_there_is_none(state):
    based = await state.add_company(Company(name="Acme", domain="acme.example"))
    placed = await state.add_company(Company(name="Lantern", domain="lantern.example", location="Dublin, Ireland"))
    collector = ProfileCollector(state)
    collector.countries = {based: "DE", placed: "DE"}
    collector.blurbs = {}
    await collector._save_blurb({"id": based, "domain": "acme.example"})
    await collector._save_blurb({"id": placed, "domain": "lantern.example"})
    assert (await state.get_company(based)).location == "Germany"
    assert (await state.get_company(placed)).location == "Dublin, Ireland"


# ── a non-local preset hit isn't located in the search city ──

@pytest.mark.asyncio
async def test_a_preset_hit_is_not_placed_in_the_search_city(state):
    biz = Business(name="Acme", domain="acme.example", provider="fake")
    cid, _ = await _upsert(state, biz, DiscoveryQuery(term="x", location="London, United Kingdom", preset="yc"))
    assert (await state.get_company(cid)).location == ""
    local = Business(name="Roofs", domain="roofs.example", provider="fake")
    cid, _ = await _upsert(state, local, DiscoveryQuery(term="roofer", location="Denver, CO"))
    assert (await state.get_company(cid)).location == "Denver, CO"


# ── the Writer parks, the Scout skips ──

class FakeBrain:
    async def think_json(self, *a, **kw):
        return None


@pytest.mark.asyncio
async def test_the_writer_parks_a_company_based_outside_the_targets(state):
    away = await state.add_company(Company(name="Acme", domain="acme.example", location="Germany"))
    home = await state.add_company(Company(name="Lantern", domain="lantern.example", location="United Kingdom"))
    unknown = await state.add_company(Company(name="Globex", domain="globex.example"))
    ids = {}
    for name, company_id in (("away", away), ("home", home), ("unknown", unknown)):
        ids[name] = await state.add_prospect(Prospect(
            first_name=name, last_name="Doe", title="CEO", company=name, company_id=company_id,
            email=f"{name}@{name}.example", email_status="verified", score=80))
    cfg = icp_config("United States", "United Kingdom")
    writer = Writer.__new__(Writer)
    writer.state, writer.config = state, cfg
    kept = await writer._park_out_of_area(await state.get_prospects_by_status("new"))
    assert sorted(p.first_name for p in kept) == ["home", "unknown"]
    assert (await state.get_prospect(ids["away"])).status == OUT_OF_AREA_STATUS
    # Parked, it no longer counts as writable, so prospecting isn't starved.
    assert (await state.get_state_summary())["writable_prospects"] == 2


class ScoutState:
    def __init__(self, location):
        self.location = location
        self.checked = []

    async def get_company(self, company_id):
        return SimpleNamespace(location=self.location)

    async def mark_prospects_checked(self, company_id):
        self.checked.append(company_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("location, skipped", [("Germany", True), ("United States", False), ("", False)])
async def test_the_scout_skips_a_company_based_outside_the_targets(location, skipped):
    cfg = SimpleNamespace(
        icp=SimpleNamespace(geography=["United States"], geo_coordinates={}, titles=[], industries=[]),
        channels=SimpleNamespace(linkedin=SimpleNamespace(enabled=False)),
        compliance=ComplianceConfig(do_not_contact=[]),
    )
    scout = Scout(brain=None, state=ScoutState(location), config=cfg, env=SimpleNamespace(hunter_api_key=""))
    assert await scout._skip_out_of_area({"id": "c1"}, "acme.example") is skipped
    assert scout.state.checked == (["c1"] if skipped else [])
