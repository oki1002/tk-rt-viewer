"""viewer.py — DicomViewer: Tkinter-embeddable MPR viewer widget.

Architecture:
    ``DicomViewer`` is a wiring layer: it builds the Tk widgets and the
    figure, constructs the collaborators, subscribes to ``SliceViewerState``
    and translates each state event into collaborator calls. None of the
    collaborators (under ``tk_rt_viewer.rendering`` unless noted) imports
    this module:

    - ``LayoutManager``   — builds the Axes for the active layout mode.
    - ``ImageLayer``      — the primary / secondary base-image artists.
    - ``ContourOverlay``  — ROI contours, one PathCollection per axis.
    - ``IsoDoseOverlay``  — isodose band fills and contour lines.
    - ``DvhPanel``        — the cumulative DVH panel.
    - ``BlitCompositor``  — background bitmaps, the blit pass, and the
      artist-list cache.
    - ``DrawingManager``  — coalesces redraw requests into one idle callback.
    - ``ViewerEventHandler`` (``event_controllers``) — routes canvas events
      and owns the pointer-hover state. It sees this widget only through
      :class:`~tk_rt_viewer.protocols.ViewerHost`.

Slice navigation:
    - Drag a crosshair line.
    - Mouse wheel over any view (``scroll_inverted`` reverses it).
    - Up / Down / PageUp / PageDown keys.

Zoom:
    Ctrl + mouse wheel zooms the view under the pointer about the pointer,
    each view independently (``set_zoom`` / ``get_zoom`` / ``reset_zoom``).
    The views fill their layout cells; a new image or layout starts fitted.

Pan:
    Dragging with the middle button (the wheel pressed) moves the view under
    the pointer, each view independently and at any zoom, even while the brush
    is active. The view cannot leave the slice; ``reset_zoom`` fits it again.

Window / level:
    Right-click drag: horizontal -> width, vertical -> centre, applied to
    ``state.window_level_target``; Shift targets the other image for that
    drag.

Blend slider:
    Shown below the canvas while a secondary image or a dose is loaded; maps
    to ``SliceViewerState.blend_alpha`` (1.0 = primary only). The isodose
    fill opacity is ``(1 - blend_alpha) * 0.4``; its lines stay opaque.
"""

import contextlib
import logging
import pathlib
import tkinter as tk
from collections.abc import Callable, Mapping
from tkinter import ttk
from typing import Any

import numpy as np
import SimpleITK as sitk
from matplotlib.artist import Artist
from matplotlib.axes import Axes
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure
from matplotlib.layout_engine import ConstrainedLayoutEngine
from matplotlib.patches import Rectangle

from .event_controllers.viewer_events import ViewerEventHandler
from .events import (
    ACTIVE_CONTOURS_CHANGED,
    ALL_CONTOURS_CHANGED,
    BLEND_ALPHA_CHANGED,
    BOUNDING_BOX_3D_CHANGED,
    BOUNDING_BOXES_CHANGED,
    CONTOUR_CACHE_BUILT,
    CROSSHAIR_CHANGED,
    CROSSHAIR_VISIBLE_CHANGED,
    DOSE_DIFFERENCE_CHANGED,
    INDEX_CHANGED,
    LAYOUT_MODE_CHANGED,
    MAIN_VIEW_CHANGED,
    OVERLAY_CONTOURS_CHANGED,
    PRIMARY_IMAGE_DATA_CHANGED,
    RT_DOSE_CHANGED,
    SECONDARY_IMAGE_CMAP_CHANGED,
    SECONDARY_IMAGE_DATA_CHANGED,
    SECONDARY_WINDOW_LEVEL_CHANGED,
    WINDOW_LEVEL_CHANGED,
)
from .geometry import (
    AXES,
    COMPARE_LAYOUT_MODES,
    VIEW_IDS,
    Box3D,
    is_secondary_view,
    secondary_view_id,
    view_axis,
)
from .io import load_dcm_series
from .rendering.blit_compositor import BlitCompositor
from .rendering.contour_overlay import ContourOverlay
from .rendering.dose_difference import DoseDifferenceOverlay
from .rendering.drawing_manager import ContourRedrawCoalescer, DrawingManager
from .rendering.dvh import DvhPanel
from .rendering.image_layer import ImageLayer
from .rendering.isodose import IsoDoseOverlay
from .rendering.layout import LayoutManager
from .rendering.render import clim_to_window_level
from .rendering.view_axes import ImageViewAxes
from .state.viewer_state import SliceViewerState

logger = logging.getLogger(__name__)


class _ViewerToolbar(NavigationToolbar2Tk):
    """Navigation toolbar whose Home button fits every view.

    Ctrl + wheel zoom and middle-button pan do not go through the toolbar's
    view history, so its own Home would have nothing to return to.
    """

    def __init__(
        self, canvas: FigureCanvasTkAgg, window: tk.Widget, on_home: Callable[[], None]
    ) -> None:
        # Must be set first: the base class binds the buttons while building
        self._on_home = on_home
        super().__init__(canvas, window)

    def home(self, *args) -> None:
        """Fit the views instead of replaying the toolbar's view history."""
        self._on_home()


