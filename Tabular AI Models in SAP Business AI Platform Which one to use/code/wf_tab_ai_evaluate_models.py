# Version: 08.12.2026
"""
wf_tab_ai_evaluate_models.py — reusable KPI evaluation library for the
tabular-AI evaluate-models workflow (workflow-tab-ai-evaluate-models.md).

Usage: import from a Jupyter notebook — all dataset-specific constants
(target column, index column, task type, etc.) stay in the notebook.
"""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import (
    accuracy_score,
    balanced_accuracy_score,
    explained_variance_score,
    f1_score,
    log_loss,
    matthews_corrcoef,
    mean_absolute_error,
    mean_squared_error,
    median_absolute_error,
    precision_score,
    r2_score,
    recall_score,
    roc_auc_score,
)
from sklearn.preprocessing import label_binarize


# ── CSV / JSON loading ─────────────────────────────────────────────────────────

def load_csv(path: Path | str, decimal: str = ",") -> pd.DataFrame:
    """Load a semicolon-delimited CSV (European decimal by default)."""
    return pd.read_csv(path, sep=";", decimal=decimal)


def load_test_csv(
    data_dir: Path | str,
    ctx_split: str,
    dataset: str,
    split_num: int,
    decimal: str = ",",
) -> pd.DataFrame:
    """Load the held-out test CSV for a given context split and split number."""
    # Reshuffled split directories do not have separate data — use the base split.
    base_split = ctx_split.replace("-reshuffled", "")
    path = Path(data_dir) / base_split / f"{dataset}_test_{split_num}.csv"
    return load_csv(path, decimal=decimal)


def load_predicted_csv(
    predictions_dir: Path | str,
    ctx_split: str,
    model_tag: str,
    dataset: str,
    split_num: int,
    decimal: str = ",",
) -> pd.DataFrame:
    """Load the predicted CSV for a given model, context split, and split number."""
    path = (
        Path(predictions_dir) / ctx_split / model_tag
        / f"{dataset}_predicted_{split_num}.csv"
    )
    return load_csv(path, decimal=decimal)


def load_run_metadata(
    predictions_dir: Path | str,
    ctx_split: str,
    model_tag: str,
    dataset: str,
    split_num: int,
) -> dict:
    """Load per-run metadata JSON. Returns {} when the file is absent."""
    path = (
        Path(predictions_dir) / ctx_split / model_tag
        / f"{dataset}_metadata_{split_num}.json"
    )
    if not path.exists():
        return {}
    with open(path) as f:
        return json.load(f)


def load_ml_metadata(datasets_dir: Path | str, dataset_folder: str) -> dict:
    """Load the ML metadata JSON for a dataset from <datasets_dir>/<folder>/dataset/."""
    path = Path(datasets_dir) / dataset_folder / "dataset" / f"{dataset_folder}-metadata-ml.json"
    with open(path) as f:
        return json.load(f)


# ── Structure discovery ────────────────────────────────────────────────────────

def discover_context_splits(predictions_dir: Path | str) -> list[str]:
    """Return sorted list of split-* subdirectory names under predictions_dir."""
    return sorted(
        p.name for p in Path(predictions_dir).iterdir()
        if p.is_dir() and p.name.startswith("split-")
    )


def discover_model_tags(split_dir: Path | str) -> list[str]:
    """Return model subfolder names inside a context-split directory."""
    return sorted(
        p.name for p in Path(split_dir).iterdir()
        if p.is_dir()
    )


def discover_split_numbers(model_dir: Path | str, dataset: str) -> list[int]:
    """Return sorted split numbers inferred from predicted CSV filenames."""
    pattern = re.compile(rf"^{re.escape(dataset)}_predicted_(\d+)\.csv$")
    nums = []
    for p in Path(model_dir).iterdir():
        m = pattern.match(p.name)
        if m:
            nums.append(int(m.group(1)))
    return sorted(nums)


# ── Model family helpers ───────────────────────────────────────────────────────

def model_family(model_tag: str) -> str:
    """Return 'rpt', 'tabpfn', or 'classical' for a model folder tag."""
    if model_tag.startswith("rpt"):
        return "rpt"
    if model_tag.startswith("tabpfn"):
        return "tabpfn"
    return "classical"


