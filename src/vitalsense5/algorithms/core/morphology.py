"""
Photoplethysmography (PPG) Morphology & Sub-Sample Fiducial Extraction (`Models_v2`).

Key upgrades over v1:
- Savitzky-Golay smoothed 1st (APG/velocity) and 2nd (VPG/acceleration) derivatives
  (`window_length ~ 105 ms`, `polyorder = 3`) replacing noisy raw `np.gradient`.
- Deterministic diastolic trough lookback bounded by `0.4 * fs`.
- Sub-sample fiducial refinement (3-point parabolic interpolation):
  1. `a1_max_slope`: sub-sample maximum systolic upstroke velocity (default for PRV/RR).
  2. `tangent_foot`: intersecting-tangent foot between max-slope tangent and trough floor.
  3. `systolic_peak`: 3-point parabolic vertex around systolic crest.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Literal, Optional, Tuple
import numpy as np
import scipy.signal

FiducialMode = Literal["a1_max_slope", "tangent_foot", "systolic_peak"]


@dataclass(frozen=True)
class BeatSegment:
    """Morphological and derivative fiducial coordinates for a single pulse cycle."""

    onset_idx: int
    systolic_peak_idx: int
    dicrotic_notch_idx: int
    diastolic_peak_idx: int
    offset_idx: int
    onset_amp: float
    systolic_amp: float
    notch_amp: float
    diastolic_amp: float
    a1_idx: int
    b1_idx: int
    a2_idx: int
    b2_idx: int
    a1_amp: float
    b1_amp: float
    a2_amp: float
    b2_amp: float
    a1_sub_idx: float = 0.0
    tangent_foot_sub_idx: float = 0.0
    systolic_peak_sub_idx: float = 0.0

    @property
    def onset(self) -> int:
        return self.onset_idx

    @property
    def systolic_peak(self) -> int:
        return self.systolic_peak_idx

    @property
    def dicrotic_notch(self) -> Optional[int]:
        return self.dicrotic_notch_idx if self.dicrotic_notch_idx >= 0 else None

    @property
    def diastolic_peak(self) -> Optional[int]:
        return self.diastolic_peak_idx if self.diastolic_peak_idx >= 0 else None

    @property
    def offset(self) -> int:
        return self.offset_idx

    @property
    def a1(self) -> int:
        return self.a1_idx

    @property
    def b1(self) -> int:
        return self.b1_idx

    @property
    def a2(self) -> int:
        return self.a2_idx

    @property
    def b2(self) -> int:
        return self.b2_idx


@dataclass(frozen=True)
class FiducialResult:
    """Container for window-level fiducials, derivative waveforms, and segmented beats."""

    systolic_peaks: np.ndarray
    diastolic_troughs: np.ndarray
    dicrotic_notches: np.ndarray
    diastolic_peaks: np.ndarray
    apg: np.ndarray  # 1st derivative (velocity)
    vpg: np.ndarray  # 2nd derivative (acceleration)
    derivative_fiducials: Dict[str, np.ndarray]
    beats: List[BeatSegment]
    a1_sub_indices: np.ndarray
    tangent_foot_sub_indices: np.ndarray
    systolic_peak_sub_indices: np.ndarray


def _parabolic_refine(y: np.ndarray, idx: int) -> float:
    """3-point parabolic vertex interpolation around discrete extremum `idx`."""
    n = len(y)
    if idx <= 0 or idx >= n - 1:
        return float(idx)
    y0 = float(y[idx - 1])
    y1 = float(y[idx])
    y2 = float(y[idx + 1])
    denom = y0 - 2.0 * y1 + y2
    if abs(denom) <= 1e-12:
        return float(idx)
    delta = 0.5 * (y0 - y2) / denom
    delta = float(np.clip(delta, -0.5, 0.5))
    return float(idx) + delta


def _interp_at(y: np.ndarray, sub_idx: float) -> float:
    """Linear interpolation of 1D array `y` at fractional sample index `sub_idx`."""
    n = len(y)
    if n == 0:
        return 0.0
    s = float(np.clip(sub_idx, 0.0, float(n - 1)))
    lo = int(np.floor(s))
    hi = min(n - 1, lo + 1)
    frac = s - lo
    return float((1.0 - frac) * y[lo] + frac * y[hi])


def _savgol_window_length(n_samples: int, fs: float) -> int:
    """Computes odd Savitzky-Golay window length (~105 ms @ fs, >= 7)."""
    wl = int(round(0.105 * float(fs)))
    if wl % 2 == 0:
        wl += 1
    wl = max(7, wl)
    if wl > n_samples:
        wl = n_samples if n_samples % 2 == 1 else n_samples - 1
    return wl


def compute_derivatives(
    signal: np.ndarray,
    fs: float = 200.0,
    polyorder: int = 3,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Computes smoothed 1st (APG/velocity) and 2nd (VPG/acceleration) derivatives
    using Savitzky-Golay filtering (`window_length ~ 105 ms`, `polyorder=3`).
    """
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1:
        raise ValueError(f"Input signal must be 1D, got ndim={signal.ndim}")
    n = len(signal)
    if n < 2:
        zeros = np.zeros_like(signal)
        return zeros, zeros

    wl = _savgol_window_length(n, fs)
    dt = 1.0 / float(fs)
    if wl <= polyorder or wl < 5:
        apg = np.gradient(signal, dt)
        vpg = np.gradient(apg, dt)
        return apg, vpg

    apg = scipy.signal.savgol_filter(
        signal, window_length=wl, polyorder=polyorder, deriv=1, delta=dt
    )
    vpg = scipy.signal.savgol_filter(
        signal, window_length=wl, polyorder=polyorder, deriv=2, delta=dt
    )
    return np.asarray(apg, dtype=np.float64), np.asarray(vpg, dtype=np.float64)


