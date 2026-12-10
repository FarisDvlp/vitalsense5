"""
Sensor- & Window-Length-Invariant 107-Feature Extraction (`Models_v2.blood_pressure`).

Canonical 107 features (`FEATURE_NAMES_107`, Categories A–F):
- Unified 200 Hz sampling rate (`resample_poly` for non-200 Hz inputs).
- Identical 0.5–8.0 Hz 4th-order zero-phase Butterworth bandpass + per-segment/window
  Z-score normalization.
- Savitzky-Golay 1st/2nd derivatives (`window_length=21, polyorder=3` @ 200 Hz).
- Window-length-invariant Category D (normalized PSD, `nfft=1024`) & Category E:
  for 60s windows, computed as the median across clean 2.1s (420-sample) sub-segments.
- Categories A–C aggregated via median across beat-template-validated pulses (`r >= 0.80`).
- Category F uses authentic clinical demographics only (zero synthetic demographics).
"""

from __future__ import annotations

import math
from typing import AbstractSet, Dict, List, Optional, Union
import numpy as np
import scipy.integrate
import scipy.signal
import scipy.stats

from ..core.morphology import BeatSegment, FiducialResult, extract_all_fiducials
from ..core.preprocessing import (
    apply_bandpass_filter,
    detrend_signal,
    resample_signal,
    zscore_normalize,
)
from ..core.sqi import BeatTemplateSQIResult, compute_beat_template_sqi

_TRAPEZOID_FN = getattr(np, "trapezoid", getattr(scipy.integrate, "trapezoid", getattr(np, "trapz", None)))

# Categories A–C (Features 1–57)
CAT_ABC_FEATURE_NAMES: List[str] = [
    # Category A: Morphological Time & Amplitude Features (1-24)
    "systolic_peak_amp",           # 1
    "diastolic_peak_amp",          # 2
    "dicrotic_notch_amp",          # 3
    "systolic_peak_time",          # 4
    "dicrotic_notch_time",         # 5
    "diastolic_peak_time",         # 6
    "delta_t",                     # 7
    "pulse_interval",              # 8
    "peak_to_peak_interval",       # 9
    "pulse_width_50",              # 10
    "inflection_point_area_ratio", # 11
    "augmentation_index",          # 12
    "alt_augmentation_index",      # 13
    "systolic_output_curve",       # 14
    "diastolic_downward_curve",    # 15
    "t1_tpp_ratio",                # 16
    "t2_tpp_ratio",                # 17
    "t3_tpp_ratio",                # 18
    "delta_t_tpp_ratio",           # 19
    "z_x_ratio",                   # 20
    "t2_z_ratio",                  # 21
    "t3_y_ratio",                  # 22
    "x_decay_rate",                # 23
    "z_decay_rate",                # 24
    # Category B: Width-Related Pulse Features (25-41)
    "pulse_width_25",              # 25
    "pulse_width_75",              # 26
    "w25_t1_ratio",                # 27
    "w25_t2_ratio",                # 28
    "w25_t3_ratio",                # 29
    "w25_delta_t_ratio",           # 30
    "w25_tpi_ratio",               # 31
    "w50_t1_ratio",                # 32
    "w50_t2_ratio",                # 33
    "w50_t3_ratio",                # 34
    "w50_delta_t_ratio",           # 35
    "w50_tpi_ratio",               # 36
    "w75_t1_ratio",                # 37
    "w75_t2_ratio",                # 38
    "w75_t3_ratio",                # 39
    "w75_delta_t_ratio",           # 40
    "w75_tpi_ratio",               # 41
    # Category C: APG & VPG Derivative Features (42-57)
    "apg_a1",                      # 42
    "time_a1",                     # 43
    "vpg_a2",                      # 44
    "time_a2",                     # 45
    "apg_b1",                      # 46
    "time_b1",                     # 47
    "vpg_b2",                      # 48
    "time_b2",                     # 49
    "vpg_ratio_b2_a2",             # 50
    "apg_ratio_b1_a1",             # 51
    "ta1_tpp_ratio",               # 52
    "tb1_tpp_ratio",               # 53
    "tb2_tpp_ratio",               # 54
    "ta2_tpp_ratio",               # 55
    "ta1_ta2_diff_ratio",          # 56
    "tb1_tb2_diff_ratio",          # 57
]