# ── Timing / context metrics from run metadata ─────────────────────────────────

def extract_timing_context(metadata: dict, model_tag: str) -> dict:
    """Extract elapsed time and context size metrics from a run metadata dict.

    Classical ML saves elapsed_train + elapsed_apply.
    Foundation models (RPT, TabPFN) save elapsed_time.
    All models write context_cells and cells_to_predict.
    """
    family = model_family(model_tag)
    result: dict = {}

    if family == "classical":
        t_train = metadata.get("elapsed_train")
        t_apply = metadata.get("elapsed_apply")
        if t_train is not None:
            result["elapsed_train_s"] = t_train
        if t_apply is not None:
            result["elapsed_apply_s"] = t_apply
        if t_train is not None and t_apply is not None:
            result["elapsed_s"] = round(t_train + t_apply, 3)
        elif t_apply is not None:
            result["elapsed_s"] = t_apply
        elif t_train is not None:
            result["elapsed_s"] = t_train
    else:
        et = metadata.get("elapsed_time")
        if et is not None:
            result["elapsed_s"] = et

    # Context / query row counts (present in all model metadata)
    cc  = metadata.get("context_cells")
    ctp = metadata.get("cells_to_predict")
    if cc is not None:
        result["context_rows_sampled"] = cc
        result["context_cells"]        = cc
    if ctp is not None:
        result["cells_to_predict"] = ctp

    # RPT: also derive context_rows from nested metadata when available
    nested = metadata.get("metadata", {})
    if isinstance(nested, dict) and nested:
        n_rows  = nested.get("num_rows")
        n_preds = nested.get("num_predictions") or nested.get("num_query_rows")
        if n_rows is not None and n_preds is not None:
            result["context_rows_sampled"] = n_rows - n_preds

    return result


# ── Alignment helpers ──────────────────────────────────────────────────────────

def align_predictions(
    df_test: pd.DataFrame,
    df_predicted: pd.DataFrame,
    target_col: str,
    index_col: str | None,
) -> tuple[pd.Series, pd.Series]:
    """Return (y_true, y_pred) Series, aligned by index_col if provided.

    Falls back to positional alignment when index_col is None or absent.
    Values are coerced to numeric; rows where either is NaN are dropped.
    """
    y_true = pd.to_numeric(df_test[target_col], errors="coerce")
    y_pred = pd.to_numeric(df_predicted[target_col], errors="coerce")

    if index_col and index_col in df_test.columns and index_col in df_predicted.columns:
        s_true = pd.Series(
            y_true.values, index=df_test[index_col], name="y_true"
        )
        s_pred = pd.Series(
            y_pred.values, index=df_predicted[index_col], name="y_pred"
        )
        combined = pd.concat([s_true, s_pred], axis=1).dropna()
        return combined["y_true"], combined["y_pred"]

    # Positional
    df_combined = pd.DataFrame({"y_true": y_true.values, "y_pred": y_pred.values})
    df_combined = df_combined.dropna()
    return df_combined["y_true"], df_combined["y_pred"]


def align_labels(
    df_test: pd.DataFrame,
    df_predicted: pd.DataFrame,
    target_col: str,
    index_col: str | None,
) -> tuple[pd.Series, pd.Series]:
    """Return (y_true, y_pred) as string/category Series for classification."""
    y_true = df_test[target_col].astype(str)
    y_pred = df_predicted[target_col].astype(str)

    if index_col and index_col in df_test.columns and index_col in df_predicted.columns:
        s_true = pd.Series(y_true.values, index=df_test[index_col], name="y_true")
        s_pred = pd.Series(y_pred.values, index=df_predicted[index_col], name="y_pred")
        combined = pd.concat([s_true, s_pred], axis=1).dropna()
        return combined["y_true"], combined["y_pred"]

    df_combined = pd.DataFrame({"y_true": y_true.values, "y_pred": y_pred.values})
    df_combined = df_combined.dropna()
    return df_combined["y_true"], df_combined["y_pred"]


# ── KPI computation: regression ───────────────────────────────────────────────

