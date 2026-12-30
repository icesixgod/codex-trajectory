"""Official pricing sync, offline behavior and price-sensitive projection caches."""

from __future__ import annotations

import io
import json
import os
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from codex_trajectory import pricing_sync as sync
from codex_trajectory.pricing import (
    BUNDLED_PRICING,
    ModelPrice,
    canonical_priced_model,
    estimate_usage_cost,
)
from codex_trajectory.tools import call_tool, tool_definitions
from conftest import rollout_events, write_rollout

TOOL = "sync_codex_trajectory_pricing"
STAMP = "2027-01-03"
# Synthetic rows in the three formats used by the public Markdown page.
PAGE = """# Pricing
Prices per 1M tokens.
Standard

### Standard pricing data

|Model| Short context input | Short context output | Short context cached input |Long context input|
| --- | --- | --- | --- | --- |
| gpt-5.6-sol | $6.00 | $32 | $0.60 | $12 |
| gpt-5.5-pro (<272K context length) | $30 | $180 | - | $60 |
| gpt-new | $1 | $5 | $0.00000001 | $2 |

| Model | Cached input | Output | Input |
| --- | --- | --- | --- |
| gpt-5.2 | $0.175 | $14 | $1.75 |

Fast
### Fast pricing data
| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-new | $2 | $10 | $0.2 |

Images
Standard
### Grouped Pricing Table data
| Model | Modality | Input | Output | Cached input |
| --- | --- | --- | --- | --- |
| gpt-image | Image | $123 | $99 | - |

Specialized models
Prices per 1M tokens.
Standard
### Grouped Pricing Table data
| Category | Model | Input | Output | Cached input | 30m write |
| --- | --- | --- | --- | --- | --- |
| Legal | gpt-new-law (short context) | $8 | $40 | $0.4 | $10 |
| Legal | gpt-new-law (long context) | $16 | $60 | $0.8 | $20 |
| Codex | gpt-5.3-codex | $1.75 | $14 | $0.175 | - |
| Embedding | text-embedding-3-small | $0.02 | - | - | - |
| Moderation | omni-moderation-latest | Free | - | - | - |

Fast
### Grouped Pricing Table data
| Category | Model | Input | Output | Cached input |
| --- | --- | --- | --- | --- |
| Codex | gpt-5.3-codex | $3.50 | $28 | $0.35 |
"""


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch, codex_home: Path) -> Mock:
    """No test may access the network or the real plugin cache."""
    monkeypatch.setattr(sync, "_today", lambda: STAMP)
    opener = Mock()
    opener.return_value.open.side_effect = AssertionError("Unexpected pricing request")
    monkeypatch.setattr(sync, "build_opener", opener)
    return opener


def test_selects_standard_short_context_text_columns() -> None:
    prices = sync.parse_standard_prices(PAGE)
    assert set(prices) == {
        "gpt-5.6-sol",
        "gpt-5.5-pro",
        "gpt-new",
        "gpt-5.2",
        "gpt-new-law",
        "gpt-5.3-codex",
    }
    assert prices["gpt-5.5-pro"].cached_input is None
    assert prices["gpt-new"] == ModelPrice(Decimal(1), Decimal("0.00000001"), Decimal(5))
    assert prices["gpt-new-law"] == ModelPrice(Decimal(8), Decimal("0.4"), Decimal(40))
    for model in ("gpt-5.2", "gpt-5.3-codex"):
        assert prices[model] == BUNDLED_PRICING.prices[model]


@pytest.mark.parametrize(
    "page",
    [
        "<html>Access denied</html>",
        PAGE.split("Specialized models")[0],
        PAGE.replace("Short context input", "Short context output"),
        PAGE.replace("Prices per 1M tokens.", "Prices per 1K tokens.", 1),
        PAGE.replace("$6.00", "6.00"),
        PAGE.replace("$6.00", "$NaN"),
        PAGE.replace("$6.00", "$0"),
        PAGE.replace("$6.00", "$-6.00"),
        PAGE.replace("$6.00", "$1e1000000000"),
        PAGE.replace("$6.00 | $32", "$6.00"),
        PAGE.replace("gpt-new-law", "gpt-new"),
        PAGE.replace("gpt-new-law", "gpt-bad/name"),
    ],
)
def test_rejects_incomplete_ambiguous_or_invalid_tables(page: str) -> None:
    with pytest.raises(ValueError):
        sync.parse_standard_prices(page)