# Category F Ratios (Features 58–75)
DEMOGRAPHIC_RATIO_FEATURE_NAMES: List[str] = [
    "height_delta_t_ratio",        # 58
    "weight_delta_t_ratio",        # 59
    "bmi_delta_t_ratio",           # 60
    "height_t1_ratio",             # 61
    "weight_t1_ratio",             # 62
    "bmi_t1_ratio",                # 63
    "height_t2_ratio",             # 64
    "weight_t2_ratio",             # 65
    "bmi_t2_ratio",                # 66
    "height_t3_ratio",             # 67
    "weight_t3_ratio",             # 68
    "bmi_t3_ratio",                # 69
    "height_tpi_ratio",            # 70
    "weight_tpi_ratio",            # 71
    "bmi_tpi_ratio",               # 72
    "height_tpp_ratio",            # 73
    "weight_tpp_ratio",            # 74
    "bmi_tpp_ratio",               # 75
]

# Category D: Spectral Features (Features 76–91)
CAT_D_FEATURE_NAMES: List[str] = [
    "spectral_peak_1",             # 76
    "spectral_peak_2",             # 77
    "spectral_peak_3",             # 78
    "spectral_freq_1",             # 79
    "spectral_freq_2",             # 80
    "spectral_freq_3",             # 81
    "spectral_area_0_2",           # 82
    "spectral_area_2_5",           # 83
    "spectral_area_ratio",         # 84
    "harmonic_peak_ratio_1",       # 85
    "harmonic_peak_ratio_2",       # 86
    "harmonic_freq_ratio_1",       # 87
    "harmonic_freq_ratio_2",       # 88
    "f_max",                       # 89
    "magnitude_at_f_max",          # 90
    "relative_spectral_energy",    # 91
]

# Category E: Statistical & Information-Theoretic Features (Features 92–101)
CAT_E_FEATURE_NAMES: List[str] = [
    "mean",                        # 92
    "median",                      # 93
    "std",                         # 94
    "percentile_25",               # 95
    "percentile_75",               # 96
    "mad",                         # 97
    "iqr",                         # 98
    "skewness",                    # 99
    "kurtosis",                    # 100
    "shannon_entropy",             # 101
]

# Category F Demographics & HR (Features 102–107)
DEMOGRAPHIC_HR_FEATURE_NAMES: List[str] = [
    "height",                      # 102
    "weight",                      # 103
    "gender",                      # 104
    "age",                         # 105
    "bmi",                         # 106
    "heart_rate",                  # 107
]

FEATURE_NAMES_107: List[str] = (
    CAT_ABC_FEATURE_NAMES
    + DEMOGRAPHIC_RATIO_FEATURE_NAMES
    + CAT_D_FEATURE_NAMES
    + CAT_E_FEATURE_NAMES
    + DEMOGRAPHIC_HR_FEATURE_NAMES
)
FEATURE_NAMES = FEATURE_NAMES_107

TARGET_FS = 200.0
SUBSEGMENT_SEC = 2.1
SUBSEGMENT_SAMPLES = int(round(SUBSEGMENT_SEC * TARGET_FS))  # 420 samples @ 200 Hz

_W25_KEYS = frozenset({
    "pulse_width_25", "w25_t1_ratio", "w25_t2_ratio",
    "w25_t3_ratio", "w25_delta_t_ratio", "w25_tpi_ratio",
})
_W50_KEYS = frozenset({
    "pulse_width_50", "w50_t1_ratio", "w50_t2_ratio",
    "w50_t3_ratio", "w50_delta_t_ratio", "w50_tpi_ratio",
})
_W75_KEYS = frozenset({
    "pulse_width_75", "w75_t1_ratio", "w75_t2_ratio",
    "w75_t3_ratio", "w75_delta_t_ratio", "w75_tpi_ratio",
})
_HANNING_420 = np.hanning(SUBSEGMENT_SAMPLES)
_RFFT_FREQS_1024_200 = np.fft.rfftfreq(1024, d=1.0 / TARGET_FS)


def _compute_pulse_width(
    pulse_waveform: np.ndarray,
    peak_idx: int,
    height_fraction: float,
    fs: float,
) -> float:
    """Computes pulse width in seconds at `height_fraction` above onset baseline."""
    v = float(pulse_waveform[0])
    x = float(pulse_waveform[peak_idx])
    if x <= v + 1e-6:
        return 0.2

    h = v + height_fraction * (x - v)
    t_rise = 0.0
    for i in range(peak_idx - 1, -1, -1):
        if pulse_waveform[i] <= h <= pulse_waveform[i + 1]:
            diff = pulse_waveform[i + 1] - pulse_waveform[i]
            frac = (h - pulse_waveform[i]) / max(diff, 1e-6)
            t_rise = float(i + frac)
            break

    t_fall = float(len(pulse_waveform) - 1)
    for i in range(peak_idx, len(pulse_waveform) - 1):
        if pulse_waveform[i] >= h >= pulse_waveform[i + 1]:
            diff = pulse_waveform[i] - pulse_waveform[i + 1]
            frac = (pulse_waveform[i] - h) / max(diff, 1e-6)
            t_fall = float(i + frac)
            break

    return float(max((t_fall - t_rise) / float(fs), 0.01))