class DicomViewer(ttk.Frame):
    """Three-plane MPR viewer widget for Tkinter.

    Embeds a Matplotlib figure (axial large-left, coronal/sagittal
    stacked-right by default) into a ``ttk.Frame`` and synchronises with
    ``SliceViewerState`` via the Observer pattern. A blend slider is shown
    automatically when a secondary image or an RT-DOSE is loaded.

    Example::

        state = SliceViewerState()
        viewer = DicomViewer(parent, state=state)
        viewer.pack(fill="both", expand=True)
        viewer.load_ct("/path/to/dicom")

    Note:
        The state is exposed as :attr:`viewer_state`, because ``state`` would
        shadow ``ttk.Frame.state()``.
    """

    # Idle time (ms) before the background is rebuilt after interaction;
    # must exceed the scroll debounce so a full render never lands mid-scroll
    _CACHE_REBUILD_IDLE_MS: int = 150

    # Constrained-layout padding (inches / figure fraction). Matplotlib's
    # defaults leave a visible frame around and between the views
    _LAYOUT_PAD_INCHES: float = 1 / 72
    _LAYOUT_SPACE: float = 0.0

    def __init__(
        self,
        parent: tk.Widget,
        state: SliceViewerState | None = None,
        fig_kwargs: dict | None = None,
        *,
        invert_scroll: bool = False,
    ) -> None:
        """Build the widget.

        Args:
            parent: Tk parent widget.
            state: Shared state; a private one is created when ``None``.
            fig_kwargs: Extra ``Figure`` keyword arguments.
            invert_scroll: Reverse the mouse-wheel direction for slice
                scrolling (see :attr:`scroll_inverted`).
        """
        super().__init__(parent)
        self._invert_scroll_initial = invert_scroll
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)

        # Only a state created here is closed in destroy(); an injected one
        # belongs to the host
        self._owns_state = state is None
        if state is None:
            state = SliceViewerState()
        self.viewer_state: SliceViewerState = state

        self._build_widgets(fig_kwargs)
        self._build_collaborators()
        self._bind_events()

        self.canvas.draw()
        self._compositor.cache_backgrounds()

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------
    def _build_widgets(self, fig_kwargs: dict | None) -> None:
        """Create the figure, canvas, toolbar and blend slider."""
        fig_kwargs = fig_kwargs or {}
        kw: dict = {"figsize": (10, 5), "facecolor": (0.02, 0.02, 0.02)}
        # Matplotlib rejects "layout" together with the legacy layout flags
        if not {"layout", "constrained_layout", "tight_layout"} & fig_kwargs.keys():
            kw["layout"] = "constrained"
        kw.update(fig_kwargs)
        self.fig = Figure(**kw)
        engine = self.fig.get_layout_engine()
        if isinstance(engine, ConstrainedLayoutEngine):
            engine.set(
                w_pad=self._LAYOUT_PAD_INCHES,
                h_pad=self._LAYOUT_PAD_INCHES,
                wspace=self._LAYOUT_SPACE,
                hspace=self._LAYOUT_SPACE,
            )
        self.canvas = FigureCanvasTkAgg(self.fig, master=self)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self.toolbar = _ViewerToolbar(self.canvas, self, on_home=self.reset_zoom)
        self.toolbar.update()
        self.toolbar.pack(side=tk.BOTTOM, fill=tk.X)

        # Must exist before the Scale: Scale.set() fires its command at once
        self._syncing_blend_slider: bool = False
        self._blend_frame = ttk.Frame(self)
        ttk.Label(self._blend_frame, text="Blend Alpha").pack(side=tk.LEFT, padx=5)
        self.blend_slider = ttk.Scale(
            self._blend_frame,
            from_=1.0,
            to=0.0,
            orient=tk.HORIZONTAL,
            command=self._on_blend_slider_change,
        )
        self.blend_slider.set(self.viewer_state.blend_alpha)
        self.blend_slider.pack(side=tk.LEFT, padx=5)
        self._blend_frame.pack_forget()

    def _build_collaborators(self) -> None:
        """Construct and wire every rendering / event collaborator."""
        self.dvh_panel = DvhPanel(self.viewer_state)
        self.layout = LayoutManager(self.fig, style_dvh_axes=self.dvh_panel.style_axes)
        # Honour the layout mode of an injected state
        # View under the pointer (which side of a compare layout is in use)
        self._hover_view: str = ""
        self._build_views()

        self._compositor = BlitCompositor(
            canvas=self.canvas,
            axes_map=lambda: self._views,
            blit_artists=self._build_blit_artists,
            overlay_artists=self._overlay_artists,
            transient_artists=self._transient_artists,
            schedule=self.after,
            cancel=self._safe_after_cancel,
            rebuild_idle_ms=self._CACHE_REBUILD_IDLE_MS,
        )
        self.drawing_manager = DrawingManager(
            redraw=self._compositor.redraw_axis,
            is_known_axis=lambda view: view in self._views,
            schedule_idle=self.after_idle,
            cancel=self._safe_after_cancel,
        )

        self.image_layer = ImageLayer(
            self.viewer_state,
            on_artists_changed=self._compositor.invalidate,
            request_redraw=self.drawing_manager.add_request,
        )
        self.contours = ContourOverlay(
            self.viewer_state, on_artists_changed=self._compositor.invalidate
        )
        self._contour_redraws = ContourRedrawCoalescer(
            schedule=self.schedule,
            cancel=self._safe_after_cancel,
            redraw=self._update_all_contours,
            active_rois=lambda: self.viewer_state.active_contours,
        )
        self.isodose = IsoDoseOverlay(
            self.viewer_state, on_artists_changed=self._compositor.invalidate
        )

        self.dose_difference = DoseDifferenceOverlay(
            self.viewer_state, on_artists_changed=self._compositor.invalidate
        )

        # Crosshair lines and box patches are simple enough to own directly
        self.crosshairs: dict[str, dict[str, Any]] = {
            view: {"h": None, "v": None} for view in VIEW_IDS
        }
        self.bbox_patches: dict[str, Any] = dict.fromkeys(VIEW_IDS)
        # Projections of the volumetric bounding box, one per view.
        self.bbox_3d_patches: dict[str, Any] = dict.fromkeys(VIEW_IDS)
        # In-view labels: Primary / Secondary and the dose difference legend
        self._view_labels: dict[str, Artist] = {}
        # Host-application overlay artists registered via add_overlay_artist.
        self._extra_blit_artists: dict[str, list] = {axis: [] for axis in AXES}

        # Last rendered slice per axis (several viewers may share one state)
        self._last_rendered_index: dict[str, int] = dict.fromkeys(AXES, -1)

        self.event_handler = ViewerEventHandler(
            self.viewer_state,
            self,
            invert_scroll=self._invert_scroll_initial,
            is_on_secondary_view=lambda: self.pointer_on_secondary_view,
        )

    def _bind_events(self) -> None:
        """Connect canvas events and subscribe to the state."""
        eh = self.event_handler
        # Kept so destroy() can disconnect everything
        self._mpl_cids: list[int] = [
            self.canvas.mpl_connect("axes_enter_event", self._on_enter_axes),
            self.canvas.mpl_connect("axes_leave_event", eh.on_leave_axes),
            self.canvas.mpl_connect("scroll_event", eh.on_scroll),
            self.canvas.mpl_connect("button_press_event", eh.on_press),
            self.canvas.mpl_connect("motion_notify_event", eh.on_motion),
            self.canvas.mpl_connect("button_release_event", eh.on_release),
            self.canvas.mpl_connect("key_press_event", eh.on_key_press),
            self.canvas.mpl_connect("draw_event", self._compositor.on_draw),
        ]

        # Tk sends key events only to the focused widget: take focus on hover
        # so arrow-key navigation works without a click
        self.canvas.get_tk_widget().bind(
            "<Enter>", lambda _event: self.canvas.get_tk_widget().focus_set()
        )

        # Kept so destroy() can unsubscribe from a (possibly shared) state
        self._state_listeners: list[tuple[str, Callable]] = [
            (PRIMARY_IMAGE_DATA_CHANGED, self._on_primary_image_data_changed),
            (SECONDARY_IMAGE_DATA_CHANGED, self._on_secondary_image_data_changed),
            (BLEND_ALPHA_CHANGED, self._on_blend_alpha_changed),
            (SECONDARY_IMAGE_CMAP_CHANGED, self._on_secondary_cmap_changed),
            (SECONDARY_WINDOW_LEVEL_CHANGED, self._on_secondary_window_level_changed),
            (RT_DOSE_CHANGED, self._on_rt_dose_changed),
            (DOSE_DIFFERENCE_CHANGED, self._on_dose_difference_changed),
            (MAIN_VIEW_CHANGED, self._on_main_view_changed),
            (LAYOUT_MODE_CHANGED, self._on_layout_mode_changed),
            (INDEX_CHANGED, self._on_index_changed),
            (WINDOW_LEVEL_CHANGED, self._on_window_level_changed),
            (CROSSHAIR_CHANGED, self._on_crosshair_changed),
            (CROSSHAIR_VISIBLE_CHANGED, self._on_crosshair_visible_changed),
            (BOUNDING_BOXES_CHANGED, self._on_bounding_boxes_changed),
            (BOUNDING_BOX_3D_CHANGED, self._on_bounding_box_3d_changed),
            (ALL_CONTOURS_CHANGED, self._on_all_contours_changed),
            (ACTIVE_CONTOURS_CHANGED, self._on_active_contours_changed),
            (OVERLAY_CONTOURS_CHANGED, self._on_overlay_contours_changed),
            (CONTOUR_CACHE_BUILT, self._on_contour_cache_built),
        ]
        for event_name, callback in self._state_listeners:
            self.viewer_state.add_listener(event_name, callback)

    # ------------------------------------------------------------------
    # ViewerHost implementation (see tk_rt_viewer.protocols)
    # ------------------------------------------------------------------
    @property
    def axes_map(self) -> Mapping[str, Axes]:
        """The Axes of the current layout, keyed by view name.

        For the axis whose secondary view is under the pointer, that view's Axes
        is returned.
        """
        axes = dict(self.axs)
        if self.pointer_on_secondary_view:
            axes[view_axis(self._hover_view)] = self._views[self._hover_view]
        return axes

    def _on_enter_axes(self, event) -> None:
        """Record the entered view, then forward the event."""
        # Recorded first so that axes_map returns this view's Axes
        self._hover_view = next(
            (view for view, ax in self._views.items() if ax is event.inaxes), ""
        )
        self.event_handler.on_enter_axes(event)

    @property
    def pointer_on_secondary_view(self) -> bool:
        """Whether the pointer is on a secondary view."""
        return is_secondary_view(self._hover_view) and self._hover_view in self._views

    @property
    def toolbar_mode(self) -> str:
        """The toolbar's active mode, or ``""`` when idle."""
        return self.toolbar.mode or ""

    def request_redraw(self, axis: str) -> None:
        """Queue a blit redraw of *axis* for the next idle iteration."""
        for view in self._views_of(axis):
            self.drawing_manager.add_request(view)

    def flush_redraws(self) -> None:
        """Run any queued redraws now instead of waiting for the idle loop."""
        self.drawing_manager.flush()

    def refresh_canvas(self) -> None:
        """Request a full canvas repaint."""
        self.canvas.draw_idle()

    def schedule(self, delay_ms: int, callback: Callable[[], None]) -> str | None:
        """Run *callback* after *delay_ms*, returning a cancellation handle.

        Returns ``None`` when no Tk event loop is available (or the widget is
        gone), so a caller can fall back to acting immediately instead of
        losing the work. Also called from the contour-build workers: ``after``
        is thread-safe with a threaded Tcl (CPython's default; see the
        README's "Threading model").
        """
        try:
            return self.after(delay_ms, callback)
        except (tk.TclError, RuntimeError):
            return None

    def cancel_scheduled(self, handle: str | None) -> None:
        """Cancel a handle from :meth:`schedule`, tolerating an unknown one."""
        self._safe_after_cancel(handle)

    def add_axes_artist(self, axis: str, artist: Any) -> None:
        """Add *artist* to *axis*' Axes."""
        self.axes_map[axis].add_artist(artist)

    def _safe_after_cancel(self, handle: str | None) -> None:
        """Cancel a scheduled callback, ignoring one Tk has already forgotten."""
        if handle is None:
            return
        with contextlib.suppress(tk.TclError, ValueError):
            self.after_cancel(handle)

    # ------------------------------------------------------------------
    # Artist collection for the blit layer
    # ------------------------------------------------------------------
    def _build_blit_artists(self, view: str) -> list[Artist]:
        """Return the visible artists to draw over *view*' background, in order.

        The brush cursor is supplied separately (:meth:`_transient_artists`).
        """
        artists: list[Artist] = list(self.image_layer.blit_artists(view))
        artists.extend(self.isodose.blit_artists(view))
        artists.extend(self.dose_difference.blit_artists(view))
        artists.extend(self.contours.blit_artists(view))
        bbox_patch = self.bbox_patches.get(view)
        if bbox_patch is not None and bbox_patch.get_visible():
            artists.append(bbox_patch)
        bbox_3d_patch = self.bbox_3d_patches.get(view)
        if bbox_3d_patch is not None and bbox_3d_patch.get_visible():
            artists.append(bbox_3d_patch)
        artists.extend(
            line
            for line in self.crosshairs[view].values()
            if line and line.get_visible()
        )
        artists.extend(
            artist
            for artist in self._extra_blit_artists.get(view, [])
            if artist.get_visible()
        )
        if view in self._view_labels:
            artists.append(self._view_labels[view])
        return artists

    def _overlay_artists(self, view: str) -> list[Artist]:
        """Return every overlay artist for *view*, visible or not.

        Hidden while the background renders. The base images are not listed:
        they are part of the background.
        """
        artists: list[Artist] = [
            line for line in self.crosshairs[view].values() if line is not None
        ]
        bbox_patch = self.bbox_patches.get(view)
        if bbox_patch is not None:
            artists.append(bbox_patch)
        bbox_3d_patch = self.bbox_3d_patches.get(view)
        if bbox_3d_patch is not None:
            artists.append(bbox_3d_patch)
        collection = self.contours.collection(view)
        if collection is not None:
            artists.append(collection)
        artists.extend(self.isodose.all_artists(view))
        artists.extend(self.dose_difference.all_artists(view))
        if view in self._view_labels:
            artists.append(self._view_labels[view])
        artists.extend(self._extra_blit_artists.get(view, []))
        return artists

    def _transient_artists(self, view: str) -> list[Artist]:
        """Return artists that must be drawn every frame but never cached."""
        brush_circle = self.event_handler.brush_handler.brush_circle
        if brush_circle is not None and brush_circle.axes is self._views.get(view):
            return [brush_circle]
        return []

    # ------------------------------------------------------------------
    # Per-axis updates
    # ------------------------------------------------------------------
    def _has_valid_primary_image(self) -> bool:
        """Return ``True`` if a non-empty primary image is loaded."""
        img = self.viewer_state.primary_image
        return img is not None and img.GetNumberOfPixels() > 0

    def _views_of(self, axis: str) -> list[str]:
        """Return the ids of the views showing *axis* in this layout."""
        return [view for view in (axis, secondary_view_id(axis)) if view in self._views]

    def _is_compare_layout(self) -> bool:
        return self._layout_key[0] in COMPARE_LAYOUT_MODES

    def _should_show_blend_slider(self) -> bool:
        """Return ``True`` if either a secondary image or RT-DOSE is loaded."""
        has_overlay = (
            self.viewer_state.secondary_image is not None
            and not self._is_compare_layout()
        )
        return (
            has_overlay
            or self.viewer_state.rt_dose_image is not None
            or self.viewer_state.dose_difference is not None
        )

    def _update_blend_slider_visibility(self) -> None:
        """Show or hide the blend-slider frame based on current state."""
        if self._should_show_blend_slider():
            self._blend_frame.pack(side=tk.BOTTOM, pady=5)
        else:
            self._blend_frame.pack_forget()

    def _update_slice_display(self, view: str) -> None:
        """Refresh the base images for *view*, if the layout builds it."""
        ax = self._views.get(view)
        if ax is None:
            # Not rendered in the current layout mode (e.g. "single").
            return
        self.image_layer.update(view, ax, blend=not self._is_compare_layout())

    def _update_all_slice_displays(self) -> None:
        """Refresh the base images for every view in the current layout."""
        for view in self._views:
            self._update_slice_display(view)

    def _update_dose_overlays(self, view: str) -> None:
        """Draw the dose difference if set, otherwise the isodose overlay."""
        ax = self._views[view]
        if self.viewer_state.dose_difference is not None:
            self.isodose.clear(view)
            self.dose_difference.update(view, ax)
            return
        self.dose_difference.clear(view)
        if self.viewer_state.rt_dose_resampled is None:
            self.isodose.clear(view)
        else:
            self.isodose.update(view, ax)

    def _update_view_labels(self) -> None:
        """Label view roles and the difference legend at the top left."""
        for label in self._view_labels.values():
            label.remove()
        self._view_labels = {}
        state = self.viewer_state
        if state.primary_image is not None:
            main_view = next(iter(self.axs))
            for view, ax in self._views.items():
                lines = []
                if self._is_compare_layout():
                    secondary = is_secondary_view(view)
                    lines.append("Secondary" if secondary else "Primary")
                if state.dose_difference is not None and view == main_view:
                    tolerance = f"{state.dose_tolerance_percent:g}%"
                    lines.append(
                        f"Dose diff  red: > +{tolerance}  blue: < -{tolerance}"
                    )
                if lines:
                    self._view_labels[view] = ax.text(
                        0.02,
                        0.98,
                        "\n".join(lines),
                        transform=ax.transAxes,
                        va="top",
                        color="white",
                        fontsize=9,
                        zorder=10,
                    )
        self._compositor.invalidate_all()

    def _update_crosshairs_display(
        self, view: str, pos: tuple[float, float] | None
    ) -> None:
        """Position (or hide) the crosshair lines for *view*.

        Visibility is toggled only on change, so a drag keeps the cached
        artist list.
        """
        ax = self._views.get(view)
        if ax is None:
            return

        show = self.viewer_state.crosshair_visible and pos is not None
        cache_invalidated = False

        if show and pos is not None:
            c1, c2 = pos
            h_line = self.crosshairs[view]["h"]
            if h_line is None:
                self.crosshairs[view]["h"] = ax.axhline(
                    c2, color="limegreen", lw=0.8, alpha=0.8
                )
                cache_invalidated = True
            else:
                h_line.set_ydata([c2])
            v_line = self.crosshairs[view]["v"]
            if v_line is None:
                self.crosshairs[view]["v"] = ax.axvline(
                    c1, color="limegreen", lw=0.8, alpha=0.8
                )
                cache_invalidated = True
            else:
                v_line.set_xdata([c1])

        for line in self.crosshairs[view].values():
            if line and line.get_visible() != show:
                line.set_visible(show)
                cache_invalidated = True

        if cache_invalidated:
            self._compositor.invalidate(view)

    def draw_contours_with_override(
        self,
        axis: str,
        override_mask: dict[int, np.ndarray] | None = None,
    ) -> None:
        """Redraw *axis*' ROI contours, optionally from caller-supplied masks.

        Args:
            axis: View axis.
            override_mask: ``{roi_number: 2-D mask}`` drawn instead of the
                stored masks (the brush's uncommitted stroke).
        """
        for view in self._views_of(axis):
            self.contours.draw(view, self._views[view], override_mask=override_mask)

    def _update_all_contours(self) -> None:
        self.contours.draw_all(self._views)
        self._compositor.schedule_rebuild()

    def _update_dvh_panel(self) -> None:
        """Render the DVH panel via DvhPanel, if the current layout has one."""
        if self._dvh_ax is not None:
            self.dvh_panel.update(self._dvh_ax)

    # ------------------------------------------------------------------
    # Artist reset
    # ------------------------------------------------------------------
    def _reset_artists(self) -> None:
        """Clear every Axes and tell each owner to drop its artist references.

        ``Axes.clear()`` already detached the artists; calling ``remove()``
        on them would raise.
        """
        for ax in self._views.values():
            ax.clear()
            LayoutManager.style_view(ax)
        self.image_layer.reset()
        self.isodose.reset()
        self.contours.reset()
        self.dose_difference.reset()
        self._view_labels = {}
        self.event_handler.brush_handler.reset()
        self.crosshairs = {view: {"h": None, "v": None} for view in VIEW_IDS}
        self.bbox_patches = dict.fromkeys(VIEW_IDS)
        self.bbox_3d_patches = dict.fromkeys(VIEW_IDS)
        self._extra_blit_artists = {axis: [] for axis in AXES}
        self._compositor.reset()
        self._last_rendered_index = dict.fromkeys(AXES, -1)

    # ------------------------------------------------------------------
    # State listeners
    # ------------------------------------------------------------------
    def _on_primary_image_data_changed(self, image: sitk.Image | None) -> None:
        self._reset_artists()
        if self._has_valid_primary_image():
            self._update_all_slice_displays()
            self._update_all_contours()
            self._on_bounding_box_3d_changed(self.viewer_state.bounding_box_3d)
            self.viewer_state.refresh_crosshair()
            self._update_view_labels()
            self._compositor.cache_backgrounds()
        # Full draw: a new aspect ratio moves the Axes, and a blit would leave
        # the previous image outside the new boxes
        self.canvas.draw()

    def _on_secondary_image_data_changed(self, image: sitk.Image | None) -> None:
        self._update_blend_slider_visibility()
        self._update_all_slice_displays()
        self._compositor.schedule_rebuild()

    def _on_blend_alpha_changed(self, alpha: float) -> None:
        # Scale.set() fires the slider command; the flag stops that echo
        # (a float that does not round-trip through Tk would re-render twice)
        self._syncing_blend_slider = True
        try:
            self.blend_slider.set(alpha)
        finally:
            self._syncing_blend_slider = False
        # The alpha is baked into the secondary LUT and the isodose colormap
        self.image_layer.rebuild_secondary_lut()
        self.isodose.on_blend_alpha_changed()
        self._update_all_slice_displays()
        if self.viewer_state.dose_difference is not None:
            for view in self._views:
                self.dose_difference.update(view, self._views[view])
                self.drawing_manager.add_request(view)

    def _on_secondary_cmap_changed(self, cmap_name: str) -> None:
        self.image_layer.rebuild_secondary_lut()
        self._update_all_slice_displays()
        self._compositor.schedule_rebuild()

    def _on_secondary_window_level_changed(
        self, window_level: tuple[float, float] | None
    ) -> None:
        """Re-window the secondary image after its own window changed."""
        self._update_all_slice_displays()
        self._compositor.schedule_rebuild()

    def _on_index_changed(self, axis: str, new_idx: int) -> None:
        """Render the new slice of *axis* (blit layer only; no background rebuild)."""
        views = self._views_of(axis)
        if not views:
            # Not built in the current layout (e.g. "single")
            return
        if self._last_rendered_index.get(axis) == new_idx:
            return
        self._last_rendered_index[axis] = new_idx

        for view in views:
            self._update_slice_display(view)
            self._update_bbox_3d_patch(view)
            self.contours.draw(view, self._views[view])
            self._update_dose_overlays(view)

    def _on_window_level_changed(self, window: float, level: float) -> None:
        """Re-window the displayed slices; the background is rebuilt later."""
        self._update_all_slice_displays()
        self._compositor.schedule_rebuild()

    def _on_crosshair_changed(self) -> None:
        for view in self._views:
            self._update_crosshairs_display(
                view, self.viewer_state.crosshair_pos.get(view_axis(view))
            )
        if not self.viewer_state.crosshair_visible:
            return
        for view in self._views:
            self.drawing_manager.add_request(view)

    def _on_crosshair_visible_changed(self, visible: bool) -> None:
        for view in self._views:
            self._update_crosshairs_display(
                view, self.viewer_state.crosshair_pos.get(view_axis(view))
            )
        self._compositor.schedule_rebuild()

    def _on_bounding_boxes_changed(self, axis: str, bbox: tuple | None) -> None:
        rect = bbox if self.viewer_state.bbox_visible else None
        for view in self._views_of(axis):
            patch = self.bbox_patches[view]
            if patch is None:
                patch = self.bbox_patches[view] = self._add_box_patch(
                    view, self._views[view]
                )
            self._place_box_patch(view, patch, rect)

    def _on_bounding_box_3d_changed(self, box: Box3D | None) -> None:
        """Redraw every view's projection of the volumetric bounding box."""
        for view in self._views:
            self._update_bbox_3d_patch(view, box)

    def _update_bbox_3d_patch(self, view: str, box: Box3D | None = None) -> None:
        """Position (or hide) *view*'s projection of the 3-D bounding box.

        Drawn solid while the displayed slice cuts through the box and dashed
        otherwise, which is what shows the box's depth.

        Args:
            view: The view to update.
            box: The box to draw; ``None`` reads the current state value.
        """
        ax = self._views.get(view)
        if ax is None:
            return
        if box is None:
            box = self.viewer_state.bounding_box_3d

        patch = self.bbox_3d_patches[view]
        if patch is None:
            patch = self.bbox_3d_patches[view] = self._add_box_patch(view, ax)
        if box is None or not self.viewer_state.bbox_3d_visible:
            self._place_box_patch(view, patch, None)
            return
        axis = view_axis(view)
        slice_coord = self.viewer_state.index_to_physical(
            axis, self.viewer_state.indices[axis]
        )
        patch.set_linestyle(
            "solid" if box.contains_coordinate(axis, slice_coord) else "dashed"
        )
        self._place_box_patch(view, patch, box.project(axis))

    def _add_box_patch(self, view: str, ax: Axes) -> Rectangle:
        """Add a hidden box outline to *ax* and invalidate its artist list."""
        patch = Rectangle(
            (0, 0),
            0,
            0,
            linewidth=1.0,
            edgecolor="red",
            facecolor="none",
            visible=False,
        )
        ax.add_patch(patch)
        self._compositor.invalidate(view)
        return patch

    def _place_box_patch(
        self,
        view: str,
        patch: Rectangle,
        rect: tuple[float, float, float, float] | None,
    ) -> None:
        """Move *patch* onto *rect* ``(x, y, width, height)``, or hide it for ``None``.

        The artist list is invalidated only when the visibility changes.
        """
        visible = rect is not None
        patch.set_bounds(*(rect if rect is not None else (0, 0, 0, 0)))
        if patch.get_visible() != visible:
            patch.set_visible(visible)
            self._compositor.invalidate(view)
        self.drawing_manager.add_request(view)

    def _on_all_contours_changed(self, structure_set) -> None:
        self._update_all_contours()
        self._update_dvh_panel()

    def _on_active_contours_changed(self, active_roi_numbers) -> None:
        self._update_all_contours()
        self._update_dvh_panel()

    def _on_overlay_contours_changed(self, enable: bool) -> None:
        self._update_all_contours()

    def _on_contour_cache_built(self, roi_number: int) -> None:
        """Queue one coalesced contour redraw for finished background builds.

        Called on a worker thread; see :class:`ContourRedrawCoalescer`.
        """
        self._contour_redraws.notify_built(roi_number)

    def _on_rt_dose_changed(self, image) -> None:
        """Update the dose overlay and DVH panel when the RT-DOSE changes."""
        self._update_blend_slider_visibility()
        self.isodose.set_fallback_ref_dose(self.viewer_state.get_dose_fallback_ref_gy())

        self._refresh_dose_display()
        self._update_dvh_panel()

    def _on_dose_difference_changed(self) -> None:
        self._update_blend_slider_visibility()
        self._update_view_labels()
        self._refresh_dose_display()

    def _refresh_dose_display(self) -> None:
        """Rebuild the dose display on every view and schedule a redraw."""
        if self.viewer_state.primary_image is None:
            for view in VIEW_IDS:
                self.isodose.clear(view)
                self.dose_difference.clear(view)
            return
        for view in self._views:
            self._update_dose_overlays(view)
        self.viewer_state.refresh_crosshair()
        # Deferred: prescription changes can arrive in quick succession
        self._compositor.schedule_rebuild()
        for view in self._views:
            self.drawing_manager.add_request(view)

    def _on_layout_mode_changed(self, mode: str) -> None:
        """Rebuild the figure layout when the state requests a mode change."""
        self._rebuild_layout()

    def _on_main_view_changed(self, axis: str) -> None:
        self._rebuild_layout()

    def _on_blend_slider_change(self, value: str) -> None:
        if self._syncing_blend_slider:
            return
        self.viewer_state.set_blend_alpha(float(value))

    # ------------------------------------------------------------------
    # Layout management
    # ------------------------------------------------------------------
    def _build_views(self) -> None:
        """Build the views for the current layout settings."""
        mode, main_view = self.viewer_state.layout_mode, self.viewer_state.main_view
        self._layout_key: tuple[str, str] = (mode, main_view)
        self._views, self._dvh_ax = self.layout.build(mode, main_view)
        #: Axes of the primary views, keyed by axis name
        self.axs: dict[str, Axes] = {
            view: ax for view, ax in self._views.items() if not is_secondary_view(view)
        }

    def _rebuild_layout(self) -> None:
        """Rebuild the views for the state's layout and re-render all content."""
        layout_key = (self.viewer_state.layout_mode, self.viewer_state.main_view)
        if self._layout_key == layout_key:
            return

        # A pending rebuild would name the old layout's axes; this one renders
        self._compositor.cancel_pending()

        self.fig.clear()
        # The toolbar's view history names the Axes that were just discarded
        self.toolbar.update()
        self._hover_view = ""
        self._build_views()
        self._reset_artists()

        if self._has_valid_primary_image():
            self._update_all_slice_displays()
            for view in self._views:
                self._update_dose_overlays(view)
            self._update_all_contours()
            self._on_bounding_box_3d_changed(self.viewer_state.bounding_box_3d)
            self.viewer_state.refresh_crosshair()
            self._update_view_labels()
            self._compositor.cache_backgrounds()

        self._update_blend_slider_visibility()
        self._update_dvh_panel()
        # Full draw: blits would leave remnants of removed or shrunk Axes
        self.canvas.draw()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def load_ct(
        self,
        ct_dir: str | pathlib.Path,
        window: tuple[float, float] | None = None,
    ) -> None:
        """Load a DICOM CT series from *ct_dir* and display it.

        Args:
            ct_dir: Path to the DICOM folder (one series).
            window: ``(window_width, window_level)``; defaults to the window
                from the DICOM metadata.
        """
        ct_dir = pathlib.Path(ct_dir)
        info = load_dcm_series(ct_dir)
        self.viewer_state.set_primary_image_data(info["sitk_image"], image_dir=ct_dir)
        ww, wl = window if window is not None else info["window_level"]
        self.viewer_state.set_window_level(float(ww), float(wl))

    def set_window(self, vmin: float, vmax: float) -> None:
        """Set the primary display window using vmin / vmax intensity values."""
        self.viewer_state.set_window_level(*clim_to_window_level((vmin, vmax)))

    def set_secondary_window(
        self, vmin: float | None, vmax: float | None = None
    ) -> None:
        """Set the secondary display window from vmin / vmax, or clear it.

        ``None`` drops the override so the secondary follows the primary.

        Args:
            vmin: Lower bound, or ``None`` to clear the override.
            vmax: Upper bound. Required unless *vmin* is ``None``.

        Raises:
            ValueError: If *vmin* is given without *vmax*.
        """
        if vmin is None:
            self.viewer_state.set_secondary_window_level(None)
            return
        if vmax is None:
            raise ValueError("set_secondary_window requires both vmin and vmax.")
        self.viewer_state.set_secondary_window_level(clim_to_window_level((vmin, vmax)))

    def set_isodose_lines(self, gy_pairs: list[tuple[float, str]] | None) -> None:
        """Replace the isodose levels and redraw.

        Args:
            gy_pairs: ``(dose_gy, "#rrggbb")`` pairs in any order. ``[]`` hides
                all isodose display; ``None`` restores the default ladder
                (:data:`~tk_rt_viewer.isodose_levels.DEFAULT_ISODOSE_LEVELS`).
        """
        self.isodose.set_custom_levels(None if gy_pairs is None else list(gy_pairs))

        if self.viewer_state.rt_dose_resampled is not None:
            for view in self._views:
                self._update_dose_overlays(view)
                self.drawing_manager.add_request(view)
            self.drawing_manager.flush()

    @property
    def scroll_inverted(self) -> bool:
        """Whether the mouse wheel scrolls slices in the reverse direction.

        Affects slice scrolling only; the brush size and the Ctrl + wheel
        zoom keep the natural direction.
        """
        return self.event_handler.invert_scroll

    @scroll_inverted.setter
    def scroll_inverted(self, inverted: bool) -> None:
        self.event_handler.invert_scroll = bool(inverted)

    def get_zoom(self, axis: str) -> float:
        """Return *axis*' zoom factor (1.0 = the whole slice fitted to the view).

        Returns 1.0 for a view the current layout does not build.
        """
        ax = self.axs.get(axis)
        return ax.zoom_factor() if isinstance(ax, ImageViewAxes) else 1.0

    def set_zoom(
        self, axis: str, zoom: float, anchor: tuple[float, float] | None = None
    ) -> None:
        """Zoom *axis* to *zoom*, independently of the other views.

        Args:
            axis: View to zoom (ignored if the current layout lacks it).
            zoom: Factor, clipped to ``[MIN_ZOOM, MAX_ZOOM]`` of
                :mod:`~tk_rt_viewer.rendering.view_axes`.
            anchor: Data point kept at its screen position; ``None`` zooms
                about the view centre.
        """
        ax = self.axs.get(axis)
        if isinstance(ax, ImageViewAxes):
            ax.zoom_to(zoom, anchor)
            self.canvas.draw_idle()

    def reset_zoom(self, axis: str | None = None) -> None:
        """Fit the whole slice into *axis*, or into every view when ``None``.

        This also undoes any pan: a fitted view is centred on the slice.
        """
        for name in [axis] if axis is not None else list(self.axs):
            self.set_zoom(name, 1.0)

    def get_slice(self, view: str) -> np.ndarray:
        """Return the current 2-D slice for *view* as a NumPy array."""
        if self.viewer_state.primary_image is None:
            raise RuntimeError("No image loaded.")
        return self.viewer_state.get_slice_data(self.viewer_state.primary_image, view)

    def add_overlay_artist(self, axis: str, artist: Artist) -> None:
        """Register a host artist so it survives the blit cycle.

        An artist added directly to ``viewer.axs[axis]`` (a marker, a
        measurement line) would be erased by the next blit, which restores a
        cached background. Call this right after adding it, and
        :meth:`remove_overlay_artist` when it goes.

        Args:
            axis: The axis the artist was added to.
            artist: Any Matplotlib artist that already belongs to
                ``self.axs[axis]``.
        """
        self._extra_blit_artists.setdefault(axis, []).append(artist)
        self._compositor.invalidate(axis)

    def remove_overlay_artist(self, axis: str, artist: Artist) -> None:
        """Unregister an artist previously added via :meth:`add_overlay_artist`.

        This does not remove *artist* from the Axes; the caller is still
        responsible for calling ``artist.remove()`` itself.
        """
        artists = self._extra_blit_artists.get(axis)
        if artists and artist in artists:
            artists.remove(artist)
        self._compositor.invalidate(axis)

    @property
    def metadata(self) -> dict[str, Any]:
        """Return the primary image's spacing / origin / size (``None`` without one)."""
        img = self.viewer_state.primary_image
        if img is None:
            return {"spacing": None, "origin": None, "size": None}
        return {
            "spacing": img.GetSpacing(),
            "origin": img.GetOrigin(),
            "size": img.GetSize(),
        }

    def destroy(self) -> None:
        """Cancel pending callbacks, unsubscribe from the state, then destroy.

        The state's thread pool is closed only when this viewer created the
        state. A host that injected a state owns it and must call
        :meth:`SliceViewerState.close` itself; its non-daemon workers
        otherwise delay interpreter exit.
        """
        self.drawing_manager.cancel()
        self._contour_redraws.cancel()
        self._compositor.cancel_pending()
        self.event_handler.cancel_pending()
        for cid in self._mpl_cids:
            self.canvas.mpl_disconnect(cid)
        self._mpl_cids.clear()
        for event_name, callback in self._state_listeners:
            self.viewer_state.remove_listener(event_name, callback)
        self._state_listeners.clear()
        if self._owns_state:
            self.viewer_state.close()
        else:
            logger.debug(
                "Viewer destroyed with an injected state; its background thread "
                "pool stays open. Call SliceViewerState.close() when the state "
                "itself is no longer needed."
            )
        super().destroy()