def detect_systolic_peaks(
    signal: np.ndarray,
    fs: float = 200.0,
    min_distance_sec: float = 0.25,
    prominence: Optional[float] = 0.3,
) -> np.ndarray:
    """Detects systolic crest indices enforcing physiological refractory blanking."""
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1 or len(signal) == 0:
        return np.array([], dtype=np.int64)

    min_dist = max(1, int(round(min_distance_sec * fs)))
    std_val = float(np.std(signal))
    ptp_val = float(np.ptp(signal))

    if prominence is not None:
        if std_val < 0.8 and ptp_val > 1e-4:
            prom_scale = ptp_val
        elif std_val > 1e-4:
            prom_scale = std_val
        else:
            prom_scale = ptp_val * 0.25 if ptp_val > 1e-4 else 1.0
        prom_val = prominence * prom_scale
    else:
        prom_val = None

    peaks, _ = scipy.signal.find_peaks(signal, distance=min_dist, prominence=prom_val)
    if len(peaks) == 0:
        peaks, _ = scipy.signal.find_peaks(signal, distance=min_dist)

    return np.asarray(peaks, dtype=np.int64)


def detect_diastolic_troughs(
    signal: np.ndarray,
    peaks: np.ndarray,
    fs: float = 200.0,
) -> np.ndarray:
    """
    Detects diastolic onset trough indices strictly preceding each systolic peak,
    bounded by a deterministic `0.4 * fs` lookback window anchored around the
    systolic upstroke max-slope foot (`0.22 * fs` before max slope).
    """
    signal = np.asarray(signal, dtype=np.float64)
    peaks = np.asarray(peaks, dtype=np.int64)
    if len(peaks) == 0 or len(signal) == 0:
        return np.array([], dtype=np.int64)

    max_lookback = max(2, int(round(0.40 * float(fs))))
    foot_win = max(2, int(round(0.22 * float(fs))))
    troughs: List[int] = []
    for i, p in enumerate(peaks):
        t_start = max(0, int(p) - max_lookback)
        if i > 0:
            t_start = max(t_start, int(peaks[i - 1]))
        if t_start >= p:
            troughs.append(max(0, int(p) - 1))
            continue

        seg = signal[t_start : int(p) + 1]
        if len(seg) >= 3:
            a1_abs = t_start + int(np.argmax(np.diff(seg)))
            foot_start = max(t_start, a1_abs - foot_win)
            sub = signal[foot_start : a1_abs + 1]
            trough_idx = foot_start + int(np.argmin(sub)) if len(sub) > 0 else t_start
        else:
            trough_idx = t_start

        if trough_idx >= p and p > 0:
            trough_idx = int(p) - 1

        troughs.append(int(trough_idx))

    return np.asarray(troughs, dtype=np.int64)


