"""
EQ Bars Visualizer plugin for Music Assistant.

Reads the PCM Music Assistant already decodes for a playing player and relays
spectrum band levels over a WebSocket endpoint on the MA webserver. The MA web
frontend can render these frames as classic bouncing equalizer bars.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

from music_assistant.models.plugin import PluginProvider

from .provider import EqBarsProvider

SUPPORTED_FEATURES: set[ProviderFeature] = set()


async def setup(
    mass: MusicAssistant,
    manifest: ProviderManifest,
    config: ProviderConfig,
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return EqBarsProvider(mass, manifest, config, SUPPORTED_FEATURES)


__all__ = ["EqBarsProvider", "PluginProvider", "setup"]
