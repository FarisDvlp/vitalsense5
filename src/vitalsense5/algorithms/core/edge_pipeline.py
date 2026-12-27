"""
Unified Single-Pass Edge Inference Pipeline for MAX30102 Fingertip PPG.

Provides:
- `PPGEdgePipeline` (with aliases `EdgePPGMonitor` and `EdgeDevicePipeline`):
  Runs single-pass 0.5–8.0 Hz bandpass filtering, auto-polarity orientation,
  sensor-profile SQI gating, 0.08–8.0 Hz respiratory conditioning, shared
  Savitzky-Golay fiducial extraction, and shared beat-template SQI across:
  1. Blood Pressure (`BPDeployEstimator` / `BPEstimator`)
  2. Pulse Rate Variability (`PRVEstimator`) + derived `hr_bpm`
  3. Respiratory Rate (`RREstimator`, pure DSP)
"""

from __future__ import annotations

import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Optional, Sequence, Union

import numpy as np

from .morphology import extract_all_fiducials
from .preprocessing import (
    apply_bandpass_filter,
    detrend_signal,
    orient_ppg_polarity,
    preprocess_window,
)
from .profiles import SensorProfile, get_sensor_profile
from .sqi import compute_beat_template_sqi, evaluate_sqi
from ..blood_pressure.bp_deploy_estimator import BPDeployEstimator
from ..prv.prv_estimator import PRVEstimator
from ..respiratory_rate.rr_estimator import RREstimator


def create_rolling_buffer(fs: float = 200.0, window_sec: float = 60.0) -> Deque[float]:
    """Create a fixed-capacity rolling FIFO buffer for real-time PPG sample ingestion."""
    maxlen = max(1, int(round(float(fs) * float(window_sec))))
    return deque(maxlen=maxlen)


def _sqi_to_dict(sqi_res: Any, inverted: bool) -> Dict[str, Any]:
    skew = float(sqi_res.skewness) if np.isfinite(sqi_res.skewness) else 0.0
    pi = float(sqi_res.perfusion_index) if np.isfinite(sqi_res.perfusion_index) else 0.0
    rel = float(sqi_res.relative_power) if np.isfinite(sqi_res.relative_power) else 0.0
    return {
        "is_valid": bool(sqi_res.is_valid),
        "status": str(sqi_res.status),
        "skewness": round(skew, 4),
        "perfusion_index": round(pi, 4),
        "relative_power": round(rel, 4),
        "saturation_ratio": round(float(sqi_res.saturation_ratio), 4),
        "max_flatline_sec": round(float(sqi_res.max_flatline_sec), 4),
        "profile_name": str(sqi_res.profile_name),
        "ppg_inverted": bool(inverted),
        "polarity_inverted": bool(inverted),
    }