def _safe_mape(y_true: pd.Series, y_pred: pd.Series) -> float | None:
    mask = y_true.abs() > 1e-9
    if mask.sum() == 0:
        return None
    return round(
        float(100.0 * ((y_true[mask] - y_pred[mask]).abs() / y_true[mask].abs()).mean()),
        6,
    )


def _adj_r2(r2: float, n: int, p: int) -> float | None:
    denom = n - p - 1
    if denom <= 0:
        return None
    return round(float(1.0 - (1.0 - r2) * (n - 1) / denom), 6)


def _ci_kpis(
    ci_lower: pd.Series, ci_upper: pd.Series, y_true: pd.Series
) -> dict:
    width = ci_upper - ci_lower
    covered = int(((y_true >= ci_lower) & (y_true <= ci_upper)).sum())
    return {
        "ci_lower_mean":  round(float(ci_lower.mean()), 6),
        "ci_upper_mean":  round(float(ci_upper.mean()), 6),
        "ci_width_mean":  round(float(width.mean()), 6),
        "ci_width_std":   round(float(width.std()), 6),
        "ci_coverage":    round(covered / len(y_true), 6),
    }


def _pi_kpis(
    p10: pd.Series, p90: pd.Series, y_true: pd.Series
) -> dict:
    width = p90 - p10
    covered = int(((y_true >= p10) & (y_true <= p90)).sum())
    return {
        "p10_mean":      round(float(p10.mean()), 6),
        "p90_mean":      round(float(p90.mean()), 6),
        "pi_width_mean": round(float(width.mean()), 6),
        "pi_width_std":  round(float(width.std()), 6),
        "pi_coverage":   round(covered / len(y_true), 6),
    }


def compute_regression_kpis(
    y_true: pd.Series,
    y_pred: pd.Series,
    n_features: int,
    df_predicted: pd.DataFrame | None = None,
) -> dict:
    """Compute all regression KPIs.

    CI fields (ci_lower_mean, …) are populated when df_predicted contains
    columns 'ci_lower' and 'ci_upper' (RPT).
    PI fields (p10_mean, …) are populated when df_predicted contains 'p10'
    and 'p90' (TabPFN).
    All other fields are always present; missing metrics are None.
    """
    n   = len(y_true)
    mae = float(mean_absolute_error(y_true, y_pred))
    mse = float(mean_squared_error(y_true, y_pred))
    r2  = float(r2_score(y_true, y_pred))

    kpi: dict = {
        "n_rows":             n,
        "mae":                round(mae, 6),
        "mse":                round(mse, 6),
        "rmse":               round(math.sqrt(mse), 6),
        "mape":               _safe_mape(y_true, y_pred),
        "median_ae":          round(float(median_absolute_error(y_true, y_pred)), 6),
        "max_ae":             round(float((y_true - y_pred).abs().max()), 6),
        "r2":                 round(r2, 6),
        "adj_r2":             _adj_r2(r2, n, n_features),
        "explained_variance": round(float(explained_variance_score(y_true, y_pred)), 6),
        "pearson_r":          round(float(y_true.corr(y_pred)), 6),
        # CI/PI — null until columns are found in df_predicted
        "ci_lower_mean":  None,
        "ci_upper_mean":  None,
        "ci_width_mean":  None,
        "ci_width_std":   None,
        "ci_coverage":    None,
        "p10_mean":       None,
        "p90_mean":       None,
        "pi_width_mean":  None,
        "pi_width_std":   None,
        "pi_coverage":    None,
    }

    if df_predicted is not None:
        if {"ci_lower", "ci_upper"}.issubset(df_predicted.columns):
            lo = pd.to_numeric(df_predicted["ci_lower"], errors="coerce")
            hi = pd.to_numeric(df_predicted["ci_upper"], errors="coerce")
            mask = lo.notna() & hi.notna() & y_true.notna()
            if mask.sum() > 0:
                kpi.update(_ci_kpis(lo[mask], hi[mask], y_true[mask]))

        if {"p10", "p90"}.issubset(df_predicted.columns):
            p10 = pd.to_numeric(df_predicted["p10"], errors="coerce")
            p90 = pd.to_numeric(df_predicted["p90"], errors="coerce")
            mask = p10.notna() & p90.notna() & y_true.notna()
            if mask.sum() > 0:
                kpi.update(_pi_kpis(p10[mask], p90[mask], y_true[mask]))

    return kpi


