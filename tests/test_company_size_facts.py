"""The Scout's fit score judges company size from what the company says.

Scoring used to see only a person's title and a company name, so a global
firm with dozens of offices and a ten-person boutique scored alike unless the
model happened to know the name. Profiling now keeps the company's own
description and the size facts it states (offices, countries, headcount,
revenue, founding year, a stock listing) as its description, and scoring
reads it.
"""

from types import SimpleNamespace

import pytest

from sellbird.agents.scout import Scout
from sellbird.collectors.profile import BLURB_MAX, ProfileCollector, company_blurb
from sellbird.config import ComplianceConfig
from sellbird.models.prospect import Prospect

BIG = ('<html><head><meta name="description" content="A global talent and workforce '
       'solutions company."></head><body><p>Founded in 2009, we are a $120 million '
       'organization with 25+ offices across 18+ countries and 600+ consultants.</p>'
       '<p>Listed on NASDAQ.</p></body></html>')
SMALL = ('<html><head><meta property="og:description" content="Boutique IT recruitment '
         'for fintech teams."></head><body>A team of 12 recruiters in one office.</body></html>')


def test_the_blurb_keeps_the_description_and_the_size_facts():
    blurb = company_blurb(BIG)
    assert blurb.startswith("A global talent and workforce solutions company.")
    for fact in ("25+ offices", "18+ countries", "600+ consultants", "$120 million",
                 "Founded in 2009", "NASDAQ"):
        assert fact in blurb


def test_the_about_page_adds_facts_the_homepage_lacks():
    home = '<html><head><meta name="description" content="Recruitment for engineers."></head></html>'
    about = "<html><body>We have grown to 15 offices in 9 countries.</body></html>"
    blurb = company_blurb(home, about)
    assert "Recruitment for engineers." in blurb
    assert "15 offices" in blurb and "9 countries" in blurb


def test_a_small_firm_reads_as_small():
    blurb = company_blurb(SMALL)
    assert "Boutique IT recruitment for fintech teams." in blurb
    assert "12 recruiters" in blurb


def test_nothing_to_say_is_empty_and_long_pages_are_capped():
    assert company_blurb("<html><body>Welcome.</body></html>") == ""
    assert company_blurb("") == ""
    many = "<html><body>" + " ".join(f"{n}+ offices {n} countries" for n in range(10, 99)) + "</body></html>"
    assert len(company_blurb(many)) <= BLURB_MAX


class DescriptionState:
    def __init__(self, existing=""):
        self.existing = existing
        self.saved = {}

    async def get_company(self, company_id):
        return SimpleNamespace(id=company_id, description=self.existing)

    async def set_company_description(self, company_id, text):
        self.saved[company_id] = text


@pytest.mark.asyncio
async def test_profiling_saves_the_blurb_as_the_description():
    state = DescriptionState()
    collector = ProfileCollector(state)
    collector.blurbs["c1"] = "Boutique IT recruitment | Size facts on its site: 12 recruiters"
    await collector._save_blurb({"id": "c1", "domain": "lantern.example"})
    assert state.saved == {"c1": "Boutique IT recruitment | Size facts on its site: 12 recruiters"}
    assert collector.blurbs == {}


@pytest.mark.asyncio
async def test_a_description_someone_else_wrote_is_kept():
    state = DescriptionState(existing="Written by the user")
    collector = ProfileCollector(state)
    collector.blurbs["c1"] = "From the homepage"
    await collector._save_blurb({"id": "c1", "domain": "lantern.example"})
    assert state.saved == {}


class ScoringBrain:
    def __init__(self):
        self.prompts = []

    async def think_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return [{"index": 1, "score": 30, "personalization": "x"},
                {"index": 2, "score": 85, "personalization": "y"}]


class CompanyState:
    companies = {
        "big": SimpleNamespace(description="A global workforce company | Size facts on its site: 25+ offices; 18+ countries"),
        "small": SimpleNamespace(description=""),
    }

    async def get_company(self, company_id):
        return self.companies.get(company_id)


def scout(brain):
    config = SimpleNamespace(
        icp=SimpleNamespace(titles=["CEO"], industries=["Staffing"], geography=[],
                            company_size="Boutique agencies; global firms score low"),
        product=SimpleNamespace(description="Remote developers"),
        channels=SimpleNamespace(linkedin=SimpleNamespace(enabled=False)),
        compliance=ComplianceConfig(do_not_contact=[]),
    )
    return Scout(brain=brain, state=CompanyState(), config=config,
                 env=SimpleNamespace(hunter_api_key=""))


@pytest.mark.asyncio
async def test_scoring_reads_what_each_company_says_about_itself():
    brain = ScoringBrain()
    big = Prospect(first_name="Sam", last_name="Doe", title="CEO", company="Globex",
                   company_id="big", industry="Staffing", email="sam@globex.example")
    small = Prospect(first_name="Ana", last_name="Roe", title="CEO", company="Lantern",
                     company_id="small", industry="Staffing", email="ana@lantern.example")
    scored = await scout(brain)._score_contacts([big, small])
    [prompt] = brain.prompts
    assert "Company, in its own words: A global workforce company" in prompt
    assert "25+ offices; 18+ countries" in prompt
    assert "Judge company size from the company's own words" in prompt
    # A company with no description adds nothing to its line.
    line = next(l for l in prompt.splitlines() if "Ana Roe" in l)
    assert "in its own words" not in line
    assert [p.company for p in scored] == ["Lantern", "Globex"]