def _extract_single_beat_features(
    beat: BeatSegment,
    next_beat_peak: Optional[int],
    z_signal: np.ndarray,
    fs: float,
    feature_subset: Optional[AbstractSet[str]] = None,
) -> Dict[str, float]:
    """Extracts Categories A, B, and C features for a single pulse cycle."""
    t_onset = beat.onset_idx
    t_sys = beat.systolic_peak_idx
    t_notch = beat.dicrotic_notch_idx
    t_dia = beat.diastolic_peak_idx
    t_offset = beat.offset_idx

    v = beat.onset_amp
    x_val = beat.systolic_amp
    z_val = beat.notch_amp if t_notch >= 0 else (v + 0.3 * (x_val - v))
    y_val = beat.diastolic_amp if t_dia >= 0 else (v + 0.5 * (x_val - v))

    t_pi = max((t_offset - t_onset) / fs, 0.1)
    t1 = max((t_sys - t_onset) / fs, 0.02)
    t2 = (t_notch - t_onset) / fs if t_notch > t_onset else (0.4 * t_pi)
    t3 = (t_dia - t_onset) / fs if t_dia > t_onset else (0.6 * t_pi)
    if t3 <= t1:
        t3 = t1 + 0.2 * t_pi
    delta_t = max(t3 - t1, 0.01)

    if next_beat_peak is not None and next_beat_peak > t_sys:
        t_pp = max((next_beat_peak - t_sys) / fs, 0.1)
    else:
        t_pp = t_pi

    start_s = max(0, t_onset)
    end_s = min(len(z_signal), max(t_offset + 1, t_sys + 2))
    pulse_slice = z_signal[start_s:end_s]
    local_peak = min(max(t_sys - start_s, 1), len(pulse_slice) - 1)

    need_w25 = feature_subset is None or bool(feature_subset & _W25_KEYS)
    need_w50 = feature_subset is None or bool(feature_subset & _W50_KEYS)
    need_w75 = feature_subset is None or bool(feature_subset & _W75_KEYS)
    need_ipa = feature_subset is None or ("inflection_point_area_ratio" in feature_subset)

    w25 = _compute_pulse_width(pulse_slice, local_peak, 0.25, fs) if need_w25 else 0.0
    w50 = _compute_pulse_width(pulse_slice, local_peak, 0.50, fs) if need_w50 else 0.0
    w75 = _compute_pulse_width(pulse_slice, local_peak, 0.75, fs) if need_w75 else 0.0

    if need_ipa:
        split_k = min(max(int(t2 * fs), 1), len(pulse_slice) - 1)
        a1_area = float(np.sum(np.maximum(pulse_slice[:split_k] - v, 0.0)))
        a2_area = float(np.sum(np.maximum(pulse_slice[split_k:] - v, 0.0)))
        area_ratio = a1_area / max(a2_area, 1e-4)
    else:
        area_ratio = 0.0

    amp_x = max(x_val - v, 1e-4)
    amp_y = max(y_val - v, 1e-4)
    amp_z = max(z_val - v, 1e-4)

    ta1 = max((beat.a1_idx - t_onset) / fs, 0.005)
    ta2 = max((beat.a2_idx - t_onset) / fs, 0.005)
    tb1 = max((beat.b1_idx - t_onset) / fs, 0.005)
    tb2 = max((beat.b2_idx - t_onset) / fs, 0.005)

    all_abc: Dict[str, float] = {
        "systolic_peak_amp": float(x_val),
        "diastolic_peak_amp": float(y_val),
        "dicrotic_notch_amp": float(z_val),
        "systolic_peak_time": float(t1),
        "dicrotic_notch_time": float(t2),
        "diastolic_peak_time": float(t3),
        "delta_t": float(delta_t),
        "pulse_interval": float(t_pi),
        "peak_to_peak_interval": float(t_pp),
        "pulse_width_50": float(w50),
        "inflection_point_area_ratio": float(area_ratio),
        "augmentation_index": float(amp_y / amp_x),
        "alt_augmentation_index": float((amp_x - amp_y) / amp_x),
        "systolic_output_curve": float(t1 / amp_x),
        "diastolic_downward_curve": float(amp_y / max(t_pi - t3, 0.01)),
        "t1_tpp_ratio": float(t1 / t_pp),
        "t2_tpp_ratio": float(t2 / t_pp),
        "t3_tpp_ratio": float(t3 / t_pp),
        "delta_t_tpp_ratio": float(delta_t / t_pp),
        "z_x_ratio": float(amp_z / amp_x),
        "t2_z_ratio": float(t2 / amp_z),
        "t3_y_ratio": float(t3 / amp_y),
        "x_decay_rate": float(amp_x / max(t_pi - t1, 0.01)),
        "z_decay_rate": float(amp_z / max(t_pi - t2, 0.01)),
        "pulse_width_25": float(w25),
        "pulse_width_75": float(w75),
        "w25_t1_ratio": float(w25 / t1),
        "w25_t2_ratio": float(w25 / max(t2, 0.01)),
        "w25_t3_ratio": float(w25 / max(t3, 0.01)),
        "w25_delta_t_ratio": float(w25 / delta_t),
        "w25_tpi_ratio": float(w25 / t_pi),
        "w50_t1_ratio": float(w50 / t1),
        "w50_t2_ratio": float(w50 / max(t2, 0.01)),
        "w50_t3_ratio": float(w50 / max(t3, 0.01)),
        "w50_delta_t_ratio": float(w50 / delta_t),
        "w50_tpi_ratio": float(w50 / t_pi),
        "w75_t1_ratio": float(w75 / t1),
        "w75_t2_ratio": float(w75 / max(t2, 0.01)),
        "w75_t3_ratio": float(w75 / max(t3, 0.01)),
        "w75_delta_t_ratio": float(w75 / delta_t),
        "w75_tpi_ratio": float(w75 / t_pi),
        "apg_a1": float(beat.a1_amp),
        "time_a1": float(ta1),
        "vpg_a2": float(beat.a2_amp),
        "time_a2": float(ta2),
        "apg_b1": float(beat.b1_amp),
        "time_b1": float(tb1),
        "vpg_b2": float(beat.b2_amp),
        "time_b2": float(tb2),
        "vpg_ratio_b2_a2": float(beat.b2_amp / (abs(beat.a2_amp) + 1e-4)),
        "apg_ratio_b1_a1": float(beat.b1_amp / (abs(beat.a1_amp) + 1e-4)),
        "ta1_tpp_ratio": float(ta1 / t_pp),
        "tb1_tpp_ratio": float(tb1 / t_pp),
        "tb2_tpp_ratio": float(tb2 / t_pp),
        "ta2_tpp_ratio": float(ta2 / t_pp),
        "ta1_ta2_diff_ratio": float((ta1 - ta2) / t_pp),
        "tb1_tb2_diff_ratio": float((tb1 - tb2) / t_pp),
    }
    if feature_subset is None:
        return all_abc
    return {k: all_abc[k] for k in all_abc if k in feature_subset}


