"""
Window-level PPG Signal Quality Index (SQI) and Pulse Rate (PR) module.

Adapted as a self-contained backend module inside
`laptop_app_dual_ppg_ecg/processing/` from the validated 10-second SQI ruleset
(30 fixed a-priori physical thresholds, zero reference SpO2/PR/PI leakage).

Key outputs in WindowSQIResult:
- `sqi_class`: Normalized 3-tier classification ("Good", "Marginal", "Poor")
- `sqi_score`: Continuous 0-100 composite score from 6 PI-independent waveform
  features (SNR IR/RED, IR-RED coherence, template correlation, IBI CV,
  amplitude CV, and DC baseline drift)
- `pr_bpm`: Pulse Rate (bpm) estimated from `60.0 / median(IBI)` over valid
  beat intervals, or None if no valid beat interval is detected
- Stability diagnostics for Z5 high-PI artifact verification
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy.signal import find_peaks, welch


# Fixed a-priori technical SQI thresholds (never tuned on SpO2/PR error or R^2).
SQI_THRESHOLDS: Dict[str, float] = {
    # Hard failure -> Poor
    "min_fill_ratio": 0.85,
    "poor_min_beats": 5,
    "poor_min_pi_ir": 0.20,          # % (standard low-perfusion floor)
    "poor_min_pi_red": 0.08,         # %
    "poor_min_ir_ac": 20.0,          # ADC counts
    "poor_min_dc": 1000.0,           # ADC counts
    "poor_min_snr_ir_db": 0.0,       # dB (cardiac signal power >= noise power)
    "poor_min_snr_red_db": -2.0,     # dB (RED naturally has lower AC than IR)
    "poor_min_ir_red_corr": 0.70,    # dual-wavelength arterial coherence
    "poor_min_tmpl_ir": 0.70,        # Orphanidou et al. (2015) morphology floor
    "poor_min_tmpl_red": 0.65,
    "poor_max_ibi_cv": 0.25,         # beat-to-beat interval CV
    "poor_max_amp_cv_ir": 0.35,      # inter-beat amplitude CV
    "poor_max_amp_cv_red": 0.40,
    "poor_max_dc_drift_pct": 8.0,    # % baseline wander within 10 s window
    "poor_max_spike_ratio": 2.5,     # max beat amp / median beat amp
    # High quality -> Good (must pass ALL in addition to not being Poor)
    "good_min_beats": 6,
    "good_min_pi_ir": 0.50,          # %
    "good_max_pi_ir": 25.0,          # % (extreme PI usually indicates motion)
    "good_min_pi_red": 0.15,         # %
    "good_min_snr_ir_db": 3.0,       # dB
    "good_min_snr_red_db": 1.5,      # dB
    "good_min_ir_red_corr": 0.85,
    "good_min_tmpl_ir": 0.85,
    "good_min_tmpl_red": 0.80,
    "good_max_ibi_cv": 0.15,
    "good_max_amp_cv_ir": 0.20,
    "good_max_amp_cv_red": 0.25,
    "good_max_dc_drift_pct": 3.0,
    "good_max_spike_ratio": 1.8,
}

MAX_ADC_18BIT = (1 << 18) - 1  # 262143


@dataclass(frozen=True)
class SQIProfileConfig:
    """Explicit configuration profile for window-level PPG SQI evaluation."""

    name: str
    window_seconds: float
    thresholds: Dict[str, float]
    snr_pr_band: Tuple[float, float] = (0.65, 3.0)
    snr_analysis_band: Tuple[float, float] = (0.3, 8.0)


def make_spo2_pi_c3_sqi_config() -> SQIProfileConfig:
    """
    Create the Stage 6/7 C3 SQI profile specifically for the 5-s SpO2 & PI branch.

    Preserves all C0 defaults unchanged; adjusts only:
    - window_seconds = 5.0
    - poor_min_beats = 3, good_min_beats = 4 (Good >= 4, Marginal == 3, Poor < 3)
    - spectral SNR noise band shifted from 0.3-8.0 Hz to 0.7-8.0 Hz (pr_band 0.70-3.0 Hz)
    - relaxed inter-beat amplitude CV bounds (poor 0.45/0.50, good 0.25/0.30)
    Strict safety limits (ir_red_corr >= 0.70, fill_ratio >= 0.85, dc_drift <= 8.0%,
    motion_spike <= 2.5x, adc_clipping) remain identical to C0.
    """
    thresholds = dict(SQI_THRESHOLDS)
    thresholds.update(
        {
            "poor_min_beats": 3,
            "good_min_beats": 4,
            "poor_max_amp_cv_ir": 0.45,
            "poor_max_amp_cv_red": 0.50,
            "good_max_amp_cv_ir": 0.25,
            "good_max_amp_cv_red": 0.30,
        }
    )
    return SQIProfileConfig(
        name="C3_SPO2_PI_5S_FLAT_TOUCH",
        window_seconds=5.0,
        thresholds=thresholds,
        snr_pr_band=(0.70, 3.0),
        snr_analysis_band=(0.7, 8.0),
    )


SPO2_PI_FLAT_TOUCH_SQI_CONFIG: SQIProfileConfig = make_spo2_pi_c3_sqi_config()


def longest_constant_run(arr: np.ndarray) -> int:
    """Return length of the longest run of identical consecutive values."""
    if arr.size == 0:
        return 0
    if arr.size == 1:
        return 1
    diffs = np.diff(arr)
    change_idx = np.flatnonzero(diffs != 0)
    starts = np.concatenate(([0], change_idx + 1))
    ends = np.concatenate((change_idx + 1, [arr.size]))
    return int(np.max(ends - starts))


def compute_spectral_snr(
    ac_signal: np.ndarray,
    fs: float = 200.0,
    pr_band: Tuple[float, float] = (0.65, 3.0),
    analysis_band: Tuple[float, float] = (0.3, 8.0),
    harmonic_bw: float = 0.25,
) -> Tuple[float, float, float]:
    """
    Compute cardiac spectral SNR (dB), cardiac power ratio, and dominant PR freq (Hz).

    Signal power = PSD integrated within +/- harmonic_bw around fundamental peak
    f0 in pr_band AND around its 2nd harmonic 2*f0 (within analysis_band).
    Noise power = remaining PSD within analysis_band.
    """
    x = np.asarray(ac_signal, dtype=np.float64)
    if x.size < int(fs * 2) or not np.all(np.isfinite(x)):
        return np.nan, np.nan, np.nan
    x = x - np.mean(x)
    if np.std(x) <= 1e-12:
        return -np.inf, 0.0, np.nan

    nperseg = min(x.size, int(round(fs * 10.0)))
    freqs, psd = welch(x, fs=fs, window="hann", nperseg=nperseg, noverlap=0)

    in_analysis = (freqs >= analysis_band[0]) & (freqs <= analysis_band[1])
    total_power = float(np.sum(psd[in_analysis]))
    if total_power <= 1e-24:
        return -np.inf, 0.0, np.nan

    in_pr = (freqs >= pr_band[0]) & (freqs <= pr_band[1])
    if not np.any(in_pr) or float(np.max(psd[in_pr])) <= 0.0:
        return -np.inf, 0.0, np.nan

    pr_freqs = freqs[in_pr]
    pr_psd = psd[in_pr]
    f0 = float(pr_freqs[int(np.argmax(pr_psd))])

    sig_mask = in_analysis & (
        (np.abs(freqs - f0) <= harmonic_bw)
        | (np.abs(freqs - 2.0 * f0) <= harmonic_bw)
    )
    sig_power = float(np.sum(psd[sig_mask]))
    noise_power = max(total_power - sig_power, 1e-24)
    snr_db = float(10.0 * np.log10(max(sig_power, 1e-24) / noise_power))

    cardiac_mask = (freqs >= 0.65) & (freqs <= 3.5)
    cardiac_ratio = float(np.sum(psd[cardiac_mask]) / total_power)
    return snr_db, cardiac_ratio, f0


def compute_template_correlation(
    ac_signal: np.ndarray,
    beat_intervals: List[Tuple[int, int]],
    resample_len: int = 50,
) -> float:
    """
    Compute Orphanidou-style mean Pearson correlation between each resampled
    beat cycle and the median beat template.
    """
    if len(beat_intervals) < 3:
        return np.nan

    x_target = np.linspace(0.0, 1.0, resample_len)
    beats_norm = []
    for start, end in beat_intervals:
        seg = ac_signal[start : end + 1]
        if seg.size < 5:
            continue
        x_orig = np.linspace(0.0, 1.0, seg.size)
        resampled = np.interp(x_target, x_orig, seg)
        std = float(np.std(resampled))
        if std <= 1e-12:
            continue
        beats_norm.append((resampled - float(np.mean(resampled))) / std)

    if len(beats_norm) < 3:
        return np.nan

    mat = np.vstack(beats_norm)
    template = np.median(mat, axis=0)
    t_std = float(np.std(template))
    if t_std <= 1e-12:
        return np.nan
    template_z = (template - float(np.mean(template))) / t_std

    corrs = np.mean(mat * template_z[None, :], axis=1)
    corrs = np.clip(corrs, -1.0, 1.0)
    return float(np.mean(corrs))


def _finite_max(a: float, b: float) -> float:
    """Return max of finite values among (a, b), or np.nan if neither is finite."""
    vals = [v for v in (a, b) if np.isfinite(v)]
    return float(max(vals)) if vals else np.nan


def safe_pearson(a: np.ndarray, b: np.ndarray) -> float:
    """Numerically safe Pearson correlation."""
    if a.size < 3 or a.size != b.size:
        return np.nan
    sa = float(np.std(a))
    sb = float(np.std(b))
    if sa <= 1e-12 or sb <= 1e-12:
        return np.nan
    r = float(np.mean(((a - np.mean(a)) / sa) * ((b - np.mean(b)) / sb)))
    return float(np.clip(r, -1.0, 1.0))


@dataclass(frozen=True)
class WindowSQIResult:
    """Technical signal quality and Pulse Rate result for one 10-s analysis window."""

    sqi_class: str  # "Good", "Marginal", "Poor"
    sqi_score: float  # 0-100 PI-independent composite score
    pr_bpm: Optional[float]  # Pulse Rate (bpm) from 60 / median(IBI), or None
    fail_reasons: str
    warn_reasons: str
    n_samples: int
    fill_ratio: float
    beats_used: int
    pi_ir_pct: float
    pi_red_pct: float
    ir_ac_counts: float
    red_ac_counts: float
    ir_dc_counts: float
    red_dc_counts: float
    snr_ir_db: float
    snr_red_db: float
    cardiac_power_ratio_ir: float
    ir_red_corr: float
    template_corr_ir: float
    template_corr_red: float
    ibi_cv: float
    amp_cv_ir: float
    amp_cv_red: float
    dc_drift_ir_pct: float
    dc_drift_red_pct: float
    ac_spike_ratio_ir: float
    ac_spike_ratio_red: float
    has_clipping: bool
    has_gap: bool


def evaluate_window_sqi(
    ir_raw: np.ndarray,
    red_raw: np.ndarray,
    ir_ac: np.ndarray,
    ir_dc: np.ndarray,
    red_ac: np.ndarray,
    red_dc: np.ndarray,
    ts_ms: np.ndarray,
    fs: float = 200.0,
    window_seconds: float = 10.0,
    max_gap_ms: int = 30,
    min_hr_bpm: float = 40.0,
    max_hr_bpm: float = 180.0,
    prominence_fraction: float = 0.10,
    profile: Optional[SQIProfileConfig] = None,
) -> WindowSQIResult:
    """
    Evaluate technical signal quality and Pulse Rate (PR) of one PPG window.

    Uses the exact same peak detection parameters as `processing/ac_dc_extraction.py`
    so that beat-consistency metrics reflect the production pipeline's view.
    When `profile` is None, uses the default 10-s C0 thresholds (RR/PRV safe).
    """
    if profile is not None:
        T = profile.thresholds
        eff_window_seconds = float(profile.window_seconds)
        pr_band = profile.snr_pr_band
        analysis_band = profile.snr_analysis_band
    else:
        T = SQI_THRESHOLDS
        eff_window_seconds = float(window_seconds)
        pr_band = (0.65, 3.0)
        analysis_band = (0.3, 8.0)

    ir_raw = np.asarray(ir_raw, dtype=np.float64)
    red_raw = np.asarray(red_raw, dtype=np.float64)
    ir_ac = np.asarray(ir_ac, dtype=np.float64)
    ir_dc = np.asarray(ir_dc, dtype=np.float64)
    red_ac = np.asarray(red_ac, dtype=np.float64)
    red_dc = np.asarray(red_dc, dtype=np.float64)
    ts_ms = np.asarray(ts_ms, dtype=np.int64)

    n = int(ir_ac.size)
    expected_n = int(round(fs * eff_window_seconds))
    fill_ratio = n / float(expected_n) if expected_n > 0 else 0.0

    has_non_finite_raw = bool(
        (ir_raw.size > 0 and not np.all(np.isfinite(ir_raw)))
        or (red_raw.size > 0 and not np.all(np.isfinite(red_raw)))
    )
    has_clipping = bool(
        np.any(ir_raw <= 0)
        or np.any(red_raw <= 0)
        or np.any(ir_raw >= MAX_ADC_18BIT)
        or np.any(red_raw >= MAX_ADC_18BIT)
    )
    dt = np.diff(ts_ms) if ts_ms.size > 1 else np.array([], dtype=np.int64)
    has_gap = bool(np.any(dt > max_gap_ms) or np.any(dt < 0))

    # Spectral SNR on filtered AC
    snr_ir_db, cpr_ir, _ = compute_spectral_snr(
        ir_ac, fs=fs, pr_band=pr_band, analysis_band=analysis_band
    )
    snr_red_db, _, _ = compute_spectral_snr(
        red_ac, fs=fs, pr_band=pr_band, analysis_band=analysis_band
    )

    # Dual-wavelength coherence
    ir_red_corr = safe_pearson(ir_ac, red_ac)

    # DC stability
    ir_dc_med = float(np.median(ir_dc)) if n > 0 else np.nan
    red_dc_med = float(np.median(red_dc)) if n > 0 else np.nan
    dc_drift_ir_pct = (
        float((np.max(ir_dc) - np.min(ir_dc)) / abs(ir_dc_med) * 100.0)
        if np.isfinite(ir_dc_med) and abs(ir_dc_med) > 1e-9
        else np.nan
    )
    dc_drift_red_pct = (
        float((np.max(red_dc) - np.min(red_dc)) / abs(red_dc_med) * 100.0)
        if np.isfinite(red_dc_med) and abs(red_dc_med) > 1e-9
        else np.nan
    )

    # Beat detection (matching ac_dc_extraction.py)
    span = float(np.percentile(ir_ac, 95) - np.percentile(ir_ac, 5)) if n >= 10 else 0.0
    ir_flatline_floor = 1e-8 * max(abs(ir_dc_med) if np.isfinite(ir_dc_med) else 1.0, 1.0)
    red_flatline_floor = 1e-8 * max(abs(red_dc_med) if np.isfinite(red_dc_med) else 1.0, 1.0)

    beat_intervals: List[Tuple[int, int]] = []
    ibis_s: List[float] = []
    ir_amps: List[float] = []
    red_amps: List[float] = []

    if n >= int(fs * 3) and span > ir_flatline_floor:
        prominence = max(span * prominence_fraction, np.finfo(float).eps)
        min_period = fs * 60.0 / max_hr_bpm
        max_period = fs * 60.0 / min_hr_bpm
        min_distance = max(1, math.ceil(min_period))
        peaks, _ = find_peaks(ir_ac, distance=min_distance, prominence=prominence)

        for p0, p1 in zip(peaks[:-1], peaks[1:]):
            period = p1 - p0
            if period < min_period or period > max_period:
                continue
            ir_cyc = ir_ac[p0 : p1 + 1]
            red_cyc = red_ac[p0 : p1 + 1]
            ia = float(np.max(ir_cyc) - np.min(ir_cyc))
            ra = float(np.max(red_cyc) - np.min(red_cyc))
            if ia <= ir_flatline_floor or ra <= red_flatline_floor:
                continue
            beat_intervals.append((int(p0), int(p1)))
            ibis_s.append(float(period) / fs)
            ir_amps.append(ia)
            red_amps.append(ra)

    beats_used = len(beat_intervals)
    if beats_used >= 1:
        ir_ac_med = float(np.median(ir_amps))
        red_ac_med = float(np.median(red_amps))
        pi_ir_pct = float(ir_ac_med / ir_dc_med * 100.0) if ir_dc_med > 0 else np.nan
        pi_red_pct = float(red_ac_med / red_dc_med * 100.0) if red_dc_med > 0 else np.nan
        pr_bpm: Optional[float] = float(60.0 / np.median(ibis_s))
        ibi_cv = float(np.std(ibis_s, ddof=1) / np.mean(ibis_s)) if beats_used > 1 else np.nan
        amp_cv_ir = float(np.std(ir_amps, ddof=1) / ir_ac_med) if (beats_used > 1 and ir_ac_med > 0) else np.nan
        amp_cv_red = float(np.std(red_amps, ddof=1) / red_ac_med) if (beats_used > 1 and red_ac_med > 0) else np.nan
        ac_spike_ratio_ir = float(np.max(ir_amps) / ir_ac_med) if ir_ac_med > 0 else np.nan
        ac_spike_ratio_red = float(np.max(red_amps) / red_ac_med) if red_ac_med > 0 else np.nan
    else:
        ir_ac_med = red_ac_med = pi_ir_pct = pi_red_pct = np.nan
        pr_bpm = None
        ibi_cv = amp_cv_ir = amp_cv_red = np.nan
        ac_spike_ratio_ir = ac_spike_ratio_red = np.nan

    template_corr_ir = compute_template_correlation(ir_ac, beat_intervals)
    template_corr_red = compute_template_correlation(red_ac, beat_intervals)

    # Rule-based classification
    fail_reasons: List[str] = []
    warn_reasons: List[str] = []

    if fill_ratio < T["min_fill_ratio"]:
        fail_reasons.append(f"low_fill({fill_ratio:.2f})")
    if has_gap:
        fail_reasons.append("timestamp_gap")
    if has_non_finite_raw:
        fail_reasons.append("non_finite_raw")
    if has_clipping:
        fail_reasons.append("adc_clipping")
    if beats_used < T["poor_min_beats"]:
        fail_reasons.append(f"few_beats({beats_used})")
    if not np.isfinite(ir_dc_med) or ir_dc_med < T["poor_min_dc"] or not np.isfinite(red_dc_med) or red_dc_med < T["poor_min_dc"]:
        fail_reasons.append("low_dc")
    if not np.isfinite(ir_ac_med) or ir_ac_med < T["poor_min_ir_ac"]:
        fail_reasons.append(f"weak_ir_ac({ir_ac_med:.1f})")
    if not np.isfinite(pi_ir_pct) or pi_ir_pct < T["poor_min_pi_ir"]:
        fail_reasons.append(f"low_pi_ir({pi_ir_pct:.2f}%)")
    if not np.isfinite(pi_red_pct) or pi_red_pct < T["poor_min_pi_red"]:
        fail_reasons.append(f"low_pi_red({pi_red_pct:.2f}%)")
    if not np.isfinite(snr_ir_db) or snr_ir_db < T["poor_min_snr_ir_db"]:
        fail_reasons.append(f"low_snr_ir({snr_ir_db:.1f}dB)")
    if not np.isfinite(snr_red_db) or snr_red_db < T["poor_min_snr_red_db"]:
        fail_reasons.append(f"low_snr_red({snr_red_db:.1f}dB)")
    if not np.isfinite(ir_red_corr) or ir_red_corr < T["poor_min_ir_red_corr"]:
        fail_reasons.append(f"low_ir_red_corr({ir_red_corr:.2f})")
    if not np.isfinite(template_corr_ir) or template_corr_ir < T["poor_min_tmpl_ir"]:
        fail_reasons.append(f"low_tmpl_ir({template_corr_ir:.2f})")
    if not np.isfinite(template_corr_red) or template_corr_red < T["poor_min_tmpl_red"]:
        fail_reasons.append(f"low_tmpl_red({template_corr_red:.2f})")
    if not np.isfinite(ibi_cv) or ibi_cv > T["poor_max_ibi_cv"]:
        fail_reasons.append(f"high_ibi_cv({ibi_cv:.2f})")
    if not np.isfinite(amp_cv_ir) or amp_cv_ir > T["poor_max_amp_cv_ir"]:
        fail_reasons.append(f"high_amp_cv_ir({amp_cv_ir:.2f})")
    if not np.isfinite(amp_cv_red) or amp_cv_red > T["poor_max_amp_cv_red"]:
        fail_reasons.append(f"high_amp_cv_red({amp_cv_red:.2f})")
    if not np.isfinite(dc_drift_ir_pct) or dc_drift_ir_pct > T["poor_max_dc_drift_pct"] or not np.isfinite(dc_drift_red_pct) or dc_drift_red_pct > T["poor_max_dc_drift_pct"]:
        fail_reasons.append(f"high_dc_drift({_finite_max(dc_drift_ir_pct, dc_drift_red_pct):.1f}%)")
    if not np.isfinite(ac_spike_ratio_ir) or ac_spike_ratio_ir > T["poor_max_spike_ratio"] or not np.isfinite(ac_spike_ratio_red) or ac_spike_ratio_red > T["poor_max_spike_ratio"]:
        fail_reasons.append(f"motion_spike({_finite_max(ac_spike_ratio_ir, ac_spike_ratio_red):.2f}x)")

    if fail_reasons:
        sqi_class = "Poor"
    else:
        if beats_used < T["good_min_beats"]:
            warn_reasons.append(f"mod_beats({beats_used})")
        if pi_ir_pct < T["good_min_pi_ir"] or pi_ir_pct > T["good_max_pi_ir"]:
            warn_reasons.append(f"mod_pi_ir({pi_ir_pct:.2f}%)")
        if pi_red_pct < T["good_min_pi_red"]:
            warn_reasons.append(f"mod_pi_red({pi_red_pct:.2f}%)")
        if snr_ir_db < T["good_min_snr_ir_db"]:
            warn_reasons.append(f"mod_snr_ir({snr_ir_db:.1f}dB)")
        if snr_red_db < T["good_min_snr_red_db"]:
            warn_reasons.append(f"mod_snr_red({snr_red_db:.1f}dB)")
        if ir_red_corr < T["good_min_ir_red_corr"]:
            warn_reasons.append(f"mod_ir_red_corr({ir_red_corr:.2f})")
        if template_corr_ir < T["good_min_tmpl_ir"]:
            warn_reasons.append(f"mod_tmpl_ir({template_corr_ir:.2f})")
        if template_corr_red < T["good_min_tmpl_red"]:
            warn_reasons.append(f"mod_tmpl_red({template_corr_red:.2f})")
        if ibi_cv > T["good_max_ibi_cv"]:
            warn_reasons.append(f"mod_ibi_cv({ibi_cv:.2f})")
        if amp_cv_ir > T["good_max_amp_cv_ir"]:
            warn_reasons.append(f"mod_amp_cv_ir({amp_cv_ir:.2f})")
        if amp_cv_red > T["good_max_amp_cv_red"]:
            warn_reasons.append(f"mod_amp_cv_red({amp_cv_red:.2f})")
        if dc_drift_ir_pct > T["good_max_dc_drift_pct"] or dc_drift_red_pct > T["good_max_dc_drift_pct"]:
            warn_reasons.append(f"mod_dc_drift({_finite_max(dc_drift_ir_pct, dc_drift_red_pct):.1f}%)")
        if ac_spike_ratio_ir > T["good_max_spike_ratio"] or ac_spike_ratio_red > T["good_max_spike_ratio"]:
            warn_reasons.append(f"mod_spike({_finite_max(ac_spike_ratio_ir, ac_spike_ratio_red):.2f}x)")

        # Normalized label: "Moderate" -> "Marginal"
        sqi_class = "Marginal" if warn_reasons else "Good"

    # Descriptive 0-100 composite score (equal-weighted PI-independent waveform components)
    def _clip01(v: float) -> float:
        return 0.0 if not np.isfinite(v) else float(np.clip(v, 0.0, 1.0))

    c_snr = _clip01((min(snr_ir_db, snr_red_db) + 2.0) / 12.0)
    c_corr = _clip01((ir_red_corr - 0.5) / 0.5)
    c_tmpl = _clip01((min(template_corr_ir, template_corr_red) - 0.5) / 0.5)
    c_ibi = _clip01(1.0 - ibi_cv / 0.30) if np.isfinite(ibi_cv) else 0.0
    c_amp = _clip01(1.0 - max(amp_cv_ir, amp_cv_red) / 0.45) if (np.isfinite(amp_cv_ir) and np.isfinite(amp_cv_red)) else 0.0
    c_dc = _clip01(1.0 - max(dc_drift_ir_pct, dc_drift_red_pct) / 10.0) if (np.isfinite(dc_drift_ir_pct) and np.isfinite(dc_drift_red_pct)) else 0.0
    sqi_score = 100.0 * (c_snr + c_corr + c_tmpl + c_ibi + c_amp + c_dc) / 6.0

    return WindowSQIResult(
        sqi_class=sqi_class,
        sqi_score=float(sqi_score),
        pr_bpm=pr_bpm,
        fail_reasons=";".join(fail_reasons),
        warn_reasons=";".join(warn_reasons),
        n_samples=n,
        fill_ratio=float(fill_ratio),
        beats_used=beats_used,
        pi_ir_pct=pi_ir_pct,
        pi_red_pct=pi_red_pct,
        ir_ac_counts=ir_ac_med,
        red_ac_counts=red_ac_med,
        ir_dc_counts=ir_dc_med,
        red_dc_counts=red_dc_med,
        snr_ir_db=snr_ir_db,
        snr_red_db=snr_red_db,
        cardiac_power_ratio_ir=cpr_ir,
        ir_red_corr=ir_red_corr,
        template_corr_ir=template_corr_ir,
        template_corr_red=template_corr_red,
        ibi_cv=ibi_cv,
        amp_cv_ir=amp_cv_ir,
        amp_cv_red=amp_cv_red,
        dc_drift_ir_pct=dc_drift_ir_pct,
        dc_drift_red_pct=dc_drift_red_pct,
        ac_spike_ratio_ir=ac_spike_ratio_ir,
        ac_spike_ratio_red=ac_spike_ratio_red,
        has_clipping=has_clipping,
        has_gap=has_gap,
    )


def evaluate_spo2_pi_window_sqi(
    ir_raw: np.ndarray,
    red_raw: np.ndarray,
    ir_ac: np.ndarray,
    ir_dc: np.ndarray,
    red_ac: np.ndarray,
    red_dc: np.ndarray,
    ts_ms: np.ndarray,
    fs: float = 200.0,
    max_gap_ms: int = 30,
    min_hr_bpm: float = 40.0,
    max_hr_bpm: float = 180.0,
    prominence_fraction: float = 0.10,
    profile: SQIProfileConfig = SPO2_PI_FLAT_TOUCH_SQI_CONFIG,
) -> WindowSQIResult:
    """
    Convenience SQI evaluator for the 5-s C3 SpO2 & PI branch (clip & flat-touch).

    Uses `SPO2_PI_FLAT_TOUCH_SQI_CONFIG` by default without altering the 10-s C0
    default `evaluate_window_sqi` path used for RR/PRV.
    """
    return evaluate_window_sqi(
        ir_raw=ir_raw,
        red_raw=red_raw,
        ir_ac=ir_ac,
        ir_dc=ir_dc,
        red_ac=red_ac,
        red_dc=red_dc,
        ts_ms=ts_ms,
        fs=fs,
        window_seconds=profile.window_seconds,
        max_gap_ms=max_gap_ms,
        min_hr_bpm=min_hr_bpm,
        max_hr_bpm=max_hr_bpm,
        prominence_fraction=prominence_fraction,
        profile=profile,
    )
