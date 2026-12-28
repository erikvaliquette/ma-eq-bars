"""Tests of the provider, loaded by a real server."""

from typing import TYPE_CHECKING, cast

from music_assistant_models.enums import ProviderTier

from music_assistant.mass import MusicAssistant
from music_assistant.models.plugin import PluginProvider
from tests import DOMAIN

if TYPE_CHECKING:
    from ma_eq_bars.provider import EqBarsProvider


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_provider_instance(mass: MusicAssistant) -> None:
    """An added provider instance is a plugin provider with its config entries."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    # the server imports this repo's provider as music_assistant.providers.<domain>, a
    # different module object than the local ma_eq_bars package, so assert isinstance
    # against the shared base class and only use the local class as a type
    assert isinstance(provider, PluginProvider)
    eq_bars = cast("EqBarsProvider", provider)
    entries = await eq_bars.get_config_entries()
    keys = {entry.key for entry in entries}
    assert {"bars", "min_freq", "max_freq", "smoothing", "bar_color", "bar_color_peak"} <= keys
    assert eq_bars.bars == 32
    assert eq_bars.min_freq == 40
    assert eq_bars.max_freq == 16000
    assert eq_bars.bar_color == "#3388ff"
    assert eq_bars.bar_color_peak == "#88ccff"