def extract_subsample_beat_fiducials(
    signal: np.ndarray,
    apg: np.ndarray,
    peaks: np.ndarray,
    troughs: np.ndarray,
    fs: float = 200.0,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Extracts sub-sample fiducial indices for each `(trough_i, peak_i)` pair:
    1. `a1_sub`: max systolic upstroke velocity (`argmax(apg)` in `[trough_i, peak_i]`) + parabolic refinement.
    2. `tangent_foot_sub`: intersecting-tangent foot on `sig[trough_i]` baseline.
    3. `systolic_peak_sub`: 3-point parabolic systolic crest.
    """
    n_beats = min(len(peaks), len(troughs))
    if n_beats == 0:
        empty = np.array([], dtype=np.float64)
        return empty, empty, empty

    a1_sub = np.zeros(n_beats, dtype=np.float64)
    foot_sub = np.zeros(n_beats, dtype=np.float64)
    peak_sub = np.zeros(n_beats, dtype=np.float64)
    fs_val = float(fs)

    for i in range(n_beats):
        tr = int(troughs[i])
        pk = int(peaks[i])
        peak_sub[i] = _parabolic_refine(signal, pk)

        if pk > tr:
            local_argmax = int(np.argmax(apg[tr : pk + 1]))
            a1_discrete = tr + local_argmax
            a1_f = _parabolic_refine(apg, a1_discrete)
            a1_f = float(np.clip(a1_f, float(tr), float(pk)))
        else:
            a1_discrete = tr
            a1_f = float(tr)
        a1_sub[i] = a1_f

        # Intersecting-tangent foot: y = y(a1) + v(a1) * (t - t_a1) intersecting y = sig[tr]
        y_a1 = _interp_at(signal, a1_f)
        slope_sec = _interp_at(apg, a1_f)  # units / sec
        y_tr = float(signal[tr])
        if slope_sec > 1e-9 and y_a1 > y_tr:
            t_foot = a1_f - fs_val * (y_a1 - y_tr) / slope_sec
            foot_sub[i] = float(np.clip(t_foot, float(tr), a1_f))
        else:
            foot_sub[i] = float(tr)

    return a1_sub, foot_sub, peak_sub


def detect_dicrotic_features(
    signal: np.ndarray,
    peaks: np.ndarray,
    troughs: np.ndarray,
    apg: np.ndarray,
    vpg: np.ndarray,
    fs: float = 200.0,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Detects dicrotic notch and secondary diastolic peak indices per pulse cycle
    using 3-tier fallback (local minimum, VPG zero-crossing, APG inflection).
    """
    signal = np.asarray(signal, dtype=np.float64)
    peaks = np.asarray(peaks, dtype=np.int64)
    troughs = np.asarray(troughs, dtype=np.int64)

    if len(peaks) == 0:
        empty = np.array([], dtype=np.int64)
        return empty, empty

    notches: List[int] = []
    dia_peaks: List[int] = []

    for i in range(len(peaks)):
        p = int(peaks[i])
        if i + 1 < len(peaks):
            p_next = int(peaks[i + 1])
            down = p_next - p
            n_limit = p_next
            if i + 1 < len(troughs):
                n_limit = min(n_limit, int(troughs[i + 1]))
        else:
            down = p - int(peaks[i - 1]) if i > 0 else int(round(0.8 * fs))
            n_limit = min(len(signal) - 1, p + down)

        n_start = p + max(1, int(round(0.10 * down)))
        n_end = min(n_limit, p + max(2, int(round(0.65 * down))))

        if n_end <= n_start or n_end >= len(signal):
            notches.append(-1)
            dia_peaks.append(-1)
            continue

        notch_idx = -1
        min_candidates = [
            k for k in range(n_start, n_end)
            if signal[k] <= signal[k - 1] and signal[k] < signal[k + 1]
        ]
        if len(min_candidates) > 0:
            notch_idx = min_candidates[0]
        else:
            zc = [k for k in range(n_start, n_end) if vpg[k] <= 0 and vpg[k + 1] > 0]
            if len(zc) > 0:
                notch_idx = zc[0]
            else:
                apg_mins = [
                    k for k in range(n_start + 1, n_end - 1)
                    if apg[k] < apg[k - 1] and apg[k] < apg[k + 1]
                ]
                if len(apg_mins) > 0:
                    notch_idx = apg_mins[0]

        notches.append(notch_idx)

        if notch_idx != -1:
            d_end = min(len(signal), p + int(round(0.90 * down)))
            if d_end > notch_idx + 1:
                dia_cand = notch_idx + 1 + int(np.argmax(signal[notch_idx + 1 : d_end]))
                dia_peak_idx = dia_cand if signal[dia_cand] > signal[notch_idx] else notch_idx
            else:
                dia_peak_idx = notch_idx
        else:
            dia_peak_idx = -1

        dia_peaks.append(dia_peak_idx)

    return np.asarray(notches, dtype=np.int64), np.asarray(dia_peaks, dtype=np.int64)


detect_dicrotic_notches = detect_dicrotic_features


def extract_derivative_fiducials(
    apg: np.ndarray,
    vpg: np.ndarray,
    peaks: np.ndarray,
    troughs: np.ndarray,
) -> Dict[str, np.ndarray]:
    """Extracts APG (a1, b1) and VPG (a2, b2) landmark coordinates per pulse cycle."""
    n_beats = min(len(peaks), len(troughs))
    if n_beats == 0:
        empty = np.array([], dtype=np.int64)
        return {"a1": empty, "b1": empty, "a2": empty, "b2": empty}

    a1_list: List[int] = []
    b1_list: List[int] = []
    a2_list: List[int] = []
    b2_list: List[int] = []

    for i in range(n_beats):
        t_v = int(troughs[i])
        t_p = int(peaks[i])
        t_next = int(peaks[i + 1]) if i + 1 < len(peaks) else min(len(apg) - 1, t_p + (t_p - t_v))

        if t_p > t_v:
            a2_idx = t_v + int(np.argmax(vpg[t_v : t_p + 1]))
        else:
            a2_idx = max(0, t_p - 1)

        if t_p > a2_idx:
            a1_idx = a2_idx + int(np.argmax(apg[a2_idx : t_p + 1]))
            if a1_idx <= a2_idx and a2_idx < t_p:
                a1_idx = min(t_p - 1, a2_idx + 1)
        else:
            a1_idx = max(0, t_p - 1)

        if t_p - t_v >= 3 and not (t_v < a2_idx < a1_idx < t_p):
            a2_idx = t_v + (t_p - t_v) // 3
            a1_idx = t_v + 2 * (t_p - t_v) // 3

        if t_next > t_p:
            b1_idx = t_p + int(np.argmin(apg[t_p : t_next]))
            if b1_idx == t_p and t_next > t_p + 1:
                b1_idx = t_p + 1 + int(np.argmin(apg[t_p + 1 : t_next]))
        else:
            b1_idx = min(len(apg) - 1, t_p + 1)

        if t_next > a1_idx:
            b2_idx = a1_idx + int(np.argmin(vpg[a1_idx : t_next]))
        else:
            b2_idx = t_p

        a1_list.append(a1_idx)
        b1_list.append(b1_idx)
        a2_list.append(a2_idx)
        b2_list.append(b2_idx)

    return {
        "a1": np.asarray(a1_list, dtype=np.int64),
        "b1": np.asarray(b1_list, dtype=np.int64),
        "a2": np.asarray(a2_list, dtype=np.int64),
        "b2": np.asarray(b2_list, dtype=np.int64),
    }


def extract_beat_segments(
    signal: np.ndarray,
    peaks: np.ndarray,
    troughs: np.ndarray,
    notches: np.ndarray,
    diastolic_peaks: np.ndarray,
    apg: np.ndarray,
    vpg: np.ndarray,
    fs: float = 200.0,
    a1_sub: Optional[np.ndarray] = None,
    foot_sub: Optional[np.ndarray] = None,
    peak_sub: Optional[np.ndarray] = None,
    deriv_fids: Optional[Dict[str, np.ndarray]] = None,
) -> List[BeatSegment]:
    """Assembles segmented individual cardiac cycles into structured BeatSegment objects."""
    signal = np.asarray(signal, dtype=np.float64)
    if deriv_fids is None:
        deriv_fids = extract_derivative_fiducials(apg, vpg, peaks, troughs)
    a1_arr = deriv_fids["a1"]
    b1_arr = deriv_fids["b1"]
    a2_arr = deriv_fids["a2"]
    b2_arr = deriv_fids["b2"]

    if a1_sub is None or foot_sub is None or peak_sub is None:
        a1_sub, foot_sub, peak_sub = extract_subsample_beat_fiducials(
            signal, apg, peaks, troughs, fs=fs
        )

    beats: List[BeatSegment] = []
    n_beats = min(len(peaks), len(troughs))

    for i in range(n_beats):
        onset = int(troughs[i])
        sp = int(peaks[i])
        if i + 1 < len(troughs):
            offset = int(troughs[i + 1])
        elif i + 1 < len(peaks):
            offset = int(peaks[i + 1])
        else:
            offset = min(len(signal) - 1, sp + (sp - onset))

        notch = int(notches[i]) if i < len(notches) else -1
        dia_peak = int(diastolic_peaks[i]) if i < len(diastolic_peaks) else -1

        a1_idx = int(a1_arr[i]) if i < len(a1_arr) else sp
        b1_idx = int(b1_arr[i]) if i < len(b1_arr) else sp
        a2_idx = int(a2_arr[i]) if i < len(a2_arr) else onset
        b2_idx = int(b2_arr[i]) if i < len(b2_arr) else sp

        beats.append(
            BeatSegment(
                onset_idx=onset,
                systolic_peak_idx=sp,
                dicrotic_notch_idx=notch,
                diastolic_peak_idx=dia_peak,
                offset_idx=offset,
                onset_amp=float(signal[onset]),
                systolic_amp=float(signal[sp]),
                notch_amp=float(signal[notch]) if notch >= 0 else float("nan"),
                diastolic_amp=float(signal[dia_peak]) if dia_peak >= 0 else float("nan"),
                a1_idx=a1_idx,
                b1_idx=b1_idx,
                a2_idx=a2_idx,
                b2_idx=b2_idx,
                a1_amp=float(apg[a1_idx]),
                b1_amp=float(apg[b1_idx]),
                a2_amp=float(vpg[a2_idx]),
                b2_amp=float(vpg[b2_idx]),
                a1_sub_idx=float(a1_sub[i]) if i < len(a1_sub) else float(a1_idx),
                tangent_foot_sub_idx=float(foot_sub[i]) if i < len(foot_sub) else float(onset),
                systolic_peak_sub_idx=float(peak_sub[i]) if i < len(peak_sub) else float(sp),
            )
        )

    return beats


segment_beats = extract_beat_segments


def extract_all_fiducials(
    signal: np.ndarray,
    fs: float = 200.0,
    min_distance_sec: float = 0.25,
    *,
    precomputed_derivatives: Optional[Tuple[np.ndarray, np.ndarray]] = None,
    precomputed_peaks: Optional[np.ndarray] = None,
) -> FiducialResult:
    """Full morphological and Savitzky-Golay derivative extraction for a window."""
    signal = np.asarray(signal, dtype=np.float64)
    if precomputed_derivatives is not None:
        apg, vpg = precomputed_derivatives
    else:
        apg, vpg = compute_derivatives(signal, fs=fs)

    empty_int = np.array([], dtype=np.int64)
    empty_flt = np.array([], dtype=np.float64)
    empty_deriv = {"a1": empty_int, "b1": empty_int, "a2": empty_int, "b2": empty_int}

    if len(signal) == 0 or np.std(signal) < 1e-4:
        return FiducialResult(
            systolic_peaks=empty_int,
            diastolic_troughs=empty_int,
            dicrotic_notches=empty_int,
            diastolic_peaks=empty_int,
            apg=apg,
            vpg=vpg,
            derivative_fiducials=empty_deriv,
            beats=[],
            a1_sub_indices=empty_flt,
            tangent_foot_sub_indices=empty_flt,
            systolic_peak_sub_indices=empty_flt,
        )

    peaks = (
        np.asarray(precomputed_peaks, dtype=np.int64)
        if precomputed_peaks is not None
        else detect_systolic_peaks(signal, fs=fs, min_distance_sec=min_distance_sec)
    )
    if len(peaks) == 0:
        return FiducialResult(
            systolic_peaks=empty_int,
            diastolic_troughs=empty_int,
            dicrotic_notches=empty_int,
            diastolic_peaks=empty_int,
            apg=apg,
            vpg=vpg,
            derivative_fiducials=empty_deriv,
            beats=[],
            a1_sub_indices=empty_flt,
            tangent_foot_sub_indices=empty_flt,
            systolic_peak_sub_indices=empty_flt,
        )

    troughs = detect_diastolic_troughs(signal, peaks, fs=fs)
    notches, dia_peaks = detect_dicrotic_features(signal, peaks, troughs, apg, vpg, fs=fs)
    deriv_fids = extract_derivative_fiducials(apg, vpg, peaks, troughs)
    a1_sub, foot_sub, peak_sub = extract_subsample_beat_fiducials(
        signal, apg, peaks, troughs, fs=fs
    )
    beats = extract_beat_segments(
        signal,
        peaks,
        troughs,
        notches,
        dia_peaks,
        apg,
        vpg,
        fs=fs,
        a1_sub=a1_sub,
        foot_sub=foot_sub,
        peak_sub=peak_sub,
        deriv_fids=deriv_fids,
    )

    return FiducialResult(
        systolic_peaks=peaks,
        diastolic_troughs=troughs,
        dicrotic_notches=notches,
        diastolic_peaks=dia_peaks,
        apg=apg,
        vpg=vpg,
        derivative_fiducials=deriv_fids,
        beats=beats,
        a1_sub_indices=a1_sub,
        tangent_foot_sub_indices=foot_sub,
        systolic_peak_sub_indices=peak_sub,
    )


def select_fiducial_timestamps(
    fiducials: FiducialResult,
    fs: float = 200.0,
    mode: FiducialMode = "a1_max_slope",
) -> np.ndarray:
    """Returns sub-sample fiducial timestamps in seconds for the requested mode."""
    if mode == "a1_max_slope":
        return np.asarray(fiducials.a1_sub_indices, dtype=np.float64) / float(fs)
    if mode == "tangent_foot":
        return np.asarray(fiducials.tangent_foot_sub_indices, dtype=np.float64) / float(fs)
    if mode == "systolic_peak":
        return np.asarray(fiducials.systolic_peak_sub_indices, dtype=np.float64) / float(fs)
    raise ValueError(
        f"Unknown fiducial_mode '{mode}'. Expected 'a1_max_slope', 'tangent_foot', or 'systolic_peak'."
    )


__all__ = [
    "FiducialMode",
    "BeatSegment",
    "FiducialResult",
    "compute_derivatives",
    "detect_systolic_peaks",
    "detect_diastolic_troughs",
    "extract_subsample_beat_fiducials",
    "detect_dicrotic_features",
    "detect_dicrotic_notches",
    "extract_derivative_fiducials",
    "extract_beat_segments",
    "segment_beats",
    "extract_all_fiducials",
    "select_fiducial_timestamps",
]
