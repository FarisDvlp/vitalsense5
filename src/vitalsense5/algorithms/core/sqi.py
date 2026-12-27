"""
Sensor-Aware Signal Quality Index (SQI) & Beat-Level Template Matching (`Models_v2`).

Provides:
1. Window-level SQI (`evaluate_sqi`):
   - `MAX30102Profile`: enforces physiological optical PI in [0.2%, 20.0%],
     positive skewness, cardiac relative power [0.5–4.0 Hz] >= 0.50, and rail/flatline checks.
   - `PM6100Profile`: bypasses upper PI ceiling (for AC-coupled/AGC-clamped signals),
     relying on skewness, cardiac relative power, saturation/rail clipping, and flatline checks.
2. Beat-level template-matching SQI (`compute_beat_template_sqi`):
   - Resamples each detected beat `[trough_i, trough_{i+1}]` to 100 points, Z-scores it,
     computes the window's median beat template, and flags motion-corrupted beats
     whose Pearson correlation `r_i < 0.80`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple, Union
import numpy as np

from .profiles import SensorProfile, get_sensor_profile

_TRAPEZOID_FN = getattr(np, "trapezoid", getattr(np, "trapz", None))
_HANN_1024 = np.hanning(1024)
_FREQS_1024_200 = np.fft.rfftfreq(1024, d=1.0 / 200.0)
_FREQS_1024_125 = np.fft.rfftfreq(1024, d=1.0 / 125.0)


@dataclass(frozen=True)
class SQIResult:
    """Window-level Signal Quality Index assessment results."""

    is_valid: bool
    skewness: float
    perfusion_index: float
    relative_power: float
    saturation_ratio: float
    max_flatline_sec: float
    profile_name: str
    status: str


@dataclass(frozen=True)
class BeatTemplateSQIResult:
    """Beat-level template-matching SQI results."""

    valid_mask: np.ndarray      # bool array, shape (n_beats,)
    correlations: np.ndarray    # float64 Pearson r per beat, shape (n_beats,)
    template: np.ndarray        # normalized median template, shape (template_len,)
    valid_ratio: float          # fraction of beats with r >= min_corr


def compute_skewness_sqi(signal: np.ndarray) -> float:
    """Computes standardized 3rd central moment (skewness)."""
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1 or len(signal) == 0:
        return 0.0
    if not np.all(np.isfinite(signal)):
        return float("nan")
    std_val = float(np.std(signal))
    if std_val < 1e-8:
        return 0.0
    diff = signal - np.mean(signal)
    m2 = float(np.mean(diff ** 2))
    m3 = float(np.mean(diff ** 3))
    if m2 < 1e-12:
        return 0.0
    return float(m3 / (m2 ** 1.5))


def compute_perfusion_index(
    raw_signal: np.ndarray,
    filtered_signal: Optional[np.ndarray] = None,
) -> float:
    """Computes optical Perfusion Index: PI = (AC / |DC|) * 100%."""
    raw_signal = np.asarray(raw_signal, dtype=np.float64)
    if raw_signal.ndim != 1 or len(raw_signal) == 0:
        return 0.0
    if not np.all(np.isfinite(raw_signal)):
        return float("nan")

    if filtered_signal is not None:
        filt = np.asarray(filtered_signal, dtype=np.float64)
        if filt.ndim != 1 or len(filt) == 0 or not np.all(np.isfinite(filt)):
            return float("nan")
        ac = float(np.ptp(filt))
    else:
        ac = float(np.ptp(raw_signal))

    dc = abs(float(np.mean(raw_signal)))
    if dc < 1e-8:
        return 0.0
    return float((ac / dc) * 100.0)


def compute_cardiac_relative_power(
    signal: np.ndarray,
    fs: float = 200.0,
    cardiac_band: Tuple[float, float] = (0.5, 4.0),
    total_band: Tuple[float, float] = (0.0, 8.0),
) -> float:
    """Computes ratio of cardiac-band [0.5, 4.0 Hz] power to total [0.0, 8.0 Hz] power."""
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1 or len(signal) == 0:
        return 0.0
    if not np.all(np.isfinite(signal)):
        return float("nan")
    if float(np.std(signal)) < 1e-8:
        return 0.0

    nperseg = min(1024, len(signal))
    if nperseg < 16:
        return 0.0

    step = max(1, nperseg - (nperseg // 2))
    segs = np.lib.stride_tricks.sliding_window_view(signal, nperseg)[::step]
    segs_centered = segs - np.mean(segs, axis=-1, keepdims=True)
    win = _HANN_1024 if nperseg == 1024 else np.hanning(nperseg)
    fft_vals = np.fft.rfft(segs_centered * win, axis=-1)
    psd = np.mean(fft_vals.real ** 2 + fft_vals.imag ** 2, axis=0)

    if nperseg == 1024 and fs == 200.0:
        freqs = _FREQS_1024_200
    elif nperseg == 1024 and fs == 125.0:
        freqs = _FREQS_1024_125
    else:
        freqs = np.fft.rfftfreq(nperseg, d=1.0 / float(fs))

    cardiac_mask = (freqs >= cardiac_band[0]) & (freqs <= cardiac_band[1])
    total_mask = (freqs >= total_band[0]) & (freqs <= total_band[1])

    p_cardiac = float(_TRAPEZOID_FN(psd[cardiac_mask], freqs[cardiac_mask])) if np.any(cardiac_mask) else 0.0
    p_total = float(_TRAPEZOID_FN(psd[total_mask], freqs[total_mask])) if np.any(total_mask) else 0.0
    if p_total <= 1e-12:
        return 0.0
    return float(np.clip(p_cardiac / p_total, 0.0, 1.0))


compute_relative_power_sqi = compute_cardiac_relative_power


def compute_saturation_metrics(
    raw_signal: np.ndarray,
    fs: float = 200.0,
) -> Tuple[float, float]:
    """
    Computes:
    - `saturation_ratio`: fraction of samples pinned at the window's min or max rail
    - `max_flatline_sec`: longest consecutive constant run in seconds
    """
    raw_signal = np.asarray(raw_signal, dtype=np.float64)
    n = len(raw_signal)
    if n < 2 or not np.all(np.isfinite(raw_signal)):
        return 1.0, float(n) / max(float(fs), 1.0)

    smin = float(np.min(raw_signal))
    smax = float(np.max(raw_signal))
    span = smax - smin
    if span < 1e-8:
        return 1.0, float(n) / max(float(fs), 1.0)

    tol = max(1e-6, 1e-4 * span)
    at_rail = (np.abs(raw_signal - smin) <= tol) | (np.abs(raw_signal - smax) <= tol)
    # Exclude single/double-sample normal extrema by requiring at least 3 consecutive rail samples
    rail_count = 0
    if np.any(at_rail):
        padded = np.concatenate([[False], at_rail, [False]])
        r_starts = np.where(~padded[:-1] & padded[1:])[0]
        r_ends = np.where(padded[:-1] & ~padded[1:])[0]
        r_lens = r_ends - r_starts
        rail_count = int(np.sum(r_lens[r_lens >= 3]))
    saturation_ratio = float(rail_count / n)

    dz = np.abs(np.diff(raw_signal)) < 1e-9
    max_flat_samples = 0
    if np.any(dz):
        padded = np.concatenate([[False], dz, [False]])
        starts = np.where(~padded[:-1] & padded[1:])[0]
        ends = np.where(padded[:-1] & ~padded[1:])[0]
        max_flat_samples = int(np.max(ends - starts)) + 1
    max_flatline_sec = float(max_flat_samples / max(float(fs), 1.0))

    return saturation_ratio, max_flatline_sec


def composite_sqi_gating(
    skewness: float,
    perfusion_index: float,
    relative_power: float,
    saturation_ratio: float = 0.0,
    max_flatline_sec: float = 0.0,
    profile: Union[str, SensorProfile, None] = None,
    skip_pi: bool = False,
) -> Tuple[bool, str]:
    """Evaluates sensor-profile-aware composite SQI gating."""
    prof = get_sensor_profile(profile)

    non_finite = []
    if not np.isfinite(skewness):
        non_finite.append(f"skewness={skewness}")
    if not skip_pi and prof.enforce_pi_upper and not np.isfinite(perfusion_index):
        non_finite.append(f"perfusion_index={perfusion_index}")
    if not np.isfinite(relative_power):
        non_finite.append(f"relative_power={relative_power}")
    if non_finite:
        return False, f"INVALID_NON_FINITE: {', '.join(non_finite)}"

    failures = []
    if skewness <= prof.min_skewness:
        failures.append(f"POOR_SKEWNESS: Skewness={skewness:.3f} <= {prof.min_skewness:.3f}")

    if not skip_pi and prof.enforce_pi_upper:
        if not (prof.pi_min <= perfusion_index <= prof.pi_max):
            failures.append(
                f"INVALID_PI: Perfusion Index={perfusion_index:.2f}% outside [{prof.pi_min}%, {prof.pi_max}%]"
            )
    elif not skip_pi and not prof.enforce_pi_upper:
        # On AC-coupled/AGC monitors, still reject dead/zero-amplitude signals if DC > 0 and PI < pi_min
        if np.isfinite(perfusion_index) and perfusion_index > 0.0 and perfusion_index < prof.pi_min:
            failures.append(
                f"INVALID_PI: Perfusion Index={perfusion_index:.2f}% < {prof.pi_min}%"
            )

    if relative_power < prof.min_cardiac_power:
        failures.append(
            f"LOW_CARDIAC_POWER: Relative Power={relative_power:.3f} < {prof.min_cardiac_power:.2f}"
        )

    if saturation_ratio > prof.max_rail_clip_ratio:
        failures.append(
            f"RAIL_SATURATION: ratio={saturation_ratio:.3f} > {prof.max_rail_clip_ratio:.2f}"
        )

    if max_flatline_sec > prof.max_flatline_sec:
        failures.append(
            f"FLATLINE_GAP: max_flat={max_flatline_sec:.2f}s > {prof.max_flatline_sec:.2f}s"
        )

    if not failures:
        return True, "VALID"
    return False, "; ".join(failures)


def evaluate_sqi(
    raw_signal: np.ndarray,
    filtered_signal: Optional[np.ndarray] = None,
    fs: float = 200.0,
    profile: Union[str, SensorProfile, None] = None,
    skip_pi: bool = False,
) -> SQIResult:
    """Evaluates multi-parametric window-level SQI under the selected SensorProfile."""
    prof = get_sensor_profile(profile)
    raw_signal = np.asarray(raw_signal, dtype=np.float64)

    def _fail(status_msg: str, nan_metrics: bool = False) -> SQIResult:
        v = float("nan") if nan_metrics else 0.0
        return SQIResult(
            is_valid=False,
            skewness=v,
            perfusion_index=v,
            relative_power=v,
            saturation_ratio=1.0 if not nan_metrics else v,
            max_flatline_sec=0.0,
            profile_name=prof.name,
            status=status_msg,
        )

    if raw_signal.ndim != 1 or len(raw_signal) == 0:
        return _fail("INVALID_EMPTY_BUFFER")
    if not np.all(np.isfinite(raw_signal)):
        return _fail("INVALID_NON_FINITE: raw_signal contains NaN or Inf", nan_metrics=True)
    if len(raw_signal) < 28:
        return _fail(f"INVALID_SHORT_BUFFER: length ({len(raw_signal)}) < 28")
    if float(np.std(raw_signal)) < 1e-6 or float(np.ptp(raw_signal)) < 1e-8:
        return _fail("INVALID_FLATLINE")

    if filtered_signal is not None:
        filtered_sig = np.asarray(filtered_signal, dtype=np.float64)
        if filtered_sig.ndim != 1 or len(filtered_sig) != len(raw_signal):
            return _fail("INVALID_SHAPE: filtered_signal length mismatch")
        if not np.all(np.isfinite(filtered_sig)):
            return _fail("INVALID_NON_FINITE: filtered_signal contains NaN or Inf", nan_metrics=True)
    else:
        from .preprocessing import apply_bandpass_filter
        high_cut = min(8.0, 0.45 * float(fs))
        filtered_sig = apply_bandpass_filter(raw_signal, lowcut=0.5, highcut=high_cut, fs=fs, order=4)

    skewness = compute_skewness_sqi(filtered_sig)
    pi = compute_perfusion_index(raw_signal, filtered_sig)
    rel_power = compute_cardiac_relative_power(
        filtered_sig, fs=fs, cardiac_band=(0.5, 4.0), total_band=(0.0, 8.0)
    )
    sat_ratio, max_flat_sec = compute_saturation_metrics(raw_signal, fs=fs)

    is_valid, status = composite_sqi_gating(
        skewness=skewness,
        perfusion_index=pi,
        relative_power=rel_power,
        saturation_ratio=sat_ratio,
        max_flatline_sec=max_flat_sec,
        profile=prof,
        skip_pi=skip_pi,
    )

    return SQIResult(
        is_valid=is_valid,
        skewness=skewness,
        perfusion_index=pi,
        relative_power=rel_power,
        saturation_ratio=sat_ratio,
        max_flatline_sec=max_flat_sec,
        profile_name=prof.name,
        status=status,
    )


def compute_beat_template_sqi(
    signal: np.ndarray,
    troughs: np.ndarray,
    peaks: Optional[np.ndarray] = None,
    template_len: int = 100,
    min_corr: float = 0.80,
) -> BeatTemplateSQIResult:
    """
    Beat-level template-matching SQI:
    1. Extract each pulse `[trough_i, trough_{i+1}]` (or trailing beat using median beat length).
    2. Resample to `template_len` (default 100) and Z-score normalize each beat.
    3. Compute the element-wise median beat template across the window.
    4. Compute Pearson correlation `r_i` vs. median template; flag `r_i < min_corr` as invalid.
    """
    signal = np.asarray(signal, dtype=np.float64)
    troughs = np.asarray(troughs, dtype=np.int64)
    n_beats = len(troughs) if peaks is None else min(len(troughs), len(peaks))

    if n_beats == 0 or len(signal) < 20:
        return BeatTemplateSQIResult(
            valid_mask=np.zeros(0, dtype=bool),
            correlations=np.zeros(0, dtype=np.float64),
            template=np.zeros(template_len, dtype=np.float64),
            valid_ratio=0.0,
        )

    if n_beats < 3:
        return BeatTemplateSQIResult(
            valid_mask=np.ones(n_beats, dtype=bool),
            correlations=np.ones(n_beats, dtype=np.float64),
            template=np.zeros(template_len, dtype=np.float64),
            valid_ratio=1.0,
        )

    diffs = np.diff(troughs[:n_beats])
    pos_diffs = diffs[diffs > 10]
    median_len = int(np.median(pos_diffs)) if len(pos_diffs) > 0 else 100

    x_target = np.linspace(0.0, 1.0, template_len)
    resampled_beats = np.zeros((n_beats, template_len), dtype=np.float64)
    extractable = np.zeros(n_beats, dtype=bool)

    for i in range(n_beats):
        start = int(troughs[i])
        if i + 1 < n_beats:
            end = int(troughs[i + 1])
        else:
            end = min(len(signal) - 1, start + median_len)
        if end - start < 10 or start < 0 or end >= len(signal):
            continue
        seg = signal[start : end + 1]
        seg_std = float(np.std(seg))
        if seg_std < 1e-8:
            continue
        x_src = np.linspace(0.0, 1.0, len(seg))
        b_resamp = np.interp(x_target, x_src, seg)
        b_std = float(np.std(b_resamp))
        if b_std < 1e-8:
            continue
        resampled_beats[i] = (b_resamp - float(np.mean(b_resamp))) / b_std
        extractable[i] = True

    if int(np.sum(extractable)) < 3:
        return BeatTemplateSQIResult(
            valid_mask=extractable.copy(),
            correlations=np.where(extractable, 1.0, 0.0),
            template=np.zeros(template_len, dtype=np.float64),
            valid_ratio=float(np.mean(extractable)),
        )

    template_raw = np.median(resampled_beats[extractable], axis=0)
    t_std = float(np.std(template_raw))
    if t_std < 1e-8:
        return BeatTemplateSQIResult(
            valid_mask=extractable.copy(),
            correlations=np.where(extractable, 1.0, 0.0),
            template=np.zeros(template_len, dtype=np.float64),
            valid_ratio=float(np.mean(extractable)),
        )
    template = (template_raw - float(np.mean(template_raw))) / t_std

    corrs = np.zeros(n_beats, dtype=np.float64)
    for i in range(n_beats):
        if extractable[i]:
            corrs[i] = float(np.clip(np.dot(resampled_beats[i], template) / float(template_len), -1.0, 1.0))

    valid_mask = extractable & (corrs >= float(min_corr))
    return BeatTemplateSQIResult(
        valid_mask=valid_mask,
        correlations=corrs,
        template=template,
        valid_ratio=float(np.mean(valid_mask)),
    )


__all__ = [
    "SQIResult",
    "BeatTemplateSQIResult",
    "compute_skewness_sqi",
    "compute_perfusion_index",
    "compute_cardiac_relative_power",
    "compute_relative_power_sqi",
    "compute_saturation_metrics",
    "composite_sqi_gating",
    "evaluate_sqi",
    "compute_beat_template_sqi",
]
