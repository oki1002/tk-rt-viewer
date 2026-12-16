"""viewer_events.py — Top-level UI event dispatcher for DicomViewer.

Responsibilities:
    - Track which view the pointer is inside.
    - Route canvas events to the appropriate sub-handler.
    - Implement right-click-drag window / level adjustment directly.
    - Implement middle-button-drag panning directly.

Event priority for ``on_press`` / ``on_motion``:
    0. Pan (middle-button drag; works even while the brush is active)
    1. Brush tool (exclusive when active)
    2. Crosshair drag
    3. Window / level adjustment (right-click drag)
    4. 3-D bounding box interaction
    5. 2-D bounding box interaction

    When both boxes are visible the 3-D box wins (the more specific tool).

Hover tracking:
    ``current_axis`` (the view under the pointer) is transient input state,
    so it lives here rather than on ``SliceViewerState``.

Scroll debounce:
    Wheel steps are accumulated for ``SCROLL_DEBOUNCE_MS`` and applied in one
    ``set_index`` call, on the Tk main thread. Brush resizing is immediate.

Wheel priority:
    1. Ctrl held: zoom the view under the pointer about the pointer
       (:class:`~tk_rt_viewer.rendering.view_axes.ImageViewAxes`), even while
       the brush is active
    2. Brush tool: resize the brush
    3. Otherwise: scroll slices; ``invert_scroll`` flips the direction

Pan:
    Pressing the middle button (the wheel) over a view and dragging moves the
    view so that the image follows the pointer. The drag is measured from the
    press, so the image tracks the pointer exactly until the view reaches the
    edge of the slice. Panning only changes the view limits; it does not
    touch the state.
"""

from collections.abc import Callable

import numpy as np

from .. import events
from ..protocols import ViewerHost
from ..rendering.view_axes import ImageViewAxes
from ..state.viewer_state import SliceViewerState
from .bbox3d_handler import Bbox3dEventHandler
from .bbox_handler import BboxEventHandler
from .brush_handler import BrushEventHandler
from .crosshair_handler import CrosshairEventHandler

#: Zoom ratio per Ctrl + wheel notch.
ZOOM_STEP: float = 1.1

#: Debounce window (ms) for batching scroll events; short enough to feel
#: immediate, long enough to coalesce a wheel flick.
SCROLL_DEBOUNCE_MS: int = 30

# Slice steps per navigation key (PageUp / PageDown move by 10)
_KEY_STEPS: dict[str, int] = {"up": 1, "down": -1, "pageup": 10, "pagedown": -10}

# Right mouse button drives the window/level drag
_WL_BUTTON: int = 3

# Middle mouse button (wheel press) drives the pan drag
_PAN_BUTTON: int = 2

# Window/level drag sensitivity (display units per pixel) at the reference
# width; scaled by the window at drag start so a 400 HU and a 4 Gy window
# feel alike
_WINDOW_UNITS_PER_PIXEL: float = 2.0
_LEVEL_UNITS_PER_PIXEL: float = 1.0
_WL_REFERENCE_WINDOW: float = 400.0

# Smallest window width a drag may produce (zero would flatten the image and
# stall the width scaling)
_MIN_WINDOW_WIDTH: float = 1.0