def _extract_segment_spectral_and_stats(
    seg_z: np.ndarray,
    fs: float = TARGET_FS,
    nfft: int = 1024,
    feature_subset: Optional[AbstractSet[str]] = None,
) -> Dict[str, float]:
    """
    Computes window-length-invariant Category D (normalized PSD, fixed `nfft=1024`)
    and Category E (statistical & Shannon entropy) features on a Z-scored segment.
    """
    seg = np.asarray(seg_z, dtype=np.float64)
    out: Dict[str, float] = {}

    need_spectral = feature_subset is None or any(k in feature_subset for k in CAT_D_FEATURE_NAMES)
    if need_spectral:
        hann = _HANNING_420 if len(seg) == SUBSEGMENT_SAMPLES else np.hanning(len(seg))
        win = seg * hann
        fft_vals = np.fft.rfft(win, n=nfft)
        freqs = (
            _RFFT_FREQS_1024_200
            if (nfft == 1024 and abs(float(fs) - TARGET_FS) < 1e-6)
            else np.fft.rfftfreq(nfft, d=1.0 / float(fs))
        )
        psd_raw = fft_vals.real ** 2 + fft_vals.imag ** 2
        psd_norm = psd_raw / max(float(np.sum(psd_raw)), 1e-12)

        cardiac_mask = (freqs >= 0.5) & (freqs <= 8.0)
        c_freqs = freqs[cardiac_mask]
        c_psd = psd_norm[cardiac_mask]

        df = float(freqs[1] - freqs[0]) if len(freqs) > 1 else 0.2
        peak_dist = max(int(round(0.5 / max(df, 1e-6))), 2)
        peak_indices, _ = scipy.signal.find_peaks(c_psd, distance=peak_dist)
        if len(peak_indices) == 0:
            peak_indices = np.argsort(c_psd)[::-1][:3]
        else:
            peak_indices = peak_indices[np.argsort(c_psd[peak_indices])[::-1]]

        p_vals = [float(c_psd[idx]) for idx in peak_indices[:3]]
        p_freqs = [float(c_freqs[idx]) for idx in peak_indices[:3]]
        while len(p_vals) < 3:
            p_vals.append(0.0)
            p_freqs.append(1.0)

        need_areas = feature_subset is None or any(
            k in feature_subset for k in ("spectral_area_0_2", "spectral_area_2_5", "spectral_area_ratio")
        )
        if need_areas:
            mask_0_2 = (freqs >= 0.0) & (freqs <= 2.0)
            mask_2_5 = (freqs >= 2.0) & (freqs <= 5.0)
            a_0_2 = float(_TRAPEZOID_FN(psd_norm[mask_0_2], freqs[mask_0_2])) if np.any(mask_0_2) else 0.0
            a_2_5 = float(_TRAPEZOID_FN(psd_norm[mask_2_5], freqs[mask_2_5])) if np.any(mask_2_5) else 1e-6
        else:
            a_0_2 = 0.0
            a_2_5 = 1e-6

        f_max = p_freqs[0]
        mag_f_max = p_vals[0]
        if feature_subset is None or "relative_spectral_energy" in feature_subset:
            mask_fmax = (freqs >= f_max - 0.25) & (freqs <= f_max + 0.25)
            energy_fmax = float(np.sum(psd_norm[mask_fmax]))
            energy_total = float(np.sum(c_psd))
            rel_energy = energy_fmax / max(energy_total, 1e-6)
        else:
            rel_energy = 0.0

        out.update(
            {
                "spectral_peak_1": p_vals[0],
                "spectral_peak_2": p_vals[1],
                "spectral_peak_3": p_vals[2],
                "spectral_freq_1": p_freqs[0],
                "spectral_freq_2": p_freqs[1],
                "spectral_freq_3": p_freqs[2],
                "spectral_area_0_2": a_0_2,
                "spectral_area_2_5": a_2_5,
                "spectral_area_ratio": a_0_2 / max(a_2_5, 1e-6),
                "harmonic_peak_ratio_1": p_vals[0] / max(p_vals[1], 1e-6),
                "harmonic_peak_ratio_2": p_vals[0] / max(p_vals[2], 1e-6),
                "harmonic_freq_ratio_1": p_freqs[0] / max(p_freqs[1], 1e-6),
                "harmonic_freq_ratio_2": p_freqs[0] / max(p_freqs[2], 1e-6),
                "f_max": f_max,
                "magnitude_at_f_max": mag_f_max,
                "relative_spectral_energy": rel_energy,
            }
        )

    need_stats = feature_subset is None or any(k in feature_subset for k in CAT_E_FEATURE_NAMES)
    if need_stats:
        need_q = feature_subset is None or any(
            k in feature_subset for k in ("percentile_25", "percentile_75", "iqr")
        )
        if need_q:
            q25, q75 = np.percentile(seg, [25.0, 75.0])
            q25_f, q75_f = float(q25), float(q75)
        else:
            q25_f, q75_f = 0.0, 0.0

        need_mean = feature_subset is None or any(k in feature_subset for k in ("mean", "mad"))
        seg_mean = float(np.mean(seg)) if need_mean else 0.0
        seg_std = float(np.std(seg)) if (feature_subset is None or "std" in feature_subset) else 0.0

        if feature_subset is None or "shannon_entropy" in feature_subset:
            counts, _ = np.histogram(seg, bins=50)
            probs = counts / max(float(np.sum(counts)), 1.0)
            shannon_h = float(-np.sum([p * math.log2(p) for p in probs if p > 0]))
        else:
            shannon_h = 0.0

        out.update(
            {
                "mean": seg_mean,
                "median": float(np.median(seg)) if (feature_subset is None or "median" in feature_subset) else 0.0,
                "std": seg_std,
                "percentile_25": q25_f,
                "percentile_75": q75_f,
                "mad": float(np.mean(np.abs(seg - seg_mean))) if (feature_subset is None or "mad" in feature_subset) else 0.0,
                "iqr": float(q75_f - q25_f),
                "skewness": float(scipy.stats.skew(seg)) if (feature_subset is None or "skewness" in feature_subset) else 0.0,
                "kurtosis": float(scipy.stats.kurtosis(seg)) if (feature_subset is None or "kurtosis" in feature_subset) else 0.0,
                "shannon_entropy": shannon_h,
            }
        )

    if feature_subset is not None:
        return {k: v for k, v in out.items() if k in feature_subset}
    return out


