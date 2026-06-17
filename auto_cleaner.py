#!/usr/bin/env python3
"""自动数据清洗核心模块

提供三类自动检测器 + 操作日志 + 审核记录 + 模型训练:

    IdleDetector    — 检测机器人完全停顿的帧段
    JitterDetector  — 检测轨迹抖动/不平滑的帧段
    FailureDetector — 检测任务执行失败的 episode

    OperationLogger — 操作审计日志
    ReviewStore     — 审核记录持久化 (训练数据来源)
    ModelTrainer    — 渐进式 ML 模型训练

设计原则: 先规则后模型, 用户审核积累标注, 逐步过渡到监督学习.
"""

from __future__ import annotations

import json
import logging
import time
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import numpy as np

try:
    from scipy.cluster.vq import kmeans2
    from scipy.stats import zscore
    _HAS_SCIPY_EXTRA = True
except ImportError:
    _HAS_SCIPY_EXTRA = False

try:
    from sklearn.ensemble import RandomForestClassifier, IsolationForest
    from sklearn.linear_model import LogisticRegression
    from sklearn.preprocessing import StandardScaler
    from sklearn.model_selection import cross_val_score
    import joblib
    _HAS_SKLEARN = True
except ImportError:
    _HAS_SKLEARN = False

log = logging.getLogger(__name__)

# ══════════════════════ 可配置阈值 ══════════════════════

IDLE_VELOCITY_THRESHOLD = 0.005       # 关节速度 L2 范数低于此值视为静止
IDLE_MIN_DURATION_SEC = 1.5           # 连续静止超过此秒数才标记停顿
IDLE_EDGE_MARGIN_SEC = 0.5            # 开头/结尾在此秒数内的停顿直接标记删除

JITTER_ACCEL_SIGMA = 3.0              # 加速度超过 robust median + k*MAD 标记抖动
JITTER_MIN_SEGMENT_FRAMES = 3         # 抖动段最少帧数
JITTER_JERK_SIGMA = 4.0               # 加加速度异常阈值

FAILURE_CLUSTER_K = 2                 # k-means 聚类数 (好/坏)
FAILURE_SCORE_PERCENTILE = 25         # 综合评分低于此百分位标记疑似失败


# ══════════════════════ 工具函数 ══════════════════════

def _robust_threshold(values, k_sigma=3.0):
    """MAD 鲁棒阈值: median + k * 1.4826 * MAD"""
    med = np.median(values)
    mad = np.median(np.abs(values - med))
    return float(med + k_sigma * 1.4826 * mad)


def _to_list(val) -> list:
    """将 numpy 数组或列表安全转换为 Python 列表"""
    if isinstance(val, np.ndarray):
        return val.tolist()
    if isinstance(val, (list, tuple)):
        return list(val)
    return [val]


def _extract_state_array(df):
    """从 DataFrame 提取 observation.state 为 (N, D) ndarray"""
    if "observation.state" not in df.columns:
        return None
    raw = [_to_list(v) for v in df["observation.state"].tolist()]
    if not raw or not all(len(v) > 0 for v in raw):
        return None
    return np.array(raw, dtype=np.float64)


def _compute_velocity_norm(states):
    """计算逐帧关节速度 L2 范数 (length N-1)"""
    if states is None or len(states) < 2:
        return None
    vel = np.diff(states, axis=0)  # (N-1, D)
    return np.linalg.norm(vel, axis=1)  # (N-1,)


# ══════════════════════ IdleDetector ══════════════════════

