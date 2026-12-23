"""Company discovery rotates through the whole ICP and never repeats itself.

Before: every cycle sent the same three searches (the first two industries,
the first country, the company_size paragraph in quotes), so once their
answers were on file discovery found nothing and still paid for each search.
Now each search is every industry in every country, oldest first; a search
waits REQUERY_DAYS before running again, and then asks for a later page.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from sellbird.agents import scout as scout_mod
from sellbird.agents.scout import Scout

INDUSTRIES = ["Software / IT Services & SaaS", "Manufacturing", "Staffing & Recruitment"]
GEOS = ["United States", "United Kingdom"]
LONG_SIZE = "Startups and small companies, roughly 5-500 employees. " * 4


class FakeState:
    def __init__(self):
        self.settings = {}

    async def get_setting(self, key, default=""):
        return self.settings.get(key, default)

    async def set_setting(self, key, value):
        self.settings[key] = value

    async def company_exists(self, domain):
        return True     # every hit is already known: only the searches matter


def make_scout(industries=INDUSTRIES, geos=GEOS, size=LONG_SIZE):
    config = SimpleNamespace(icp=SimpleNamespace(
        industries=list(industries), geography=list(geos), company_size=size))
    scout = Scout(brain=None, state=FakeState(), config=config, env=SimpleNamespace())
    scout._seen_domains = set()
    scout.searched = []

    async def search(query, page=1):
        scout._queries_this_cycle += 1
        scout.searched.append((query, page))
        return [("https://known.example/", "")]
    async def no_page(url):
        return []
    scout._web_search = search
    scout._scrape_directory_page = no_page    # never a real fetch
    return scout


async def cycle(scout):
    scout._queries_this_cycle = 0
    await scout._find_companies_via_search()
    await scout._find_companies_via_directories()


def test_every_industry_is_searched_in_every_country():
    queries = make_scout()._build_company_search_queries()
    for industry in ["Software IT Services SaaS", "Manufacturing", "Staffing Recruitment"]:
        for geo in GEOS:
            assert f"{industry} companies in {geo}" in queries
            assert f"top {industry} companies {geo}" in queries
    assert len(queries) == len(set(queries)) == 2 * len(INDUSTRIES) * len(GEOS)


def test_no_label_is_quoted_and_a_long_size_is_left_out():
    queries = make_scout()._build_company_search_queries()
    assert not any('"' in q or "/" in q or "&" in q for q in queries)
    assert not any("employees" in q for q in queries)


def test_a_short_size_is_kept_as_plain_words():
    queries = make_scout(size="10-50 employees")._build_company_search_queries()
    assert "Manufacturing companies in United States 10-50 employees" in queries


def test_consecutive_searches_change_industry_and_country():
    pairs = make_scout()._icp_pairs()
    assert len(pairs) == len(set(pairs)) == len(INDUSTRIES) * len(GEOS)
    assert pairs[0][1] != pairs[1][1] and pairs[0][0] != pairs[1][0]


def test_no_geography_still_searches_each_industry():
    queries = make_scout(geos=[])._build_company_search_queries()
    assert "Manufacturing companies" in queries


@pytest.mark.asyncio
async def test_cycles_work_through_every_search_without_repeating():
    scout = make_scout()
    total = len(scout._build_company_search_queries()) + len(scout._build_directory_queries())
    for _ in range(total):     # more cycles than needed
        await cycle(scout)
    queries = [q for q, _ in scout.searched]
    assert len(queries) == len(set(queries)) == total
    assert all(page == 1 for _, page in scout.searched)
    # Everything ran this week: the next cycle spends nothing.
    before = len(scout.searched)
    await cycle(scout)
    assert len(scout.searched) == before


@pytest.mark.asyncio
async def test_a_search_comes_back_after_requery_days_on_the_next_page():
    scout = make_scout()
    await cycle(scout)
    first = scout.searched[0][0]
    import json
    log = json.loads(scout.state.settings[scout_mod.QUERY_LOG_KEY])
    old = datetime.now(timezone.utc) - timedelta(days=scout_mod.REQUERY_DAYS + 1)
    # Everything else is fresh, so only the aged search is due.
    for q in scout._build_company_search_queries() + scout._build_directory_queries():
        log.setdefault(q, {"runs": 1, "last": datetime.now(timezone.utc).isoformat()})
    log[first]["last"] = old.isoformat()
    scout.state.settings[scout_mod.QUERY_LOG_KEY] = json.dumps(log)
    scout.searched.clear()
    await cycle(scout)
    assert scout.searched == [(first, 2)]


@pytest.mark.asyncio
async def test_the_rotation_survives_a_restart():
    scout = make_scout()
    await cycle(scout)
    ran = {q for q, _ in scout.searched}
    again = make_scout()
    again.state = scout.state                 # same database, new process
    await cycle(again)
    assert ran.isdisjoint(q for q, _ in again.searched)


@pytest.mark.asyncio
async def test_a_damaged_log_starts_the_rotation_over():
    scout = make_scout()
    scout.state.settings[scout_mod.QUERY_LOG_KEY] = "not json"
    await cycle(scout)
    assert scout.searched[0] == (scout._build_company_search_queries()[0], 1)


# ── search phrases and cities ──

def focused(**icp):
    scout = make_scout()
    scout.config.icp.keyword_variants = {"Staffing & Recruitment": ["IT recruiter", "tech staffing agency"]}
    for key, value in icp.items():
        setattr(scout.config.icp, key, value)
    return scout


def test_phrases_run_first_in_every_country_and_city():
    scout = focused(search_cities=["Denver", "Leeds"])
    queries = scout._build_company_search_queries()
    focus = ["Staffing Recruitment Denver", "Staffing Recruitment Leeds"] + [
        f"{v} {p}" for v in ("IT recruiter", "tech staffing agency") for p in ("Denver", "Leeds", *GEOS)]
    assert sorted(queries[:len(focus)]) == sorted(focus)
    assert "Manufacturing Denver" not in queries          # no phrases of its own
    assert queries[len(focus):] == make_scout()._build_company_search_queries()


def test_cities_without_phrases_add_no_searches():
    scout = make_scout()
    scout.config.icp.search_cities = ["Denver"]
    assert scout._build_company_search_queries() == make_scout()._build_company_search_queries()


def test_every_search_knows_its_industry():
    scout = focused(search_cities=["Denver"])
    known = scout._query_industries()
    assert set(known) == set(scout._build_company_search_queries() + scout._build_directory_queries())
    assert known["IT recruiter Denver"] == "Staffing & Recruitment"
    assert known["top Software IT Services SaaS companies United States"] == "Software / IT Services & SaaS"


@pytest.mark.asyncio
async def test_a_found_company_gets_the_industry_that_was_searched():
    scout = focused(search_cities=["Denver"])

    async def unknown(domain):
        return False

    async def page(domain):
        return {"name": "Acme"}
    scout.state.company_exists = unknown
    scout._scrape_company_info = page
    scout._is_candidate_domain = lambda domain: True
    scout._queries_this_cycle = 0
    found = await scout._find_companies_via_search()
    assert found and {c["industry"] for c in found} == {"Staffing & Recruitment"}
