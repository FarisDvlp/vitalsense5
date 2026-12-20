"""
Photoplethysmography (PPG) Decoupled Signal Conditioning Module (`Models_v2`).

Provides three clean signal views from a single 60-second (or sub-segment) PPG buffer:
1. `resp_preserved`: 0.08–8.0 Hz zero-phase Butterworth bandpass preserving 0.1–0.5 Hz
   respiratory amplitude/baseline modulations for RIAV, RIIV, and RISSDV.
2. `bandpass`: 4th-order zero-phase Butterworth 0.5–8.0 Hz for cardiac peak/trough
   and PRV fiducial extraction.
3. `z_norm`: Per-window Z-score standardized `bandpass` (`(x - mean) / (std + 1e-8)`)
   for sensor-invariant BP morphological and spectral feature extraction.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import gcd
import math
from typing import Dict, List, Optional, Tuple
import numpy as np
import scipy.signal


@dataclass(frozen=True)
class PreprocessedWindow:
    """Decoupled conditioned views of a PPG window."""

    resp_preserved: np.ndarray  # 0.08–8.0 Hz (preserves respiratory modulation)
    bandpass: np.ndarray        # 0.5–8.0 Hz (cardiac morphology & fiducials)
    z_norm: np.ndarray          # (bandpass - mean) / (std + 1e-8)
    raw_detrended: np.ndarray   # Linearly detrended raw input
    mean: float                 # Mean of bandpass view
    std: float                  # Std of bandpass view
    fs: float                   # Sampling rate in Hz

    # Backwards-compatible property aliases matching v1 PreprocessResult
    @property
    def filtered(self) -> np.ndarray:
        return self.bandpass

    @property
    def detrended(self) -> np.ndarray:
        return self.bandpass

    @property
    def normalized(self) -> np.ndarray:
        return self.z_norm


PreprocessResult = PreprocessedWindow

# Cached SOS filter banks for common sampling rates and cutoffs
_SOS_CACHE: Dict[Tuple[float, float, float, int], np.ndarray] = {}


def _get_bandpass_sos(lowcut: float, highcut: float, fs: float, order: int) -> np.ndarray:
    key = (float(lowcut), float(highcut), float(fs), int(order))
    sos = _SOS_CACHE.get(key)
    if sos is None:
        nyq = 0.5 * float(fs)
        if lowcut <= 0.0 or highcut >= nyq or lowcut >= highcut:
            raise ValueError(
                f"Invalid bandpass cutoffs [{lowcut}, {highcut}] Hz for fs={fs} Hz (Nyquist={nyq} Hz)"
            )
        sos = scipy.signal.butter(order, [lowcut, highcut], btype="bandpass", fs=fs, output="sos")
        _SOS_CACHE[key] = sos
    return sos


def apply_bandpass_filter(
    signal: np.ndarray,
    lowcut: float = 0.5,
    highcut: float = 8.0,
    fs: float = 200.0,
    order: int = 4,
) -> np.ndarray:
    """
    Applies a zero-phase SOS Butterworth bandpass filter.

    Uses second-order sections (`sosfiltfilt`) for numerical stability down to 0.08 Hz.
    """
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1:
        raise ValueError(f"Input signal must be 1D array, got shape {signal.shape}")
    if len(signal) == 0:
        raise ValueError("Input signal is empty")
    if not np.all(np.isfinite(signal)):
        raise ValueError("Input signal contains NaN or Inf values")

    sos = _get_bandpass_sos(lowcut, highcut, float(fs), int(order))
    min_len = 3 * (2 * order + 1) + 1
    if len(signal) < min_len:
        raise ValueError(
            f"Input signal length ({len(signal)}) must be >= {min_len} samples for order={order} filtering."
        )

    return scipy.signal.sosfiltfilt(sos, signal)


butterworth_bandpass_filter = apply_bandpass_filter


def detrend_signal(signal: np.ndarray, type: str = "linear") -> np.ndarray:
    """Performs linear or constant detrending to remove DC offset and slow linear drift."""
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1:
        raise ValueError(f"Input signal must be 1D array, got shape {signal.shape}")
    if len(signal) <= 1:
        return signal.copy()
    if np.std(signal) < 1e-12:
        return np.zeros_like(signal, dtype=np.float64)
    return scipy.signal.detrend(signal, type=type, axis=-1)


def zscore_normalize(
    signal: np.ndarray,
    eps: float = 1e-8,
) -> Tuple[np.ndarray, float, float]:
    """
    Applies per-window Z-score standardization: (x - mu) / (sigma + eps).

    Guards against flatline inputs (sigma < eps) by returning zeros.
    """
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1:
        raise ValueError(f"Input signal must be 1D array, got shape {signal.shape}")
    if len(signal) == 0:
        return np.array([], dtype=np.float64), 0.0, 0.0

    mean_val = float(np.mean(signal))
    std_val = float(np.std(signal))
    if std_val < eps:
        return np.zeros_like(signal, dtype=np.float64), mean_val, 0.0

    normalized = (signal - mean_val) / (std_val + eps)
    return normalized, mean_val, std_val


normalize_zscore = zscore_normalize


def resample_signal(
    signal: np.ndarray,
    orig_fs: float,
    target_fs: float = 200.0,
) -> np.ndarray:
    """Resamples a 1D waveform from `orig_fs` to `target_fs` via polyphase filtering."""
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1 or len(signal) == 0:
        raise ValueError("Input signal must be a non-empty 1D array")
    orig_i = int(round(orig_fs))
    targ_i = int(round(target_fs))
    if abs(orig_fs - target_fs) < 1e-6:
        return signal.copy()
    if abs(orig_fs - orig_i) < 1e-6 and abs(target_fs - targ_i) < 1e-6 and orig_i > 0 and targ_i > 0:
        g = gcd(orig_i, targ_i)
        up = targ_i // g
        down = orig_i // g
        return np.asarray(
            scipy.signal.resample_poly(signal, up, down, padtype="line"),
            dtype=np.float64,
        )
    new_len = max(1, int(round(len(signal) * float(target_fs) / float(orig_fs))))
    return np.asarray(scipy.signal.resample(signal, new_len), dtype=np.float64)


def segment_windows(
    signal: np.ndarray,
    window_len_sec: float = 60.0,
    fs: float = 200.0,
    overlap_sec: float = 0.0,
) -> List[np.ndarray]:
    """Segments a continuous 1D signal into fixed-length windows."""
    signal = np.asarray(signal, dtype=np.float64)
    if signal.ndim != 1:
        raise ValueError(f"Input signal must be 1D array, got shape {signal.shape}")

    window_size = int(round(window_len_sec * fs))
    if window_size <= 0:
        raise ValueError(f"Window size must be positive, got {window_size}")
    if len(signal) < window_size:
        raise ValueError(
            f"Signal length ({len(signal)}) is less than window length ({window_size} samples)."
        )
    if overlap_sec >= window_len_sec:
        raise ValueError("overlap_sec must be strictly less than window_len_sec")

    step_size = max(1, int(round((window_len_sec - overlap_sec) * fs)))
    windows: List[np.ndarray] = []
    start = 0
    while start + window_size <= len(signal):
        windows.append(signal[start : start + window_size].copy())
        start += step_size
    return windows


def orient_ppg_polarity(
    raw_signal: np.ndarray,
    filtered_signal: Optional[np.ndarray] = None,
    fs: float = 200.0,
) -> Tuple[np.ndarray, np.ndarray, bool]:
    """
    Auto-detect and flip inverted reflected IR PPG polarity around the DC median.

    Reuses `filtered_signal` when already computed to avoid duplicate bandpass passes.
    Preserves positive DC mean for optical Perfusion Index validation.
    """
    from .sqi import compute_skewness_sqi

    raw = np.asarray(raw_signal, dtype=np.float64)
    if filtered_signal is not None:
        filt = np.asarray(filtered_signal, dtype=np.float64)
    else:
        high_cut = min(8.0, 0.45 * float(fs))
        filt = apply_bandpass_filter(raw, lowcut=0.5, highcut=high_cut, fs=float(fs), order=4)

    skew_val = compute_skewness_sqi(filt)
    if np.isfinite(skew_val) and skew_val < 0.0:
        dc_med = float(np.median(raw))
        return (2.0 * dc_med) - raw, -filt, True
    return raw, filt, False


def preprocess_window(
    raw_signal: np.ndarray,
    fs: float = 200.0,
    bandpass_signal: Optional[np.ndarray] = None,
    raw_detrended: Optional[np.ndarray] = None,
) -> PreprocessedWindow:
    """
    Produces decoupled signal views for a PPG window buffer:
    - `resp_preserved`: 0.08–8.0 Hz (order 2 zero-phase Butterworth SOS)
    - `bandpass`: 0.5–8.0 Hz (order 4 zero-phase Butterworth SOS)
    - `z_norm`: per-window Z-score standardized `bandpass`

    Accepts optional precomputed `bandpass_signal` and `raw_detrended` to eliminate
    duplicate filtering in single-pass pipeline orchestration.
    """
    raw_signal = np.asarray(raw_signal, dtype=np.float64)
    if raw_signal.ndim != 1:
        raise ValueError(f"Expected 1D buffer, got shape {raw_signal.shape}")
    if len(raw_signal) < 28:
        raise ValueError(f"Buffer length ({len(raw_signal)}) must be >= 28 samples")
    if not np.all(np.isfinite(raw_signal)):
        raise ValueError("raw_signal contains NaN or Inf values")

    fs_val = float(fs)
    if np.std(raw_signal) < 1e-6:
        zeros = np.zeros_like(raw_signal, dtype=np.float64)
        return PreprocessedWindow(
            resp_preserved=zeros,
            bandpass=zeros,
            z_norm=zeros,
            raw_detrended=zeros,
            mean=float(np.mean(raw_signal)),
            std=0.0,
            fs=fs_val,
        )

    if raw_detrended is not None:
        detrended = np.asarray(raw_detrended, dtype=np.float64)
    else:
        detrended = detrend_signal(raw_signal, type="linear")

    high_cut = min(8.0, 0.45 * fs_val)

    if bandpass_signal is not None:
        bandpass = np.asarray(bandpass_signal, dtype=np.float64)
    else:
        bandpass = apply_bandpass_filter(detrended, lowcut=0.5, highcut=high_cut, fs=fs_val, order=4)

    # Order 2 bandpass (0.08–8.0 Hz) preserves respiratory modulation without DC drift
    if len(detrended) >= max(28, int(round(1.5 * fs_val))):
        resp_preserved = apply_bandpass_filter(
            detrended, lowcut=0.08, highcut=high_cut, fs=fs_val, order=2
        )
    else:
        resp_preserved = detrended.copy()

    z_norm, mean_val, std_val = zscore_normalize(bandpass)

    return PreprocessedWindow(
        resp_preserved=resp_preserved,
        bandpass=bandpass,
        z_norm=z_norm,
        raw_detrended=detrended,
        mean=mean_val,
        std=std_val,
        fs=fs_val,
    )


def estimate_effective_sample_rate(
    ts_ms: np.ndarray,
    nominal_fs: float = 200.0,
) -> float:
    """
    Estimate the effective sampling rate (Hz) from millisecond sample timestamps.

    Ignores non-positive jumps and large packet-drop gaps (> 50 ms), falling back
    to `nominal_fs` whenever timestamps are absent, too short, or out of range.
    """
    nom = float(nominal_fs)
    try:
        ts = np.asarray(ts_ms, dtype=np.float64)
    except Exception:
        return nom
    if ts.ndim != 1 or ts.size < 20 or not np.all(np.isfinite(ts)):
        return nom

    dt = np.diff(ts)
    valid_dt = dt[(dt >= 0.0) & (dt <= 50.0)]
    if valid_dt.size < 19 or int(np.sum(valid_dt > 0.0)) < 5:
        return nom

    total_ms = float(np.sum(valid_dt))
    if total_ms <= 500.0:
        return nom

    measured = float(valid_dt.size * 1000.0 / total_ms)
    if math.isfinite(measured) and 25.0 <= measured <= 500.0:
        return measured
    return nom


def estimate_fast_warmup_bpm(ir_short: np.ndarray, fs: float = 200.0) -> Optional[int]:
    """
    Shared fast heart-rate (BPM) estimator for short warm-up PPG buffers (5s..60s).

    Applies a single 0.5–8.0 Hz bandpass pass, auto-orients inverted polarity,
    detects systolic peaks, and computes median valid PPI in [250, 2000] ms.
    """
    from .morphology import detect_systolic_peaks

    arr = np.asarray(ir_short, dtype=np.float64)
    if arr.ndim != 1 or len(arr) < 28 or not np.all(np.isfinite(arr)):
        return None
    if float(np.std(arr)) < 1e-6:
        return None

    fs_val = float(fs)
    high_cut = min(8.0, 0.45 * fs_val)
    filt = apply_bandpass_filter(arr, lowcut=0.5, highcut=high_cut, fs=fs_val, order=4)
    _, oriented_filt, _ = orient_ppg_polarity(arr, filtered_signal=filt, fs=fs_val)
    norm_f, _, std_f = zscore_normalize(oriented_filt)
    if std_f < 1e-8:
        return None

    peaks = detect_systolic_peaks(norm_f, fs=fs_val, min_distance_sec=0.25)
    if len(peaks) < 3:
        return None

    ppi_ms = np.diff(peaks) * (1000.0 / fs_val)
    valid_ppi = ppi_ms[(ppi_ms >= 250.0) & (ppi_ms <= 2000.0)]
    if len(valid_ppi) < 2:
        return None

    med_ppi = float(np.median(valid_ppi))
    if med_ppi <= 0.0 or not math.isfinite(med_ppi):
        return None

    cand = int(round(60000.0 / med_ppi))
    return cand if 30 <= cand <= 220 else None


__all__ = [
    "PreprocessedWindow",
    "PreprocessResult",
    "apply_bandpass_filter",
    "butterworth_bandpass_filter",
    "detrend_signal",
    "zscore_normalize",
    "normalize_zscore",
    "resample_signal",
    "segment_windows",
    "orient_ppg_polarity",
    "preprocess_window",
    "estimate_effective_sample_rate",
    "estimate_fast_warmup_bpm",
]