def test_only_explicit_empty_app_call_fetches_fixed_public_document(offline: Mock) -> None:
    descriptor = next(tool for tool in tool_definitions() if tool["name"] == TOOL)
    assert descriptor["_meta"] == {"ui": {"visibility": ["app"]}, "openai/visibility": "private"}
    assert descriptor["annotations"]["readOnlyHint"] is False
    assert descriptor["annotations"]["openWorldHint"] is True
    assert descriptor["inputSchema"] == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
    for args in ({"sessionId": "session-alpha"}, {"url": "https://example.invalid"}, []):
        assert call_tool(TOOL, args)["isError"]
    call_tool("get_codex_trajectory", {"sessionId": "session-alpha"})
    call_tool("get_codex_trajectory_update", {"sessionId": "session-alpha"})
    offline.assert_not_called()
    assert not sync.pricing_path().exists()

    response = io.BytesIO(PAGE.encode())
    response.status = 200
    response.headers = {"Content-Length": str(len(PAGE.encode()))}
    offline.return_value.open.side_effect = None
    offline.return_value.open.return_value = response
    result = call_tool(TOOL, {}, metadata={"threadId": "private-thread"})
    assert result["structuredContent"] == {
        "pricingUpdatedAt": STAMP,
        "modelCount": 6,
        "changedCount": 3,
    }
    offline.assert_called_once_with(sync._NoRedirects)
    assert sync._NoRedirects().redirect_request() is None
    request = offline.return_value.open.call_args.args[0]
    assert request.get_method() == "GET" and request.data is None
    assert request.full_url == "https://developers.openai.com/api/docs/pricing.md"
    assert request.header_items() == [("Accept", "text/markdown")]
    assert offline.return_value.open.call_args.kwargs["timeout"] == sync.TIMEOUT_SECONDS
    assert response.closed
    cache = sync.pricing_path()
    assert set(json.loads(cache.read_bytes())) == {"schemaVersion", "pricingUpdatedAt", "rates"}
    assert "private-thread" not in cache.read_text()
    assert "session-alpha" not in cache.read_text()
    if os.name != "nt":
        assert cache.stat().st_mode & 0o777 == 0o600
    with sync.local_pricing():
        assert canonical_priced_model("gpt-new") == "gpt-new"
        assert canonical_priced_model("gpt-new-preview") is None
        assert canonical_priced_model("gpt-5.3-codex-spark") is None
        assert canonical_priced_model("gpt-5") == "gpt-5"  # no longer on the pricing page
        usage = {"input_tokens": 1_000_000, "cached_input_tokens": 1_000_000, "output_tokens": 0}
        assert estimate_usage_cost("gpt-new", usage)["totalUsd"] == 1e-8
        assert estimate_usage_cost("gpt-5.6", usage)["totalUsd"] == 0.6
    assert canonical_priced_model("gpt-new") is None


@pytest.mark.parametrize("failure", ["network", "format", "write", "size", "short", "status"])
def test_failure_preserves_last_valid_rates(
    offline: Mock, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    with monkeypatch.context() as setup:
        setup.setattr(sync, "_download_pricing", lambda: PAGE)
        sync.sync_pricing()
    cache = sync.pricing_path()
    original = cache.read_bytes()
    if failure == "network":
        offline.return_value.open.side_effect = TimeoutError("sensitive proxy address")
    else:
        raw = PAGE.replace("$6.00", "$7.00").encode()
        if failure == "format":
            raw = b"invalid sensitive document"
        if failure == "size":
            raw += b" " * sync.MAX_PAGE_BYTES
        if failure == "write":
            monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("sensitive file")))
        response = io.BytesIO(raw)
        response.status = 206 if failure == "status" else 200
        response.headers = {"Content-Length": "9999"} if failure == "short" else {}
        offline.return_value.open.side_effect = None
        offline.return_value.open.return_value = response
    result = call_tool(TOOL, {})
    assert result["isError"]
    assert "sensitive" not in json.dumps(result)
    assert cache.read_bytes() == original
    assert sync.load_pricing().prices["gpt-5.6"].input == Decimal(6)
    assert list(cache.parent.iterdir()) == [cache]


