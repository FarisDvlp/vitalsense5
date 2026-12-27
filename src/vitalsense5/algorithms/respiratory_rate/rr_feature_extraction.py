"""
DSP Helper Functions for Respiratory Rate Estimation (`respiratory_rate`).

Provides Burg AR spectral estimation, 50% systolic pulse-width extraction (RPWV),
CubicSpline 4 Hz RIV resampling, and artifact-band spectral suppression.
"""

from __future__ import annotations

from typing import Sequence, Tuple
import numpy as np
from scipy.interpolate import CubicSpline


def burg_ar_coefficients(x: np.ndarray, order: int) -> Tuple[np.ndarray, float]:
    """Computes Burg autoregressive (AR) model coefficients `[1, a_1, ..., a_p]` and error variance."""
    x = np.asarray(x, dtype=np.float64)
    n = len(x)
    if n <= order + 2 or float(np.std(x)) < 1e-12:
        return np.array([1.0], dtype=np.float64), 1.0

    ef = x[1:].copy()
    eb = x[:-1].copy()
    a = np.zeros(order + 1, dtype=np.float64)
    a[0] = 1.0
    e = float(np.mean(x ** 2))

    for k in range(1, order + 1):
        denom = float(np.dot(ef, ef) + np.dot(eb, eb))
        if denom <= 1e-15:
            break
        num = -2.0 * float(np.dot(ef, eb))
        mu = float(np.clip(num / denom, -0.999, 0.999))

        a_prev = a[: k + 1].copy()
        for j in range(1, k):
            a[j] = a_prev[j] + mu * a_prev[k - j]
        a[k] = mu

        e *= max(1e-6, 1.0 - mu * mu)
        if k < order:
            ef_next = ef[1:] + mu * eb[1:]
            eb_next = eb[:-1] + mu * ef[:-1]
            ef = ef_next
            eb = eb_next

    return a, max(e, 1e-12)


def compute_burg_psd(
    x: np.ndarray,
    freqs: np.ndarray,
    fs: float = 4.0,
    order: int = 14,
) -> np.ndarray:
    """Evaluates Burg AR Power Spectral Density at frequencies `freqs` (Hz)."""
    x_norm = np.asarray(x, dtype=np.float64)
    x_norm = x_norm - float(np.mean(x_norm))
    std = float(np.std(x_norm))
    if std < 1e-12 or len(x_norm) < order + 4:
        return np.ones_like(freqs, dtype=np.float64)
    x_norm = x_norm / std

    eff_order = min(order, max(4, len(x_norm) // 3))
    a, err_var = burg_ar_coefficients(x_norm, eff_order)
    k = np.arange(len(a), dtype=np.float64)[:, np.newaxis]
    omega = 2.0 * np.pi * freqs[np.newaxis, :] / float(fs)
    denom = np.sum(a[:, np.newaxis] * np.exp(-1j * omega * k), axis=0)
    psd = err_var / np.maximum(np.abs(denom) ** 2, 1e-12)
    return np.asarray(psd, dtype=np.float64)


def pulse_width_50(sig: np.ndarray, onset: int, peak: int, offset: int, fs: float) -> float:
    """Computes 50% systolic height pulse width in seconds."""
    if peak <= onset or offset <= peak or onset < 0 or offset >= len(sig):
        return 0.25
    seg = sig[onset : offset + 1]
    lp = peak - onset
    v = float(seg[0])
    x = float(seg[lp])
    if x <= v + 1e-8:
        return 0.25
    h = v + 0.5 * (x - v)

    t_rise = 0.0
    for i in range(lp - 1, -1, -1):
        if seg[i] <= h <= seg[i + 1]:
            frac = (h - seg[i]) / max(seg[i + 1] - seg[i], 1e-8)
            t_rise = float(i + frac)
            break

    t_fall = float(len(seg) - 1)
    for i in range(lp, len(seg) - 1):
        if seg[i] >= h >= seg[i + 1]:
            frac = (seg[i] - h) / max(seg[i] - seg[i + 1], 1e-8)
            t_fall = float(i + frac)
            break

    return float(max((t_fall - t_rise) / float(fs), 0.02))


def resample_riv_4hz(
    values: np.ndarray,
    t_non_uniform: np.ndarray,
    resample_fs: float = 4.0,
) -> Tuple[np.ndarray, np.ndarray]:
    """Resamples a non-uniform beat series onto a clamped uniform 4 Hz grid."""
    values = np.asarray(values, dtype=np.float64)
    t_non_uniform = np.asarray(t_non_uniform, dtype=np.float64)
    valid = np.isfinite(values) & np.isfinite(t_non_uniform)
    values = values[valid]
    t_non_uniform = t_non_uniform[valid]

    if len(values) < 4:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64)

    order = np.argsort(t_non_uniform)
    t_sorted = t_non_uniform[order]
    v_sorted = values[order]
    t_u, idx = np.unique(t_sorted, return_index=True)
    v_u = v_sorted[idx]

    if len(t_u) < 4 or (t_u[-1] - t_u[0]) < 5.0:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64)

    dt_grid = 1.0 / float(resample_fs)
    t_grid = np.arange(t_u[0], t_u[-1] + 1e-9, dt_grid)
    t_grid = t_grid[(t_grid >= t_u[0]) & (t_grid <= t_u[-1])]
    if len(t_grid) < 16:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64)

    cs = CubicSpline(t_u, v_u, bc_type="natural", extrapolate=False)
    resampled = cs(t_grid)
    nan_mask = ~np.isfinite(resampled)
    if np.any(nan_mask):
        resampled[nan_mask] = np.interp(t_grid[nan_mask], t_u, v_u)
    return np.asarray(resampled, dtype=np.float64), t_grid


