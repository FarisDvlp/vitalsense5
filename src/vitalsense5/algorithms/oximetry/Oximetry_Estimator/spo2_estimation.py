"""
Experimental SpO2 estimator for streaming MAX30102 RED/IR PPG.

Upstream signal path:
    raw RED/IR
      -> StreamingPPGProcessingPipeline
         (Butterworth LPF 8 Hz + DC baseline LPF 0.3 Hz)
      -> StreamingSpO2Estimator
      -> R (ratio of ratios)
      -> provisional Maxim polynomial
      -> SpO2 (%)

Published calculation used as the provisional curve:
    R = (AC_RED / DC_RED) / (AC_IR / DC_IR)
    SpO2 = -45.06 * R**2 + 30.354 * R + 94.845

The polynomial and an R acceptance range of 0 < R < 1.2 are reported by:
Chen et al., "A comparative study of accuracy in major adaptive filters
for motion artifact removal in sleep apnea tests", Medical and Biological
Engineering and Computing, 62, 829-842 (2024),
doi: 10.1007/s11517-023-02979-9.

That study reports a MAX30102 with nominal 660 nm RED and 880 nm IR LEDs,
but acquired at 25 samples/s. The present project uses the same sensor
family/nominal wavelengths but a different sampling configuration (100 Hz),
signal processing chain, breakout/mechanical arrangement, and potentially
different LED settings. Therefore this is a provisional research curve,
NOT a calibration validated for this particular device or a medical reading.

AC amplitude and DC are obtained using the project's existing
calculate_window_ac_dc() helper. That helper currently defines AC as the
median per-cycle peak-to-trough amplitude and DC as the median baseline
over accepted cycles. This is the project's present operational definition;
it is not claimed to reproduce every detail of Chen et al.'s peak/valley
averaging procedure.

Keep one StreamingSpO2Estimator instance alive during acquisition.
The estimator uses a rolling window, resets on finger-off/gaps, and does
not clip invalid values into a plausible-looking percentage.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Optional

import numpy as np

from processing.ac_dc_extraction import calculate_window_ac_dc


UINT32_MASK = 0xFFFFFFFF
UINT32_HALF = 0x80000000

# Provisional coefficients reported for the Maxim customized polynomial
# in Chen et al. (2024), Equation (3).
MAXIM_POLYNOMIAL_C1 = -45.06
MAXIM_POLYNOMIAL_C2 = 30.354
MAXIM_POLYNOMIAL_C3 = 94.845

# Validated MonoQuad calibration curve (Cirebon + Garut, SQI Good + Marginal)
MONOQUAD_C2 = -16.580278405173434
MONOQUAD_C1 = 3.316055681034687
MONOQUAD_C0 = 99.28152007582953

DEFAULT_SPO2_CURVE_MODE = "monoquad"
SUPPORTED_SPO2_CURVE_MODES = ("monoquad", "maxim")

# R validity gate reported in the same study. This is a signal/algorithm
# screening range, not a universal physiological calibration range.
DEFAULT_R_MIN_EXCLUSIVE = 0.0
DEFAULT_R_MAX_EXCLUSIVE = 1.2


@dataclass(frozen=True)
class SpO2Estimate:
    timestamp_ms: int
    window_start_ms: int
    window_end_ms: int
    spo2_percent: float
    ratio_of_ratios: float
    red_ac_counts: float
    red_dc_counts: float
    ir_ac_counts: float
    ir_dc_counts: float
    red_ac_dc_ratio: float
    ir_ac_dc_ratio: float
    beats_used: int
    valid: bool
    reason: str = ""


def maxim_polynomial_spo2(ratio_of_ratios: float) -> float:
    """
    Convert R to a provisional SpO2 estimate using the published polynomial.

    Raises ValueError for non-finite or out-of-range R. No clipping is done.
    """
    r = float(ratio_of_ratios)
    if not np.isfinite(r):
        raise ValueError("Ratio of ratios is not finite.")
    if not (DEFAULT_R_MIN_EXCLUSIVE < r < DEFAULT_R_MAX_EXCLUSIVE):
        raise ValueError(
            f"R={r:.4f} is outside the study's accepted range "
            f"(0, {DEFAULT_R_MAX_EXCLUSIVE})."
        )

    spo2 = (
        MAXIM_POLYNOMIAL_C1 * r * r
        + MAXIM_POLYNOMIAL_C2 * r
        + MAXIM_POLYNOMIAL_C3
    )
    if not np.isfinite(spo2) or not (0.0 < spo2 <= 100.0):
        raise ValueError(
            f"Polynomial returned a non-physical output ({spo2!r}%)."
        )
    return float(spo2)


def monoquad_polynomial_spo2(ratio_of_ratios: float) -> float:
    """
    Convert R to SpO2 (%) using the validated MonoQuad polynomial clipped to [0, 100].
    """
    r = float(ratio_of_ratios)
    if not np.isfinite(r):
        raise ValueError("Ratio of ratios is not finite.")
    if not (DEFAULT_R_MIN_EXCLUSIVE < r < DEFAULT_R_MAX_EXCLUSIVE):
        raise ValueError(
            f"R={r:.4f} is outside the accepted range "
            f"(0, {DEFAULT_R_MAX_EXCLUSIVE})."
        )

    spo2 = MONOQUAD_C2 * r * r + MONOQUAD_C1 * r + MONOQUAD_C0
    if not np.isfinite(spo2):
        raise ValueError(
            f"MonoQuad polynomial returned a non-finite output ({spo2!r}%)."
        )
    return float(np.clip(spo2, 0.0, 100.0))


class StreamingSpO2Estimator:
    """
    Rolling-window SpO2 estimator using paired RED/IR AC/DC values.

    Defaults:
      - 10-second analysis window
      - first result after 10 seconds of continuous finger-present samples
      - update every 1 second
      - at least 3 valid pulse intervals
      - R accepted only within the study's 0 < R < 1.2 range

    Call update_processed_sample() once per ProcessedPPGSample produced by
    StreamingPPGProcessingPipeline.
    """

    def __init__(
        self,
        sample_rate_hz: float = 200.0,
        window_seconds: float = 10.0,
        update_interval_seconds: float = 1.0,
        warmup_seconds: float = 10.0,
        min_beats: int = 3,
        min_window_fill: float = 0.85,
        max_gap_ms: int = 30,
        min_hr_bpm: float = 40.0,
        max_hr_bpm: float = 180.0,
        prominence_fraction: float = 0.10,
        r_min_exclusive: float = DEFAULT_R_MIN_EXCLUSIVE,
        r_max_exclusive: float = DEFAULT_R_MAX_EXCLUSIVE,
        curve_mode: str = DEFAULT_SPO2_CURVE_MODE,
    ) -> None:
        if sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be greater than 0.")
        if window_seconds <= 0 or update_interval_seconds <= 0:
            raise ValueError("Window and update interval must be positive.")
        if warmup_seconds < window_seconds:
            raise ValueError("warmup_seconds must be >= window_seconds.")
        if min_beats < 1:
            raise ValueError("min_beats must be at least 1.")
        if not 0 < min_window_fill <= 1:
            raise ValueError("min_window_fill must be in (0, 1].")
        if max_gap_ms <= 0:
            raise ValueError("max_gap_ms must be positive.")
        if not 0 < min_hr_bpm < max_hr_bpm:
            raise ValueError("Require 0 < min_hr_bpm < max_hr_bpm.")
        if not r_min_exclusive < r_max_exclusive:
            raise ValueError("R minimum must be below R maximum.")
        if curve_mode not in SUPPORTED_SPO2_CURVE_MODES:
            raise ValueError(
                f"curve_mode must be one of {SUPPORTED_SPO2_CURVE_MODES}, got {curve_mode!r}."
            )

        self.sample_rate_hz = float(sample_rate_hz)
        self.window_seconds = float(window_seconds)
        self.update_interval_seconds = float(update_interval_seconds)
        self.warmup_seconds = float(warmup_seconds)
        self.min_beats = int(min_beats)
        self.min_window_fill = float(min_window_fill)
        self.max_gap_ms = int(max_gap_ms)
        self.max_seq_gap = max(1, int(round(self.max_gap_ms * self.sample_rate_hz / 1000.0)))
        self.min_hr_bpm = float(min_hr_bpm)
        self.max_hr_bpm = float(max_hr_bpm)
        self.prominence_fraction = float(prominence_fraction)
        self.r_min_exclusive = float(r_min_exclusive)
        self.r_max_exclusive = float(r_max_exclusive)
        self.curve_mode = str(curve_mode)

        # timestamp, IR AC, IR DC, RED AC, RED DC
        self._buffer: Deque[tuple[int, float, float, float, float]] = deque()
        self._last_raw_timestamp: Optional[int] = None
        self._unwrapped_timestamp: Optional[int] = None
        self._first_timestamp: Optional[int] = None
        self._last_estimate_timestamp: Optional[int] = None
        self._last_seq: Optional[int] = None
        self._status = "Waiting for finger-present PPG samples."

    @property
    def status_text(self) -> str:
        if self._first_timestamp is None or self._unwrapped_timestamp is None:
            return self._status

        elapsed = max(0, self._unwrapped_timestamp - self._first_timestamp) / 1000.0
        if elapsed < self.warmup_seconds:
            return f"SpO2 warming up: {self.warmup_seconds - elapsed:.1f} s remaining."

        return (
            f"SpO2 window ready: {self.window_seconds:.0f} s rolling window; "
            f"{len(self._buffer)} samples buffered."
        )

    def reset(self, reason: str = "SpO2 estimator reset.") -> None:
        self._buffer.clear()
        self._last_raw_timestamp = None
        self._unwrapped_timestamp = None
        self._first_timestamp = None
        self._last_estimate_timestamp = None
        self._last_seq = None
        self._status = reason

    def _unwrap_timestamp(self, raw_timestamp_ms: int) -> tuple[int, bool]:
        raw = int(raw_timestamp_ms) & UINT32_MASK
        if self._last_raw_timestamp is None or self._unwrapped_timestamp is None:
            return raw, False

        delta = (raw - self._last_raw_timestamp) & UINT32_MASK
        if delta >= UINT32_HALF:
            return raw, True

        return self._unwrapped_timestamp + delta, False

    def update(
        self,
        timestamp_ms: int,
        ir_ac: float,
        ir_dc: float,
        red_ac: float,
        red_dc: float,
        finger_present: bool = True,
        seq: Optional[int] = None,
    ) -> Optional[SpO2Estimate]:
        if not finger_present:
            self.reset("Finger not detected. SpO2 estimate paused.")
            return None

        values = np.asarray([ir_ac, ir_dc, red_ac, red_dc], dtype=np.float64)
        if not np.all(np.isfinite(values)):
            self.reset("Non-finite AC/DC sample. Waiting for a clean SpO2 window.")
            return None

        raw_timestamp = int(timestamp_ms) & UINT32_MASK
        unwrapped, timestamp_reset = self._unwrap_timestamp(raw_timestamp)

        if timestamp_reset:
            self.reset("Device timestamp reset. SpO2 window restarted.")
            unwrapped = raw_timestamp

        if self._unwrapped_timestamp is not None:
            delta_ms = unwrapped - self._unwrapped_timestamp
            if delta_ms > self.max_gap_ms:
                self.reset("Timestamp gap detected. SpO2 window restarted.")
                unwrapped = raw_timestamp

        seq_norm = (int(seq) & UINT32_MASK) if seq is not None else None
        if seq_norm is not None and self._last_seq is not None:
            seq_delta = (seq_norm - self._last_seq) & UINT32_MASK
            if seq_delta == 0 or seq_delta >= UINT32_HALF or seq_delta > self.max_seq_gap:
                self.reset("Sequence gap/reset detected. SpO2 window restarted.")
                unwrapped = raw_timestamp

        self._last_raw_timestamp = raw_timestamp
        self._unwrapped_timestamp = unwrapped
        self._last_seq = seq_norm

        if self._first_timestamp is None:
            self._first_timestamp = unwrapped

        self._buffer.append(
            (unwrapped, float(ir_ac), float(ir_dc), float(red_ac), float(red_dc))
        )

        cutoff_ms = unwrapped - int(round(self.window_seconds * 1000.0))
        while self._buffer and self._buffer[0][0] < cutoff_ms:
            self._buffer.popleft()

        elapsed_ms = unwrapped - self._first_timestamp
        if elapsed_ms < int(round(self.warmup_seconds * 1000.0)):
            return None

        interval_ms = int(round(self.update_interval_seconds * 1000.0))
        if (
            self._last_estimate_timestamp is not None
            and unwrapped - self._last_estimate_timestamp < interval_ms
        ):
            return None

        self._last_estimate_timestamp = unwrapped
        rows = list(self._buffer)
        expected_samples = int(round(self.sample_rate_hz * self.window_seconds))
        minimum_samples = int(np.ceil(expected_samples * self.min_window_fill))
        window_start = rows[0][0] if rows else unwrapped

        if len(rows) < minimum_samples:
            return self._invalid_result(
                unwrapped,
                window_start,
                "Insufficient samples in the SpO2 analysis window.",
            )

        data = np.asarray(rows, dtype=np.float64)
        metrics = calculate_window_ac_dc(
            ir_ac=data[:, 1],
            ir_dc=data[:, 2],
            red_ac=data[:, 3],
            red_dc=data[:, 4],
            sample_rate_hz=self.sample_rate_hz,
            min_hr_bpm=self.min_hr_bpm,
            max_hr_bpm=self.max_hr_bpm,
            min_beats=self.min_beats,
            prominence_fraction=self.prominence_fraction,
        )

        if not metrics.valid:
            return self._invalid_result(
                unwrapped,
                window_start,
                metrics.reason or "AC/DC extraction was not valid.",
                beats_used=metrics.beats_used,
            )

        r_value = float(metrics.ratio_of_ratios)
        if not np.isfinite(r_value):
            return self._invalid_result(
                unwrapped, window_start, "Ratio of ratios is not finite.",
                metrics=metrics,
            )

        if not (self.r_min_exclusive < r_value < self.r_max_exclusive):
            return self._invalid_result(
                unwrapped,
                window_start,
                (
                    f"R={r_value:.4f} is outside the configured acceptance range "
                    f"({self.r_min_exclusive}, {self.r_max_exclusive})."
                ),
                metrics=metrics,
            )

        if self.curve_mode == "monoquad":
            spo2 = monoquad_polynomial_spo2(r_value)
        else:
            spo2 = (
                MAXIM_POLYNOMIAL_C1 * r_value * r_value
                + MAXIM_POLYNOMIAL_C2 * r_value
                + MAXIM_POLYNOMIAL_C3
            )
            if not np.isfinite(spo2) or not (0.0 < spo2 <= 100.0):
                return self._invalid_result(
                    unwrapped,
                    window_start,
                    f"Calibration polynomial returned invalid output ({spo2!r}%).",
                    metrics=metrics,
                )

        return SpO2Estimate(
            timestamp_ms=unwrapped,
            window_start_ms=window_start,
            window_end_ms=unwrapped,
            spo2_percent=float(spo2),
            ratio_of_ratios=r_value,
            red_ac_counts=float(metrics.red_ac_counts),
            red_dc_counts=float(metrics.red_dc_counts),
            ir_ac_counts=float(metrics.ir_ac_counts),
            ir_dc_counts=float(metrics.ir_dc_counts),
            red_ac_dc_ratio=float(metrics.red_ac_dc_ratio),
            ir_ac_dc_ratio=float(metrics.ir_ac_dc_ratio),
            beats_used=int(metrics.beats_used),
            valid=True,
            reason="",
        )

    def _invalid_result(
        self,
        timestamp_ms: int,
        window_start_ms: int,
        reason: str,
        beats_used: int = 0,
        metrics: object | None = None,
    ) -> SpO2Estimate:
        nan = float("nan")
        return SpO2Estimate(
            timestamp_ms=timestamp_ms,
            window_start_ms=window_start_ms,
            window_end_ms=timestamp_ms,
            spo2_percent=nan,
            ratio_of_ratios=(
                float(getattr(metrics, "ratio_of_ratios", nan))
                if metrics is not None else nan
            ),
            red_ac_counts=(
                float(getattr(metrics, "red_ac_counts", nan))
                if metrics is not None else nan
            ),
            red_dc_counts=(
                float(getattr(metrics, "red_dc_counts", nan))
                if metrics is not None else nan
            ),
            ir_ac_counts=(
                float(getattr(metrics, "ir_ac_counts", nan))
                if metrics is not None else nan
            ),
            ir_dc_counts=(
                float(getattr(metrics, "ir_dc_counts", nan))
                if metrics is not None else nan
            ),
            red_ac_dc_ratio=(
                float(getattr(metrics, "red_ac_dc_ratio", nan))
                if metrics is not None else nan
            ),
            ir_ac_dc_ratio=(
                float(getattr(metrics, "ir_ac_dc_ratio", nan))
                if metrics is not None else nan
            ),
            beats_used=int(getattr(metrics, "beats_used", beats_used)),
            valid=False,
            reason=reason,
        )

    def update_processed_sample(
        self, sample: object, finger_present: bool = True
    ) -> Optional[SpO2Estimate]:
        required = ("timestamp_ms", "ir_ac", "ir_dc", "red_ac", "red_dc")
        missing = [name for name in required if not hasattr(sample, name)]
        if missing:
            raise TypeError(
                "Processed sample is missing required attributes: "
                + ", ".join(missing)
            )

        is_finger_present = finger_present and bool(getattr(sample, "valid", True))
        if is_finger_present and bool(getattr(sample, "reset_occurred", False)):
            self.reset("Segment reset detected. SpO2 window restarted.")

        return self.update(
            timestamp_ms=int(sample.timestamp_ms),
            ir_ac=float(sample.ir_ac),
            ir_dc=float(sample.ir_dc),
            red_ac=float(sample.red_ac),
            red_dc=float(sample.red_dc),
            finger_present=is_finger_present,
            seq=getattr(sample, "seq", None),
        )
