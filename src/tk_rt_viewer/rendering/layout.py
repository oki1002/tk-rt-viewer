"""layout.py — Builds the Matplotlib Axes for each layout mode."""

from collections.abc import Callable
from typing import cast

import matplotlib.gridspec as gridspec
from matplotlib.axes import Axes
from matplotlib.figure import Figure

from ..geometry import AXES, LAYOUT_MODES, secondary_view_id
from .view_axes import ImageViewAxes


class LayoutManager:
    """Builds the Axes layout for a given mode inside a shared Figure.

    The image views are :class:`ImageViewAxes`, which fill their cell and
    support zooming; the DVH panel is a plain Axes.

    Supported modes (*main* is the ``main_view`` given to :meth:`build`):
        ``"mpr_wide"``    — left column: large *main*; right column: the other
            two stacked (default, no DVH panel).
        ``"mpr"``         — 2x2 grid: top row *main* + DVH; bottom row the
            other two.
        ``"single"``      — *main* filling the whole figure.
        ``"compare_1x2"`` — *main*: primary left, secondary right.
        ``"compare_2x2"`` — two rows (*main* and the next orientation), each
            primary left, secondary right.
    """

    def __init__(self, fig: Figure, style_dvh_axes: Callable[[Axes], None]) -> None:
        """Initialise the layout manager.

        Args:
            fig: The Figure to add Axes to. Clear it before :meth:`build`
                when replacing a layout.
            style_dvh_axes: Styles a new DVH Axes (``DvhPanel.style_axes``).
        """
        self._fig = fig
        self._style_dvh_axes = style_dvh_axes

    def build(
        self, mode: str, main_view: str = "axial"
    ) -> tuple[dict[str, Axes], Axes | None]:
        """Create Axes for *mode* and return ``(axs, dvh_ax)``.

        Args:
            mode: One of :data:`~tk_rt_viewer.geometry.LAYOUT_MODES`.
            main_view: The orientation shown large (``"mpr_wide"``), top left
                (``"mpr"``, ``"compare_2x2"``) or alone (``"single"``,
                ``"compare_1x2"``).

        Returns:
            A ``(axs, dvh_ax)`` tuple. ``axs`` is keyed by view id: the
            orientation name for a primary view,
            :func:`~tk_rt_viewer.geometry.secondary_view_id` for the secondary
            view of a compare layout. ``dvh_ax`` is ``None`` except for
            ``"mpr"``.

        Raises:
            ValueError: If *mode* or *main_view* is unknown.
        """
        if mode not in LAYOUT_MODES:
            raise ValueError(
                f"Unknown layout mode: {mode!r}. Expected one of: {LAYOUT_MODES}."
            )
        if main_view not in AXES:
            raise ValueError(
                f"Unknown main view: {main_view!r}. Expected one of: {AXES}."
            )

        first, second = (axis for axis in AXES if axis != main_view)
        axs: dict[str, Axes]
        dvh_ax = None
        if mode == "single":
            axs = {main_view: self._add_view(111)}
        elif mode == "mpr_wide":
            gs = gridspec.GridSpec(2, 2, figure=self._fig, width_ratios=[2, 1])
            axs = {
                main_view: self._add_view(gs[:, 0]),
                first: self._add_view(gs[0, 1]),
                second: self._add_view(gs[1, 1]),
            }
        elif mode == "mpr":
            gs = gridspec.GridSpec(2, 2, figure=self._fig)
            axs = {
                main_view: self._add_view(gs[0, 0]),
                first: self._add_view(gs[1, 0]),
                second: self._add_view(gs[1, 1]),
            }
            dvh_ax = self._fig.add_subplot(gs[0, 1])
            self._style_dvh_axes(dvh_ax)
        else:
            rows = (main_view,) if mode == "compare_1x2" else (main_view, first)
            gs = gridspec.GridSpec(len(rows), 2, figure=self._fig)
            axs = {}
            for row, axis in enumerate(rows):
                primary = self._add_view(gs[row, 0])
                axs[axis] = primary
                # Shared axes keep zoom and pan in step across the pair
                axs[secondary_view_id(axis)] = self._add_view(
                    gs[row, 1], sharex=primary, sharey=primary
                )

        for ax in axs.values():
            self.style_view(ax)

        return axs, dvh_ax

    @staticmethod
    def style_view(ax: Axes) -> None:
        """Apply the image-view styling (also after ``Axes.clear()``)."""
        ax.set_facecolor("black")
        ax.tick_params(colors="white")
        ax.set_axis_off()

    def _add_view(self, spec, **kwargs) -> ImageViewAxes:
        """Add an image view in the grid cell *spec*."""
        # add_subplot is typed as returning Axes, whatever axes_class is
        return cast(
            ImageViewAxes,
            self._fig.add_subplot(spec, axes_class=ImageViewAxes, **kwargs),
        )
