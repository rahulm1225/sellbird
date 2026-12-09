"""channels.email.min_write_score must not stop Sellbird from prospecting.

The Writer skips a prospect scored below the threshold and leaves it 'new'.
The heartbeat counted every 'new' prospect with a deliverable email as
writable, so two low-scored ones made it choose write_campaign every cycle,
the Writer skipped them every cycle, and Scout never ran again. The backfill
pass made that likely: it saved the contacts it found without scoring them,
so every one sat at 0, below any threshold.
"""

from types import SimpleNamespace

import pytest
import pytest_asyncio

from sellbird.agents.scout import Scout
from sellbird.config import ComplianceConfig, min_write_score
from sellbird.main import decide_next_action
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager


def config(threshold=None):
    email = {"provider": "gmail", "require_approval": True}
    if threshold is not None:
        email["min_write_score"] = threshold
    return SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(**email)))


@pytest_asyncio.fixture
async def state(tmp_path):
    state = StateManager(str(tmp_path / "min-score.db"))
    await state.init_db()
    return state


async def add(state, n, score):
    await state.add_prospect(Prospect(
        first_name=f"P{n}", last_name="Doe", title="Owner", company=f"Co{n}",
        email=f"p{n}@co{n}.example", email_status="verified", score=score,
    ))


def test_the_threshold_helper():
    assert min_write_score(config()) == 0
    assert min_write_score(config(60)) == 60
    assert min_write_score(config("not a number")) == 0
    assert min_write_score(config(-5)) == 0
    assert min_write_score(SimpleNamespace()) == 0


@pytest.mark.asyncio
async def test_the_summary_counts_only_prospects_at_or_above_the_threshold(state):
    await add(state, 1, 0)
    await add(state, 2, 59)
    await add(state, 3, 60)
    await add(state, 4, 90)
    assert (await state.get_state_summary())["writable_prospects"] == 4
    assert (await state.get_state_summary(min_score=60))["writable_prospects"] == 2


@pytest.mark.asyncio
async def test_prospects_below_the_threshold_lead_back_to_prospecting(state):
    await add(state, 1, 0)
    await add(state, 2, 40)
    cfg = config(60)
    summary = await state.get_state_summary(min_score=min_write_score(cfg))
    assert await decide_next_action(None, state, cfg, summary=summary) == "prospect"
    # Without a summary, the heartbeat builds one with the same threshold.
    assert await decide_next_action(None, state, cfg) == "prospect"


@pytest.mark.asyncio
async def test_one_prospect_at_the_threshold_is_written_for(state):
    await add(state, 1, 0)
    await add(state, 2, 75)
    cfg = config(60)
    assert await decide_next_action(None, state, cfg) == "write_campaign"


@pytest.mark.asyncio
async def test_no_threshold_writes_for_everyone_as_before(state):
    await add(state, 1, 0)
    assert await decide_next_action(None, state, config()) == "write_campaign"


class BackfillState:
    def __init__(self):
        self.added = []

    async def companies_needing_prospects(self, limit=10, **kw):
        return [{"id": "c1", "domain": "lantern.example", "name": "Lantern",
                 "industry": "Software"}]

    async def mark_prospects_checked(self, company_id):
        pass

    async def add_prospect(self, prospect):
        self.added.append(prospect)
        return f"p{len(self.added)}"


@pytest.mark.asyncio
async def test_backfilled_contacts_are_scored_before_they_are_saved():
    cfg = SimpleNamespace(
        icp=SimpleNamespace(titles=["Founder"], industries=["Software"], geography=[]),
        channels=SimpleNamespace(linkedin=SimpleNamespace(enabled=False)),
        compliance=ComplianceConfig(do_not_contact=[]),
    )
    scout = Scout(brain=None, state=BackfillState(), config=cfg,
                  env=SimpleNamespace(hunter_api_key=""))
    found = Prospect(first_name="Sam", last_name="Doe", title="Founder", company="Lantern",
                     email="sam@lantern.example", email_status="verified")

    async def contacts(company_id, domain, **kw):
        return [found]

    scored = []

    async def score(batch):
        scored.extend(batch)
        for p in batch:
            p.score = 82
        return batch

    scout._contacts_from_company = contacts
    scout._score_contacts = score
    assert await scout._prospect_via_known_companies() == 1
    assert scored == [found]
    assert [p.score for p in scout.state.added] == [82]
