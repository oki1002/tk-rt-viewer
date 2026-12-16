"""Tests for the 2.4.0 views, dose difference and registration memory."""

import tkinter as tk

import numpy as np
import pytest
import SimpleITK as sitk
from matplotlib.patches import Circle

from tk_rt_viewer import DicomViewer, SliceViewerState
from tk_rt_viewer.registration import RegistrationSession, deformable
from tk_rt_viewer.registration.session import crop_moving_to_region
from tk_rt_viewer.rendering.dose_difference import difference_to_rgba


def _image(array: np.ndarray) -> sitk.Image:
    return sitk.GetImageFromArray(array)


@pytest.fixture
def viewer():
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    state = SliceViewerState()
    widget = DicomViewer(root, state=state)
    widget.pack(fill="both", expand=True)
    state.set_primary_image_data(_image(np.zeros((12, 16, 20), dtype=np.int16)))
    yield widget
    widget.destroy()
    state.close()
    root.destroy()


class TestLayouts:
    @pytest.mark.parametrize("main", ["axial", "coronal", "sagittal"])
    def test_main_view_takes_the_large_cell(self, viewer, main) -> None:
        viewer.viewer_state.set_main_view(main)
        widths = {axis: ax.get_position().width for axis, ax in viewer.axs.items()}
        assert max(widths, key=widths.get) == main

    def test_unknown_main_view_is_rejected(self) -> None:
        state = SliceViewerState()
        with pytest.raises(ValueError, match="main view"):
            state.set_main_view("oblique")
        state.close()

    @pytest.mark.parametrize(("mode", "rows"), [("compare_1x2", 1), ("compare_2x2", 2)])
    def test_compare_layout_pairs_the_views(self, viewer, mode, rows) -> None:
        viewer.viewer_state.set_layout_mode(mode)
        assert len(viewer.axs) == rows
        assert len(viewer._views) == rows * 2

    def test_compare_views_share_zoom(self, viewer) -> None:
        viewer.viewer_state.set_layout_mode("compare_1x2")
        viewer.set_zoom("axial", 2.0)
        primary, secondary = viewer._views.values()
        assert secondary.get_xlim() == pytest.approx(primary.get_xlim())

    def test_scroll_updates_both_views(self, viewer) -> None:
        state = viewer.viewer_state
        data = np.arange(12, dtype=np.int16)[:, None, None] * np.ones((1, 16, 20))
        state.set_secondary_image_data(_image(data.astype(np.int16) * 20))
        state.set_layout_mode("compare_1x2")
        artist = viewer.image_layer.primary_artist("axial:secondary")
        before = artist.get_array().copy()
        state.set_index("axial", 11)
        assert not np.array_equal(before, artist.get_array())


class TestDoseDifference:
    def test_colors_follow_the_sign_of_the_difference(self) -> None:
        percent = np.array([[6.0, 5.0, 0.0, -5.0, -6.0, np.nan]])
        rgba = difference_to_rgba(percent, 5.0, 0.5)[0]
        assert rgba[0, 0] > rgba[0, 2]
        assert rgba[4, 2] > rgba[4, 0]
        assert list(rgba[[1, 2, 3, 5], 3]) == [0, 0, 0, 0]

    def test_difference_is_percent_of_the_reference_maximum(self, viewer) -> None:
        state = viewer.viewer_state
        reference = np.full((12, 16, 20), 50.0, dtype=np.float32)
        evaluation = reference.copy()
        evaluation[6] = 55.0
        state.set_dose_difference(_image(reference), _image(evaluation))
        assert state.get_dose_difference_slice("axial")[0, 0] == pytest.approx(10.0)
        assert viewer.dose_difference.blit_artists("axial")
        state.clear_dose_difference()
        assert not viewer.dose_difference.blit_artists("axial")

    def test_area_outside_either_grid_is_not_a_difference(self, viewer) -> None:
        state = viewer.viewer_state
        reference = _image(np.full((12, 16, 20), 50.0, dtype=np.float32))
        evaluation = _image(np.full((12, 16, 10), 50.0, dtype=np.float32))
        state.set_dose_difference(reference, evaluation)
        percent = state.get_dose_difference_slice("axial")
        assert np.isnan(percent[:, 15]).all()

    def test_negative_tolerance_is_rejected(self) -> None:
        state = SliceViewerState()
        with pytest.raises(ValueError, match="tolerance"):
            state.set_dose_tolerance_percent(-1.0)
        state.close()

    def test_new_primary_image_clears_the_difference(self, viewer) -> None:
        state = viewer.viewer_state
        dose = _image(np.ones((12, 16, 20), dtype=np.float32))
        state.set_dose_difference(dose, dose)
        state.set_primary_image_data(_image(np.zeros((4, 4, 4), dtype=np.int16)))
        assert state.dose_difference is None


class TestRegistrationMemory:
    def test_moving_is_cropped_around_the_region(self) -> None:
        image = sitk.Image([300, 300, 300], sitk.sitkInt16)
        session = RegistrationSession.create(image, image)
        region = image[100:140, 100:140, 100:140]
        shift = sitk.TranslationTransform(3, (20.0, 0.0, 0.0))
        cropped = crop_moving_to_region(session, region, shift, margin_mm=10.0)
        assert all(size < 70 for size in cropped.GetSize())
        assert cropped.GetOrigin()[0] == pytest.approx(110.0, abs=1.0)

    def test_demons_skips_fine_levels_for_large_regions(self, monkeypatch) -> None:
        monkeypatch.setattr(deformable, "DEMONS_MAX_VOXELS", 1000)
        assert deformable._demons_factors(512) == (4, 2, 1)
        assert deformable._demons_factors(8000) == (4, 2)
        assert deformable._demons_factors(10**9) == (4,)


class TestSecondaryViewInput:
    def test_brush_cursor_is_added_to_the_hovered_view(self, viewer) -> None:
        viewer.viewer_state.set_layout_mode("compare_1x2")
        secondary = viewer._views["axial:secondary"]
        viewer._hover_view = "axial:secondary"
        circle = Circle((0, 0), 1.0)
        viewer.add_axes_artist("axial", circle)
        assert circle.axes is secondary
