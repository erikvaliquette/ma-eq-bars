"""Provider implementation for the EQ Bars Visualizer plugin."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.plugin import PluginProvider

from .relay import EqBarsRelay

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant

DEFAULT_BARS = 32
DEFAULT_MIN_FREQ = 40
DEFAULT_MAX_FREQ = 16000
DEFAULT_SMOOTHING = 0.6
DEFAULT_BAR_COLOR = "#3388ff"
DEFAULT_BAR_COLOR_PEAK = "#88ccff"


class EqBarsProvider(PluginProvider):
    """Streams spectrum band levels of what a player is playing to web viewers."""

    def __init__(
        self,
        mass: MusicAssistant,
        manifest: ProviderManifest,
        config: ProviderConfig,
        supported_features: set[ProviderFeature],
    ) -> None:
        """Initialize the provider."""
        super().__init__(mass, manifest, config, supported_features)
        self._relay = EqBarsRelay(self)

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the options of this provider instance."""
        return (
            ConfigEntry(
                key="bars",
                type=ConfigEntryType.INTEGER,
                label="bars",
                default_value=DEFAULT_BARS,
                range=(8, 64),
                required=False,
            ),
            ConfigEntry(
                key="min_freq",
                type=ConfigEntryType.INTEGER,
                label="min_freq",
                default_value=DEFAULT_MIN_FREQ,
                range=(20, 1000),
                required=False,
            ),
            ConfigEntry(
                key="max_freq",
                type=ConfigEntryType.INTEGER,
                label="max_freq",
                default_value=DEFAULT_MAX_FREQ,
                range=(2000, 22050),
                required=False,
            ),
            ConfigEntry(
                key="smoothing",
                type=ConfigEntryType.FLOAT,
                label="smoothing",
                default_value=DEFAULT_SMOOTHING,
                required=False,
            ),
            ConfigEntry(
                key="bar_color",
                type=ConfigEntryType.STRING,
                label="bar_color",
                default_value=DEFAULT_BAR_COLOR,
                required=False,
            ),
            ConfigEntry(
                key="bar_color_peak",
                type=ConfigEntryType.STRING,
                label="bar_color_peak",
                default_value=DEFAULT_BAR_COLOR_PEAK,
                required=False,
            ),
        )

    @property
    def bars(self) -> int:
        """Return the configured number of equalizer bars."""
        value = self.config.get_value("bars", DEFAULT_BARS)
        return int(value) if isinstance(value, (int, float)) else DEFAULT_BARS

    @property
    def min_freq(self) -> int:
        """Return the frequency of the leftmost bar in Hz."""
        value = self.config.get_value("min_freq", DEFAULT_MIN_FREQ)
        return int(value) if isinstance(value, (int, float)) else DEFAULT_MIN_FREQ

    @property
    def max_freq(self) -> int:
        """Return the frequency of the rightmost bar in Hz."""
        value = self.config.get_value("max_freq", DEFAULT_MAX_FREQ)
        return int(value) if isinstance(value, (int, float)) else DEFAULT_MAX_FREQ

    @property
    def smoothing(self) -> float:
        """Return how much each bar keeps of its previous level, clamped to 0..0.95."""
        value = self.config.get_value("smoothing", DEFAULT_SMOOTHING)
        level = float(value) if isinstance(value, (int, float)) else DEFAULT_SMOOTHING
        return min(0.95, max(0.0, level))

    @property
    def bar_color(self) -> str:
        """Return the hex color of the equalizer bars."""
        value = self.config.get_value("bar_color", DEFAULT_BAR_COLOR)
        return value if isinstance(value, str) and value else DEFAULT_BAR_COLOR

    @property
    def bar_color_peak(self) -> str:
        """Return the hex color of the bar peaks for the gradient top."""
        value = self.config.get_value("bar_color_peak", DEFAULT_BAR_COLOR_PEAK)
        return value if isinstance(value, str) and value else DEFAULT_BAR_COLOR_PEAK

    async def loaded_in_mass(self) -> None:
        """Register the WebSocket relay once the provider is loaded."""
        await super().loaded_in_mass()
        self._relay.setup()

    async def unload(self, is_removed: bool = False) -> None:
        """Tear down the relay when the provider unloads."""
        await self._relay.close()
        await super().unload(is_removed)