class PPGEdgePipeline:
    """
    Unified multi-parameter physiological monitoring pipeline for edge deployment on Raspberry Pi 5.

    Coordinates zero-redundancy signal conditioning, SQI gating, shared fiducials,
    and inference across:
    1. Respiratory Rate (`RREstimator`)
    2. Pulse Rate Variability (`PRVEstimator`)
    3. Blood Pressure (`BPDeployEstimator`)
    """

    def __init__(
        self,
        fs: float = 200.0,
        sensor_profile: Union[str, SensorProfile] = "max30102",
        bp_algorithm: str = "blend",
        auto_invert_ppg: bool = True,
        sqi_gate_enabled: bool = True,
        rr_enable_smoothing: bool = False,
        min_window_sec: float = 15.0,
        use_pure_python: bool = True,
        model_dir: Optional[Union[str, Path]] = None,
        bp_model_dir: Optional[Union[str, Path]] = None,
        **kwargs: Any,
    ) -> None:
        self.fs = float(fs)
        self.profile: SensorProfile = get_sensor_profile(sensor_profile)
        self.use_pure_python = bool(use_pure_python)
        self.sqi_gate_enabled: bool = bool(sqi_gate_enabled)
        self.auto_orient_polarity: bool = bool(auto_invert_ppg)
        self.min_window_sec = float(min_window_sec)

        resolved_model_dir = model_dir if model_dir is not None else bp_model_dir
        self.bp_estimator = BPDeployEstimator(
            sensor_profile=self.profile,
            model_dir=resolved_model_dir,
            use_pure_python=self.use_pure_python,
            fs=self.fs,
            algorithm=bp_algorithm,
            **kwargs,
        )
        self.prv_estimator = PRVEstimator(
            fs=self.fs,
            sensor_profile=self.profile,
            window_sec=60.0,
        )
        self.rr_estimator = RREstimator(
            fs=self.fs,
            sensor_profile=self.profile,
            window_sec=60.0,
            mode="dsp",
            enable_temporal_smoothing=bool(rr_enable_smoothing),
        )

    @property
    def bp_algorithm(self) -> str:
        return self.bp_estimator.algorithm

    @property
    def auto_invert_ppg(self) -> bool:
        return self.auto_orient_polarity

    @auto_invert_ppg.setter
    def auto_invert_ppg(self, value: bool) -> None:
        self.auto_orient_polarity = bool(value)

    def set_bp_algorithm(self, algorithm: str) -> None:
        """Switch BP inference algorithm ('blend', 'ridge', or 'xgboost')."""
        self.bp_estimator.set_algorithm(algorithm)

    def reset(self) -> None:
        """Reset stateful temporal smoothing across sessions / finger-off transitions."""
        self.rr_estimator.reset()

    def warmup(self, duration_sec: float = 60.0) -> Dict[str, Any]:
        """Execute a single synthetic warm-up cycle to initialize filter/SciPy caches."""
        n_samples = int(round(duration_sec * self.fs))
        period = int(round(self.fs * 0.8))  # 75 bpm
        t_beat = np.linspace(0.0, 1.0, period, endpoint=False)
        beat = np.exp(-0.5 * ((t_beat - 0.20) / 0.05) ** 2) + 0.35 * np.exp(
            -0.5 * ((t_beat - 0.45) / 0.08) ** 2
        )
        beat = (beat - beat.min()) / max(float(beat.max() - beat.min()), 1e-8)
        raw = np.tile(beat, n_samples // period + 2)[:n_samples]
        t = np.linspace(0.0, duration_sec, n_samples, endpoint=False)
        resp = 0.08 * np.sin(2.0 * np.pi * 0.25 * t)
        synth = (raw + resp) * 250.0 + 10000.0
        return self.process_window(synth, fs=self.fs)

    def process_window(
        self,
        ppg_buffer: Union[Sequence[float], np.ndarray, Deque[float], None],
        fs: Optional[float] = None,
        demographics: Optional[Dict[str, Any]] = None,
        *,
        run_bp: bool = True,
        run_prv: bool = True,
        run_rr: bool = True,
    ) -> Dict[str, Any]:
        """
        Process a single PPG window buffer (typically 60s @ 200 Hz) with zero
        duplicate filtering, fiducial extraction, or beat-template SQI.
        """
        t0 = time.perf_counter()
        fs_val = float(fs) if fs is not None else self.fs

        def _reject(
            status_msg: str,
            sqi_dict: Optional[Dict[str, Any]] = None,
            n_samp: int = 0,
        ) -> Dict[str, Any]:
            lat = round((time.perf_counter() - t0) * 1000.0, 2)
            if sqi_dict is None:
                sqi_dict = {
                    "is_valid": False,
                    "status": status_msg,
                    "skewness": 0.0,
                    "perfusion_index": 0.0,
                    "relative_power": 0.0,
                    "saturation_ratio": 0.0,
                    "max_flatline_sec": 0.0,
                    "profile_name": self.profile.name,
                    "ppg_inverted": False,
                    "polarity_inverted": False,
                }
            return {
                "is_valid": False,
                "all_valid": False,
                "rr_valid": False,
                "prv_valid": False,
                "bp_valid": False,
                "bpm_valid": False,
                "polarity_inverted": bool(sqi_dict.get("polarity_inverted", False)),
                "fs_hz": fs_val,
                "n_samples": int(n_samp),
                "window_sec": round(n_samp / max(fs_val, 1e-6), 2),
                "sqi": sqi_dict,
                "rr": {
                    "rr_bpm": 0.0,
                    "confidence": 0.0,
                    "is_valid": False,
                    "latency_ms": 0.0,
                    "status": status_msg,
                },
                "prv": {
                    "hr_bpm": 0.0,
                    "mean_ppi": 0.0,
                    "sdppi": 0.0,
                    "rmssd": 0.0,
                    "pppi50": 0.0,
                    "lf": 0.0,
                    "hf": 0.0,
                    "lf_hf_ratio": 0.0,
                    "is_valid": False,
                    "latency_ms": 0.0,
                    "status": status_msg,
                },
                "bp": {
                    "sbp_mmHg": 0.0,
                    "dbp_mmHg": 0.0,
                    "map_mmHg": 0.0,
                    "pp_mmHg": 0.0,
                    "is_valid": False,
                    "algorithm": self.bp_algorithm,
                    "latency_ms": 0.0,
                    "status": status_msg,
                },
                "total_latency_ms": lat,
                "status": status_msg,
            }

        # 1. Input sanity checks
        if ppg_buffer is None:
            return _reject("INVALID_INPUT_NONE")

        try:
            ppg_arr = np.asarray(ppg_buffer, dtype=np.float64)
        except Exception as err:
            return _reject(f"INVALID_INPUT_TYPE: {err}")

        if ppg_arr.ndim != 1 or len(ppg_arr) == 0:
            return _reject("INVALID_EMPTY_BUFFER", n_samp=ppg_arr.size)
        if not np.all(np.isfinite(ppg_arr)):
            return _reject(
                "INVALID_NON_FINITE: Buffer contains NaN or Inf",
                n_samp=len(ppg_arr),
            )

        if float(np.std(ppg_arr)) < 1e-4 or float(np.ptp(ppg_arr)) < 1e-5:
            return _reject("INVALID_FLATLINE", n_samp=len(ppg_arr))

        min_samples = int(round(max(15.0, self.min_window_sec) * fs_val))
        if len(ppg_arr) < min_samples:
            return _reject(
                f"INVALID_SHORT_BUFFER: Buffer length ({len(ppg_arr)}) < {min_samples} samples ({max(15.0, self.min_window_sec)}s @ {fs_val} Hz)",
                n_samp=len(ppg_arr),
            )

        # 2. Single-pass 0.5–8.0 Hz bandpass + auto polarity orientation + SQI gating
        try:
            raw_detrended = detrend_signal(ppg_arr, type="linear")
            high_cut = min(8.0, 0.45 * fs_val)
            raw_filtered = apply_bandpass_filter(
                raw_detrended, lowcut=0.5, highcut=high_cut, fs=fs_val, order=4
            )
            if self.auto_orient_polarity:
                corrected_buf, bp_sig, polarity_inverted = orient_ppg_polarity(
                    ppg_arr,
                    filtered_signal=raw_filtered,
                    fs=fs_val,
                )
                oriented_detrended = -raw_detrended if polarity_inverted else raw_detrended
            else:
                corrected_buf, bp_sig, polarity_inverted, oriented_detrended = (
                    ppg_arr,
                    raw_filtered,
                    False,
                    raw_detrended,
                )
            sqi_res = evaluate_sqi(
                corrected_buf,
                filtered_signal=bp_sig,
                fs=fs_val,
                profile=self.profile,
            )
        except Exception as err:
            return _reject(f"SQI_EVALUATION_ERROR: {err}", n_samp=len(ppg_arr))

        sqi_dict = _sqi_to_dict(sqi_res, inverted=polarity_inverted)
        if self.sqi_gate_enabled and not sqi_res.is_valid:
            return _reject(
                f"SQI_REJECTED: {sqi_res.status}",
                sqi_dict=sqi_dict,
                n_samp=len(ppg_arr),
            )

        # 3. Single-pass conditioning (reuses bp_sig & oriented_detrended)
        try:
            prep = preprocess_window(
                corrected_buf,
                fs=fs_val,
                bandpass_signal=bp_sig,
                raw_detrended=oriented_detrended,
            )
        except Exception as err:
            return _reject(f"PREPROCESSING_ERROR: {err}", sqi_dict=sqi_dict, n_samp=len(ppg_arr))

        # 4. Shared fiducial extraction & beat-template SQI (computed once on z_norm)
        shared_fids = None
        shared_tpl = None
        try:
            shared_fids = extract_all_fiducials(prep.z_norm, fs=fs_val, min_distance_sec=0.25)
            if len(shared_fids.beats) >= 5:
                shared_tpl = compute_beat_template_sqi(
                    prep.z_norm,
                    shared_fids.diastolic_troughs,
                    shared_fids.systolic_peaks,
                    min_corr=self.profile.beat_template_min_corr,
                )
        except Exception:
            shared_fids = None
            shared_tpl = None

        # 5. Dispatch to BP, PRV, and RR estimators reusing shared intermediates
        is_200hz = abs(fs_val - 200.0) <= 1e-6
        if run_bp:
            res_bp = self.bp_estimator.estimate(
                prep.bandpass,
                is_filtered=True,
                fs=fs_val,
                demographics=demographics,
                precomputed_z_sig=prep.z_norm if is_200hz else None,
                precomputed_fiducials=shared_fids if is_200hz else None,
                precomputed_template_sqi=shared_tpl if is_200hz else None,
            )
        else:
            res_bp = {
                "sbp_mmHg": 0.0,
                "dbp_mmHg": 0.0,
                "map_mmHg": 0.0,
                "pp_mmHg": 0.0,
                "is_valid": False,
                "algorithm": self.bp_algorithm,
                "latency_ms": 0.0,
                "status": "SKIPPED",
            }
        if run_prv:
            res_prv = self.prv_estimator.estimate(
                prep.bandpass,
                is_filtered=True,
                fs=fs_val,
                precomputed_fiducials=shared_fids,
                precomputed_template_sqi=shared_tpl,
            )
        else:
            res_prv = {
                "hr_bpm": 0.0,
                "mean_ppi": 0.0,
                "sdppi": 0.0,
                "rmssd": 0.0,
                "pppi50": 0.0,
                "lf": 0.0,
                "hf": 0.0,
                "lf_hf_ratio": 0.0,
                "is_valid": False,
                "latency_ms": 0.0,
                "status": "SKIPPED",
            }
        if run_rr:
            res_rr = self.rr_estimator.estimate(
                prep.bandpass,
                is_filtered=True,
                fs=fs_val,
                resp_signal=prep.resp_preserved,
                precomputed_fiducials=shared_fids,
                precomputed_template_sqi=shared_tpl,
            )
        else:
            res_rr = {
                "rr_bpm": 0.0,
                "confidence": 0.0,
                "is_valid": False,
                "latency_ms": 0.0,
                "status": "SKIPPED",
            }

        total_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        sqi_ok = sqi_res.is_valid if self.sqi_gate_enabled else True
        rr_valid = bool(res_rr.get("is_valid", False))
        prv_valid = bool(res_prv.get("is_valid", False))
        bp_valid = bool(res_bp.get("is_valid", False))
        mean_ppi = float(res_prv.get("mean_ppi", 0.0)) if prv_valid else 0.0
        bpm_valid = bool(prv_valid and mean_ppi > 1.0 and np.isfinite(mean_ppi))

        any_valid = bool(rr_valid or prv_valid or bp_valid)
        all_valid = bool(rr_valid and prv_valid and bp_valid)
        overall_valid = bool(sqi_ok and any_valid)

        if sqi_ok and all_valid:
            overall_status = "VALID"
        else:
            reasons = []
            if not rr_valid:
                reasons.append(f"RR:{res_rr.get('status', 'INVALID')}")
            if not prv_valid:
                reasons.append(f"PRV:{res_prv.get('status', 'INVALID')}")
            if not bp_valid:
                reasons.append(f"BP:{res_bp.get('status', 'INVALID')}")
            overall_status = "; ".join(reasons) if reasons else "ESTIMATOR_INVALID"

        return {
            "is_valid": overall_valid,
            "all_valid": bool(sqi_ok and all_valid),
            "rr_valid": rr_valid,
            "prv_valid": prv_valid,
            "bp_valid": bp_valid,
            "bpm_valid": bpm_valid,
            "polarity_inverted": bool(polarity_inverted),
            "fs_hz": fs_val,
            "n_samples": len(ppg_arr),
            "window_sec": round(len(ppg_arr) / max(fs_val, 1e-6), 2),
            "sqi": sqi_dict,
            "rr": res_rr,
            "prv": res_prv,
            "bp": res_bp,
            "total_latency_ms": total_latency_ms,
            "status": overall_status,
        }


EdgePPGMonitor = PPGEdgePipeline
EdgeDevicePipeline = PPGEdgePipeline

__all__ = ["PPGEdgePipeline", "EdgePPGMonitor", "EdgeDevicePipeline", "create_rolling_buffer"]