class ViewerEventHandler:
    """Dispatch matplotlib canvas events to specialised sub-handlers."""

    def __init__(
        self,
        state: SliceViewerState,
        viewer: ViewerHost,
        *,
        invert_scroll: bool = False,
        is_on_secondary_view: Callable[[], bool] = lambda: False,
    ) -> None:
        self.state = state
        # On a secondary view of a compare layout, W/L drags target the secondary
        self._is_on_secondary_view = is_on_secondary_view
        self.viewer = viewer
        #: Reverse the wheel direction for slice scrolling only (the brush
        #: size and zoom keep theirs)
        self.invert_scroll: bool = invert_scroll

        self._current_axis: str = ""

        self.crosshair_handler = CrosshairEventHandler(state, viewer, self)
        self.brush_handler = BrushEventHandler(state, viewer, self)
        self.bbox_handler = BboxEventHandler(state, viewer, self)
        self.bbox_3d_handler = Bbox3dEventHandler(state, viewer, self)

        # Window / level drag state.
        self._dragging_wl: bool = False
        self._wl_start_pos: tuple[int, int] | None = None
        self._wl_initial: tuple[float, float] | None = None
        self._wl_target: str = "primary"

        # Pan drag state: the view being panned and the pointer position
        # (display pixels) and view limits at the press. ``None`` when idle.
        self._pan_axis: str = ""
        self._pan_start: (
            tuple[float, float, tuple[float, float], tuple[float, float]] | None
        ) = None

        # Scroll debounce state (Tk main thread only)
        self._scroll_handle: str | None = None
        self._scroll_accum: int = 0
        self._scroll_axis: str | None = None

        self.state.add_listener(
            events.BRUSH_TOOL_ACTIVE_CHANGED, self._on_brush_tool_active_changed
        )

    @property
    def current_axis(self) -> str:
        """The view the pointer is inside, or ``""`` when it is outside all views."""
        return self._current_axis

    # ------------------------------------------------------------------
    # Brush tool activation
    # ------------------------------------------------------------------
    def _on_brush_tool_active_changed(self, is_active: bool) -> None:
        if is_active:
            self.brush_handler.activate()
            # The brush claims the mouse: abandon every other drag
            self._reset_wl_drag()
            self._end_pan()
            self.crosshair_handler.cancel()
            self.bbox_handler.cancel()
            self.bbox_3d_handler.cancel()
        else:
            self.brush_handler.deactivate()

    def _reset_wl_drag(self) -> None:
        """Clear all window/level drag state."""
        self._dragging_wl = False
        self._wl_start_pos = None
        self._wl_initial = None

    # ------------------------------------------------------------------
    # Axes enter / leave
    # ------------------------------------------------------------------
    def on_enter_axes(self, event) -> None:
        """Track which view the cursor is currently inside."""
        self._current_axis = next(
            (axis for axis, ax in self.viewer.axes_map.items() if event.inaxes == ax),
            "",
        )

    def on_leave_axes(self, event) -> None:
        """Clear the active axis and hide the brush cursor on exit."""
        self._current_axis = ""
        if self.state.brush_tool_active:
            self.brush_handler.remove_cursor()
            self.viewer.refresh_canvas()

    # ------------------------------------------------------------------
    # Scroll
    # ------------------------------------------------------------------
    def on_scroll(self, event) -> None:
        """Zoom (Ctrl), resize the brush, or accumulate a debounced slice scroll."""
        if self._ctrl_held(event):
            self._zoom_at_pointer(event)
            return

        if self.state.brush_tool_active and self._current_axis:
            self.brush_handler.handle_scroll(event)
            return

        axis = self._current_axis
        if not axis or self.state.primary_image is None:
            return

        # Flush the previous view's pending steps before switching views
        if self._scroll_axis is not None and self._scroll_axis != axis:
            self._cancel_scroll_timer()
            self._flush_scroll()

        self._scroll_axis = axis
        direction = -1 if self.invert_scroll else 1
        self._scroll_accum += direction * int(np.sign(event.step))

        self._cancel_scroll_timer()
        handle = self.viewer.schedule(SCROLL_DEBOUNCE_MS, self._flush_scroll)
        if handle is None:
            # No Tk event loop (headless): apply immediately
            self._flush_scroll()
            return
        self._scroll_handle = handle

    def _zoom_at_pointer(self, event) -> None:
        """Zoom the view under the pointer one notch, about the pointer."""
        ax = self.viewer.axes_map.get(self._current_axis)
        if (
            not isinstance(ax, ImageViewAxes)
            or self.state.primary_image is None
            or event.xdata is None
            or event.ydata is None
            or not event.step
        ):
            return
        factor = ZOOM_STEP ** float(np.sign(event.step))
        ax.zoom_to(ax.zoom_factor() * factor, anchor=(event.xdata, event.ydata))
        self.viewer.refresh_canvas()

    @staticmethod
    def _ctrl_held(event) -> bool:
        """Return whether Ctrl is held during *event*.

        ``modifiers`` (Matplotlib >= 3.7) is read from the GUI event itself;
        ``key`` only reflects the last key event the canvas received, so it
        is a fallback.
        """
        modifiers = getattr(event, "modifiers", None)
        if modifiers is not None:
            return "ctrl" in modifiers
        key = event.key or ""
        return key in ("control", "ctrl") or key.startswith("ctrl+")

    def _cancel_scroll_timer(self) -> None:
        """Cancel the pending scroll-debounce callback, if any."""
        if self._scroll_handle is None:
            return
        self.viewer.cancel_scheduled(self._scroll_handle)
        self._scroll_handle = None

    def _flush_scroll(self) -> None:
        """Apply the accumulated scroll steps and draw the new slice immediately."""
        accum = self._scroll_accum
        axis = self._scroll_axis
        self._scroll_accum = 0
        self._scroll_axis = None
        self._scroll_handle = None

        if not axis or accum == 0 or self.state.primary_image is None:
            return

        current = self.state.indices.get(axis, 0)
        self.state.set_index(axis, current + accum, update_crosshair=True)
        self.viewer.flush_redraws()

    def cancel_pending(self) -> None:
        """Cancel a pending scroll flush and unregister from the state (teardown)."""
        self._cancel_scroll_timer()
        self._scroll_accum = 0
        self._scroll_axis = None
        self.state.remove_listener(
            events.BRUSH_TOOL_ACTIVE_CHANGED, self._on_brush_tool_active_changed
        )

    # ------------------------------------------------------------------
    # Mouse press
    # ------------------------------------------------------------------
    def on_press(self, event) -> None:
        """Dispatch a mouse press to the handler with the highest priority.

        A drag still in progress when a new press arrives means its release
        was lost; it is ended first so it cannot resume on the next motion.
        """
        if self.viewer.toolbar_mode:
            # The toolbar's zoom / pan owns the mouse
            return

        if self._any_drag_in_progress():
            self._recover_lost_drag(event)

        # Priority 0: pan, even while the brush is active
        if event.button == _PAN_BUTTON:
            self._begin_pan(event)
            return

        # Priority 1: brush tool (exclusive)
        if self.state.brush_tool_active:
            self.brush_handler.handle_press(event)
            return

        # Priority 2: crosshair drag
        if self.crosshair_handler.handle_press(event):
            return

        # Priority 3: window / level (right-click)
        if event.button == _WL_BUTTON:
            self._begin_wl_drag(event)
            return

        # Priority 4: 3-D bounding box, then priority 5: 2-D bounding box
        if event.button == 1 and self._current_axis:
            if self.bbox_3d_handler.handle_press(event):
                return
            self.bbox_handler.handle_press(event)

    # ------------------------------------------------------------------
    # Pan
    # ------------------------------------------------------------------
    def _begin_pan(self, event) -> None:
        """Start panning the view under the pointer, if it can be panned."""
        ax = self.viewer.axes_map.get(self._current_axis)
        if (
            not isinstance(ax, ImageViewAxes)
            or self.state.primary_image is None
            or event.x is None
            or event.y is None
        ):
            return
        self._pan_axis = self._current_axis
        self._pan_start = (event.x, event.y, ax.get_xlim(), ax.get_ylim())

    def _apply_pan(self, event) -> None:
        """Move the view so the image follows the pointer since the press.

        The shift is converted from display pixels to data units with the
        limits at the press, so it keeps its sign on an inverted axis.
        """
        ax = self.viewer.axes_map.get(self._pan_axis)
        if (
            self._pan_start is None
            or not isinstance(ax, ImageViewAxes)
            or event.x is None
            or event.y is None
        ):
            return
        width, height = ax.bbox.width, ax.bbox.height
        if width <= 0 or height <= 0:
            return
        start_x, start_y, xlim, ylim = self._pan_start
        shift_x = (event.x - start_x) / width * (xlim[1] - xlim[0])
        shift_y = (event.y - start_y) / height * (ylim[1] - ylim[0])
        ax.pan_to(
            (xlim[0] + xlim[1]) / 2 - shift_x,
            (ylim[0] + ylim[1]) / 2 - shift_y,
        )
        self.viewer.refresh_canvas()

    def _end_pan(self) -> None:
        """Clear all pan drag state."""
        self._pan_axis = ""
        self._pan_start = None

    def _begin_wl_drag(self, event) -> None:
        """Start a window/level drag, resolving its target image once.

        Shift targets the other image for this drag, when a secondary image
        is loaded.
        """
        target = (
            "secondary"
            if self._is_on_secondary_view()
            else self.state.window_level_target
        )
        if event.key == "shift" and self.state.secondary_image is not None:
            target = "secondary" if target == "primary" else "primary"
        if target == "secondary" and self.state.secondary_image is None:
            target = "primary"

        self._wl_target = target
        self._dragging_wl = True
        self._wl_start_pos = (event.x, event.y)
        self._wl_initial = (
            self.state.window_level
            if target == "primary"
            else self.state.effective_secondary_window_level()
        )

    # ------------------------------------------------------------------
    # Mouse motion
    # ------------------------------------------------------------------
    def on_motion(self, event) -> None:
        """Route a mouse motion to the drag in progress, by priority.

        A drag flag still set while no button is held means the release was
        lost (released outside the canvas, a focus change, the toolbar
        grabbing the mouse); the drag is ended instead of resumed.
        """
        if self._no_button_held(event) and self._any_drag_in_progress():
            self._recover_lost_drag(event)
            return

        if self._pan_start is not None:
            self._apply_pan(event)
            return
        if self.state.brush_tool_active:
            self.brush_handler.handle_motion(event)
            return
        if self.crosshair_handler.is_dragging:
            self.crosshair_handler.handle_motion(event)
            return
        if self._dragging_wl:
            self._apply_wl_drag(event)
            return
        if self.bbox_3d_handler.is_dragging:
            self.bbox_3d_handler.handle_motion(event)
            return
        if self.bbox_handler.is_dragging:
            self.bbox_handler.handle_motion(event)

    @staticmethod
    def _no_button_held(event) -> bool:
        """Return whether *event* carries no currently-held mouse button.

        Uses ``event.buttons`` (Matplotlib >= 3.10), built from the event's
        own button mask. The singular ``event.button`` is useless here: for
        motion events Matplotlib fills it from the last press, and it stays
        set exactly when the release was lost.
        """
        buttons = getattr(event, "buttons", None)
        if buttons is not None:
            return not buttons
        return event.button is None

    def _any_drag_in_progress(self) -> bool:
        """``True`` if any sub-handler (or the W/L or pan drag) is mid-drag."""
        return (
            self.brush_handler.is_dragging
            or self.crosshair_handler.is_dragging
            or self._dragging_wl
            or self._pan_start is not None
            or self.bbox_handler.is_dragging
            or self.bbox_3d_handler.is_dragging
        )

    def _recover_lost_drag(self, event) -> None:
        """End whichever drag is in progress after its release event was lost.

        A brush stroke is committed (the user saw the paint land); the other
        drags already applied every motion, so their flags are just cleared.
        """
        if self.brush_handler.is_dragging:
            self.brush_handler.handle_release(event)
        if self.crosshair_handler.is_dragging:
            self.crosshair_handler.cancel()
        if self.bbox_handler.is_dragging:
            self.bbox_handler.cancel()
        if self.bbox_3d_handler.is_dragging:
            self.bbox_3d_handler.cancel()
        if self._dragging_wl:
            self._reset_wl_drag()
        if self._pan_start is not None:
            self._end_pan()

    def _apply_wl_drag(self, event) -> None:
        """Translate a right-drag into a window/level change.

        Horizontal drag adjusts the window width, vertical drag the level.
        """
        if (
            self._wl_start_pos is None
            or self._wl_initial is None
            or event.x is None
            or event.y is None
        ):
            return
        dx = event.x - self._wl_start_pos[0]
        dy = event.y - self._wl_start_pos[1]
        init_window, init_level = self._wl_initial
        scale = max(abs(init_window), _MIN_WINDOW_WIDTH) / _WL_REFERENCE_WINDOW
        new_window = max(
            _MIN_WINDOW_WIDTH,
            init_window + dx * _WINDOW_UNITS_PER_PIXEL * scale,
        )
        new_level = init_level - dy * _LEVEL_UNITS_PER_PIXEL * scale
        self.state.apply_window_level_delta(self._wl_target, new_window, new_level)

    # ------------------------------------------------------------------
    # Mouse release
    # ------------------------------------------------------------------
    def on_release(self, event) -> None:
        """Release all in-progress drag operations."""
        if event.button == _PAN_BUTTON and self._pan_start is not None:
            self._end_pan()
            return

        if self.state.brush_tool_active:
            self.brush_handler.handle_release(event)
            return

        self.crosshair_handler.handle_release(event)

        if self.bbox_3d_handler.is_dragging:
            self.bbox_3d_handler.handle_release(event)

        if self.bbox_handler.is_dragging:
            self.bbox_handler.handle_release(event)

        if self._dragging_wl:
            self._reset_wl_drag()

    # ------------------------------------------------------------------
    # Keyboard
    # ------------------------------------------------------------------
    def on_key_press(self, event) -> None:
        """Navigate slices with Up / Down (+-1) and PageUp / PageDown (+-10) keys."""
        axis = self._current_axis
        if not axis or self.state.primary_image is None:
            return
        delta = _KEY_STEPS.get(event.key)
        if delta is None:
            return
        current = self.state.indices[axis]
        self.state.set_index(axis, current + delta, update_crosshair=True)
        self.viewer.flush_redraws()
