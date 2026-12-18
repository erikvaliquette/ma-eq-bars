"""Tests of the provider, loaded by a real server."""

from music_assistant_models.enums import ProviderTier

from music_assistant.mass import MusicAssistant
from music_assistant.models.plugin import PluginProvider
from tests import DOMAIN


async def test_provider_loads(mass: MusicAssistant) -> None:
    """The server loads the provider from this repository as a community provider."""
    assert mass.get_provider_manifest(DOMAIN).tier == ProviderTier.COMMUNITY


async def test_provider_instance(mass: MusicAssistant) -> None:
    """An added provider instance is a plugin provider with its config entries."""
    step = await mass.config.setup_provider(DOMAIN)
    assert step.result is not None
    provider = mass.get_provider(step.result["instance_id"])
    assert isinstance(provider, PluginProvider)
    entries = await provider.get_config_entries()
    keys = {entry.key for entry in entries}
    assert {"bars", "min_freq", "max_freq", "smoothing"} <= keys
    assert provider.bars == 32
    assert provider.min_freq == 40
    assert provider.max_freq == 16000