@pytest.mark.parametrize(
    "change",
    [
        {"schemaVersion": True},
        {"pricingUpdatedAt": "2026-11-19"},
        {"pricingUpdatedAt": "2032-01-01"},
        {"pricingUpdatedAt": "2026-12-32"},
        {"rates": {"gpt-new": ["1", "0.2"]}},
        {"rates": {"gpt-new": ["1", "NaN", "3"]}},
        {"rates": {"gpt-new": ["1", True, "3"]}},
        {"rates": {"unknown/name": ["1", None, "3"]}},
    ],
)
def test_cache_must_be_valid_and_at_least_as_new_as_bundled(change: dict[str, object]) -> None:
    cache = sync.pricing_path()
    cache.parent.mkdir()
    state = {"schemaVersion": 1, "pricingUpdatedAt": STAMP, "rates": {"gpt-new": ["1", None, "3"]}}
    cache.write_text(json.dumps({**state, **change}))
    assert sync.load_pricing() is BUNDLED_PRICING


def test_price_changes_invalidate_turn_page_subagent_and_live_caches(
    codex_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = rollout_events("root")
    parent[1]["payload"]["model"] = "gpt-5.6"
    child = rollout_events("agent-1")
    child[1]["payload"]["model"] = "gpt-new"
    write_rollout(codex_home / "sessions/rollout-root.jsonl", parent)
    write_rollout(codex_home / "archived_sessions/rollout-child.jsonl", child)
    args = {"sessionId": "root"}
    before = call_tool("get_codex_trajectory", args)
    assert before["structuredContent"]["stats"]["cost"]["coverage"] == "partial"
    assert before["structuredContent"]["turns"][0]["cost"]["totalUsd"] == 0.0008
    revision = before["_meta"]["codex-trajectory/revision"]
    monkeypatch.setattr(sync, "_download_pricing", lambda: PAGE)
    sync.sync_pricing()
    first = call_tool("get_codex_trajectory_update", {**args, "revision": revision})[
        "structuredContent"
    ]
    assert first["unchanged"] is False
    assert first["trajectory"]["stats"]["cost"]["coverage"] == "complete"
    assert first["trajectory"]["stats"]["cost"]["totalUsd"] == 0.00107
    assert first["trajectory"]["turns"][0]["cost"]["totalUsd"] == 0.00092
    assert first["trajectory"]["stats"]["cost"]["pricingUpdatedAt"] == STAMP
    assert sync.sync_pricing()["changedCount"] == 0
    next_args = {**args, "revision": first["revision"]}
    assert call_tool("get_codex_trajectory_update", next_args)["structuredContent"]["unchanged"]

    # Even two syncs on the same date can return different prices.
    monkeypatch.setattr(sync, "_download_pricing", lambda: PAGE.replace("$6.00", "$9.00"))
    assert sync.sync_pricing()["changedCount"] == 1
    second = call_tool("get_codex_trajectory_update", next_args)["structuredContent"]
    assert not second["unchanged"]
    assert second["trajectory"]["stats"]["cost"]["totalUsd"] == 0.00137
    page = call_tool("show_codex_trajectory", {**args, "detailLevel": "full", "beforeRecord": 6})
    assert page["structuredContent"]["turns"][0]["cost"]["totalUsd"] == 0.00122
    assert (
        page["structuredContent"]["stats"]["tokens"]
        == before["structuredContent"]["stats"]["tokens"]
    )
    sync.pricing_path().unlink()
    restored = call_tool("open_codex_trajectory", {}, metadata={"thread_id": "root"})
    assert (
        restored["structuredContent"]["stats"]["cost"]
        == before["structuredContent"]["stats"]["cost"]
    )