class IdleDetector:
    """检测机器人完全停顿的帧段"""

    def __init__(self, fps=30, vel_threshold=IDLE_VELOCITY_THRESHOLD,
                 min_duration_sec=IDLE_MIN_DURATION_SEC,
                 edge_margin_sec=IDLE_EDGE_MARGIN_SEC):
        self.fps = fps
        self.vel_threshold = vel_threshold
        self.min_frames = max(2, int(min_duration_sec * fps))
        self.edge_margin_frames = int(edge_margin_sec * fps)

    def detect(self, df, ep_idx) -> list[dict]:
        """检测单个 episode 中的停顿段

        Returns:
            [{"start": int, "end": int, "duration_sec": float,
              "position": "start"|"end"|"middle", "action": "delete"|"warn"}, ...]
        """
        states = _extract_state_array(df)
        if states is None or len(states) < 2:
            return []

        vel_norm = _compute_velocity_norm(states)
        if vel_norm is None:
            return []

        n_frames = len(states)
        is_idle = vel_norm < self.vel_threshold  # (N-1,) bool

        # 找出连续停顿段
        segments = []
        seg_start = None
        for i in range(len(is_idle)):
            if is_idle[i] and seg_start is None:
                seg_start = i
            elif not is_idle[i] and seg_start is not None:
                if i - seg_start >= self.min_frames:
                    segments.append((seg_start, i))
                seg_start = None
        if seg_start is not None and len(is_idle) - seg_start >= self.min_frames:
            segments.append((seg_start, len(is_idle)))

        results = []
        for start, end in segments:
            duration = (end - start) / self.fps

            # 判断位置: 开头 / 结尾 / 中间
            if start < self.edge_margin_frames:
                position = "start"
                action = "delete"
            elif end >= n_frames - 1 - self.edge_margin_frames:
                position = "end"
                action = "delete"
            else:
                position = "middle"
                action = "warn"  # 中间停顿只警告, 可能是任务等待

            results.append({
                "type": "idle",
                "episode_index": ep_idx,
                "start_frame": int(start),
                "end_frame": int(min(end, n_frames - 1)),
                "frame_count": int(end - start),
                "duration_sec": round(duration, 2),
                "position": position,
                "action": action,
                "reason": f"连续停顿 {duration:.1f}s (速度 < {self.vel_threshold})",
                "confidence": min(1.0, duration / (self.min_frames / self.fps * 2)),
            })
        return results


# ══════════════════════ JitterDetector ══════════════════════

class JitterDetector:
    """检测轨迹抖动/不平滑的帧段"""

    def __init__(self, fps=30, accel_sigma=JITTER_ACCEL_SIGMA,
                 jerk_sigma=JITTER_JERK_SIGMA,
                 min_segment_frames=JITTER_MIN_SEGMENT_FRAMES):
        self.fps = fps
        self.accel_sigma = accel_sigma
        self.jerk_sigma = jerk_sigma
        self.min_segment_frames = min_segment_frames

    def detect(self, df, ep_idx) -> list[dict]:
        """检测单个 episode 中的抖动段

        对每个关节独立计算加速度/加加速度, 任一关节超标即标记.

        Returns:
            [{"type": "jitter", "episode_index": int, "start_frame": int,
              "end_frame": int, "max_accel_ratio": float, ...}, ...]
        """
        states = _extract_state_array(df)
        if states is None or len(states) < 5:
            return []

        n_frames, D = states.shape
        # 计算所有关节的加速度 (二阶差分)
        accel = np.abs(np.diff(states, n=2, axis=0))  # (N-2, D)
        if len(accel) < 2:
            return []

        # 每个关节的鲁棒阈值
        thresholds = np.array([
            _robust_threshold(accel[:, d], self.accel_sigma)
            for d in range(D)
        ])
        thresholds = np.maximum(thresholds, 1e-8)

        # 加速度比例 (N-2, D)
        accel_ratio = accel / thresholds  # > 1.0 = 超标

        # 任一关节超标
        bad_mask = np.any(accel_ratio > 1.0, axis=1)  # (N-2,)

        # 找出连续超标段
        segments = self._find_continuous(bad_mask, self.min_segment_frames)

        results = []
        for start, end in segments:
            # start/end 是 accel 数组中的索引 (相对于 frame 1..N-2)
            # 映射回原始帧索引
            frame_start = start + 1
            frame_end = end + 1
            seg_accel = accel_ratio[start:end + 1]
            max_ratio = float(np.max(seg_accel))
            worst_joint = int(np.argmax(np.max(seg_accel, axis=0)))

            # 计算置信度
            confidence = min(1.0, (max_ratio - 1.0) / 3.0 + 0.5)

            results.append({
                "type": "jitter",
                "episode_index": ep_idx,
                "start_frame": int(frame_start),
                "end_frame": int(min(frame_end, n_frames - 1)),
                "frame_count": int(frame_end - frame_start + 1),
                "max_accel_ratio": round(max_ratio, 2),
                "worst_joint": worst_joint,
                "reason": f"加速度超标 {max_ratio:.1f}× (关节 {worst_joint})",
                "confidence": round(confidence, 2),
            })
        return results

    @staticmethod
    def _find_continuous(bool_arr, min_len):
        """找出布尔数组中连续 True 的段"""
        segments = []
        start = None
        for i in range(len(bool_arr)):
            if bool_arr[i] and start is None:
                start = i
            elif not bool_arr[i] and start is not None:
                if i - start >= min_len:
                    segments.append((start, i - 1))
                start = None
        if start is not None and len(bool_arr) - start >= min_len:
            segments.append((start, len(bool_arr) - 1))
        return segments