# ── KPI computation: classification ───────────────────────────────────────────

def compute_classification_kpis(
    y_true: pd.Series,
    y_pred: pd.Series,
    class_order: list | None = None,
    df_predicted: pd.DataFrame | None = None,
) -> dict:
    """Compute all classification KPIs, uniformly for binary and multi-class.

    Precision/recall/f1 use **macro** averaging for every classification task
    (binary and multi-class alike). Macro needs no positive-class label, never fails
    on string labels, weights every class equally (imbalance-aware), and makes recall
    equal the balanced accuracy. This is the single convention the whole benchmark
    is built on, so binary and multi-class datasets stay directly comparable.

    ``class_order`` is the declared full class set: it decides binary-vs-multi-class
    (so a test fold that happens to miss a class is not mis-typed) and fixes the
    label order for the multi-class AUC. Falls back to the distinct labels in
    ``y_true`` when not given.

    AUC: multi-class gets a directional One-vs-Rest macro AUC over *hard*
    predictions — ``run_models`` saves only the predicted-class confidence, not a
    full per-class probability vector, so a calibrated probability-AUC is not
    available. For binary tasks there is no usable positive-class probability, so
    AUC is left as NaN rather than computed from the misleading predicted-class
    confidence. ``log_loss_val`` likewise needs a real probability vector and is
    left as None. (``df_predicted`` is accepted for signature compatibility.)
    """
    n = len(y_true)
    n_classes = len(class_order) if class_order else int(y_true.nunique())
    is_multiclass = n_classes > 2

    kpi: dict = {
        "n_rows":            n,
        "accuracy":          round(float(accuracy_score(y_true, y_pred)), 6),
        "balanced_accuracy": round(float(balanced_accuracy_score(y_true, y_pred)), 6),
        "precision":         round(float(precision_score(y_true, y_pred, average="macro", zero_division=0)), 6),
        "recall":            round(float(recall_score(y_true, y_pred, average="macro", zero_division=0)), 6),
        "f1":                round(float(f1_score(y_true, y_pred, average="macro", zero_division=0)), 6),
        "mcc":               round(float(matthews_corrcoef(y_true, y_pred)), 6),
        "auc":               float("nan"),
        "log_loss_val":      None,
    }

    # Multi-class: directional OvR macro AUC from hard predictions (see docstring).
    # Binary: no usable positive-class probability is saved, so AUC stays NaN.
    if is_multiclass:
        labels = class_order or sorted(y_true.unique())
        try:
            y_true_bin = label_binarize(y_true, classes=labels)
            y_pred_bin = label_binarize(y_pred, classes=labels)
            kpi["auc"] = round(
                float(roc_auc_score(y_true_bin, y_pred_bin, multi_class="ovr", average="macro")),
                6,
            )
        except Exception:
            pass

    return kpi


# ── Full per-run evaluation ────────────────────────────────────────────────────

def evaluate_run(
    df_test: pd.DataFrame,
    df_predicted: pd.DataFrame,
    target_col: str,
    index_col: str | None,
    task_type: str,
    n_features: int,
    metadata: dict,
    model_tag: str,
    dataset: str,
    ctx_split: str,
    split_num: int,
    class_order: list | None = None,
) -> dict:
    """End-to-end evaluation of one model run.

    Aligns predictions with actuals, computes all KPIs for the task type,
    and merges in timing/context metrics from the run metadata.

    Returns a KPI dict ready to be saved as <dataset>_kpi_<split_num>.json.
    """
    header = {
        "dataset":    dataset,
        "ctx_split":  ctx_split,
        "model":      model_tag,
        "split_num":  split_num,
        "task_type":  task_type,
        "n_features": n_features,
    }

    if task_type == "regression":
        y_true, y_pred = align_predictions(df_test, df_predicted, target_col, index_col)
        kpi = compute_regression_kpis(y_true, y_pred, n_features, df_predicted)
    else:
        y_true, y_pred = align_labels(df_test, df_predicted, target_col, index_col)
        kpi = compute_classification_kpis(
            y_true, y_pred,
            class_order=class_order, df_predicted=df_predicted,
        )

    timing = extract_timing_context(metadata, model_tag)
    return {**header, **kpi, **timing}


