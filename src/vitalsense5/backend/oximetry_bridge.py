"""Read-only bridge loading and executing src/vitalsense5/algorithms/oximetry/Oximetry_Estimator."""

from __future__ import annotations

import importlib.util
import logging
import math
from pathlib import Path
import sys
import types
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

_OXIMETRY_DIR = (
    Path(__file__).resolve().parents[1]
    / "algorithms"
    / "oximetry"
    / "Oximetry_Estimator"
)

_LOADED_MODULES: dict[str, Any] | None = None


def _ensure_oximetry_modules() -> dict[str, Any]:
    """Load unmodified Oximetry_Estimator modules without editing algorithms/oximetry/."""
    global _LOADED_MODULES
    if _LOADED_MODULES is not None:
        return _LOADED_MODULES

    if "processing" not in sys.modules:
        pkg = types.ModuleType("processing")
        pkg.__path__ = [str(_OXIMETRY_DIR)]  # type: ignore[attr-defined]
        sys.modules["processing"] = pkg

    ordered_names = (
        "lowpass_filter",
        "ac_dc_extraction",
        "sqi_window",
        "pi_estimation",
        "spo2_estimation",
        "operational_gating",
    )
    loaded: dict[str, Any] = {}
    for mod_name in ordered_names:
        fq_name = f"processing.{mod_name}"
        existing = sys.modules.get(fq_name)
        if existing is not None:
            loaded[mod_name] = existing
            continue
        mod_path = _OXIMETRY_DIR / f"{mod_name}.py"
        spec = importlib.util.spec_from_file_location(fq_name, str(mod_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load oximetry module spec: {mod_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[fq_name] = module
        spec.loader.exec_module(module)
        loaded[mod_name] = module

    _LOADED_MODULES = loaded
    return loaded


class OximetryWindowEstimator:
    """Stateless 10s-window wrapper invoking unmodified Oximetry_Estimator modules."""

    def __init__(
        self,
        *,
        sample_rate_hz: float = 200.0,
        window_seconds: float = 10.0,
    ) -> None:
        self._fs = float(sample_rate_hz)
        self._window_seconds = float(window_seconds)
        self._window_samples = max(1, int(round(self._fs * self._window_seconds)))
        self._mods = _ensure_oximetry_modules()

    @property
    def window_samples(self) -> int:
        return self._window_samples

    def estimate_window(
        self,
        ir_raw: np.ndarray,
        red_raw: np.ndarray,
        ts_ms: np.ndarray | None = None,
        *,
        fs: float | None = None,
    ) -> tuple[float | None, float | None]:
        """Compute (pi_percent, spo2_percent) from paired raw IR & Red arrays.

        Returns ``(None, None)`` when the window is shorter than 10s, invalid, or gated.
        """
        try:
            eff_fs = float(fs) if fs is not None and math.isfinite(fs) and fs > 0.0 else self._fs
            win_samples = max(1, int(round(eff_fs * self._window_seconds)))
            ir_arr = np.asarray(ir_raw, dtype=np.float64)
            red_arr = np.asarray(red_raw, dtype=np.float64)
            if (
                ir_arr.ndim != 1
                or red_arr.ndim != 1
                or ir_arr.size != red_arr.size
                or ir_arr.size < win_samples
            ):
                return None, None

            ir_win = ir_arr[-win_samples :]
            red_win = red_arr[-win_samples :]
            if not (np.all(np.isfinite(ir_win)) and np.all(np.isfinite(red_win))):
                return None, None

            if ts_ms is not None:
                ts_arr = np.asarray(ts_ms, dtype=np.int64)
                if ts_arr.ndim == 1 and ts_arr.size >= win_samples:
                    ts_win = ts_arr[-win_samples :]
                else:
                    step_ms = max(1, int(round(1000.0 / eff_fs)))
                    ts_win = np.arange(win_samples, dtype=np.int64) * step_ms
            else:
                step_ms = max(1, int(round(1000.0 / eff_fs)))
                ts_win = np.arange(win_samples, dtype=np.int64) * step_ms

            lpf = self._mods["lowpass_filter"].StreamingPPGLowPass(
                sample_rate_hz=eff_fs,
                cutoff_hz=8.0,
                order=2,
            )
            ir_filt, red_filt = lpf.process(ir_win, red_win)

            acdc = self._mods["ac_dc_extraction"].StreamingACDCExtractor(
                sample_rate_hz=eff_fs,
                dc_cutoff_hz=0.3,
                order=2,
            )
            acdc_res = acdc.process(ir_filt, red_filt, finger_present=True)
            if not acdc_res.valid:
                return None, None

            metrics = self._mods["ac_dc_extraction"].calculate_window_ac_dc(
                ir_ac=acdc_res.ir_ac,
                ir_dc=acdc_res.ir_dc,
                red_ac=acdc_res.red_ac,
                red_dc=acdc_res.red_dc,
                sample_rate_hz=eff_fs,
            )
            if not metrics.valid:
                return None, None

            sqi_res = self._mods["sqi_window"].evaluate_window_sqi(
                ir_raw=ir_win,
                red_raw=red_win,
                ir_ac=acdc_res.ir_ac,
                ir_dc=acdc_res.ir_dc,
                red_ac=acdc_res.red_ac,
                red_dc=acdc_res.red_dc,
                ts_ms=ts_win,
                fs=eff_fs,
                window_seconds=self._window_seconds,
            )

            pi_est = self._mods["pi_estimation"].PIEstimate(
                timestamp_ms=int(ts_win[-1]),
                window_start_ms=int(ts_win[0]),
                window_end_ms=int(ts_win[-1]),
                pi_percent=float(metrics.pi_percent),
                ir_ac_counts=float(metrics.ir_ac_counts),
                ir_dc_counts=float(metrics.ir_dc_counts),
                beats_used=int(metrics.beats_used),
                valid=bool(metrics.valid),
                reason=metrics.reason,
            )

            gating = self._mods["operational_gating"].evaluate_operational_gating(
                pi_estimate=pi_est,
                finger_present=True,
                sqi_result=sqi_res,
            )

            pi_out: float | None = None
            if gating.allow_pi_display and math.isfinite(float(metrics.pi_percent)):
                pi_out = round(float(metrics.pi_percent), 2)

            spo2_out: float | None = None
            if gating.allow_spo2_pr_display and math.isfinite(float(metrics.ratio_of_ratios)):
                try:
                    spo2_val = self._mods["spo2_estimation"].monoquad_polynomial_spo2(
                        float(metrics.ratio_of_ratios)
                    )
                    if math.isfinite(spo2_val):
                        spo2_out = round(float(spo2_val), 1)
                except ValueError:
                    spo2_out = None

            return pi_out, spo2_out
        except Exception as exc:
            logger.debug("OximetryWindowEstimator failed on window: %s", exc)
            return None, None


__all__ = ["OximetryWindowEstimator"]
