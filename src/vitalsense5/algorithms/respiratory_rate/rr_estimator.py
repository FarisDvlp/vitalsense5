"""
Respiratory Rate (RR) Estimation Module (`Models_v2`, DSP-only).

Dual-profile pure-DSP RR estimator supporting:
- `max30102` (200 Hz raw optical DC+AC PPG, 5-RIV consensus, zero notch distortion)
- `pm6100` (200 Hz AC-coupled/AGC-clamped PPG, timing-first RIFV+RPWV consensus with
  `0.385-0.435 Hz` packet-timing artifact suppression unless corroborated by amplitude cues)
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union
import numpy as np
import scipy.signal
from scipy.interpolate import PchipInterpolator

from ..core.morphology import FiducialResult, extract_all_fiducials
from ..core.preprocessing import _get_bandpass_sos, preprocess_window
from ..core.profiles import SensorProfile, get_sensor_profile
from ..core.sqi import BeatTemplateSQIResult, compute_beat_template_sqi, evaluate_sqi
from .rr_feature_extraction import (
    compute_burg_psd,
    pulse_width_50 as _pulse_width_50,
    resample_riv_4hz,
    suppress_psd_bands,
)

RRMode = Literal["dsp"]


class RREstimator:
    """Dual-profile DSP Respiratory Rate Estimator for 200 Hz PPG."""

    def __init__(
        self,
        fs: float = 200.0,
        sensor_profile: Union[str, SensorProfile, None] = "max30102",
        window_sec: float = 60.0,
        resample_fs: float = 4.0,
        burg_order: int = 10,
        n_fft: int = 1024,
        consensus_tol_bpm: float = 3.0,
        enable_temporal_smoothing: bool = False,
        ema_alpha: float = 0.35,
        ema_min_confidence: float = 0.60,
        mode: RRMode = "dsp",
        min_confidence: float = 0.0,
        enable_smart_fusion_gating: bool = False,
        smart_fusion_max_sd_bpm: float = 4.0,
        smart_fusion_min_agree: int = 3,
        smart_fusion_min_template_sqi: float = 0.70,
    ) -> None:
        if mode != "dsp":
            raise ValueError(
                f"Only DSP mode ('dsp') is supported in edge deployment; got mode={mode!r}."
            )
        self.profile: SensorProfile = get_sensor_profile(sensor_profile)
        self.fs = float(fs)
        self.window_sec = float(window_sec)
        self.resample_fs = float(resample_fs)
        self.burg_order = int(burg_order)
        self.n_fft = int(n_fft)
        self.consensus_tol_bpm = float(consensus_tol_bpm)
        self.enable_temporal_smoothing = bool(enable_temporal_smoothing)
        self.ema_alpha = float(ema_alpha)
        self.ema_min_confidence = float(ema_min_confidence)
        self.mode: RRMode = mode
        self.min_confidence = float(np.clip(min_confidence, 0.0, 1.0))
        self.enable_smart_fusion_gating = bool(enable_smart_fusion_gating)
        self.smart_fusion_max_sd_bpm = float(smart_fusion_max_sd_bpm)
        self.smart_fusion_min_agree = int(smart_fusion_min_agree)
        self.smart_fusion_min_template_sqi = float(smart_fusion_min_template_sqi)
        self.previous_rr: Optional[float] = None

    def reset(self) -> None:
        """Clears temporal streaming state between sessions."""
        self.previous_rr = None

    def resample_4hz(
        self,
        values: np.ndarray,
        t_non_uniform: np.ndarray,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Resamples non-uniform beat series onto a clamped uniform 4 Hz grid."""
        return resample_riv_4hz(values, t_non_uniform, resample_fs=self.resample_fs)

    def _bandpass_riv(self, sig_4hz: np.ndarray, lowcut: float, highcut: float) -> np.ndarray:
        """Applies zero-phase Butterworth bandpass (4th-order when length >= 30) to a 4 Hz RIV series."""
        sig = scipy.signal.detrend(np.asarray(sig_4hz, dtype=np.float64), type="linear")
        if len(sig) < 24 or float(np.std(sig)) < 1e-12:
            return sig
        hi = min(highcut, 0.45 * self.resample_fs)
        lo = max(0.05, min(lowcut, hi - 0.05))
        order = 4 if len(sig) >= 30 else 2
        sos = _get_bandpass_sos(lo, hi, self.resample_fs, order)
        return np.asarray(scipy.signal.sosfiltfilt(sos, sig), dtype=np.float64)

    def _dual_psd(
        self,
        sig_4hz: np.ndarray,
        f_low: float,
        f_high: float,
        suppress_bands: Sequence[Tuple[float, float]] = (),
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Computes fused Burg AR (p=14) + Welch PSD over `[f_low, f_high]` Hz."""
        freqs_full = np.fft.rfftfreq(self.n_fft, d=1.0 / self.resample_fs)
        band = (freqs_full >= f_low) & (freqs_full <= f_high)
        freqs_band = freqs_full[band]
        if len(freqs_band) < 3 or len(sig_4hz) < 24 or float(np.std(sig_4hz)) < 1e-12:
            return freqs_band, np.zeros_like(freqs_band, dtype=np.float64)

        nperseg = min(len(sig_4hz), 240)
        noverlap = min(nperseg // 2, len(sig_4hz) // 2)
        _, p_welch_full = scipy.signal.welch(
            sig_4hz,
            fs=self.resample_fs,
            window="hann",
            nperseg=nperseg,
            noverlap=noverlap,
            nfft=self.n_fft,
            detrend="linear",
        )
        p_welch = p_welch_full[band]
        eff_burg_order = min(self.burg_order, max(4, len(sig_4hz) // 12))
        p_burg = compute_burg_psd(
            sig_4hz, freqs=freqs_band, fs=self.resample_fs, order=eff_burg_order
        )

        w_sum = float(np.sum(p_welch))
        b_sum = float(np.sum(p_burg))
        p_w_norm = p_welch / max(w_sum, 1e-15)
        p_b_norm = p_burg / max(b_sum, 1e-15)
        fused_psd = 0.50 * p_b_norm + 0.50 * p_w_norm
        if suppress_bands:
            fused_psd = suppress_psd_bands(freqs_band, fused_psd, suppress_bands)
        return freqs_band, fused_psd

    def _pick_peak_with_harmonic_guard(
        self,
        freqs: np.ndarray,
        psd: np.ndarray,
        ref_freq: Optional[float] = None,
    ) -> Tuple[float, float]:
        """
        Selects dominant respiratory peak in `psd` with `0.5x / 2x` harmonic guard
        and computes Peak-to-Noise Ratio (PNR).
        """
        if len(psd) == 0 or float(np.sum(psd)) <= 1e-15:
            return 0.25, 0.0

        pk_idx = int(np.argmax(psd))
        f_pk = float(freqs[pk_idx])
        p_pk = float(psd[pk_idx])

        # Harmonic guard: only switch to half-frequency when f_pk >= 0.42 Hz (25.2 brpm)
        # AND a genuine local maximum (not a rising filter skirt) exists near f_pk / 2.
        if f_pk >= max(0.42, 2.0 * float(freqs[0])):
            f_half = 0.5 * f_pk
            local_peaks, _ = scipy.signal.find_peaks(psd)
            if len(local_peaks) > 0:
                half_candidates = [
                    int(idx) for idx in local_peaks if abs(float(freqs[idx]) - f_half) <= 0.025
                ]
                if half_candidates:
                    best_idx = max(half_candidates, key=lambda idx: float(psd[idx]))
                    p_half = float(psd[best_idx])
                    f_half_best = float(freqs[best_idx])
                    if p_half >= 0.75 * p_pk and (
                        ref_freq is None or abs(f_half_best - ref_freq) < abs(f_pk - ref_freq)
                    ):
                        f_pk = f_half_best
                        p_pk = p_half

        noise_power = float((np.sum(psd) - p_pk) / max(1, len(psd) - 1))
        pnr = float(p_pk / max(noise_power, 1e-15))
        return f_pk, pnr

    @staticmethod
    def _compute_psd_clarity(psd: np.ndarray) -> Tuple[float, float]:
        """Returns `(normalized_spectral_entropy, top2_peak_ratio p1/p2)`."""
        total = float(np.sum(psd))
        if len(psd) < 3 or total <= 1e-15:
            return 1.0, 1.0
        p = np.asarray(psd, dtype=np.float64) / total
        nz = p[p > 1e-12]
        entropy = float(-np.sum(nz * np.log2(nz)) / max(np.log2(len(p)), 1.0))

        pks, _ = scipy.signal.find_peaks(p)
        if len(pks) >= 2:
            vals = np.sort(p[pks])[::-1]
            p1_p2 = float(min(vals[0] / max(vals[1], 1e-12), 20.0))
        elif len(pks) == 1:
            p1_p2 = 10.0
        else:
            vals = np.sort(p)[::-1]
            p1_p2 = float(min(vals[0] / max(vals[1], 1e-12), 20.0))
        return float(np.clip(entropy, 0.0, 1.0)), float(max(1.0, p1_p2))

    def smart_consensus_fuse(
        self,
        channel_names: List[str],
        estimates_bpm: List[float],
        pnrs: List[float],
        spectral_entropies: Optional[List[float]] = None,
        peak_ratios: Optional[List[float]] = None,
        return_details: bool = False,
    ) -> Union[Tuple[float, float], Tuple[float, float, Dict[str, Any]]]:
        """Profile-weighted consensus clustering within `consensus_tol_bpm`."""
        empty_det: Dict[str, Any] = {
            "best_cluster_indices": [],
            "cluster_size": 0,
            "cluster_std_bpm": 0.0,
            "riv_std_bpm": 0.0,
            "core3_std_bpm": 0.0,
            "weight_share": 0.0,
        }
        if len(estimates_bpm) == 0:
            return (0.0, 0.0, empty_det) if return_details else (0.0, 0.0)

        ests = np.asarray(estimates_bpm, dtype=np.float64)
        p_arr = np.asarray(pnrs, dtype=np.float64)
        prof_w = np.asarray(
            [float(self.profile.rr_weights.get(name, 0.1)) for name in channel_names],
            dtype=np.float64,
        )
        eff_weights = np.maximum(0.0, prof_w) * np.log1p(np.minimum(np.maximum(0.0, p_arr), 20.0))

        active = eff_weights > 0.0
        if not np.any(active):
            med = float(np.median(ests))
            return (med, 0.0, empty_det) if return_details else (med, 0.0)

        active_orig_idx = np.where(active)[0]
        ests = ests[active]
        p_arr = p_arr[active]
        eff_weights = eff_weights[active]
        ents = (
            np.asarray(spectral_entropies, dtype=np.float64)[active]
            if spectral_entropies is not None and len(spectral_entropies) == len(channel_names)
            else None
        )
        prs = (
            np.asarray(peak_ratios, dtype=np.float64)[active]
            if peak_ratios is not None and len(peak_ratios) == len(channel_names)
            else None
        )

        riv_std_bpm = float(np.std(ests, ddof=1)) if len(ests) >= 2 else 0.0
        est_by_name = {channel_names[idx]: float(estimates_bpm[idx]) for idx in range(len(channel_names))}
        core3 = [est_by_name[k] for k in ("RIAV", "RIIV", "RIFV") if k in est_by_name]
        core3_std_bpm = float(np.std(core3, ddof=1)) if len(core3) >= 2 else riv_std_bpm

        n = len(ests)
        if n == 1:
            pnr_f = float(1.0 - np.exp(-max(0.0, p_arr[0]) / 10.0))
            if ents is not None and prs is not None:
                ent_f = float(np.clip(1.15 - ents[0], 0.25, 1.0))
                pr_f = float(np.clip(1.0 - 0.5 * np.exp(-max(0.0, prs[0] - 1.0)), 0.5, 1.0))
                conf = float(np.clip(pnr_f * (0.55 + 0.45 * ent_f * pr_f), 0.0, 1.0))
            else:
                conf = float(np.clip(pnr_f, 0.0, 1.0))
            det1 = {
                "best_cluster_indices": [int(active_orig_idx[0])],
                "cluster_size": 1,
                "cluster_std_bpm": 0.0,
                "riv_std_bpm": 0.0,
                "core3_std_bpm": 0.0,
                "weight_share": 1.0,
            }
            return (float(ests[0]), conf, det1) if return_details else (float(ests[0]), conf)

        tol = self.consensus_tol_bpm if self.profile.is_agc_clamped else max(self.consensus_tol_bpm, 3.5)
        clusters = [
            [j for j in range(n) if abs(ests[i] - ests[j]) <= tol]
            for i in range(n)
        ]

        def _cluster_score(c: List[int]) -> Tuple[float, int]:
            w_sum = float(np.sum(eff_weights[c]))
            return (w_sum, len(c))

        best_c = max(clusters, key=_cluster_score)
        c_ests = ests[best_c]
        c_weights = np.maximum(1e-8, eff_weights[best_c])
        fused_rr = float(np.sum(c_weights * c_ests) / np.sum(c_weights))

        weight_share = float(np.sum(eff_weights[best_c]) / max(float(np.sum(eff_weights)), 1e-8))
        mean_pnr = float(np.mean(p_arr[best_c]))
        pnr_factor = float(1.0 - np.exp(-max(0.0, mean_pnr) / 10.0))

        if ents is not None and prs is not None:
            mean_ent = float(np.mean(ents[best_c]))
            mean_pr = float(np.mean(prs[best_c]))
            ent_factor = float(np.clip(1.15 - mean_ent, 0.25, 1.0))
            pr_factor = float(np.clip(1.0 - 0.5 * np.exp(-max(0.0, mean_pr - 1.0)), 0.5, 1.0))
            clarity = 0.55 + 0.45 * ent_factor * pr_factor
        else:
            clarity = 1.0

        confidence = float(np.clip(weight_share * pnr_factor * clarity, 0.0, 1.0))
        det = {
            "best_cluster_indices": [int(active_orig_idx[j]) for j in best_c],
            "cluster_size": int(len(best_c)),
            "cluster_std_bpm": float(np.std(c_ests, ddof=1)) if len(c_ests) >= 2 else 0.0,
            "riv_std_bpm": riv_std_bpm,
            "core3_std_bpm": core3_std_bpm,
            "weight_share": weight_share,
        }
        return (fused_rr, confidence, det) if return_details else (fused_rr, confidence)

    def _compute_geometric_mean_psd(
        self,
        ch_names: List[str],
        ch_specs: List[Tuple[np.ndarray, np.ndarray]],
        indices: Sequence[int],
    ) -> Optional[Tuple[np.ndarray, np.ndarray]]:
        """Computes profile-weighted geometric-mean PSD over selected RIV channels."""
        if not indices:
            return None
        freqs_ref = ch_specs[indices[0]][0]
        if len(freqs_ref) < 3:
            return None
        log_p = np.zeros_like(freqs_ref, dtype=np.float64)
        w_sum = 0.0
        for idx in indices:
            nm = ch_names[idx]
            f_i, p_i = ch_specs[idx]
            if len(f_i) != len(freqs_ref):
                continue
            p_tot = float(np.sum(p_i))
            if p_tot <= 1e-15:
                continue
            w = max(0.01, float(self.profile.rr_weights.get(nm, 0.1)))
            log_p += w * np.log((p_i / p_tot) + 1e-12)
            w_sum += w
        if w_sum <= 0.0:
            return None
        p_geo = np.exp(log_p / w_sum)
        p_geo_sum = float(np.sum(p_geo))
        if p_geo_sum <= 1e-15:
            return None
        return freqs_ref, p_geo / p_geo_sum

    def _evaluate_band(
        self,
        resampled_channels: List[Tuple[str, np.ndarray]],
        f_low: float,
        f_high: float,
        return_diagnostics: bool = False,
    ) -> Optional[Any]:
        """Filters, suppresses profile-scoped artifacts if uncorroborated, and consensus-fuses."""
        notch_bands = self.profile.artifact_notch_bands_hz

        amp_specs: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
        corroborated = False
        for name, resamp in resampled_channels:
            if name not in ("RIFV", "RPWV"):
                filt_riv = self._bandpass_riv(resamp, lowcut=f_low, highcut=f_high)
                freqs_b, psd_b = self._dual_psd(filt_riv, f_low=f_low, f_high=f_high)
                if len(freqs_b) >= 3 and float(np.sum(psd_b)) > 0.0:
                    amp_specs[name] = (freqs_b, psd_b)
                    if notch_bands:
                        pk_f, pnr = self._pick_peak_with_harmonic_guard(freqs_b, psd_b)
                        if pnr >= 2.0 and any(lo <= pk_f <= hi for lo, hi in notch_bands):
                            corroborated = True

        ch_names: List[str] = []
        ch_specs: List[Tuple[np.ndarray, np.ndarray]] = []
        for name, resamp in resampled_channels:
            if name in amp_specs:
                ch_names.append(name)
                ch_specs.append(amp_specs[name])
                continue
            filt_riv = self._bandpass_riv(resamp, lowcut=f_low, highcut=f_high)
            apply_notch = notch_bands if (notch_bands and name in ("RIFV", "RPWV") and not corroborated) else ()
            freqs_b, psd_b = self._dual_psd(
                filt_riv, f_low=f_low, f_high=f_high, suppress_bands=apply_notch
            )
            if len(freqs_b) >= 3 and float(np.sum(psd_b)) > 0.0:
                ch_names.append(name)
                ch_specs.append((freqs_b, psd_b))

        if not ch_specs:
            return None

        estimates_bpm: List[float] = []
        pnrs: List[float] = []
        entropies: List[float] = []
        peak_ratios: List[float] = []
        for name, (freqs_b, psd_b) in zip(ch_names, ch_specs):
            pk_f, pnr = self._pick_peak_with_harmonic_guard(freqs_b, psd_b, ref_freq=None)
            ent, p1_p2 = self._compute_psd_clarity(psd_b)
            estimates_bpm.append(float(pk_f * 60.0))
            pnrs.append(float(pnr))
            entropies.append(ent)
            peak_ratios.append(p1_p2)

        fused_cmean, confidence, fuse_det = self.smart_consensus_fuse(
            ch_names,
            estimates_bpm,
            pnrs,
            spectral_entropies=entropies,
            peak_ratios=peak_ratios,
            return_details=True,
        )

        fused_rr = float(fused_cmean)
        f_geo_bpm = float(fused_cmean)
        if not self.profile.is_agc_clamped:
            geo_indices = (
                fuse_det["best_cluster_indices"]
                if fuse_det["cluster_size"] >= 3
                else list(range(len(ch_names)))
            )
            geo_res = self._compute_geometric_mean_psd(ch_names, ch_specs, geo_indices)
            if geo_res is not None:
                f_geo_arr, p_geo_arr = geo_res
                f_geo_hz, _ = self._pick_peak_with_harmonic_guard(
                    f_geo_arr, p_geo_arr, ref_freq=fused_cmean / 60.0
                )
                f_geo_bpm = float(f_geo_hz * 60.0)
                fused_rr = float(0.5 * fused_cmean + 0.5 * f_geo_bpm)

        fused_rr = float(np.clip(fused_rr, f_low * 60.0, f_high * 60.0))
        if not return_diagnostics:
            return fused_rr, confidence, pnrs

        cluster_ents = [entropies[i] for i in fuse_det["best_cluster_indices"] if 0 <= i < len(entropies)]
        mean_entropy = float(np.mean(cluster_ents)) if cluster_ents else 1.0
        diag = {
            "riv_estimates_bpm": {nm: round(val, 2) for nm, val in zip(ch_names, estimates_bpm)},
            "riv_pnrs": {nm: round(val, 2) for nm, val in zip(ch_names, pnrs)},
            "riv_std_bpm": round(float(fuse_det["riv_std_bpm"]), 3),
            "core3_std_bpm": round(float(fuse_det["core3_std_bpm"]), 3),
            "cluster_size": int(fuse_det["cluster_size"]),
            "cluster_std_bpm": round(float(fuse_det["cluster_std_bpm"]), 3),
            "f_geo_bpm": round(float(np.clip(f_geo_bpm, f_low * 60.0, f_high * 60.0)), 2),
            "mean_entropy": round(mean_entropy, 4),
        }
        return fused_rr, confidence, pnrs, diag

    def estimate(
        self,
        ppg_buffer: np.ndarray,
        is_filtered: bool = False,
        fs: Optional[float] = None,
        resp_signal: Optional[np.ndarray] = None,
        *,
        precomputed_fiducials: Optional[FiducialResult] = None,
        precomputed_template_sqi: Optional[BeatTemplateSQIResult] = None,
    ) -> Dict[str, Any]:
        """
        Estimate respiratory rate (bpm) from a PPG buffer using DSP-v2.1 consensus.
        """
        t0 = time.perf_counter()
        fs_val = float(fs) if fs is not None else self.fs
        buffer = np.asarray(ppg_buffer, dtype=np.float64)

        def _invalid(status_msg: str) -> Dict[str, Any]:
            return {
                "rr_bpm": 0.0,
                "confidence": 0.0,
                "is_valid": False,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "status": status_msg,
            }

        if buffer.ndim != 1 or len(buffer) == 0:
            return _invalid("INVALID_EMPTY")
        if not np.all(np.isfinite(buffer)):
            return _invalid("INVALID_NON_FINITE")
        if len(buffer) < int(round(15.0 * fs_val)):
            return _invalid("INVALID_SHORT_BUFFER")
        if float(np.std(buffer)) < 1e-5 or float(np.ptp(buffer)) < 1e-6:
            return _invalid("INVALID_FLATLINE")

        if not is_filtered:
            sqi_res = evaluate_sqi(buffer, fs=fs_val, profile=self.profile)
            if not sqi_res.is_valid:
                return _invalid(sqi_res.status)
            prep = preprocess_window(buffer, fs=fs_val)
            bp_sig = prep.bandpass
            resp_sig = prep.resp_preserved
        else:
            bp_sig = buffer
            resp_sig = (
                np.asarray(resp_signal, dtype=np.float64)
                if resp_signal is not None
                else buffer
            )

        # Fiducial detection + Beat-template SQI (reused when precomputed)
        try:
            fids = (
                precomputed_fiducials
                if precomputed_fiducials is not None
                else extract_all_fiducials(bp_sig, fs=fs_val, min_distance_sec=0.25)
            )
        except Exception as err:
            return _invalid(f"ERROR_FIDUCIALS: {err}")

        n_beats = len(fids.beats)
        if n_beats < 6:
            return _invalid("POOR_FIDUCIALS")

        tpl_res = (
            precomputed_template_sqi
            if precomputed_template_sqi is not None
            else compute_beat_template_sqi(
                bp_sig,
                fids.diastolic_troughs,
                fids.systolic_peaks,
                min_corr=self.profile.beat_template_min_corr,
            )
        )
        valid_beats = tpl_res.valid_mask
        min_clean_beats = max(6, int(0.25 * n_beats))
        if int(np.sum(valid_beats)) < min_clean_beats:
            relaxed = tpl_res.correlations >= 0.65
            if int(np.sum(relaxed)) >= min_clean_beats:
                valid_beats = relaxed
            else:
                return _invalid("POOR_BEAT_TEMPLATE_SQI")

        # Sub-sample a1_max_slope beat timestamps (seconds)
        t_a1 = np.asarray(fids.a1_sub_indices, dtype=np.float64) / fs_val
        peaks = fids.systolic_peaks[:n_beats]
        troughs = fids.diastolic_troughs[:n_beats]

        # 1. RIFV with ectopic cleaning + PCHIP interpolation
        dt_raw = np.diff(t_a1)
        valid_pairs = valid_beats[:-1] & valid_beats[1:]
        env_ok = (dt_raw >= 0.30) & (dt_raw <= 1.50)
        med_ok = np.zeros_like(env_ok)
        dt_clamped = np.clip(dt_raw, 0.30, 1.50)
        for i in range(len(dt_raw)):
            lo = max(0, i - 2)
            hi = min(len(dt_raw), i + 3)
            loc_med = float(np.median(dt_clamped[lo:hi]))
            if loc_med > 0 and abs(dt_raw[i] - loc_med) / loc_med <= 0.20:
                med_ok[i] = True

        valid_ibi = valid_pairs & env_ok & med_ok
        if int(np.sum(valid_ibi)) < 5:
            valid_ibi = env_ok & med_ok
        if int(np.sum(valid_ibi)) < 4:
            return _invalid("INSUFFICIENT_VALID_IBI")

        t_ibi = t_a1[1:]
        v_idx = np.where(valid_ibi)[0]
        if len(v_idx) < len(dt_raw):
            pchip = PchipInterpolator(t_ibi[v_idx], dt_raw[v_idx], extrapolate=False)
            dt_clean = pchip(t_ibi)
            nan_mask = ~np.isfinite(dt_clean)
            if np.any(nan_mask):
                dt_clean[nan_mask] = np.interp(t_ibi[nan_mask], t_ibi[v_idx], dt_raw[v_idx])
        else:
            dt_clean = dt_raw.copy()
        dt_clean = np.clip(dt_clean, 0.30, 1.50)
        rifv = 1.0 / dt_clean
        hr_hz = 1.0 / float(np.median(dt_raw[valid_ibi]))

        # 2. RPWV (50% systolic pulse width) on template-validated beats
        rpwv_vals = []
        rpwv_t = []
        for i, b in enumerate(fids.beats):
            if valid_beats[i]:
                w50 = _pulse_width_50(bp_sig, b.onset_idx, b.systolic_peak_idx, b.offset_idx, fs_val)
                rpwv_vals.append(w50)
                rpwv_t.append(t_a1[i])

        # 3. Amplitude RIVs from resp_sig (`0.08–8.0 Hz` when raw input)
        v_peaks = peaks[valid_beats]
        v_troughs = troughs[valid_beats]
        t_valid = t_a1[valid_beats]
        riav = np.maximum(resp_sig[v_peaks] - resp_sig[v_troughs], 1e-6)
        riiv = 0.5 * (resp_sig[v_peaks] + resp_sig[v_troughs])
        rissdv = np.abs(np.diff(resp_sig[v_peaks]))
        t_rissdv = t_valid[1:]

        channels: List[Tuple[str, np.ndarray, np.ndarray]] = [
            ("RIFV", rifv, t_ibi),
            ("RPWV", np.asarray(rpwv_vals, dtype=np.float64), np.asarray(rpwv_t, dtype=np.float64)),
            ("RIAV", riav, t_valid),
            ("RIIV", riiv, t_valid),
            ("RISSDV", rissdv, t_rissdv),
        ]

        # Resample RIV channels once onto 4 Hz grid
        resampled_channels: List[Tuple[str, np.ndarray]] = []
        for name, vals, t_s in channels:
            if float(self.profile.rr_weights.get(name, 0.0)) <= 0.0:
                continue
            resamp, _ = self.resample_4hz(vals, t_s)
            if len(resamp) >= 24:
                resampled_channels.append((name, resamp))

        if not resampled_channels:
            return _invalid("NO_VALID_RIV_CHANNELS")

        # RSA Nyquist guard: f_resp < HR / 2
        f_low_default, f_high_default = self.profile.resp_band_hz
        f_high = min(f_high_default, max(f_low_default + 0.05, 0.5 * hr_hz - 0.01))

        primary = self._evaluate_band(
            resampled_channels, f_low=f_low_default, f_high=f_high, return_diagnostics=True
        )
        if primary is None:
            return _invalid("NO_VALID_RIV_CHANNELS")
        dsp_rr, dsp_conf, _, dsp_diag = primary

        ext_low = float(self.profile.resp_high_pnr_lowcut_hz)
        if ext_low < f_low_default - 1e-6:
            ext = self._evaluate_band(
                resampled_channels, f_low=ext_low, f_high=f_high, return_diagnostics=True
            )
            if ext is not None:
                ext_rr, ext_conf, ext_pnrs, ext_diag = ext
                if ext_rr < f_low_default * 60.0:
                    ext_med_pnr = float(np.median(ext_pnrs)) if ext_pnrs else 0.0
                    ext_ent = float(ext_diag.get("mean_entropy", 1.0))
                    near_edge_ok = (
                        dsp_rr <= (f_low_default + 0.025) * 60.0
                        and ext_diag["cluster_size"] >= 3
                        and ext_diag["cluster_std_bpm"] <= 2.5
                        and ext_conf >= 0.65
                        and ext_med_pnr >= 6.0
                        and ext_ent <= 0.75
                    )
                    harmonic_slow_ok = (
                        abs(dsp_rr - 2.0 * ext_rr) <= 3.5
                        and ext_diag["cluster_size"] >= 4
                        and ext_diag["cluster_std_bpm"] <= 1.5
                        and ext_conf >= 0.70
                        and ext_conf > dsp_conf + 0.10
                        and ext_med_pnr >= 15.0
                        and ext_ent <= 0.70
                    )
                    if near_edge_ok or harmonic_slow_ok:
                        dsp_rr, dsp_conf, dsp_diag = ext_rr, ext_conf, ext_diag

        fused_rr = float(dsp_rr)
        confidence = float(dsp_conf)

        if (
            self.enable_temporal_smoothing
            and self.previous_rr is not None
            and confidence >= self.ema_min_confidence
        ):
            fused_rr = float(
                self.ema_alpha * fused_rr + (1.0 - self.ema_alpha) * self.previous_rr
            )

        has_core3 = all(k in dsp_diag["riv_estimates_bpm"] for k in ("RIAV", "RIIV", "RIFV"))
        agree_sd = float(dsp_diag["core3_std_bpm"] if has_core3 else dsp_diag["riv_std_bpm"])
        smart_fusion_accepted = bool(
            dsp_diag["cluster_size"] >= self.smart_fusion_min_agree
            and agree_sd <= self.smart_fusion_max_sd_bpm
            and float(tpl_res.valid_ratio) >= self.smart_fusion_min_template_sqi
        )
        if not self.profile.is_agc_clamped:
            sd_factor = float(np.exp(-0.5 * (agree_sd / max(self.smart_fusion_max_sd_bpm, 1e-6)) ** 2))
            confidence = float(np.clip(0.50 * dsp_conf + 0.30 * sd_factor + 0.20 * float(tpl_res.valid_ratio), 0.0, 1.0))

        status = "VALID"
        is_valid = True
        if self.enable_smart_fusion_gating and not smart_fusion_accepted:
            is_valid = False
            status = "LOW_SMART_FUSION_CONSENSUS"
        elif self.min_confidence > 0.0 and confidence < self.min_confidence:
            is_valid = False
            status = "LOW_CONFIDENCE_GATED"
        elif confidence < 0.05:
            is_valid = False
            status = "LOW_CONFIDENCE"
        elif confidence < 0.15:
            status = "LOW_CONFIDENCE"

        if is_valid and self.enable_temporal_smoothing:
            self.previous_rr = fused_rr

        return {
            "rr_bpm": round(fused_rr, 2),
            "confidence": round(confidence, 4),
            "is_valid": is_valid,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "status": status,
            "smart_fusion_accepted": smart_fusion_accepted,
            "riv_estimates_bpm": dsp_diag["riv_estimates_bpm"],
            "riv_pnrs": dsp_diag["riv_pnrs"],
            "riv_std_bpm": dsp_diag["riv_std_bpm"],
            "core3_std_bpm": dsp_diag["core3_std_bpm"],
            "cluster_size": dsp_diag["cluster_size"],
            "cluster_std_bpm": dsp_diag["cluster_std_bpm"],
            "f_geo_bpm": dsp_diag["f_geo_bpm"],
            "template_pass_ratio": round(float(tpl_res.valid_ratio), 4),
        }


__all__ = ["RRMode", "RREstimator", "compute_burg_psd"]
