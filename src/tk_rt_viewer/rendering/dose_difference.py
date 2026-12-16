"""dose_difference.py — Dose difference overlay (higher: red, lower: blue)."""

from collections.abc import Callable
from typing import TYPE_CHECKING

import numpy as np
from matplotlib.artist import Artist
from matplotlib.axes import Axes
from matplotlib.image import AxesImage

from ..geometry import VIEW_IDS, view_axis

if TYPE_CHECKING:
    from ..state.viewer_state import SliceViewerState

_HIGHER_RGB: tuple[int, int, int] = (230, 40, 40)
_LOWER_RGB: tuple[int, int, int] = (40, 100, 230)


def difference_to_rgba(
    percent: np.ndarray, tolerance_percent: float, alpha: float
) -> np.ndarray:
    """Colour a 2-D difference (%); within tolerance and NaN are transparent."""
    rgba = np.zeros((*percent.shape, 4), dtype=np.uint8)
    opacity = round(float(np.clip(alpha, 0.0, 1.0)) * 255)
    rgba[percent > tolerance_percent] = (*_HIGHER_RGB, opacity)
    rgba[percent < -tolerance_percent] = (*_LOWER_RGB, opacity)
    return rgba


class DoseDifferenceOverlay:
    """Owns the dose difference image of each view."""

    def __init__(
        self,
        state: "SliceViewerState",
        on_artists_changed: Callable[[str], None],
    ) -> None:
        self._state = state
        self._on_artists_changed = on_artists_changed
        self._images: dict[str, AxesImage | None] = dict.fromkeys(VIEW_IDS)

    def reset(self) -> None:
        """Drop artist references after ``Axes.clear()`` or a layout rebuild."""
        self._images = dict.fromkeys(VIEW_IDS)

    def clear(self, view: str) -> None:
        """Hide the difference on *view*."""
        image = self._images[view]
        if image is not None and image.get_visible():
            image.set_visible(False)
            self._on_artists_changed(view)

    def update(self, view: str, ax: Axes) -> None:
        """Draw the difference for the current slice of *view*."""
        state = self._state
        axis = view_axis(view)
        percent = state.get_dose_difference_slice(axis)
        if percent.size == 0:
            self.clear(view)
            return

        rgba = difference_to_rgba(
            percent, state.dose_tolerance_percent, 1.0 - state.blend_alpha
        )
        extent = state.get_extent(axis)
        image = self._images[view]
        if image is None:
            self._images[view] = ax.imshow(
                rgba,
                origin="lower",
                extent=extent,
                interpolation="nearest",
                zorder=2,
            )
            self._on_artists_changed(view)
            return

        image.set_data(rgba)
        if tuple(image.get_extent()) != extent:
            image.set_extent(extent)
        if not image.get_visible():
            image.set_visible(True)
            self._on_artists_changed(view)

    def blit_artists(self, view: str) -> list[Artist]:
        """Return the visible artists of *view*."""
        image = self._images[view]
        return [image] if image is not None and image.get_visible() else []

    def all_artists(self, view: str) -> list[Artist]:
        """Return every artist created for *view*, visible or not."""
        image = self._images[view]
        return [] if image is None else [image]
