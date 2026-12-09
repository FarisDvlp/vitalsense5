"""
Streaming Butterworth low-pass filter for MAX30102 RED/IR PPG.

Default starting configuration:
    Sampling rate : 200 Hz
    Cutoff        : 8 Hz
    Filter order  : 2

Use one StreamingPPGLowPass instance throughout an acquisition session.
The filter state is preserved between calls to process(), so do not create
a new instance for every serial packet or data batch.

This module performs noise-reduction LPF only. Its output still contains
both the pulsatile AC component and the slowly varying DC baseline.
Use ac_dc_extraction.py for the next AC/DC separation stage.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from numbers import Integral, Real
from typing import Optional

import numpy as np
from scipy.signal import butter, sosfilt, sosfilt_zi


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
class StreamingPPGLowPass:
    sample_rate_hz: float = 200.0
    cutoff_hz: float = 8.0
    order: int = 2

    def __post_init__(self) -> None:
        self.sample_rate_hz = _validate_positive_finite_float(
            self.sample_rate_hz, "sample_rate_hz"
        )
        self.cutoff_hz = _validate_positive_finite_float(
            self.cutoff_hz, "cutoff_hz"
        )
        if not 0.0 < self.cutoff_hz < self.sample_rate_hz / 2.0:
            raise ValueError(
                "cutoff_hz must be between 0 and Nyquist "
                f"({self.sample_rate_hz / 2:.2f} Hz)."
            )
        self.order = _validate_filter_order(self.order, "order")

        self._sos = butter(
            self.order,
            self.cutoff_hz,
            btype="lowpass",
            fs=self.sample_rate_hz,
            output="sos",
        )
        self._zi_ir: Optional[np.ndarray] = None
        self._zi_red: Optional[np.ndarray] = None

    def reset(self) -> None:
        """Reset filter states after finger removal or serial reconnection."""
        self._zi_ir = None
        self._zi_red = None

    def _filter_channel(
        self,
        samples: np.ndarray,
        zi: Optional[np.ndarray],
    ) -> tuple[np.ndarray, Optional[np.ndarray]]:
        x = np.asarray(samples, dtype=np.float64)

        if x.ndim != 1:
            raise ValueError("Each channel must be a one-dimensional array.")
        if not np.all(np.isfinite(x)):
            raise ValueError("Input samples contain NaN or infinite values.")
        if x.size == 0:
            return x.copy(), zi

        # Initialize to the first sample's steady-state value to reduce
        # startup transient while preserving the incoming DC level.
        if zi is None:
            zi = sosfilt_zi(self._sos) * x[0]

        y, zf = sosfilt(self._sos, x, zi=zi)
        return y, zf

    def process(
        self,
        ir_samples: np.ndarray,
        red_samples: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        """
        Filter a matching batch of IR and RED samples.

        Returns:
            ir_filtered, red_filtered
        """
        ir = np.asarray(ir_samples, dtype=np.float64)
        red = np.asarray(red_samples, dtype=np.float64)

        if ir.ndim != 1 or red.ndim != 1:
            raise ValueError("IR and RED inputs must be one-dimensional.")
        if ir.size != red.size:
            raise ValueError("IR and RED batches must have equal length.")
        if not np.all(np.isfinite(ir)) or not np.all(np.isfinite(red)):
            raise ValueError("Input samples contain NaN or infinite values.")

        ir_out, self._zi_ir = self._filter_channel(ir, self._zi_ir)
        red_out, self._zi_red = self._filter_channel(red, self._zi_red)
        return ir_out, red_out


def create_lpf(
    sample_rate_hz: float = 200.0,
    cutoff_hz: float = 8.0,
    order: int = 2,
) -> StreamingPPGLowPass:
    """Create a streaming Butterworth LPF for RED and IR channels."""
    return StreamingPPGLowPass(
        sample_rate_hz=sample_rate_hz,
        cutoff_hz=cutoff_hz,
        order=order,
    )