def suppress_psd_bands(
    freqs: np.ndarray,
    psd: np.ndarray,
    bands_hz: Sequence[Tuple[float, float]],
    max_skirt_pad_hz: float = 0.025,
) -> np.ndarray:
    """
    Smoothly interpolates PSD across specified artifact notch bands (expanding along
    monotonically descending skirts up to `max_skirt_pad_hz` to prevent cliff-edge
    peaks at band boundaries) and renormalizes.
    """
    if not bands_hz or len(freqs) < 4 or float(np.sum(psd)) <= 1e-15:
        return psd
    freqs_arr = np.asarray(freqs, dtype=np.float64)
    out = np.asarray(psd, dtype=np.float64).copy()
    n = len(freqs_arr)
    mask = np.zeros(n, dtype=bool)
    for lo, hi in bands_hz:
        lo_f, hi_f = float(lo), float(hi)
        b_mask = (freqs_arr >= lo_f) & (freqs_arr <= hi_f)
        if not np.any(b_mask):
            continue
        idx = np.where(b_mask)[0]
        i_left = int(idx[0])
        i_right = int(idx[-1])
        while (
            i_left > 0
            and out[i_left - 1] < out[i_left]
            and (lo_f - freqs_arr[i_left - 1]) <= max_skirt_pad_hz
        ):
            i_left -= 1
        while (
            i_right < n - 1
            and out[i_right + 1] < out[i_right]
            and (freqs_arr[i_right + 1] - hi_f) <= max_skirt_pad_hz
        ):
            i_right += 1
        mask[i_left : i_right + 1] = True
    if np.any(mask) and np.any(~mask):
        out[mask] = np.interp(freqs_arr[mask], freqs_arr[~mask], out[~mask])
        total = float(np.sum(out))
        if total > 1e-15:
            out /= total
    return out


__all__ = [
    "burg_ar_coefficients",
    "compute_burg_psd",
    "pulse_width_50",
    "resample_riv_4hz",
    "suppress_psd_bands",
]
