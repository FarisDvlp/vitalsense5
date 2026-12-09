"""
Operational PI_raw Gating (Opsi 2 / G2) and 5-Zone Classification Module.

Separates operational validity/gating decisions from raw DSP/PI estimation and
SpO2/PR estimators so raw PI values remain auditable even when SpO2/PR outputs
are held due to low perfusion, low signal quality, or motion artifacts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

from processing.pi_estimation import PIEstimate
from processing.sqi_window import WindowSQIResult


PI_HARD_REJECT_MAX = 0.20
PI_G2_MIN_PERCENT = 0.30
PI_LOW_PERFUSION_MAX = 0.50
PI_OPERATIONAL_MAX = 5.00
G2_MIN_BEATS = 3

Z5_MAX_SPIKE_RATIO = 2.5
Z5_MAX_DC_DRIFT_PCT = 8.0
Z5_MAX_AMP_CV_IR = 0.35
Z5_MAX_IBI_CV = 0.25
Z5_MIN_TEMPLATE_CORR_IR = 0.70


@dataclass(frozen=True)
class GatingDecision:
    """Decision output of Operational Gating G2 for one 10-s analysis window."""

    g2_passed: bool
    zone: str
    zone_label: str
    allow_pi_display: bool
    allow_spo2_pr_display: bool
    low_perfusion_flag: bool
    artifact_warning_flag: bool
    status_message: str
    reasons: List[str]


def classify_pi_zone(pi_percent: float) -> Tuple[str, str]:
    """Classify `PI_raw` (%) into five mutually exclusive operational zones."""
    if not np.isfinite(pi_percent) or pi_percent < 0.0:
        return "INVALID", "Invalid PI"
    if pi_percent < PI_HARD_REJECT_MAX:
        return "Z1", "Hard Reject"
    if pi_percent < PI_G2_MIN_PERCENT:
        return "Z2", "Very Low Perfusion"
    if pi_percent < PI_LOW_PERFUSION_MAX:
        return "Z3", "Low Perfusion (Conditional)"
    if pi_percent <= PI_OPERATIONAL_MAX:
        return "Z4", "Operational Valid Range"
    return "Z5", "High PI — Artifact Check"


def _check_z5_waveform_stability(sqi_result: WindowSQIResult) -> List[str]:
    """Check waveform stability features required before accepting Z5 (PI > 5.00%)."""
    z5_failures: List[str] = []
    if not np.isfinite(sqi_result.ac_spike_ratio_ir) or sqi_result.ac_spike_ratio_ir > Z5_MAX_SPIKE_RATIO:
        z5_failures.append("z5_high_spike_ratio")
    if not np.isfinite(sqi_result.dc_drift_ir_pct) or sqi_result.dc_drift_ir_pct > Z5_MAX_DC_DRIFT_PCT:
        z5_failures.append("z5_high_dc_drift")
    if not np.isfinite(sqi_result.amp_cv_ir) or sqi_result.amp_cv_ir > Z5_MAX_AMP_CV_IR:
        z5_failures.append("z5_high_amp_cv")
    if not np.isfinite(sqi_result.ibi_cv) or sqi_result.ibi_cv > Z5_MAX_IBI_CV:
        z5_failures.append("z5_high_ibi_cv")
    if not np.isfinite(sqi_result.template_corr_ir) or sqi_result.template_corr_ir < Z5_MIN_TEMPLATE_CORR_IR:
        z5_failures.append("z5_low_template_corr")
    return z5_failures


def evaluate_operational_gating(
    pi_estimate: PIEstimate,
    finger_present: bool,
    sqi_result: Optional[WindowSQIResult],
) -> GatingDecision:
    """
    Evaluate VitalSense 5 Operational Gating G2 without modifying raw PI estimates.

    Base rule:
        finger_present == True
        AND pi_estimate.valid == True
        AND pi_percent >= 0.30%
        AND beats_used >= 3
        AND sqi_result is not None
        AND sqi_result.sqi_class != "Poor"
    """
    pi_valid_finite = bool(pi_estimate.valid and np.isfinite(pi_estimate.pi_percent))
    allow_pi_display = bool(finger_present and pi_valid_finite)

    pi_val = float(pi_estimate.pi_percent) if pi_valid_finite else float("nan")
    zone, zone_label = classify_pi_zone(pi_val)

    reasons: List[str] = []
    if not finger_present:
        reasons.append("finger_not_present")
    if not pi_valid_finite:
        reasons.append("pi_estimate_invalid")
    elif pi_val < PI_G2_MIN_PERCENT:
        reasons.append("pi_below_g2_threshold")

    if int(pi_estimate.beats_used) < G2_MIN_BEATS:
        reasons.append("insufficient_beats")

    if sqi_result is None:
        reasons.append("sqi_unavailable")
    elif sqi_result.sqi_class == "Poor":
        reasons.append("sqi_poor")

    base_g2_passed = len(reasons) == 0

    if zone == "Z5":
        if sqi_result is None:
            return GatingDecision(
                g2_passed=False,
                zone=zone,
                zone_label=zone_label,
                allow_pi_display=allow_pi_display,
                allow_spo2_pr_display=False,
                low_perfusion_flag=False,
                artifact_warning_flag=True,
                status_message="High PI — Motion Artifact Detected (Output Held)",
                reasons=reasons,
            )

        z5_failures = _check_z5_waveform_stability(sqi_result)
        all_reasons = reasons + [r for r in z5_failures if r not in reasons]
        if base_g2_passed and not z5_failures:
            return GatingDecision(
                g2_passed=True,
                zone=zone,
                zone_label=zone_label,
                allow_pi_display=allow_pi_display,
                allow_spo2_pr_display=True,
                low_perfusion_flag=False,
                artifact_warning_flag=False,
                status_message="High PI — Waveform Verified",
                reasons=[],
            )
        return GatingDecision(
            g2_passed=False,
            zone=zone,
            zone_label=zone_label,
            allow_pi_display=allow_pi_display,
            allow_spo2_pr_display=False,
            low_perfusion_flag=False,
            artifact_warning_flag=True,
            status_message="High PI — Motion Artifact Detected (Output Held)",
            reasons=all_reasons,
        )

    if base_g2_passed and zone == "Z3":
        return GatingDecision(
            g2_passed=True,
            zone=zone,
            zone_label=zone_label,
            allow_pi_display=allow_pi_display,
            allow_spo2_pr_display=True,
            low_perfusion_flag=True,
            artifact_warning_flag=False,
            status_message="Low Perfusion — Conditional Pass",
            reasons=[],
        )

    if base_g2_passed and zone == "Z4":
        return GatingDecision(
            g2_passed=True,
            zone=zone,
            zone_label=zone_label,
            allow_pi_display=allow_pi_display,
            allow_spo2_pr_display=True,
            low_perfusion_flag=False,
            artifact_warning_flag=False,
            status_message="Operational Valid Range",
            reasons=[],
        )

    low_perf_flag = zone in ("Z1", "Z2", "Z3")
    return GatingDecision(
        g2_passed=False,
        zone=zone,
        zone_label=zone_label,
        allow_pi_display=allow_pi_display,
        allow_spo2_pr_display=False,
        low_perfusion_flag=low_perf_flag,
        artifact_warning_flag=False,
        status_message=f"Gating G2 Held ({zone_label})",
        reasons=reasons,
    )
