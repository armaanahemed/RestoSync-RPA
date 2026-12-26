"""Hybrid worker package (API adapters, Playwright RPA bots, local Voice KB sync)."""

from __future__ import annotations

from rpa_engine.workers.aggregator_bot import run_aggregator_bot
from rpa_engine.workers.api_adapters import run_petpooja_adapter, run_urbanpiper_adapter
from rpa_engine.workers.storefront_bot import run_storefront_bot
from rpa_engine.workers.voice_kb_sync import run_voice_kb_sync

__all__ = [
    "run_urbanpiper_adapter",
    "run_petpooja_adapter",
    "run_aggregator_bot",
    "run_storefront_bot",
    "run_voice_kb_sync",
]