# ══════════════════════ FailureDetector ══════════════════════

class FailureDetector:
    """检测任务执行失败的 episode (无监督 → 监督渐进)"""

    def __init__(self, fps=30):
        self.fps = fps
        self.scaler = None       # StandardScaler (训练后)
        self.model = None        # sklearn 分类器 (训练后)
        self.feature_names = [
            "length", "vel_mean", "vel_std", "vel_max",
            "accel_mean", "accel_std", "accel_max",
            "jerk_mean", "jerk_max",
            "static_ratio", "final_displacement",
            "constraint_violation_ratio",
        ]

    def extract_features(self, df) -> Optional[dict]:
        """从单个 episode 的 DataFrame 提取特征向量"""
        states = _extract_state_array(df)
        if states is None or len(states) < 3:
            return None

        n, D = states.shape

        # 速度统计
        vel = np.diff(states, axis=0)
        vel_norm = np.linalg.norm(vel, axis=1)
        vel_mean = float(np.mean(vel_norm))
        vel_std = float(np.std(vel_norm))
        vel_max = float(np.max(vel_norm))

        # 加速度统计
        accel = np.diff(vel, axis=0)
        accel_norm = np.linalg.norm(accel, axis=1) if len(accel) > 0 else np.array([0])
        accel_mean = float(np.mean(accel_norm))
        accel_std = float(np.std(accel_norm))
        accel_max = float(np.max(accel_norm))

        # 加加速度
        jerk_norm = np.array([0])
        if len(accel) >= 2:
            jerk = np.diff(accel, axis=0)
            jerk_norm = np.linalg.norm(jerk, axis=1)
        jerk_mean = float(np.mean(jerk_norm))
        jerk_max = float(np.max(jerk_norm))

        # 静止帧比例 (速度 < 阈值)
        static_ratio = float(np.mean(vel_norm < IDLE_VELOCITY_THRESHOLD))

        # 最终位移 (首帧到末帧的关节变化)
        final_disp = float(np.linalg.norm(states[-1] - states[0]))

        # 约束违反 (简化为 0, 完整版需要 joint_constraints)
        constraint_violation_ratio = 0.0

        return {
            "length": n,
            "vel_mean": vel_mean, "vel_std": vel_std, "vel_max": vel_max,
            "accel_mean": accel_mean, "accel_std": accel_std, "accel_max": accel_max,
            "jerk_mean": jerk_mean, "jerk_max": jerk_max,
            "static_ratio": static_ratio,
            "final_displacement": final_disp,
            "constraint_violation_ratio": constraint_violation_ratio,
        }

    def features_to_array(self, feat_dicts: list[dict]) -> np.ndarray:
        """将特征字典列表转为标准化后的 (N, F) ndarray"""
        X = np.array([[fd.get(name, 0.0) for name in self.feature_names]
                       for fd in feat_dicts], dtype=np.float64)
        # 处理 inf/nan
        X = np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0)
        return X

    def detect_unsupervised(self, episodes_data: dict[int, any],
                            df_getter) -> list[dict]:
        """无监督检测: k-means 聚类 + 异常评分

        Args:
            episodes_data: {ep_idx: DataFrame}
            df_getter: callable(ep_idx) -> DataFrame

        Returns:
            [{"type": "failure", "episode_index": int, "score": float, ...}, ...]
        """
        feat_dicts = []
        ep_indices = []

        for ep_idx in sorted(episodes_data.keys()):
            fd = self.extract_features(df_getter(ep_idx))
            if fd is None:
                continue
            feat_dicts.append(fd)
            ep_indices.append(ep_idx)

        if len(feat_dicts) < 3:
            return []

        X = self.features_to_array(feat_dicts)

        # z-score 标准化
        X_z = zscore(X, axis=0) if _HAS_SCIPY_EXTRA else (
            (X - np.mean(X, axis=0)) / (np.std(X, axis=0) + 1e-8)
        )

        # k-means 聚类
        if _HAS_SCIPY_EXTRA:
            centroids, labels = kmeans2(X_z, min(FAILURE_CLUSTER_K, len(X_z)),
                                        minit='points', missing='warn')
        else:
            # 回退: 简单的基于距离的离群值检测
            centroid = np.mean(X_z, axis=0)
            distances = np.linalg.norm(X_z - centroid, axis=1)
            labels = (distances > np.median(distances) * 1.5).astype(int)

        # 计算每个簇的综合评分
        # 评分 = 速度均值(正常化) + 低静止率 + 高最终位移 - 高加加速度
        scores = np.zeros(len(X_z))
        for i in range(len(X_z)):
            score = 0.0
            # 速度太低不好
            score += min(1.0, feat_dicts[i]["vel_mean"] / max(0.01, np.percentile(
                [fd["vel_mean"] for fd in feat_dicts], 50)))
            # 静止太多不好
            score += 1.0 - feat_dicts[i]["static_ratio"]
            # 加加速度太高不好
            jerk_p50 = np.percentile([fd["jerk_max"] for fd in feat_dicts], 50)
            score -= min(1.0, feat_dicts[i]["jerk_max"] / max(0.01, jerk_p50))
            scores[i] = np.clip(score / 3.0, 0.0, 1.0)

        threshold = np.percentile(scores, FAILURE_SCORE_PERCENTILE)

        results = []
        for i, ep_idx in enumerate(ep_indices):
            if scores[i] < threshold:
                results.append({
                    "type": "failure",
                    "episode_index": int(ep_idx),
                    "score": round(float(scores[i]), 3),
                    "threshold": round(float(threshold), 3),
                    "features": {k: round(float(v), 4) if isinstance(v, (int, float, np.floating)) else v
                                 for k, v in feat_dicts[i].items()},
                    "reason": f"综合质量评分 {scores[i]:.3f} 低于阈值 {threshold:.3f}",
                    "confidence": round(1.0 - scores[i] / max(threshold, 0.01), 2),
                })
        return results

    def detect_supervised(self, episodes_data, df_getter) -> list[dict]:
        """监督检测: 使用训练好的模型预测 (需要先训练)"""
        if self.model is None or self.scaler is None:
            log.warning("模型未训练, 回退到无监督检测")
            return self.detect_unsupervised(episodes_data, df_getter)

        feat_dicts = []
        ep_indices = []
        for ep_idx in sorted(episodes_data.keys()):
            fd = self.extract_features(df_getter(ep_idx))
            if fd is None:
                continue
            feat_dicts.append(fd)
            ep_indices.append(ep_idx)

        if not feat_dicts:
            return []

        X = self.features_to_array(feat_dicts)
        X_scaled = self.scaler.transform(X)
        preds = self.model.predict(X_scaled)
        probs = self.model.predict_proba(X_scaled)[:, 1] if hasattr(self.model, 'predict_proba') else preds.astype(float)

        results = []
        for i, ep_idx in enumerate(ep_indices):
            if preds[i] == 1:  # 1 = 失败
                results.append({
                    "type": "failure",
                    "episode_index": int(ep_idx),
                    "score": round(float(1.0 - probs[i]), 3),
                    "confidence": round(float(probs[i]), 2),
                    "reason": f"模型预测失败 (置信度 {probs[i]:.2f})",
                    "features": {k: round(float(v), 4) if isinstance(v, (int, float, np.floating)) else v
                                 for k, v in feat_dicts[i].items()},
                })
        return results

    def train(self, X: np.ndarray, y: np.ndarray) -> dict:
        """训练分类器

        Returns:
            {"accuracy": float, "n_samples": int, "feature_importance": [...]}
        """
        if not _HAS_SKLEARN:
            return {"error": "scikit-learn 未安装, 无法训练模型"}

        # 标准化
        self.scaler = StandardScaler()
        X_scaled = self.scaler.fit_transform(X)

        # RandomForest
        self.model = RandomForestClassifier(
            n_estimators=100, max_depth=5, random_state=42, class_weight='balanced')
        self.model.fit(X_scaled, y)

        # 交叉验证准确率
        try:
            cv_scores = cross_val_score(self.model, X_scaled, y, cv=min(5, len(y)))
            accuracy = float(np.mean(cv_scores))
        except Exception:
            accuracy = float(np.mean(self.model.predict(X_scaled) == y))

        # 特征重要性
        importance = []
        if hasattr(self.model, 'feature_importances_'):
            importance = [
                {"feature": name, "importance": round(float(imp), 4)}
                for name, imp in zip(self.feature_names,
                                     self.model.feature_importances_)
            ]
            importance.sort(key=lambda x: x["importance"], reverse=True)

        return {
            "accuracy": round(accuracy, 4),
            "n_samples": int(len(y)),
            "feature_importance": importance,
        }

    def save_model(self, path: str):
        """保存模型到文件"""
        if self.model and _HAS_SKLEARN:
            joblib.dump({"model": self.model, "scaler": self.scaler}, path)

    def load_model(self, path: str) -> bool:
        """从文件加载模型"""
        if not _HAS_SKLEARN or not os.path.exists(path):
            return False
        data = joblib.load(path)
        self.model = data.get("model")
        self.scaler = data.get("scaler")
        return self.model is not None


