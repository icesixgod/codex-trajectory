"""Explicitly refresh standard text-token rates from OpenAI's public pricing tables."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .filesystem import read_private_json, write_private_json
from .pricing import (
    BUNDLED_PRICING,
    PRICING_SOURCE,
    ModelPrice,
    PricingSnapshot,
    current_pricing,
)
from .sessions import codex_home

MAX_PAGE_BYTES = 512 * 1024
MAX_CACHE_BYTES = 128 * 1024
MAX_MODELS = 512
TIMEOUT_SECONDS = 10
_MODEL_ID = re.compile(r"(?=.{2,96}$)(?:(?:gpt|codex|chat)-[a-z0-9]+|o[0-9]+)(?:[.-][a-z0-9]+)*")
_RATE = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,8})?")


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _download_pricing() -> str:
    """GET a fixed public document. Never send task, model or account data."""
    request = Request(PRICING_SOURCE + ".md", headers={"Accept": "text/markdown"})
    deadline = time.monotonic() + TIMEOUT_SECONDS
    try:
        with build_opener(_NoRedirects).open(request, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise OSError("Unexpected pricing response.")
            body = bytearray()
            while chunk := response.read1(64 * 1024):
                if time.monotonic() > deadline or len(body) + len(chunk) > MAX_PAGE_BYTES:
                    raise OSError("Pricing download exceeded its limits.")
                body.extend(chunk)
            length = response.headers.get("Content-Length")
            if length is not None and length != str(len(body)):
                raise OSError("Incomplete pricing response.")
            return body.decode("utf-8")
    except HTTPError as error:
        error.close()
        raise


def _rate(value: Any) -> Decimal:
    if not isinstance(value, str) or not _RATE.fullmatch(value):
        raise ValueError("Invalid token rate.")
    rate = Decimal(value)
    if rate <= 0:
        raise ValueError("Invalid token rate.")
    return rate


def _usd(cell: str) -> Decimal:
    if not cell.startswith("$"):
        raise ValueError("Expected a USD price.")
    return _rate(cell[1:])


def parse_standard_prices(markdown: str) -> dict[str, ModelPrice]:
    """Read the flagship and specialized Standard sections, by column name, never position."""
    prices: dict[str, ModelPrice] = {}
    units = previous = ""
    section = ""
    headers: list[str] = []
    tables: set[str] = set()
    for raw in markdown.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not line.startswith("|"):
            headers = []
            section = ""
            if units == "Prices per 1M tokens." and previous == "Standard":
                if line == "### Standard pricing data":
                    section = "flagship"
                elif line == "### Grouped Pricing Table data":
                    section = "specialized"
            units, previous = previous, line
            continue
        if not section:
            continue
        cells = [cell.strip() for cell in line[1:-1].split("|")]
        if "Model" in cells:
            # Image and audio tables have per-modality rates, not text model rates.
            if section == "specialized" and "Category" not in cells:
                section = ""
                continue
            headers = [column.lower() for column in cells]
            if len(set(headers)) != len(headers):
                raise ValueError("Ambiguous pricing columns.")
            continue
        if not headers or len(cells) != len(headers) or not line.endswith("|"):
            raise ValueError("Incomplete pricing table.")
        if cells[0].startswith("---"):
            continue
        row = dict(zip(headers, cells, strict=True))
        model = row["model"]
        if row.get("category") in {"Embedding", "Moderation"}:
            continue
        if model.endswith(" (long context)"):
            continue
        model = model.removesuffix(" (short context)").removesuffix(" (<272K context length)")
        if not _MODEL_ID.fullmatch(model):
            raise ValueError("Unrecognized model ID.")
        prefix = "short context " if "short context input" in row else ""
        input_cell = row.get(prefix + "input", "")
        cached_cell = row.get(prefix + "cached input", "")
        output_cell = row.get(prefix + "output", "")
        price = ModelPrice(
            _usd(input_cell), None if cached_cell == "-" else _usd(cached_cell), _usd(output_cell)
        )
        if model in prices and prices[model] != price:
            raise ValueError("Conflicting standard prices.")
        prices[model] = price
        tables.add("short" if prefix else section)

    if not {"short", "flagship", "specialized"}.issubset(tables) or len(prices) > MAX_MODELS:
        raise ValueError("Incomplete standard prices.")
    return prices


def pricing_path() -> Path:
    return codex_home() / "codex-trajectory" / "pricing-v1.json"


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def load_pricing() -> PricingSnapshot:
    """Read once per request so other running panels pick up atomic replacements."""
    state = read_private_json(pricing_path(), MAX_CACHE_BYTES)
    if (
        not isinstance(state, dict)
        or set(state) != {"schemaVersion", "pricingUpdatedAt", "rates"}
        or type(state["schemaVersion"]) is not int
        or state["schemaVersion"] != 1
    ):
        return BUNDLED_PRICING
    stamp, rates = state["pricingUpdatedAt"], state["rates"]
    if (
        not isinstance(stamp, str)
        or not BUNDLED_PRICING.updated_at <= stamp <= _today()
        or not isinstance(rates, dict)
        or not 0 < len(rates) <= MAX_MODELS
    ):
        return BUNDLED_PRICING
    prices = dict(BUNDLED_PRICING.prices)
    try:
        if date.fromisoformat(stamp).isoformat() != stamp:
            return BUNDLED_PRICING
        for model, values in rates.items():
            if not _MODEL_ID.fullmatch(model) or not isinstance(values, list) or len(values) != 3:
                return BUNDLED_PRICING
            raw_input, cached, output = values
            prices[model] = ModelPrice(
                _rate(raw_input), None if cached is None else _rate(cached), _rate(output)
            )
    except ValueError:
        return BUNDLED_PRICING
    # The published gpt-5.6 alias routes to Sol.
    prices["gpt-5.6"] = prices["gpt-5.6-sol"]
    if prices == BUNDLED_PRICING.prices:
        revision = stamp
    else:
        revision = hashlib.sha256(json.dumps(state, sort_keys=True).encode("ascii")).hexdigest()
    return PricingSnapshot(prices, stamp, revision)


@contextmanager
def local_pricing() -> Iterator[None]:
    token = current_pricing.set(load_pricing())
    try:
        yield
    finally:
        current_pricing.reset(token)


def sync_pricing() -> dict[str, Any]:
    """Validate before replacing the last usable local table. Keep historical rates."""
    try:
        published = parse_standard_prices(_download_pricing())
    except (OSError, HTTPException, ValueError) as error:
        raise ValueError("Could not download or verify OpenAI pricing.") from error

    current = load_pricing()
    stamp = _today()
    if stamp < current.updated_at:
        raise ValueError("Check the system date before updating prices.")
    changed = sum(price != current.prices.get(model) for model, price in published.items())
    prices = {**current.prices, **published}
    if len(prices) > MAX_MODELS:
        raise ValueError("Too many pricing entries.")
    rates = {
        model: [
            format(p.input, "f"),
            format(p.cached_input, "f") if p.cached_input is not None else None,
            format(p.output, "f"),
        ]
        for model, p in prices.items()
        if model != "gpt-5.6"
    }
    write_private_json(
        pricing_path(),
        {"schemaVersion": 1, "pricingUpdatedAt": stamp, "rates": rates},
        MAX_CACHE_BYTES,
    )
    return {"pricingUpdatedAt": stamp, "modelCount": len(published), "changedCount": changed}
