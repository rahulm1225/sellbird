"""Tests for usage tracking: schema, pricing, result parsing, reconciliation, quota."""

import json
import os
import tempfile
from pathlib import Path

import pytest
import pytest_asyncio

from sellbird.brain import Brain
from sellbird.state import StateManager
from sellbird.integrations.quota import _parse_window, _token_from_json_blob


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = os.path.join(tmpdir, "test.db")
        sm = StateManager(db_path)
        await sm.init_db()
        yield sm


# ── usage_events table + aggregations ──


@pytest.mark.asyncio
async def test_record_usage_event_and_totals(state):
    ok = await state.record_usage_event(
        agent="writer", task="write_sequence", session_id="sess-1",
        model="claude-opus-4-8", input_tokens=100, output_tokens=500,
        cache_read_tokens=2000, cache_creation_tokens=300,
        cost_usd=0.05, duration_ms=1200, num_turns=1,
    )
    assert ok

    totals = await state.usage_totals()
    assert totals["today"]["calls"] == 1
    assert totals["today"]["output_tokens"] == 500
    assert totals["today"]["cost_usd"] == pytest.approx(0.05)
    assert totals["week"]["input_tokens"] == 100


@pytest.mark.asyncio
async def test_usage_by_agent_groups_and_counts_sessions(state):
    # Two model-rows from the SAME call (same session) → one "call"
    await state.record_usage_event(
        agent="scout", session_id="sess-a", model="claude-opus-4-8",
        output_tokens=10, cost_usd=0.01,
    )
    await state.record_usage_event(
        agent="scout", session_id="sess-a", model="claude-haiku-4-5",
        output_tokens=5, cost_usd=0.001,
    )
    await state.record_usage_event(
        agent="handler", session_id="sess-b", model="claude-opus-4-8",
        output_tokens=20, cost_usd=0.02,
    )

    rows = await state.usage_by_agent(days=7)
    by_name = {r["agent"]: r for r in rows}
    assert by_name["scout"]["calls"] == 1
    assert by_name["scout"]["output_tokens"] == 15
    assert by_name["handler"]["calls"] == 1


@pytest.mark.asyncio
async def test_request_key_dedup(state):
    first = await state.record_usage_event(
        request_key="msg_1:req_1", model="claude-opus-4-8",
        output_tokens=50, source="transcript",
    )
    second = await state.record_usage_event(
        request_key="msg_1:req_1", model="claude-opus-4-8",
        output_tokens=50, source="transcript",
    )
    assert first is True
    assert second is False  # unique index makes reconciliation idempotent

    totals = await state.usage_totals()
    assert totals["today"]["output_tokens"] == 50


# ── Brain result-JSON parsing ──


SAMPLE_RESULT = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "duration_ms": 1428,
    "num_turns": 1,
    "result": "Hello from Claude",
    "session_id": "f362e409-925c-4eb1-ba98-60484bb2dcf5",
    "total_cost_usd": 0.0182948,
    "usage": {"input_tokens": 10, "output_tokens": 51},
    "modelUsage": {
        "claude-haiku-4-5-20251001": {
            "inputTokens": 10, "outputTokens": 51,
            "cacheReadInputTokens": 17198, "cacheCreationInputTokens": 8155,
            "costUSD": 0.0182948,
        }
    },
}


def test_parse_result_payload_json():
    text, payload = Brain._parse_result_payload(json.dumps(SAMPLE_RESULT))
    assert text == "Hello from Claude"
    assert payload["session_id"] == "f362e409-925c-4eb1-ba98-60484bb2dcf5"


def test_parse_result_payload_plain_text_fallback():
    text, payload = Brain._parse_result_payload("just plain text output")
    assert text == "just plain text output"
    assert payload is None
    # A JSON response body that isn't a CLI result envelope stays verbatim
    text2, payload2 = Brain._parse_result_payload('{"intent": "interested"}')
    assert text2 == '{"intent": "interested"}'
    assert payload2 is None


@pytest.mark.asyncio
async def test_brain_records_usage_from_payload(state):
    brain = Brain(state)
    await brain._record_usage(
        SAMPLE_RESULT, agent="", task="", label="sellbird-scout-score"
    )
    rows = await state.usage_by_agent(days=1)
    assert len(rows) == 1
    assert rows[0]["agent"] == "scout"  # derived from the sellbird-* label
    assert rows[0]["output_tokens"] == 51
    assert rows[0]["cost_usd"] == pytest.approx(0.0182948, abs=1e-4)

    by_model = await state.usage_by_model(days=1)
    assert by_model[0]["model"] == "claude-haiku-4-5-20251001"


@pytest.mark.asyncio
async def test_usage_is_sellbird_only(state):
    """Sanity: the ledger only contains rows Sellbird's Brain wrote. There is
    no transcript scan to pull in other projects' Claude sessions."""
    import sellbird.usage as usage_mod
    assert not hasattr(usage_mod, "reconcile_transcripts")
    assert not hasattr(usage_mod, "parse_transcript_events")


# ── quota client helpers ──


def test_token_from_json_blob():
    blob = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-abc"}})
    assert _token_from_json_blob(blob) == "sk-ant-oat01-abc"
    assert _token_from_json_blob("not json") is None
    assert _token_from_json_blob(json.dumps({"other": 1})) is None


def test_parse_window():
    parsed = _parse_window({"utilization": 42.5, "resets_at": "2026-08-29T01:00:00Z"})
    assert parsed == {"utilization": 42.5, "resets_at": "2026-08-29T01:00:00Z"}
    assert _parse_window({"utilization": "bad"}) is None
    assert _parse_window(None) is None
    assert _parse_window({"utilization": 0})["utilization"] == 0.0


def test_quota_reads_only_the_default_login_without_a_config_dir(monkeypatch, tmp_path):
    from sellbird.integrations import quota
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert quota.keychain_service() == "Claude Code-credentials"


def test_quota_reads_the_config_dirs_own_login(monkeypatch, tmp_path):
    """Two accounts on one machine: the gauge must read the login Sellbird's
    claude -p runs on, never another account's keychain item."""
    import hashlib
    from sellbird.integrations import quota

    config = str(tmp_path / "second")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", config)
    mine = "Claude Code-credentials-" + hashlib.sha256(config.encode()).hexdigest()[:8]
    assert quota.keychain_service() == mine

    other = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-other"}})
    ours = json.dumps({"claudeAiOauth": {"accessToken": "sk-ant-oat01-ours"}})
    items = {"Claude Code-credentials": other, mine: ours}
    asked = []

    def fake_run(cmd, **kwargs):
        service = cmd[cmd.index("-s") + 1]
        asked.append(service)
        class R:
            returncode = 0 if service in items else 44
            stdout = items.get(service, "")
        return R()

    monkeypatch.setattr(quota.sys, "platform", "darwin")
    monkeypatch.setattr(quota.subprocess, "run", fake_run)
    assert quota.get_oauth_token() == "sk-ant-oat01-ours"
    assert asked == [mine]

    # Not logged in there yet: no token, rather than the other account's.
    del items[mine]
    assert quota.get_oauth_token() is None