def _resolve_authentic_demographics(
    demographics: Optional[Dict[str, Union[float, int, str]]],
    agg_beat_features: Dict[str, float],
) -> Dict[str, float]:
    """
    Resolves authentic clinical demographics (zero synthetic estimation).
    Missing fields remain `np.nan` so XGBoost handles them natively.
    `heart_rate` is taken from `demographics` if provided, else derived from PPG `t_pp`.
    """
    res: Dict[str, float] = {
        "height": float("nan"),
        "weight": float("nan"),
        "gender": float("nan"),
        "age": float("nan"),
        "bmi": float("nan"),
        "heart_rate": float("nan"),
    }

    if demographics:
        for k in ("height", "weight", "age", "bmi", "heart_rate"):
            val = demographics.get(k)
            if val is not None:
                try:
                    fval = float(val)
                    if np.isfinite(fval):
                        res[k] = fval
                except (TypeError, ValueError):
                    pass

        if "height_cm" in demographics and not np.isfinite(res["height"]):
            try:
                fval = float(demographics["height_cm"])
                if np.isfinite(fval):
                    res["height"] = fval
            except (TypeError, ValueError):
                pass

        if "weight_kg" in demographics and not np.isfinite(res["weight"]):
            try:
                fval = float(demographics["weight_kg"])
                if np.isfinite(fval):
                    res["weight"] = fval
            except (TypeError, ValueError):
                pass

        g_raw = demographics.get("gender")
        if g_raw is not None:
            if isinstance(g_raw, str):
                gs = g_raw.strip().lower()
                if gs in ("male", "m", "1", "1.0"):
                    res["gender"] = 1.0
                elif gs in ("female", "f", "0", "0.0"):
                    res["gender"] = 0.0
            else:
                try:
                    gv = float(g_raw)
                    if np.isfinite(gv):
                        res["gender"] = gv
                except (TypeError, ValueError):
                    pass

        if not np.isfinite(res["bmi"]) and np.isfinite(res["height"]) and np.isfinite(res["weight"]):
            h_m = res["height"] / 100.0 if res["height"] > 3.0 else res["height"]
            if h_m > 0.5:
                res["bmi"] = float(res["weight"] / (h_m ** 2))

    if not np.isfinite(res["heart_rate"]):
        t_pp = float(agg_beat_features.get("peak_to_peak_interval", 0.0))
        if np.isfinite(t_pp) and t_pp > 0.1:
            res["heart_rate"] = float(np.clip(60.0 / t_pp, 30.0, 220.0))

    return res