# ── KPI file I/O ───────────────────────────────────────────────────────────────

def save_kpi_json(kpi: dict, path: Path | str) -> None:
    """Write a KPI dict to a JSON file (creates parent dirs automatically)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(kpi, f, indent=2, default=str)


def kpi_path(
    predictions_dir: Path | str,
    ctx_split: str,
    model_tag: str,
    dataset: str,
    split_num: int,
) -> Path:
    """Return the canonical path for a per-run KPI JSON file."""
    return (
        Path(predictions_dir) / ctx_split / model_tag
        / f"{dataset}_kpi_{split_num}.json"
    )


# ── Aggregation ────────────────────────────────────────────────────────────────

def _numeric_vals(kpi_list: list[dict], key: str) -> list[float]:
    out = []
    for k in kpi_list:
        v = k.get(key)
        if v is None:
            continue
        try:
            f = float(v)
            if not math.isnan(f):
                out.append(f)
        except (TypeError, ValueError):
            pass
    return out


def _meta_keys() -> frozenset[str]:
    return frozenset({"dataset", "ctx_split", "model", "split_num", "task_type", "n_features"})


def aggregate_kpi_list(kpi_list: list[dict]) -> dict:
    """Compute mean ± std for every numeric field across a list of KPI dicts.

    Returns {<key>_mean, <key>_std, n_splits, task_type, model, ctx_split, dataset}.
    Fields with no valid values get None for both mean and std.
    """
    if not kpi_list:
        return {"n_splits": 0}

    all_keys = set()
    for k in kpi_list:
        all_keys.update(k.keys())

    result: dict = {"n_splits": len(kpi_list)}
    # Copy scalar meta from first entry
    first = kpi_list[0]
    for key in ("task_type", "model", "ctx_split", "dataset", "n_features"):
        if key in first:
            result[key] = first[key]

    for key in sorted(all_keys - _meta_keys() - {"split_num"}):
        vals = _numeric_vals(kpi_list, key)
        if not vals:
            result[f"{key}_mean"] = None
            result[f"{key}_std"]  = None
        else:
            mean = sum(vals) / len(vals)
            std  = (
                math.sqrt(sum((v - mean) ** 2 for v in vals) / (len(vals) - 1))
                if len(vals) > 1 else 0.0
            )
            result[f"{key}_mean"] = round(mean, 6)
            result[f"{key}_std"]  = round(std, 6)

    return result


def collect_split_kpis(
    predictions_dir: Path | str,
    ctx_split: str,
    model_tag: str,
    dataset: str,
) -> list[dict]:
    """Load all per-split <dataset>_kpi_*.json from one model folder."""
    folder = Path(predictions_dir) / ctx_split / model_tag
    pattern = re.compile(rf"^{re.escape(dataset)}_kpi_(\d+)\.json$")
    kpi_list = []
    for p in sorted(folder.iterdir()):
        if pattern.match(p.name):
            with open(p) as f:
                kpi_list.append(json.load(f))
    return kpi_list


def aggregate_model_folder(
    predictions_dir: Path | str,
    ctx_split: str,
    model_tag: str,
    dataset: str,
) -> dict:
    """Aggregate all per-split KPIs for one (ctx_split, model_tag) into mean ± std."""
    kpi_list = collect_split_kpis(predictions_dir, ctx_split, model_tag, dataset)
    return aggregate_kpi_list(kpi_list)


def build_split_folder_summary(
    predictions_dir: Path | str,
    ctx_split: str,
    dataset: str,
) -> dict:
    """Load all kpi-<model_tag>.json files in a context-split folder.

    Returns {model_tag: aggregated_kpi, ...}. Used to build the next-level
    rollup file saved in predictions_dir as kpi-<ctx_split>.json.
    """
    split_dir = Path(predictions_dir) / ctx_split
    summary: dict = {}
    for p in sorted(split_dir.iterdir()):
        if p.name.startswith("kpi-") and p.name.endswith(".json"):
            model_tag = p.stem[len("kpi-"):]
            with open(p) as f:
                summary[model_tag] = json.load(f)
    return summary
