"""
Pulse Rate Variability (PRV) Estimation Module (`Models_v2`).

Key v2 upgrades:
1. Sensor-aware window SQI (`MAX30102Profile` vs `PM6100Profile`) + beat-level
   template-matching SQI (`r >= 0.80`) rejecting transient motion artifacts.
2. Sub-sample fiducial timing via `core.morphology`:
   defaults to `fiducial_mode="a1_max_slope"` (also supports `"tangent_foot"`
   and `"systolic_peak"`).
3. Two-tier ectopic/outlier masking (`[300, 1500] ms` and 5-beat median +/- 20%):
   - Excludes interpolated intervals from direct `RMSSD` and `pPPI50` successive
     difference sums.
   - Uses PCHIP interpolation (`scipy.interpolate.PchipInterpolator`) clamped strictly
     within `[t_start, t_end]` for `4 Hz` spectral resampling.
4. High-resolution spectral estimation:
   - `psd_method="welch"` (default `welch_nperseg=240`, `nfft=1024`, `detrend="linear"`).
   - `psd_method="lombscargle"` for direct irregular-grid PSD.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Literal, Optional, Tuple, Union
import numpy as np
import scipy.integrate
import scipy.signal
from scipy.interpolate import PchipInterpolator

from ..core.morphology import (
    FiducialMode,
    FiducialResult,
    detect_systolic_peaks,
    extract_all_fiducials,
    select_fiducial_timestamps,
)
from ..core.preprocessing import preprocess_window
from ..core.profiles import SensorProfile, get_sensor_profile
from ..core.sqi import BeatTemplateSQIResult, compute_beat_template_sqi, evaluate_sqi

PSDMethod = Literal["welch", "lombscargle"]

if hasattr(np, "trapezoid"):
    _trapezoid_integrate = np.trapezoid
elif hasattr(scipy.integrate, "trapezoid"):
    _trapezoid_integrate = scipy.integrate.trapezoid
else:
    _trapezoid_integrate = getattr(np, "trapz")


def _estimate_adaptive_min_distance_sec(proc_sig: np.ndarray, fs: float = 200.0) -> float:
    """
    Estimate an HR-guided systolic peak refractory period (in seconds) from
    bandpass-filtered PPG using Welch PSD with a sub-harmonic bifid-pulse guard.
    """
    x = np.asarray(proc_sig, dtype=np.float64)
    if len(x) < int(fs * 2.0):
        return 0.25
    x = x - np.mean(x)
    nperseg = min(len(x), int(fs * 8.0))
    freqs, pxx = scipy.signal.welch(x, fs=fs, nperseg=nperseg, nfft=4096)
    band = (freqs >= 0.65) & (freqs <= 3.33)  # 39-200 bpm
    if not np.any(band):
        return 0.25
    f_b = freqs[band]
    p_b = pxx[band]
    max_p = float(np.max(p_b))
    if max_p <= 0.0:
        return 0.25

    f_peak = float(f_b[int(np.argmax(p_b))])
    half_f = 0.5 * f_peak
    if half_f >= 0.65:
        m_half = (f_b >= half_f - 0.12) & (f_b <= half_f + 0.12)
        if np.any(m_half) and float(np.max(p_b[m_half])) >= 0.25 * max_p:
            f_peak = float(f_b[m_half][int(np.argmax(p_b[m_half]))])

    return float(np.clip(0.55 / max(f_peak, 0.65), 0.25, 0.65))


class PRVEstimator:
    """Dual-profile Pulse Rate Variability (PRV) Estimator for 200 Hz PPG."""

    def __init__(
        self,
        fs: float = 200.0,
        sensor_profile: Union[str, SensorProfile, None] = "max30102",
        fiducial_mode: FiducialMode = "a1_max_slope",
        psd_method: PSDMethod = "welch",
        window_sec: float = 60.0,
        resample_fs: float = 4.0,
        envelope_bounds_ms: Tuple[float, float] = (300.0, 1500.0),
        median_dev_tol: float = 0.20,
        median_window_len: int = 5,
        welch_nperseg: int = 240,
        nfft: int = 1024,
        lf_band: Tuple[float, float] = (0.04, 0.15),
        hf_band: Tuple[float, float] = (0.15, 0.40),
        adaptive_min_distance: bool = True,
        **kwargs: Any,
    ) -> None:
        self.profile: SensorProfile = get_sensor_profile(sensor_profile)
        self.fs = float(fs)
        self.fiducial_mode: FiducialMode = fiducial_mode
        self.psd_method: PSDMethod = psd_method
        self.window_sec = float(window_sec)
        self.resample_fs = float(resample_fs)
        if "envelope_ms" in kwargs:
            self.envelope_bounds = (
                float(kwargs["envelope_ms"][0]),
                float(kwargs["envelope_ms"][1]),
            )
        else:
            self.envelope_bounds = (
                float(envelope_bounds_ms[0]),
                float(envelope_bounds_ms[1]),
            )
        self.median_dev_tol = float(median_dev_tol)
        self.median_window_len = int(median_window_len)
        self.welch_nperseg = int(welch_nperseg)
        self.nfft = int(nfft)
        self.lf_band = (float(lf_band[0]), float(lf_band[1]))
        self.hf_band = (float(hf_band[0]), float(hf_band[1]))
        self.adaptive_min_distance = bool(adaptive_min_distance)

    def identify_valid_intervals(
        self,
        raw_ppi: np.ndarray,
        beat_valid_mask: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """
        Returns a boolean mask of valid (non-ectopic, non-corrupted) intervals.
        An interval `raw_ppi[i]` is valid iff both bounding beats pass template SQI,
        `raw_ppi[i]` lies in `[300, 1500] ms`, and deviates `<= 20%` from the 5-beat median.
        """
        raw_ppi = np.asarray(raw_ppi, dtype=np.float64)
        n = len(raw_ppi)
        if n == 0:
            return np.zeros(0, dtype=bool)

        low_env, high_env = self.envelope_bounds
        mask_env = (raw_ppi >= low_env) & (raw_ppi <= high_env)

        if beat_valid_mask is not None and len(beat_valid_mask) >= n + 1:
            pair_ok = np.asarray(beat_valid_mask[:n], dtype=bool) & np.asarray(
                beat_valid_mask[1 : n + 1], dtype=bool
            )
        else:
            pair_ok = np.ones(n, dtype=bool)

        if n < 3:
            return mask_env & pair_ok

        ppi_clamped = np.clip(raw_ppi, low_env, high_env)
        half_win = self.median_window_len // 2
        med_ok = np.zeros(n, dtype=bool)
        for i in range(n):
            w_start = max(0, i - half_win)
            w_end = min(n, i + half_win + 1)
            local_med = float(np.median(ppi_clamped[w_start:w_end]))
            if local_med > 0 and abs(raw_ppi[i] - local_med) / local_med <= self.median_dev_tol:
                med_ok[i] = True

        return mask_env & pair_ok & med_ok

    def filter_intervals(
        self,
        raw_ppi: np.ndarray,
        valid_mask: Optional[np.ndarray] = None,
    ) -> np.ndarray:
        """
        Cleans outlier intervals using PCHIP interpolation over valid points
        (clamped at boundaries without cubic overshoot).
        """
        raw_ppi = np.asarray(raw_ppi, dtype=np.float64)
        n = len(raw_ppi)
        if n == 0:
            return np.array([], dtype=np.float64)

        low_env, high_env = self.envelope_bounds
        if valid_mask is None:
            valid_mask = self.identify_valid_intervals(raw_ppi)

        valid_idx = np.where(valid_mask)[0]
        if len(valid_idx) == 0:
            return np.clip(raw_ppi, low_env, high_env)
        if len(valid_idx) == 1:
            return np.full(n, float(np.clip(raw_ppi[valid_idx[0]], low_env, high_env)), dtype=np.float64)
        if len(valid_idx) == n:
            return raw_ppi.copy()

        all_idx = np.arange(n, dtype=np.float64)
        pchip = PchipInterpolator(valid_idx.astype(np.float64), raw_ppi[valid_idx], extrapolate=False)
        clean_ppi = pchip(all_idx)
        nan_mask = ~np.isfinite(clean_ppi)
        if np.any(nan_mask):
            clean_ppi[nan_mask] = np.interp(all_idx[nan_mask], valid_idx.astype(np.float64), raw_ppi[valid_idx])

        return np.clip(clean_ppi, low_env, high_env)

    def compute_time_domain(
        self,
        ppi_ms: np.ndarray,
        valid_mask: Optional[np.ndarray] = None,
    ) -> Dict[str, float]:
        """
        Computes time-domain PRV metrics.
        When `valid_mask` is provided, `mean_ppi` and `sdppi` use only non-interpolated
        intervals, and `rmssd`/`pppi50` exclude any differences spanning interpolated intervals.
        """
        ppi_ms = np.asarray(ppi_ms, dtype=np.float64)
        n = len(ppi_ms)
        if n == 0:
            return {"mean_ppi": 0.0, "sdppi": 0.0, "rmssd": 0.0, "pppi50": 0.0}

        if valid_mask is None:
            valid_mask = np.ones(n, dtype=bool)
        else:
            valid_mask = np.asarray(valid_mask, dtype=bool)

        valid_vals = ppi_ms[valid_mask]
        if len(valid_vals) == 0:
            return {"mean_ppi": 0.0, "sdppi": 0.0, "rmssd": 0.0, "pppi50": 0.0}
        if len(valid_vals) == 1:
            return {"mean_ppi": float(valid_vals[0]), "sdppi": 0.0, "rmssd": 0.0, "pppi50": 0.0}

        mean_ppi = float(np.mean(valid_vals))
        sdppi = float(np.std(valid_vals, ddof=1))

        adj_valid = valid_mask[:-1] & valid_mask[1:]
        if np.any(adj_valid):
            diff_valid = np.diff(ppi_ms)[adj_valid]
            rmssd = float(np.sqrt(np.mean(diff_valid ** 2)))
            pppi50 = float(np.mean(np.abs(diff_valid) > 50.0) * 100.0)
        else:
            diff_all = np.diff(valid_vals)
            rmssd = float(np.sqrt(np.mean(diff_all ** 2)))
            pppi50 = float(np.mean(np.abs(diff_all) > 50.0) * 100.0)

        return {
            "mean_ppi": float(mean_ppi),
            "sdppi": float(sdppi),
            "rmssd": float(rmssd),
            "pppi50": float(pppi50),
        }

    def compute_freq_domain(
        self,
        ppi_ms: np.ndarray,
        t_intervals_sec: Optional[np.ndarray] = None,
        valid_mask: Optional[np.ndarray] = None,
        duration_sec: Optional[float] = None,
    ) -> Dict[str, float]:
        """
        Computes LF and HF power via either:
        - `welch`: PCHIP resampling onto uniform 4 Hz grid (clamped within `[t0, t1]`),
          linear detrending, and Welch PSD (`nperseg=240`, `nfft=1024`).
        - `lombscargle`: direct irregular-grid Lomb-Scargle PSD normalized via Parseval's theorem.
        """
        ppi_ms = np.asarray(ppi_ms, dtype=np.float64)
        n = len(ppi_ms)
        if n < 4:
            return {"lf": 0.0, "hf": 0.0, "lf_hf_ratio": 0.0}

        if valid_mask is None:
            valid_mask = np.ones(n, dtype=bool)
        else:
            valid_mask = np.asarray(valid_mask, dtype=bool)

        if t_intervals_sec is None:
            t_pts = np.cumsum(ppi_ms) / 1000.0
        else:
            t_pts = np.asarray(t_intervals_sec, dtype=np.float64)

        t_v = t_pts[valid_mask]
        y_v = ppi_ms[valid_mask]
        if len(t_v) < 4 or float(np.std(y_v)) < 1e-6:
            return {"lf": 0.0, "hf": 0.0, "lf_hf_ratio": 0.0}

        order = np.argsort(t_v)
        t_v = t_v[order]
        y_v = y_v[order]
        t_v, u_idx = np.unique(t_v, return_index=True)
        y_v = y_v[u_idx]
        if len(t_v) < 4 or (t_v[-1] - t_v[0]) < 5.0:
            return {"lf": 0.0, "hf": 0.0, "lf_hf_ratio": 0.0}

        if self.psd_method == "lombscargle":
            slope, intercept = np.polyfit(t_v, y_v, 1)
            y_det = y_v - (slope * t_v + intercept)
            y_det = y_det - float(np.mean(y_det))
            var_y = float(np.var(y_det))
            if var_y < 1e-12:
                return {"lf": 0.0, "hf": 0.0, "lf_hf_ratio": 0.0}
            f = np.linspace(0.01, 0.50, 512)
            omega = 2.0 * np.pi * f
            p_ls = scipy.signal.lombscargle(t_v, y_det, omega)
            total_area = float(_trapezoid_integrate(p_ls, f))
            if total_area <= 1e-12:
                return {"lf": 0.0, "hf": 0.0, "lf_hf_ratio": 0.0}
            psd = p_ls * (var_y / total_area)
        else:
            t_grid = np.arange(t_v[0], t_v[-1] + 1e-9, 1.0 / self.resample_fs)
            t_grid = t_grid[(t_grid >= t_v[0]) & (t_grid <= t_v[-1])]
            if len(t_grid) < 16:
                return {"lf": 0.0, "hf": 0.0, "lf_hf_ratio": 0.0}
            pchip = PchipInterpolator(t_v, y_v, extrapolate=False)
            resampled = pchip(t_grid)
            if not np.all(np.isfinite(resampled)):
                resampled = np.interp(t_grid, t_v, y_v)
            detrended = scipy.signal.detrend(resampled, type="linear")
            if float(np.std(detrended)) < 1e-8:
                return {"lf": 0.0, "hf": 0.0, "lf_hf_ratio": 0.0}

            n_perseg = min(len(detrended), self.welch_nperseg)
            n_overlap = min(len(detrended) // 2, n_perseg // 2)
            f, psd = scipy.signal.welch(
                detrended,
                fs=self.resample_fs,
                window="hann",
                nperseg=n_perseg,
                noverlap=n_overlap,
                nfft=max(self.nfft, n_perseg),
                detrend="linear",
            )

        lf_mask = (f >= self.lf_band[0]) & (f <= self.lf_band[1])
        hf_mask = (f >= self.hf_band[0]) & (f <= self.hf_band[1])

        lf = max(0.0, float(_trapezoid_integrate(psd[lf_mask], f[lf_mask]))) if np.any(lf_mask) else 0.0
        hf = max(0.0, float(_trapezoid_integrate(psd[hf_mask], f[hf_mask]))) if np.any(hf_mask) else 0.0

        if hf > 1e-6:
            lf_hf_ratio = float(min(lf / hf, 100.0))
        elif lf > 0.0:
            lf_hf_ratio = float(min(lf / 1e-3, 100.0))
        else:
            lf_hf_ratio = 0.0

        return {
            "lf": float(lf),
            "hf": float(hf),
            "lf_hf_ratio": float(lf_hf_ratio),
        }

    def estimate(
        self,
        ppg_buffer: np.ndarray,
        is_filtered: bool = False,
        fs: Optional[float] = None,
        *,
        precomputed_fiducials: Optional[FiducialResult] = None,
        precomputed_template_sqi: Optional[BeatTemplateSQIResult] = None,
    ) -> Dict[str, Any]:
        """Estimate complete PRV time and frequency metrics from a 60s PPG buffer."""
        t0 = time.perf_counter()
        fs_val = float(fs) if fs is not None else self.fs
        ppg_buffer = np.asarray(ppg_buffer, dtype=np.float64)

        def _invalid(status: str) -> Dict[str, Any]:
            return {
                "hr_bpm": 0.0,
                "mean_ppi": 0.0,
                "sdppi": 0.0,
                "rmssd": 0.0,
                "pppi50": 0.0,
                "lf": 0.0,
                "hf": 0.0,
                "lf_hf_ratio": 0.0,
                "ppg_ectopic_frac": 1.0,
                "template_pass_ratio": 0.0,
                "ppg_quality_tier": "degraded",
                "is_valid": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "status": status,
            }

        if ppg_buffer.ndim != 1 or len(ppg_buffer) == 0 or not np.all(np.isfinite(ppg_buffer)):
            return _invalid("INVALID_NON_FINITE")
        if len(ppg_buffer) < int(fs_val * 10.0):
            return _invalid("INVALID_SHORT_BUFFER")
        if float(np.std(ppg_buffer)) < 1e-4 or float(np.ptp(ppg_buffer)) < 1e-5:
            return _invalid("INVALID_FLATLINE")

        if is_filtered:
            proc_sig = ppg_buffer
        else:
            sqi_res = evaluate_sqi(ppg_buffer, fs=fs_val, profile=self.profile)
            if not sqi_res.is_valid:
                return _invalid(sqi_res.status)
            prep_res = preprocess_window(ppg_buffer, fs=fs_val)
            proc_sig = prep_res.bandpass

        tpl_res: Optional[BeatTemplateSQIResult] = None
        try:
            min_dist_sec = (
                _estimate_adaptive_min_distance_sec(proc_sig, fs=fs_val)
                if self.adaptive_min_distance
                else 0.25
            )
            if precomputed_fiducials is not None:
                if min_dist_sec <= 0.25 + 1e-6:
                    fids = precomputed_fiducials
                    tpl_res = precomputed_template_sqi
                else:
                    peaks = detect_systolic_peaks(proc_sig, fs=fs_val, min_distance_sec=min_dist_sec)
                    if np.array_equal(peaks, precomputed_fiducials.systolic_peaks):
                        fids = precomputed_fiducials
                        tpl_res = precomputed_template_sqi
                    else:
                        fids = extract_all_fiducials(
                            proc_sig,
                            fs=fs_val,
                            min_distance_sec=min_dist_sec,
                            precomputed_derivatives=(precomputed_fiducials.apg, precomputed_fiducials.vpg),
                            precomputed_peaks=peaks,
                        )
            else:
                fids = extract_all_fiducials(proc_sig, fs=fs_val, min_distance_sec=min_dist_sec)
        except Exception as err:
            return _invalid(f"ERROR_FIDUCIALS: {err}")

        n_beats = len(fids.beats)
        if n_beats < 5:
            return _invalid("POOR_FIDUCIALS")

        if tpl_res is None:
            tpl_res = compute_beat_template_sqi(
                proc_sig,
                fids.diastolic_troughs,
                fids.systolic_peaks,
                min_corr=self.profile.beat_template_min_corr,
            )
        template_pass_ratio = float(tpl_res.valid_ratio)
        beat_valid = tpl_res.valid_mask
        min_clean = max(5, int(0.25 * n_beats))
        if int(np.sum(beat_valid)) < min_clean:
            relaxed = tpl_res.correlations >= 0.65
            if int(np.sum(relaxed)) >= min_clean:
                beat_valid = relaxed
            else:
                return _invalid("POOR_BEAT_TEMPLATE_SQI")

        t_fids_sec = select_fiducial_timestamps(fids, fs=fs_val, mode=self.fiducial_mode)
        if len(t_fids_sec) < 5:
            return _invalid("INSUFFICIENT_INTERVALS")

        raw_ppi = np.diff(t_fids_sec) * 1000.0
        t_intervals = t_fids_sec[1:]
        primary_valid_mask = self.identify_valid_intervals(raw_ppi, beat_valid_mask=beat_valid)
        ppg_ectopic_frac = float(1.0 - np.mean(primary_valid_mask)) if len(raw_ppi) > 0 else 1.0
        valid_mask = primary_valid_mask
        if int(np.sum(valid_mask)) < 4:
            # Fallback to envelope+median without strict beat template if needed
            valid_mask = self.identify_valid_intervals(raw_ppi, beat_valid_mask=None)
        if int(np.sum(valid_mask)) < 3:
            return _invalid("INSUFFICIENT_VALID_INTERVALS")

        ppg_quality_tier = (
            "clean"
            if (ppg_ectopic_frac <= 0.10 and template_pass_ratio >= 0.70)
            else "degraded"
        )

        time_metrics = self.compute_time_domain(raw_ppi, valid_mask=valid_mask)
        freq_metrics = self.compute_freq_domain(
            raw_ppi,
            t_intervals_sec=t_intervals,
            valid_mask=valid_mask,
            duration_sec=len(ppg_buffer) / fs_val,
        )

        mean_ppi = time_metrics["mean_ppi"]
        hr_bpm = round(60000.0 / mean_ppi, 1) if mean_ppi > 1.0 else 0.0

        return {
            "hr_bpm": hr_bpm,
            "mean_ppi": round(mean_ppi, 2),
            "sdppi": round(time_metrics["sdppi"], 2),
            "rmssd": round(time_metrics["rmssd"], 2),
            "pppi50": round(time_metrics["pppi50"], 2),
            "lf": round(freq_metrics["lf"], 4),
            "hf": round(freq_metrics["hf"], 4),
            "lf_hf_ratio": round(freq_metrics["lf_hf_ratio"], 4),
            "ppg_ectopic_frac": round(ppg_ectopic_frac, 4),
            "template_pass_ratio": round(template_pass_ratio, 4),
            "ppg_quality_tier": ppg_quality_tier,
            "is_valid": True,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "status": "VALID",
        }


__all__ = ["PRVEstimator", "PSDMethod"]