def extract_107_features_from_window(
    sig: np.ndarray,
    fs: float = 200.0,
    as_dict: bool = False,
    is_filtered: bool = False,
    demographics: Optional[Dict[str, Union[float, int, str]]] = None,
    *,
    precomputed_z_sig: Optional[np.ndarray] = None,
    precomputed_fiducials: Optional[FiducialResult] = None,
    precomputed_template_sqi: Optional[BeatTemplateSQIResult] = None,
    feature_subset: Optional[AbstractSet[str]] = None,
) -> Union[np.ndarray, Dict[str, float]]:
    """
    Extracts the canonical 107 sensor- and window-length-invariant features (`FEATURE_NAMES_107`).

    When `feature_subset` is provided, only those features (plus their required
    intermediate quantities) are computed; remaining slots are filled with `0.0`
    while preserving the 107-element layout.
    """
    sig_arr = np.asarray(sig, dtype=np.float64)
    if sig_arr.ndim != 1 or len(sig_arr) < int(round(1.5 * float(fs))):
        empty_dict = {name: float("nan") for name in FEATURE_NAMES_107}
        if as_dict:
            return empty_dict
        return np.full(len(FEATURE_NAMES_107), np.nan, dtype=np.float64)

    # 1 & 2. Unified 200 Hz sampling rate + bandpass + Z-score conditioning
    if precomputed_z_sig is not None and abs(float(fs) - TARGET_FS) <= 1e-6:
        z_sig = np.asarray(precomputed_z_sig, dtype=np.float64)
        std_val = float(np.std(z_sig))
    else:
        if abs(float(fs) - TARGET_FS) > 1e-6:
            sig_200 = resample_signal(sig_arr, orig_fs=float(fs), target_fs=TARGET_FS)
        else:
            sig_200 = sig_arr

        if is_filtered:
            bp_sig = sig_200
        else:
            det = detrend_signal(sig_200, type="linear")
            bp_sig = apply_bandpass_filter(det, lowcut=0.5, highcut=8.0, fs=TARGET_FS, order=4)
        z_sig, _, std_val = zscore_normalize(bp_sig)

    if std_val < 1e-8:
        empty_dict = {name: float("nan") for name in FEATURE_NAMES_107}
        if as_dict:
            return empty_dict
        return np.full(len(FEATURE_NAMES_107), np.nan, dtype=np.float64)

    # Expand feature_subset with Category ABC dependencies of selected Category F ratios
    abc_subset: Optional[set[str]] = None
    if feature_subset is not None:
        abc_subset = set(feature_subset) & set(CAT_ABC_FEATURE_NAMES)
        _ratio_deps = {
            "delta_t": ("height_delta_t_ratio", "weight_delta_t_ratio", "bmi_delta_t_ratio"),
            "systolic_peak_time": ("height_t1_ratio", "weight_t1_ratio", "bmi_t1_ratio"),
            "dicrotic_notch_time": ("height_t2_ratio", "weight_t2_ratio", "bmi_t2_ratio"),
            "diastolic_peak_time": ("height_t3_ratio", "weight_t3_ratio", "bmi_t3_ratio"),
            "pulse_interval": ("height_tpi_ratio", "weight_tpi_ratio", "bmi_tpi_ratio"),
            "peak_to_peak_interval": ("height_tpp_ratio", "weight_tpp_ratio", "bmi_tpp_ratio", "heart_rate"),
        }
        for dep_key, triggers in _ratio_deps.items():
            if any(t in feature_subset for t in triggers):
                abc_subset.add(dep_key)

    # 3. Morphology & Beat-Template Gating (Categories A–C)
    fiducials: FiducialResult = (
        precomputed_fiducials
        if precomputed_fiducials is not None
        else extract_all_fiducials(z_sig, fs=TARGET_FS, min_distance_sec=0.25)
    )
    n_beats = len(fiducials.beats)

    beat_indices = list(range(n_beats))
    if n_beats >= 5:
        tpl_res = (
            precomputed_template_sqi
            if precomputed_template_sqi is not None
            else compute_beat_template_sqi(
                z_sig,
                fiducials.diastolic_troughs,
                fiducials.systolic_peaks,
                min_corr=0.80,
            )
        )
        clean_idx = [i for i in range(n_beats) if tpl_res.valid_mask[i]]
        if len(clean_idx) >= 3:
            beat_indices = clean_idx

    beat_features_list: List[Dict[str, float]] = []
    for i in beat_indices:
        beat = fiducials.beats[i]
        next_peak = (
            fiducials.beats[i + 1].systolic_peak_idx if i + 1 < n_beats else None
        )
        beat_features_list.append(
            _extract_single_beat_features(
                beat, next_peak, z_sig, TARGET_FS, feature_subset=abc_subset
            )
        )

    agg_beat_features: Dict[str, float] = {}
    target_abc_keys = abc_subset if abc_subset is not None else CAT_ABC_FEATURE_NAMES
    if beat_features_list:
        for k in target_abc_keys:
            vals = [bf[k] for bf in beat_features_list if np.isfinite(bf[k])]
            agg_beat_features[k] = float(np.median(vals)) if vals else 0.0
    else:
        for k in target_abc_keys:
            agg_beat_features[k] = 0.0

    # 4. Window-length-invariant Categories D & E (2.1s = 420-sample aligned)
    target_de_keys = (
        [k for k in CAT_D_FEATURE_NAMES + CAT_E_FEATURE_NAMES if k in feature_subset]
        if feature_subset is not None
        else CAT_D_FEATURE_NAMES + CAT_E_FEATURE_NAMES
    )
    if target_de_keys:
        if len(z_sig) >= 2 * SUBSEGMENT_SAMPLES:
            sub_feats_list: List[Dict[str, float]] = []
            for start in range(0, len(z_sig) - SUBSEGMENT_SAMPLES + 1, SUBSEGMENT_SAMPLES):
                chunk = z_sig[start : start + SUBSEGMENT_SAMPLES]
                chunk_z, _, chunk_std = zscore_normalize(chunk)
                if chunk_std < 1e-6:
                    continue
                sub_feats_list.append(
                    _extract_segment_spectral_and_stats(
                        chunk_z, fs=TARGET_FS, nfft=1024, feature_subset=feature_subset
                    )
                )
            if not sub_feats_list:
                sub_feats_list.append(
                    _extract_segment_spectral_and_stats(
                        z_sig, fs=TARGET_FS, nfft=1024, feature_subset=feature_subset
                    )
                )
            cat_de_features: Dict[str, float] = {}
            for k in target_de_keys:
                vals = [sf[k] for sf in sub_feats_list if np.isfinite(sf[k])]
                cat_de_features[k] = float(np.median(vals)) if vals else 0.0
        else:
            cat_de_features = _extract_segment_spectral_and_stats(
                z_sig, fs=TARGET_FS, nfft=1024, feature_subset=feature_subset
            )
    else:
        cat_de_features = {}

    # 5. Authentic Clinical Demographics & Stiffness Ratios (Category F)
    demo_hr = _resolve_authentic_demographics(demographics, agg_beat_features)
    has_beats = len(beat_features_list) > 0
    demo_ratios: Dict[str, float] = {}
    if has_beats:
        h_val = demo_hr["height"]
        w_val = demo_hr["weight"]
        b_val = demo_hr["bmi"]
        dt_val = max(agg_beat_features.get("delta_t", 0.22), 0.01)
        t1_val = max(agg_beat_features.get("systolic_peak_time", 0.16), 0.01)
        t2_val = max(agg_beat_features.get("dicrotic_notch_time", 0.32), 0.01)
        t3_val = max(agg_beat_features.get("diastolic_peak_time", 0.38), 0.01)
        tpi_val = max(agg_beat_features.get("pulse_interval", 0.80), 0.05)
        tpp_val = max(agg_beat_features.get("peak_to_peak_interval", 0.80), 0.05)
        demo_ratios = {
            "height_delta_t_ratio": float(h_val / dt_val),
            "weight_delta_t_ratio": float(w_val / dt_val),
            "bmi_delta_t_ratio": float(b_val / dt_val),
            "height_t1_ratio": float(h_val / t1_val),
            "weight_t1_ratio": float(w_val / t1_val),
            "bmi_t1_ratio": float(b_val / t1_val),
            "height_t2_ratio": float(h_val / t2_val),
            "weight_t2_ratio": float(w_val / t2_val),
            "bmi_t2_ratio": float(b_val / t2_val),
            "height_t3_ratio": float(h_val / t3_val),
            "weight_t3_ratio": float(w_val / t3_val),
            "bmi_t3_ratio": float(b_val / t3_val),
            "height_tpi_ratio": float(h_val / tpi_val),
            "weight_tpi_ratio": float(w_val / tpi_val),
            "bmi_tpi_ratio": float(b_val / tpi_val),
            "height_tpp_ratio": float(h_val / tpp_val),
            "weight_tpp_ratio": float(w_val / tpp_val),
            "bmi_tpp_ratio": float(b_val / tpp_val),
        }
    else:
        for name in DEMOGRAPHIC_RATIO_FEATURE_NAMES:
            demo_ratios[name] = float("nan")

    full_dict: Dict[str, float] = {}
    full_dict.update(agg_beat_features)
    full_dict.update(demo_ratios)
    full_dict.update(cat_de_features)
    full_dict.update(demo_hr)

    default_fill = 0.0 if feature_subset is not None else float("nan")
    if as_dict:
        return {k: full_dict.get(k, default_fill) for k in FEATURE_NAMES_107}

    vec = np.array([full_dict.get(k, default_fill) for k in FEATURE_NAMES_107], dtype=np.float64)
    return vec


extract_features_from_window = extract_107_features_from_window


__all__ = [
    "CAT_ABC_FEATURE_NAMES",
    "DEMOGRAPHIC_RATIO_FEATURE_NAMES",
    "CAT_D_FEATURE_NAMES",
    "CAT_E_FEATURE_NAMES",
    "DEMOGRAPHIC_HR_FEATURE_NAMES",
    "FEATURE_NAMES_107",
    "FEATURE_NAMES",
    "extract_107_features_from_window",
    "extract_features_from_window",
]
