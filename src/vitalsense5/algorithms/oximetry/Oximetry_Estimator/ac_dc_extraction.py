"""
AC/DC extraction for RED and IR PPG after the primary noise-reduction LPF.

Signal path:
    raw PPG -> StreamingPPGLowPass (e.g. 8 Hz) -> StreamingACDCExtractor

This module:
- estimates the slowly varying DC baseline using a low-pass filter
- obtains the pulsatile AC waveform by subtraction: AC = filtered PPG - DC
- optionally calculates robust per-beat peak-to-trough AC amplitudes and
  corresponding DC levels over a window.

Important:
- Feed only contiguous finger-present samples.
- When finger_status becomes 0, call process(..., finger_present=False)
  or reset() and do not include finger-off samples in parameter estimation.
- Keep one extractor instance alive throughout a recording. Do not recreate
  it for each serial batch.
- The default 0.3 Hz baseline cutoff is an initial engineering choice and
  must be validated against the signal and methodology.
- This module does not calculate SpO2 because the R-to-SpO2 calibration curve
  has not yet been selected/validated.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from numbers import Integral, Real
from typing import Optional

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi, find_peaks

# Empirical float64 IIR (8 Hz LPF + 0.3 Hz DC LPF) rounding residual on an
# ideal constant 18-bit MAX30102 ADC signal (0..262143 counts) is ~1.5e-12 * DC
# (up to ~3e-7 counts at full scale). Scaling the flatline guard by
# 1e-8 * max(median(|DC|), 1.0) gives ~1e4x margin above numerical noise while
# staying ~380x below 1 ADC LSB (1.0 count) even at 18-bit full scale.
_FLATLINE_NOISE_FLOOR_REL = 1e-8


def _validate_positive_finite_float(value: object, name: str) -> float:
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, Real):
        raise ValueError(
            f"{name} must be a finite real number, not {type(value).__name__}."
        )
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite (not NaN or Inf).")
    if result <= 0.0:
        raise ValueError(f"{name} must be greater than 0.")
    return result


def _validate_filter_order(value: object, name: str = "order") -> int:
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, Integral):
        raise ValueError(
            f"{name} must be an integer >= 1, not {type(value).__name__}."
        )
    result = int(value)
    if result < 1:
        raise ValueError(f"{name} must be at least 1.")
    return result


@dataclass
class ACDCResult:
    ir_ac: np.ndarray
    ir_dc: np.ndarray
    red_ac: np.ndarray
    red_dc: np.ndarray
    valid: bool
    reason: str = ""


@dataclass
class ACDCWindowMetrics:
    ir_ac_counts: float
    ir_dc_counts: float
    red_ac_counts: float
    red_dc_counts: float
    ir_ac_dc_ratio: float
    red_ac_dc_ratio: float
    pi_percent: float
    ratio_of_ratios: float
    beats_used: int
    valid: bool
    reason: str = ""


class StreamingACDCExtractor:
    """
    Stateful baseline/DC estimator for streaming filtered PPG.

    Inputs are RED/IR signals already passed through the primary LPF
    (for example, Butterworth 8 Hz, order 2).
    """

    def __init__(
        self,
        sample_rate_hz: float = 200.0,
        dc_cutoff_hz: float = 0.3,
        order: int = 2,
    ) -> None:
        self.sample_rate_hz = _validate_positive_finite_float(
            sample_rate_hz, "sample_rate_hz"
        )
        self.dc_cutoff_hz = _validate_positive_finite_float(
            dc_cutoff_hz, "dc_cutoff_hz"
        )
        if not 0.0 < self.dc_cutoff_hz < self.sample_rate_hz / 2.0:
            raise ValueError("dc_cutoff_hz must be between 0 and Nyquist.")
        self.order = _validate_filter_order(order, "order")

        self._sos = butter(
            self.order,
            self.dc_cutoff_hz,
            btype="lowpass",
            fs=self.sample_rate_hz,
            output="sos",
        )
        self._zi_ir: Optional[np.ndarray] = None
        self._zi_red: Optional[np.ndarray] = None

    def reset(self) -> None:
        """Reset baseline-filter states after finger removal/reconnection."""
        self._zi_ir = None
        self._zi_red = None

    def _estimate_dc(
        self, samples: np.ndarray, zi: Optional[np.ndarray]
    ) -> tuple[np.ndarray, Optional[np.ndarray]]:
        x = np.asarray(samples, dtype=np.float64)

        if x.ndim != 1:
            raise ValueError("Each channel must be a one-dimensional array.")
        if not np.all(np.isfinite(x)):
            raise ValueError("Input contains NaN or infinite values.")
        if x.size == 0:
            return x.copy(), zi

        # Initialize to the first sample's steady-state value to avoid
        # a large zero-initialization transient.
        if zi is None:
            zi = sosfilt_zi(self._sos) * x[0]

        dc, zf = sosfilt(self._sos, x, zi=zi)
        return dc, zf

    def process(
        self,
        ir_filtered: np.ndarray,
        red_filtered: np.ndarray,
        finger_present: bool = True,
    ) -> ACDCResult:
        """
        Split already-low-pass-filtered IR/RED into AC and DC arrays.

        Both arrays must represent matching timestamps and have equal length.
        """
        ir = np.asarray(ir_filtered, dtype=np.float64)
        red = np.asarray(red_filtered, dtype=np.float64)

        if ir.ndim != 1 or red.ndim != 1:
            raise ValueError("IR and RED inputs must be one-dimensional.")
        if ir.size != red.size:
            raise ValueError("IR and RED arrays must have equal length.")

        if not finger_present:
            self.reset()
            invalid = np.full(ir.size, np.nan, dtype=np.float64)
            return ACDCResult(
                ir_ac=invalid.copy(),
                ir_dc=invalid.copy(),
                red_ac=invalid.copy(),
                red_dc=invalid.copy(),
                valid=False,
                reason="Finger not detected; AC/DC output suppressed.",
            )

        if not np.all(np.isfinite(ir)) or not np.all(np.isfinite(red)):
            raise ValueError("Input contains NaN or infinite values.")

        ir_dc, self._zi_ir = self._estimate_dc(ir, self._zi_ir)
        red_dc, self._zi_red = self._estimate_dc(red, self._zi_red)

        ir_ac = ir - ir_dc
        red_ac = red - red_dc

        return ACDCResult(
            ir_ac=ir_ac,
            ir_dc=ir_dc,
            red_ac=red_ac,
            red_dc=red_dc,
            valid=True,
            reason="",
        )


def calculate_window_ac_dc(
    ir_ac: np.ndarray,
    ir_dc: np.ndarray,
    red_ac: np.ndarray,
    red_dc: np.ndarray,
    sample_rate_hz: float = 200.0,
    min_hr_bpm: float = 40.0,
    max_hr_bpm: float = 180.0,
    min_beats: int = 3,
    prominence_fraction: float = 0.10,
) -> ACDCWindowMetrics:
    """
    Estimate representative AC and DC over one contiguous analysis window.

    AC is estimated as median per-beat peak-to-trough amplitude. Candidate
    systolic peaks are detected on IR_AC; each beat interval is then used
    to calculate peak-to-trough amplitudes in both IR_AC and RED_AC.
    DC is the median baseline over accepted beat intervals.

    Note on polarity and peak orientation:
    - Peak-to-trough amplitude (max - min over a beat interval) is invariant
      to signal polarity.
    - However, ``find_peaks(ir_ac_arr, ...)`` detects positive peaks only, so
      the detected peak locations depend on signal orientation (inverting the
      waveform shifts detected peaks to the original troughs).

    This is an initial algorithm for evaluation, not a validated clinical
    SpO2/PI algorithm. Check beat detection and waveform morphology first.
    """
    arrays = [
        np.asarray(ir_ac, dtype=np.float64),
        np.asarray(ir_dc, dtype=np.float64),
        np.asarray(red_ac, dtype=np.float64),
        np.asarray(red_dc, dtype=np.float64),
    ]
    if any(a.ndim != 1 for a in arrays):
        raise ValueError("All inputs must be one-dimensional arrays.")
    lengths = {a.size for a in arrays}
    if len(lengths) != 1:
        raise ValueError("All AC/DC arrays must have equal length.")
    if not np.all([np.all(np.isfinite(a)) for a in arrays]):
        raise ValueError("Input contains NaN or infinite values.")
    sample_rate_hz = _validate_positive_finite_float(sample_rate_hz, "sample_rate_hz")
    min_hr_bpm = _validate_positive_finite_float(min_hr_bpm, "min_hr_bpm")
    max_hr_bpm = _validate_positive_finite_float(max_hr_bpm, "max_hr_bpm")
    if not (min_hr_bpm < max_hr_bpm):
        raise ValueError("Require 0 < min_hr_bpm < max_hr_bpm.")
    min_beats = _validate_filter_order(min_beats, "min_beats")
    prominence_fraction = _validate_positive_finite_float(
        prominence_fraction, "prominence_fraction"
    )

    ir_ac_arr, ir_dc_arr, red_ac_arr, red_dc_arr = arrays
    empty = np.nan

    if ir_ac_arr.size < int(sample_rate_hz * 3):
        return ACDCWindowMetrics(
            empty, empty, empty, empty, empty, empty, empty, empty, 0,
            False, "At least 3 seconds of contiguous finger-present data is required."
        )

    ir_dc_scale = max(float(np.median(np.abs(ir_dc_arr))), 1.0)
    red_dc_scale = max(float(np.median(np.abs(red_dc_arr))), 1.0)
    ir_flatline_floor = _FLATLINE_NOISE_FLOOR_REL * ir_dc_scale
    red_flatline_floor = _FLATLINE_NOISE_FLOOR_REL * red_dc_scale

    # Adaptive prominence threshold. This suppresses tiny local peaks while
    # leaving threshold tuning possible for different subjects/sensor contact.
    span = float(np.percentile(ir_ac_arr, 95) - np.percentile(ir_ac_arr, 5))
    if span <= ir_flatline_floor:
        return ACDCWindowMetrics(
            empty, empty, empty, empty, empty, empty, empty, empty, 0,
            False, "IR AC signal is flatline (within numerical noise floor)."
        )

    prominence = max(span * prominence_fraction, np.finfo(float).eps)
    min_period = sample_rate_hz * 60.0 / max_hr_bpm
    max_period = sample_rate_hz * 60.0 / min_hr_bpm
    # Ceil ensures integer find_peaks() distance never permits intervals
    # shorter than min_period (e.g. 67 vs 66.67 samples at 200 Hz / 180 bpm).
    min_distance = max(1, math.ceil(min_period))

    # Positive-peak detection depends on signal orientation even though
    # peak-to-trough amplitude (max - min) is polarity-invariant.
    peaks, _ = find_peaks(
        ir_ac_arr,
        distance=min_distance,
        prominence=prominence,
    )

    ir_amps: list[float] = []
    red_amps: list[float] = []
    ir_dcs: list[float] = []
    red_dcs: list[float] = []

    for previous_peak, current_peak in zip(peaks[:-1], peaks[1:]):
        period = current_peak - previous_peak
        if period < min_period or period > max_period:
            continue

        # One full cycle between consecutive IR systolic peaks.
        ir_cycle = ir_ac_arr[previous_peak:current_peak + 1]
        red_cycle = red_ac_arr[previous_peak:current_peak + 1]

        ir_amp = float(np.max(ir_cycle) - np.min(ir_cycle))
        red_amp = float(np.max(red_cycle) - np.min(red_cycle))
        if ir_amp <= ir_flatline_floor or red_amp <= red_flatline_floor:
            continue

        ir_amps.append(ir_amp)
        red_amps.append(red_amp)
        ir_dcs.append(float(np.median(ir_dc_arr[previous_peak:current_peak + 1])))
        red_dcs.append(float(np.median(red_dc_arr[previous_peak:current_peak + 1])))

    beats_used = len(ir_amps)
    if beats_used < min_beats:
        return ACDCWindowMetrics(
            empty, empty, empty, empty, empty, empty, empty, empty, beats_used,
            False,
            f"Only {beats_used} valid beat intervals found; at least {min_beats} required."
        )

    ir_ac_value = float(np.median(ir_amps))
    red_ac_value = float(np.median(red_amps))
    ir_dc_value = float(np.median(ir_dcs))
    red_dc_value = float(np.median(red_dcs))

    if min(ir_dc_value, red_dc_value) <= 0:
        return ACDCWindowMetrics(
            ir_ac_value, ir_dc_value, red_ac_value, red_dc_value,
            empty, empty, empty, empty, beats_used, False,
            "DC baseline must be positive for AC/DC ratios."
        )

    ir_ratio = ir_ac_value / ir_dc_value
    red_ratio = red_ac_value / red_dc_value
    pi = ir_ratio * 100.0
    ratio_of_ratios = red_ratio / ir_ratio if ir_ratio > 0 else empty

    return ACDCWindowMetrics(
        ir_ac_counts=ir_ac_value,
        ir_dc_counts=ir_dc_value,
        red_ac_counts=red_ac_value,
        red_dc_counts=red_dc_value,
        ir_ac_dc_ratio=ir_ratio,
        red_ac_dc_ratio=red_ratio,
        pi_percent=pi,
        ratio_of_ratios=ratio_of_ratios,
        beats_used=beats_used,
        valid=True,
        reason="",
    )