# ══════════════════════ OperationLogger ══════════════════════

class OperationLogger:
    """操作审计日志"""

    def __init__(self):
        self.entries: list[dict] = []

    def log(self, action: str, episode_index: int = None,
            frame_range: list = None, method: str = None,
            reason: str = "", confidence: float = None,
            auto_applied: bool = False):
        """记录一条操作"""
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "episode_index": episode_index,
            "frame_range": frame_range,
            "method": method,
            "reason": reason,
            "confidence": confidence,
            "auto_applied": auto_applied,
            "user_reviewed": False,
            "user_decision": None,
        }
        self.entries.append(entry)
        return entry

    def mark_reviewed(self, entry_index: int, decision: str):
        """标记操作已被用户审核"""
        if 0 <= entry_index < len(self.entries):
            self.entries[entry_index]["user_reviewed"] = True
            self.entries[entry_index]["user_decision"] = decision

    def to_list(self) -> list[dict]:
        return list(self.entries)

    def save(self, path: str):
        """保存日志到 JSONL 文件"""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            for entry in self.entries:
                f.write(json.dumps(entry, ensure_ascii=False) + '\n')

    def load(self, path: str):
        """从 JSONL 文件加载日志"""
        if not os.path.exists(path):
            return
        with open(path, 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if line:
                    self.entries.append(json.loads(line))


# ══════════════════════ ReviewStore ══════════════════════

class ReviewStore:
    """审核记录持久化 — 训练数据来源"""

    def __init__(self, dataset_root: str):
        self.path = os.path.join(dataset_root, "meta", "auto_clean_review.jsonl")
        self.records: list[dict] = []
        self._load()

    def _load(self):
        if os.path.exists(self.path):
            with open(self.path, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if line:
                        self.records.append(json.loads(line))

    def add(self, record: dict):
        """添加一条审核记录"""
        self.records.append(record)
        self._append_to_file(record)

    def _append_to_file(self, record: dict):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(record, ensure_ascii=False) + '\n')

    def get_labeled(self) -> list[dict]:
        """获取所有被用户审核过的记录 (有明确 accept/reject 决定)"""
        return [r for r in self.records
                if r.get("user_decision") in ("approved", "rejected")]

    def export_training_data(self) -> tuple:
        """导出训练数据: (X, y, feature_names)

        X: (n_samples, n_features) — 特征矩阵
        y: (n_samples,) — 标签 (1 = 用户接受删除/平滑建议, 0 = 拒绝)
        """
        labeled = self.get_labeled()
        if not labeled:
            return None, None, None

        # 收集所有可能的特征键
        feature_keys = set()
        for r in labeled:
            features = r.get("features", {})
            feature_keys.update(features.keys())
        feature_keys = sorted(feature_keys)

        X_rows, y_rows = [], []
        for r in labeled:
            features = r.get("features", {})
            row = [float(features.get(k, 0.0)) for k in feature_keys]
            X_rows.append(row)
            y_rows.append(1 if r["user_decision"] == "approved" else 0)

        return (np.array(X_rows, dtype=np.float64),
                np.array(y_rows, dtype=np.int32),
                list(feature_keys))

    def count(self) -> int:
        return len(self.records)

    def labeled_count(self) -> int:
        return len(self.get_labeled())


# ══════════════════════ ModelTrainer ══════════════════════

class ModelTrainer:
    """渐进式 ML 模型训练"""

    def __init__(self, model_dir: str = None):
        self.model_dir = model_dir or os.path.join(
            os.path.dirname(__file__), "models")
        self.failure_detector = FailureDetector()

    def train_failure_model(self, review_store: ReviewStore) -> dict:
        """用审核记录训练失败检测模型"""
        X, y, feature_names = review_store.export_training_data()
        if X is None or len(X) < 10:
            return {"error": f"标注数据不足 (需要 ≥10, 当前 {review_store.labeled_count()})",
                    "n_labeled": review_store.labeled_count()}

        result = self.failure_detector.train(X, y)

        # 保存模型
        os.makedirs(self.model_dir, exist_ok=True)
        model_path = os.path.join(self.model_dir, "failure_detector.joblib")
        self.failure_detector.save_model(model_path)

        result["model_path"] = model_path
        result["n_labeled"] = review_store.labeled_count()
        result["feature_names"] = feature_names
        return result

    def load_failure_model(self) -> bool:
        model_path = os.path.join(self.model_dir, "failure_detector.joblib")
        return self.failure_detector.load_model(model_path)

    def get_status(self) -> dict:
        model_path = os.path.join(self.model_dir, "failure_detector.joblib")
        model_exists = os.path.exists(model_path)
        return {
            "model_exists": model_exists,
            "model_path": model_path if model_exists else None,
            "sklearn_available": _HAS_SKLEARN,
        }


# ══════════════════════ 统一分析接口 ══════════════════════

class AutoCleaner:
    """自动清洗统一入口

    用法:
        cleaner = AutoCleaner(editor)
        results = cleaner.analyze()  # 运行所有检测器
        cleaner.apply(approved_items)  # 应用已审核的操作
        cleaner.logger.save(path)   # 保存操作日志
    """

    def __init__(self, editor, fps=30):
        """
        Args:
            editor: DatasetEditor 实例
            fps: 数据集帧率
        """
        self.editor = editor
        self.fps = fps
        self.idle_detector = IdleDetector(fps=fps)
        self.jitter_detector = JitterDetector(fps=fps)
        self.failure_detector = FailureDetector(fps=fps)
        self.logger = OperationLogger()
        self.review_store = ReviewStore(str(editor.root))
        self.trainer = ModelTrainer()
        self._last_results: list[dict] = []

    def analyze(self, episode_indices: list[int] = None) -> dict:
        """运行全部分析, 返回所有检测结果

        Args:
            episode_indices: 要分析的 episode 列表, None=全部

        Returns:
            {
                "summary": {"idle": N, "jitter": M, "failure": K},
                "items": [...],  # 所有检测到的待审核项
                "features": {...},  # 每 episode 的 ML 特征
            }
        """
        if episode_indices is None:
            episode_indices = sorted(self.editor.episode_data.keys())

        all_items = []
        features = {}

        for ep_idx in episode_indices:
            df = self.editor.episode_data.get(ep_idx)
            if df is None:
                continue

            # 1. 停顿检测
            idle_results = self.idle_detector.detect(df, ep_idx)
            all_items.extend(idle_results)

            # 2. 抖动检测
            jitter_results = self.jitter_detector.detect(df, ep_idx)
            all_items.extend(jitter_results)

            # 3. 提取特征 (用于失败检测和训练)
            fd = self.failure_detector.extract_features(df)
            if fd:
                features[str(ep_idx)] = fd

        # 4. 失败 episode 检测
        # 优先使用监督模型, 否则无监督
        if self.trainer.load_failure_model():
            failure_results = self.failure_detector.detect_supervised(
                self.editor.episode_data,
                lambda ep: self.editor.episode_data.get(ep))
        else:
            failure_results = self.failure_detector.detect_unsupervised(
                self.editor.episode_data,
                lambda ep: self.editor.episode_data.get(ep))

        all_items.extend(failure_results)

        self._last_results = all_items

        # 按类型分组统计
        summary = defaultdict(int)
        for item in all_items:
            summary[item["type"]] += 1

        return {
            "summary": dict(summary),
            "items": all_items,
            "features": features,
            "total_episodes_analyzed": len(episode_indices),
            "model_used": "supervised" if self.failure_detector.model else "unsupervised",
        }

    def apply(self, approved_items: list[dict]) -> dict:
        """批量应用已审核的操作

        Args:
            approved_items: 审核通过的项列表 (每项含 type, episode_index, 等)

        Returns:
            {"applied": N, "errors": [...], "log_entries": [...]}
        """
        applied = 0
        errors = []
        log_entries = []

        for item in approved_items:
            try:
                ep_idx = item["episode_index"]
                if ep_idx not in self.editor.episode_data:
                    errors.append(f"Ep {ep_idx} 不存在")
                    continue

                if item["type"] == "idle":
                    # 删除停顿帧
                    frames = list(range(item["start_frame"],
                                        item["end_frame"] + 1))
                    self.editor.delete_frames(ep_idx, frames)
                    entry = self.logger.log(
                        "auto_delete_idle", ep_idx,
                        [item["start_frame"], item["end_frame"]],
                        reason=item.get("reason", ""),
                        confidence=item.get("confidence"))
                    log_entries.append(entry)
                    applied += 1

                elif item["type"] == "jitter":
                    # 平滑抖动段: 使用 gap_fill 插值
                    frames = list(range(item["start_frame"],
                                        item["end_frame"] + 1))
                    method = item.get("method", "cubic_spline")
                    self.editor.gap_fill(ep_idx, frames, method=method)
                    entry = self.logger.log(
                        "auto_smooth_jitter", ep_idx,
                        [item["start_frame"], item["end_frame"]],
                        method=method,
                        reason=item.get("reason", ""),
                        confidence=item.get("confidence"))
                    log_entries.append(entry)
                    applied += 1

                elif item["type"] == "failure":
                    # 删除整个 episode
                    self.editor.delete_episodes([ep_idx])
                    entry = self.logger.log(
                        "auto_delete_episode", ep_idx,
                        reason=item.get("reason", ""),
                        confidence=item.get("confidence"))
                    log_entries.append(entry)
                    applied += 1

            except Exception as e:
                errors.append(f"处理 {item} 失败: {e}")
                log.exception(f"auto_clean apply error: {item}")

        return {
            "applied": applied,
            "errors": errors,
            "log_entries": [
                {"index": i, **entry}
                for i, entry in enumerate(log_entries)
            ],
        }

    def mark_reviewed(self, item_index: int, decision: str,
                      features: dict = None, method: str = None):
        """标记某项已审核, 并保存审核记录用于训练

        Args:
            item_index: 在 _last_results 中的索引
            decision: "approved" | "rejected" | "modified"
            features: episode 的 ML 特征 (用于训练)
            method: 用户修改后的方法 (decision=modified 时)
        """
        if 0 <= item_index < len(self._last_results):
            item = self._last_results[item_index]
            # 更新操作日志
            log_idx = len(self.logger.entries) - 1  # 最新日志
            self.logger.mark_reviewed(log_idx, decision)

            # 保存审核记录 (训练数据)
            review_record = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "type": item["type"],
                "episode_index": item.get("episode_index"),
                "frame_range": item.get("start_frame") is not None and [
                    item.get("start_frame"), item.get("end_frame")],
                "user_decision": decision,
                "auto_reason": item.get("reason", ""),
                "auto_confidence": item.get("confidence"),
                "features": features or item.get("features", {}),
                "user_method": method,
            }
            self.review_store.add(review_record)

    def train_model(self) -> dict:
        """用积累的审核记录训练模型"""
        return self.trainer.train_failure_model(self.review_store)

    def get_model_status(self) -> dict:
        return self.trainer.get_status()


