"""dose_difference.py — Difference between a reference and an evaluation dose."""

from collections.abc import Callable
from dataclasses import dataclass

import SimpleITK as sitk

#: Default tolerance treated as agreement (% of the normalization dose)
DEFAULT_DOSE_TOLERANCE_PERCENT: float = 5.0


@dataclass(frozen=True, eq=False)
class DoseDifference:
    """Dose difference on the primary grid.

    Attributes:
        percent: float32 image of (evaluation - reference) in % of the
            normalization dose; NaN outside either dose grid.
        normalization_gy: The dose taken as 100 % (Gy).
    """

    percent: sitk.Image
    normalization_gy: float


def compute_dose_difference(
    reference: sitk.Image,
    evaluation: sitk.Image,
    resample: Callable[[sitk.Image, sitk.Transform | None, float], sitk.Image],
    evaluation_transform: sitk.Transform | None = None,
    normalization_gy: float | None = None,
) -> DoseDifference:
    """Resample both doses onto the primary grid and subtract them.

    Args:
        reference: Reference dose (Gy).
        evaluation: Dose to compare (Gy).
        resample: ``(image, transform, fill_value)`` onto the primary grid.
        evaluation_transform: Maps primary points to *evaluation* points.
        normalization_gy: Dose taken as 100 %; defaults to the reference maximum.

    Raises:
        ValueError: If the normalization dose is not positive.
    """
    if normalization_gy is None:
        statistics = sitk.MinimumMaximumImageFilter()
        statistics.Execute(reference)
        normalization_gy = statistics.GetMaximum()
    if not normalization_gy > 0:
        raise ValueError(f"Normalization dose must be positive: {normalization_gy}.")

    # NaN outside a grid, so area covered by one dose only is not a difference
    base = resample(sitk.Cast(reference, sitk.sitkFloat32), None, float("nan"))
    target = resample(
        sitk.Cast(evaluation, sitk.sitkFloat32), evaluation_transform, float("nan")
    )
    percent = sitk.Cast((target - base) * (100.0 / normalization_gy), sitk.sitkFloat32)
    return DoseDifference(percent=percent, normalization_gy=float(normalization_gy))
