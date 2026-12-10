"""
Standalone Real-World Unseen-Subject BP Deployment Estimator
(`blood_pressure.bp_deploy_estimator`).

Defaults to `sensor_profile="max30102"` (right index fingertip, sitting resting state),
uses the canonical 107-feature extractor + Top-20 RReliefF selection, and supports
pure-Python inference for both exported XGBoost (`model_*_deploy.json`) and Ridge
Regression (`model_*_deploy_ridge.json`) deployment models without requiring
scikit-learn or xgboost at edge runtime.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union
import numpy as np

from .bp_feature_extraction import FEATURE_NAMES_107, extract_107_features_from_window
from ..core.morphology import FiducialResult
from ..core.profiles import SensorProfile, get_sensor_profile
from ..core.sqi import BeatTemplateSQIResult, evaluate_sqi

_SUPPORTED_ALGORITHMS = ("blend", "ridge", "xgboost")


class BPDeployEstimator:
    """Standalone Pure-Python Deployment Estimator for Resting Sitting MAX30102 BP."""

    def __init__(
        self,
        sensor_profile: Union[str, SensorProfile] = "max30102",
        model_dir: Optional[Union[str, Path]] = None,
        use_pure_python: bool = True,
        fs: float = 200.0,
        algorithm: Optional[str] = None,
    ) -> None:
        self.profile: SensorProfile = get_sensor_profile(sensor_profile)
        self.fs = float(fs)
        # Pure-Python evaluation is always used on edge deployment (zero xgboost dependency)
        self.use_pure_python = bool(use_pure_python)

        if model_dir is None:
            self.model_dir = Path(__file__).resolve().parent / "models"
        else:
            self.model_dir = Path(model_dir)

        self.metadata_path = self.model_dir / "model_metadata_deploy.json"
        self.metadata: Dict[str, Any] = {}
        self.algorithm: str = "blend"
        self.sbp_indices: Optional[List[int]] = None
        self.dbp_indices: Optional[List[int]] = None
        self._needed_features: Optional[Set[str]] = None
        self.sbp_cal_slope: float = 1.0
        self.sbp_cal_intercept: float = 0.0
        self.dbp_cal_slope: float = 1.0
        self.dbp_cal_intercept: float = 0.0

        # XGBoost state
        self.base_score_sbp: float = 120.0
        self.base_score_dbp: float = 80.0
        self.trees_sbp: List[Dict[str, Any]] = []
        self.trees_dbp: List[Dict[str, Any]] = []

        # Ridge state
        self.ridge_sbp: Optional[Dict[str, Any]] = None
        self.ridge_dbp: Optional[Dict[str, Any]] = None

        # Blend weights (weight on Ridge; 1 - w on XGBoost)
        self.sbp_blend_w_ridge: float = 0.5
        self.dbp_blend_w_ridge: float = 0.5

        self._load_metadata(algorithm_override=algorithm)
        self._load_models()

    def _load_metadata(self, algorithm_override: Optional[str] = None) -> None:
        if not self.metadata and self.metadata_path.exists():
            with open(self.metadata_path, "r", encoding="utf-8") as f:
                self.metadata = json.load(f)
        if algorithm_override is not None:
            algo = algorithm_override.strip().lower()
        else:
            algo = str(self.metadata.get("winning_algorithm", "blend")).strip().lower()
        if algo not in _SUPPORTED_ALGORITHMS:
            raise ValueError(
                f"Unsupported deployment algorithm '{algo}'; expected 'xgboost', 'ridge', or 'blend'."
            )
        self.algorithm = algo

        algo_cfg = self.metadata.get("algorithms", {}).get(algo, {})
        self.sbp_blend_w_ridge = float(algo_cfg.get("sbp_blend_w_ridge", self.metadata.get("sbp_blend_w_ridge", 0.5)))
        self.dbp_blend_w_ridge = float(algo_cfg.get("dbp_blend_w_ridge", self.metadata.get("dbp_blend_w_ridge", 0.5)))
        s_idx = algo_cfg.get("sbp_selected_indices", self.metadata.get("sbp_selected_indices"))
        d_idx = algo_cfg.get("dbp_selected_indices", self.metadata.get("dbp_selected_indices"))
        if s_idx is not None:
            self.sbp_indices = [int(i) for i in s_idx]
        if d_idx is not None:
            self.dbp_indices = [int(i) for i in d_idx]

        all_names = self.metadata.get("all_feature_names", FEATURE_NAMES_107)
        if self.sbp_indices and self.dbp_indices and len(all_names) == len(FEATURE_NAMES_107):
            needed: Set[str] = set()
            for idx in self.sbp_indices + self.dbp_indices:
                if 0 <= idx < len(all_names):
                    needed.add(str(all_names[idx]))
            self._needed_features = needed
        else:
            self._needed_features = None

        self.sbp_cal_slope = float(algo_cfg.get("sbp_cal_slope", self.metadata.get("sbp_cal_slope", 1.0)))
        self.sbp_cal_intercept = float(algo_cfg.get("sbp_cal_intercept", self.metadata.get("sbp_cal_intercept", 0.0)))
        self.dbp_cal_slope = float(algo_cfg.get("dbp_cal_slope", self.metadata.get("dbp_cal_slope", 1.0)))
        self.dbp_cal_intercept = float(algo_cfg.get("dbp_cal_intercept", self.metadata.get("dbp_cal_intercept", 0.0)))

    @staticmethod
    def _parse_xgb_trees(json_path: Path) -> Tuple[float, List[Dict[str, Any]]]:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        base_score_str = str(
            data.get("learner", {}).get("learner_model_param", {}).get("base_score", "0.5")
        )
        base_score = float(base_score_str.strip("[]"))
        trees = data.get("learner", {}).get("gradient_booster", {}).get("model", {}).get("trees", [])
        for tree in trees:
            if "split_conditions" in tree:
                tree["split_conditions"] = [np.float32(s) for s in tree.get("split_conditions", [])]
        return base_score, trees

    @staticmethod
    def _parse_ridge_json(json_path: Path) -> Dict[str, Any]:
        with open(json_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return {
            "medians": np.asarray(raw["medians"], dtype=np.float64),
            "center": np.asarray(raw["center"], dtype=np.float64),
            "scale": np.asarray(raw["scale"], dtype=np.float64),
            "clip_z": float(raw["clip_z"]),
            "coef": np.asarray(raw["coef"], dtype=np.float64),
            "intercept": float(raw["intercept"]),
        }

    def _load_models(self) -> None:
        if self.algorithm in ("xgboost", "blend"):
            sbp_path = self.model_dir / "model_sbp_deploy.json"
            dbp_path = self.model_dir / "model_dbp_deploy.json"
            if not self.trees_sbp and sbp_path.exists():
                self.base_score_sbp, self.trees_sbp = self._parse_xgb_trees(sbp_path)
            if not self.trees_dbp and dbp_path.exists():
                self.base_score_dbp, self.trees_dbp = self._parse_xgb_trees(dbp_path)
        if self.algorithm in ("ridge", "blend"):
            sbp_path = self.model_dir / "model_sbp_deploy_ridge.json"
            dbp_path = self.model_dir / "model_dbp_deploy_ridge.json"
            if self.ridge_sbp is None and sbp_path.exists():
                self.ridge_sbp = self._parse_ridge_json(sbp_path)
            if self.ridge_dbp is None and dbp_path.exists():
                self.ridge_dbp = self._parse_ridge_json(dbp_path)

    def set_algorithm(self, algorithm: str) -> None:
        """Switch inference algorithm between 'blend', 'ridge', and 'xgboost'."""
        self._load_metadata(algorithm_override=algorithm)
        self._load_models()

    @property
    def is_loaded(self) -> bool:
        has_xgb = bool(self.trees_sbp) and bool(self.trees_dbp)
        has_rdg = self.ridge_sbp is not None and self.ridge_dbp is not None
        if self.algorithm == "xgboost":
            return has_xgb
        if self.algorithm == "ridge":
            return has_rdg
        return has_xgb and has_rdg

    @staticmethod
    def _evaluate_single_tree(x: np.ndarray, tree: Dict[str, Any]) -> float:
        if not isinstance(x, np.ndarray) or x.dtype != np.float32:
            x = np.asarray(x, dtype=np.float32)
        left = tree["left_children"]
        right = tree["right_children"]
        feat_indices = tree["split_indices"]
        splits = tree["split_conditions"]
        default_left = tree["default_left"]
        n_feats = len(x)
        node = 0
        while left[node] != -1:
            feat_idx = feat_indices[node]
            v = x[feat_idx] if feat_idx < n_feats else np.nan
            if np.isnan(v):
                node = left[node] if default_left[node] else right[node]
            elif v < splits[node]:
                node = left[node]
            else:
                node = right[node]
        return float(splits[node])

    def _predict_trees(self, x: np.ndarray, trees: List[Dict[str, Any]], base_score: float) -> float:
        x_f32 = np.asarray(x, dtype=np.float32)
        val = np.float32(base_score)
        for tree in trees:
            val += np.float32(self._evaluate_single_tree(x_f32, tree))
        return float(val)

    def _apply_calibration(self, preds: np.ndarray, target: str) -> np.ndarray:
        if "sbp" in target.lower():
            slope, intercept = self.sbp_cal_slope, self.sbp_cal_intercept
        else:
            slope, intercept = self.dbp_cal_slope, self.dbp_cal_intercept
        if slope != 1.0 or intercept != 0.0:
            return slope * preds + intercept
        return preds

    def _slice_features(self, X_arr: np.ndarray, target: str) -> np.ndarray:
        indices = self.sbp_indices if "sbp" in target.lower() else self.dbp_indices
        if not indices:
            return X_arr
        expected_k = len(indices)
        expected_full = len(self.metadata.get("all_feature_names", [])) or 107
        n_cols = X_arr.shape[1]
        if n_cols == expected_k:
            return X_arr
        if n_cols == expected_full and max(indices) < n_cols:
            return X_arr[:, indices]
        raise ValueError(
            f"Expected {expected_k} (or {expected_full}) features for target '{target}', got {n_cols}."
        )

    @staticmethod
    def _predict_ridge_array(X_sel: np.ndarray, ridge_state: Dict[str, Any]) -> np.ndarray:
        X_f64 = np.asarray(X_sel, dtype=np.float64)
        medians = ridge_state["medians"]
        X_imp = np.where(np.isfinite(X_f64), X_f64, medians[np.newaxis, :])
        z = (X_imp - ridge_state["center"][np.newaxis, :]) / ridge_state["scale"][np.newaxis, :]
        z = np.clip(z, -ridge_state["clip_z"], ridge_state["clip_z"])
        return np.asarray(z @ ridge_state["coef"] + ridge_state["intercept"], dtype=np.float64)

    def predict_pure_python(self, X: np.ndarray, target: str = "sbp") -> np.ndarray:
        """Pure-Python/NumPy prediction matching native XGBoost, Ridge, or their blend."""
        X_arr = np.asarray(X, dtype=np.float64 if self.algorithm in ("ridge", "blend") else np.float32)
        if X_arr.ndim == 1:
            X_arr = X_arr.reshape(1, -1)

        X_sel = self._slice_features(X_arr, target=target)
        is_sbp = "sbp" in target.lower()
        default_val = 120.0 if is_sbp else 80.0

        def _pred_rdg() -> np.ndarray:
            state = self.ridge_sbp if is_sbp else self.ridge_dbp
            if state is None:
                return np.full(X_sel.shape[0], default_val, dtype=np.float64)
            return self._predict_ridge_array(X_sel, state)

        def _pred_xgb_py() -> np.ndarray:
            base_score, trees = (
                (self.base_score_sbp, self.trees_sbp) if is_sbp else (self.base_score_dbp, self.trees_dbp)
            )
            if not trees:
                return np.full(X_sel.shape[0], default_val, dtype=np.float64)
            X_f32 = np.asarray(X_sel, dtype=np.float32)
            out = np.zeros(X_f32.shape[0], dtype=np.float64)
            for i in range(X_f32.shape[0]):
                out[i] = self._predict_trees(X_f32[i], trees, base_score)
            return out

        if self.algorithm == "ridge":
            preds = _pred_rdg()
        elif self.algorithm == "xgboost":
            preds = _pred_xgb_py()
        else:
            w_r = self.sbp_blend_w_ridge if is_sbp else self.dbp_blend_w_ridge
            preds = w_r * _pred_rdg() + (1.0 - w_r) * _pred_xgb_py()
        return self._apply_calibration(preds, target=target)

    def predict(self, X: np.ndarray, target: str = "sbp") -> np.ndarray:
        """Predicts SBP or DBP using pure-Python tree/Ridge evaluation."""
        return self.predict_pure_python(X, target=target)

    def estimate(
        self,
        ppg_buffer: np.ndarray,
        is_filtered: bool = False,
        fs: Optional[float] = None,
        demographics: Optional[Dict[str, Any]] = None,
        *,
        age: Optional[float] = None,
        gender: Optional[Union[float, int, str]] = None,
        height: Optional[float] = None,
        weight: Optional[float] = None,
        bmi: Optional[float] = None,
        precomputed_107: Optional[np.ndarray] = None,
        precomputed_z_sig: Optional[np.ndarray] = None,
        precomputed_fiducials: Optional[FiducialResult] = None,
        precomputed_template_sqi: Optional[BeatTemplateSQIResult] = None,
    ) -> Dict[str, Any]:
        """Estimates sitting resting BP (SBP, DBP, MAP, PP) from a fingertip MAX30102 PPG buffer."""
        t0 = time.perf_counter()
        fs_val = float(fs) if fs is not None else self.fs

        def _invalid(status_msg: str) -> Dict[str, Any]:
            return {
                "sbp_mmHg": 0.0,
                "dbp_mmHg": 0.0,
                "map_mmHg": 0.0,
                "pp_mmHg": 0.0,
                "is_valid": False,
                "algorithm": self.algorithm,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "status": status_msg,
            }

        try:
            buf = np.asarray(ppg_buffer, dtype=np.float64)
        except Exception:
            return _invalid("INVALID_INPUT_TYPE")

        if buf.ndim != 1:
            return _invalid("INVALID_DIMENSION")
        if len(buf) < int(round(fs_val * 2.0)):
            return _invalid("BUFFER_TOO_SHORT")
        if not np.all(np.isfinite(buf)):
            return _invalid("NON_FINITE_INPUT")
        if float(np.std(buf)) < 1e-4:
            return _invalid("SQI_FLATLINE_REJECTED")

        if not is_filtered:
            sqi_res = evaluate_sqi(buf, fs=fs_val, profile=self.profile)
            if not sqi_res.is_valid:
                return _invalid(f"SQI_REJECTED: {sqi_res.status}")

        if not self.is_loaded:
            return _invalid("MODELS_NOT_LOADED")

        merged_demo: Dict[str, Any] = dict(demographics) if demographics else {}
        if age is not None:
            merged_demo["age"] = age
        if gender is not None:
            merged_demo["gender"] = gender
        if height is not None:
            merged_demo["height"] = height
        if weight is not None:
            merged_demo["weight"] = weight
        if bmi is not None:
            merged_demo["bmi"] = bmi

        try:
            if precomputed_107 is not None:
                feat_vec = np.asarray(precomputed_107, dtype=np.float64)
            else:
                feat_vec = extract_107_features_from_window(
                    buf,
                    fs=fs_val,
                    as_dict=False,
                    is_filtered=is_filtered,
                    demographics=merged_demo if merged_demo else None,
                    precomputed_z_sig=precomputed_z_sig,
                    precomputed_fiducials=precomputed_fiducials,
                    precomputed_template_sqi=precomputed_template_sqi,
                    feature_subset=self._needed_features,
                )
        except Exception as err:
            return _invalid(f"FEATURE_EXTRACTION_ERROR: {err}")

        feat_vec = np.where(np.isinf(feat_vec), np.nan, feat_vec)
        x_in = feat_vec.reshape(1, -1)

        raw_sbp = float(self.predict(x_in, target="sbp")[0])
        raw_dbp = float(self.predict(x_in, target="dbp")[0])

        sbp_val = float(np.clip(raw_sbp, 70.0, 220.0))
        dbp_val = float(np.clip(raw_dbp, 40.0, 140.0))
        if sbp_val <= dbp_val + 10.0:
            if dbp_val + 10.0 <= 220.0:
                sbp_val = dbp_val + 10.0
            else:
                dbp_val = sbp_val - 10.0

        pp_val = float(sbp_val - dbp_val)
        map_val = float(dbp_val + pp_val / 3.0)

        return {
            "sbp_mmHg": sbp_val,
            "dbp_mmHg": dbp_val,
            "map_mmHg": map_val,
            "pp_mmHg": pp_val,
            "is_valid": True,
            "algorithm": self.algorithm,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "status": "VALID",
        }


BPEstimator = BPDeployEstimator

__all__ = ["BPDeployEstimator", "BPEstimator"]