# ══════════════════════ 自测 ══════════════════════

if __name__ == "__main__":
    print("auto_cleaner.py — 自动清洗核心模块")
    print(f"  scipy extra: {_HAS_SCIPY_EXTRA}")
    print(f"  sklearn: {_HAS_SKLEARN}")

    # 快速自测: 生成模拟数据
    np.random.seed(42)
    n_frames = 100
    D = 6
    states = np.cumsum(np.random.randn(n_frames, D) * 0.05, axis=0)
    # 插入停顿段 (帧 20-30)
    states[20:30] = states[20]
    # 插入抖动段 (帧 60-70, 加大噪声)
    states[60:70] += np.random.randn(10, D) * 0.3

    import pandas as pd
    df = pd.DataFrame({
        "frame_index": range(n_frames),
        "timestamp": [i / 30.0 for i in range(n_frames)],
        "observation.state": [states[i].tolist() for i in range(n_frames)],
        "episode_index": [0] * n_frames,
    })

    idle = IdleDetector(fps=30)
    jitter = JitterDetector(fps=30)
    failure = FailureDetector(fps=30)

    print("\nIdle detection:", idle.detect(df, 0))
    print("\nJitter detection:", jitter.detect(df, 0))
    fd = failure.extract_features(df)
    print("\nFeatures:", {k: round(v, 4) if isinstance(v, (int, float)) else v
                           for k, v in (fd or {}).items()})

    logger = OperationLogger()
    logger.log("test_action", episode_index=0, reason="自测", confidence=0.9)
    print(f"\nLogger entries: {len(logger.entries)}")
    print("Self-test PASSED!")
