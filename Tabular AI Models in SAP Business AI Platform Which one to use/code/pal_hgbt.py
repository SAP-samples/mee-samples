# Version: 08.12.2026
"""
Shared helpers for training and applying SAP HANA PAL HGBT (HybridGradientBoostingTree) models.

Provides:
  prepare_pal_hgbt_train_param  — encode training data and upload to HANA
  train_pal_hgbt                — run GridSearchCV and return the fitted model artifact
  save_pal_hgbt_model           — persist best hyperparameters to a JSON file
  prepare_pal_hgbt_apply_param  — encode prediction data and upload to HANA
  apply_pal_hgbt                — apply the fitted model and return a predictions DataFrame
"""

import json
import time
from pathlib import Path

import pandas as pd

from cross_model import (
    connect,
    create_dataframe_from_pandas,
    load_model_limits,
    _build_label_maps,
    _check_hana as _check_hana_base,
    _encode_df,
    _sanitize_col,
)

try:
    from hana_ml.algorithms.pal.model_selection import GridSearchCV
    from hana_ml.algorithms.pal.unified_classification import UnifiedClassification
    from hana_ml.algorithms.pal.unified_regression import UnifiedRegression
    _PAL_AVAILABLE = True
except ImportError:
    GridSearchCV = None
    UnifiedClassification = None
    UnifiedRegression = None
    _PAL_AVAILABLE = False


# ── Model registry ─────────────────────────────────────────────────────────────
# This library handles the PAL HGBT model. Its capability limits live centrally
# in tab-ai-model-limits.json (loaded into MODEL_LIMITS below); check_pal_hgbt_limits
# reads them to validate inputs before training. Edit the limits there, not here.
MODEL_NAME = "pal-hgbt"

MODEL_LIMITS: dict[str, dict] = load_model_limits([MODEL_NAME])

DEFAULT_PARAM_GRID: dict = {
    "learning_rate": [0.05, 0.1, 0.2],
    "n_estimators":  [50, 100, 200],
    "max_depth":     [4, 6],
}
DEFAULT_CV_FOLDS = 3


# ── Connection helpers ─────────────────────────────────────────────────────────

def _check_hana() -> None:
    _check_hana_base()
    if not _PAL_AVAILABLE:
        raise ImportError("hana_ml PAL algorithms are not available. Run: pip install hana_ml")


# ── Public functions ───────────────────────────────────────────────────────────

def check_pal_hgbt_limits(
    pal_model: str | dict | None,
    df: pd.DataFrame,
    target_columns: list[dict],
    skip_cols: set[str] | None = None,
) -> tuple[bool, str, dict]:
    """Check whether training inputs fit within *all* of a model's limits (MODEL_LIMITS).

    All quantities are derived by *reading* ``df`` (never copied or mutated —
    the argument is just a reference), mirroring how prepare_pal_hgbt_train_param
    interprets the same inputs: every column except ``skip_cols`` and the target
    becomes an input (feature) column, and the lone target is the label.

    PAL HGBT trains a single label per model, so the target (name and task_type)
    is taken from ``target_columns[0]``. Passing more than one target column
    exceeds the single-target limit and fails the "target columns" check — this
    is how the single-target constraint is surfaced.

    Every test is evaluated (no early return) so the returned ``details`` dict
    reports the result of *all* applicable checks, in this order:
        training rows       — len(df)                      vs max_training_rows
        target columns      — len(target_columns)          vs max_target_columns (1)
        tasks               — the target's ``task_type`` is supported
        input columns       — df columns, minus skip_cols/target vs max_input_columns
        column name length  — max HANA-sanitized name len  vs column_name_length
        target classes      — distinct values of the target vs max_target_classes
                              (classification only; omitted otherwise)

    Args:
        pal_model:      Either a model name (key in MODEL_LIMITS, e.g. "pal-hgbt"),
                        the model's limit dict directly, or None. A name not in
                        MODEL_LIMITS and None both mean "no limits to enforce"
                        → (True, "", {}).
        df:             Training dataset. Read-only; not copied.
        target_columns: Target config dicts, e.g.
                        [{"name": "PRICE", "task_type": "regression"}]. The target
                        name and task_type are read from the first entry.
        skip_cols:      Optional set of columns excluded from the HANA schema (e.g.
                        the index column); they do not count toward max_input_columns.
                        Defaults to None (nothing skipped besides the target).

    Returns:
        (ok, reason, details):
            ok      — True iff *every* test passed (within all limits);
                      False means skip this run.
            reason  — the first failing test as "<key>: <value>", or "" when ok.
            details — one entry per applicable test, numeric tests formatted as
                      "<value> (max <limit>)" for both pass and fail.
        When no limits apply (unknown model name, or None) returns (True, "", {}).
    """
    if pal_model is None:
        return True, "", {}  # no limits to enforce
    if isinstance(pal_model, dict):
        lim = pal_model
    elif pal_model not in MODEL_LIMITS:
        return True, "", {}  # no limits defined for this model → nothing to check
    else:
        lim = MODEL_LIMITS[pal_model]
    if not target_columns:
        return False, "no target_columns provided", {}

    skip_cols = skip_cols or set()
    target_col = target_columns[0]["name"]
    details: dict = {}
    failures: list[str] = []

    def _record_num(key: str, value: int, limit: int) -> None:
        details[key] = f"{value} (max {limit})"
        if value > limit:
            failures.append(f"{key}: {details[key]}")

    _record_num("training rows", len(df), lim["max_training_rows"])
    _record_num("target columns", len(target_columns), lim["max_target_columns"])

    task_types = [tc.get("task_type") for tc in target_columns if tc.get("task_type") is not None]
    if task_types:
        requested = ", ".join(sorted(set(task_types)))
        details["tasks"] = f"{requested} (allowed: {', '.join(lim['tasks'])})"
        if any(t not in lim["tasks"] for t in task_types):
            failures.append(f"tasks: {details['tasks']}")

    input_cols = [c for c in df.columns if c not in skip_cols and c != target_col]
    _record_num("input columns", len(input_cols), lim["max_input_columns"])

    # The HANA column-name length limit applies to the (sanitized) names actually
    # uploaded: the input columns plus the target column.
    max_name_len = max((len(_sanitize_col(c)) for c in input_cols + [target_col]), default=0)
    _record_num("column name length", max_name_len, lim["column_name_length"])

    class_counts = [
        int(df[tc["name"]].dropna().nunique())
        for tc in target_columns
        if tc.get("task_type") == "classification" and tc["name"] in df.columns
    ]
    if class_counts:
        _record_num("target classes", max(class_counts), lim["max_target_classes"])

    ok = not failures
    reason = failures[0] if failures else ""
    return ok, reason, details


def prepare_pal_hgbt_train_param(
    df_train: pd.DataFrame,
    target_col: str,
    string_cols: set[str],
    skip_cols: set[str],
    task_type: str,
    cc: "ConnectionContext",
    table_name: str,
) -> dict:
    """Encode training data and upload it to HANA as a typed HANA DataFrame.

    Builds integer label maps from the training data for all string columns,
    uploads the encoded DataFrame to HANA, and casts numeric feature columns
    to DOUBLE.

    Args:
        df_train:    Training pandas DataFrame.
        target_col:  Name of the target column.
        string_cols: Set of categorical column names (will be label-encoded).
        skip_cols:   Set of column names to exclude (e.g. original index columns).
        task_type:   "classification" or "regression".
        cc:          Open HANA ConnectionContext.
        table_name:  HANA table name for the uploaded training data.

    Returns:
        train_params dict with keys:
            hdf_train   — HANA DataFrame ready for GridSearchCV.fit
            features    — list of feature column names (HANA-sanitized)
            n_features  — number of feature columns
            target_hana — sanitized target column name
            label_maps  — encoding maps (pass to prepare_pal_hgbt_apply_param)
            string_cols — passed through
            skip_cols   — passed through
            task_type   — passed through
            table_name  — for cleanup after training
    """
    _check_hana()
    target_hana = _sanitize_col(target_col)
    label_maps  = _build_label_maps(df_train, string_cols)
    str_hana    = {_sanitize_col(c) for c in string_cols}

    df_enc = _encode_df(
        df_train, target_col, string_cols, skip_cols, label_maps,
        include_target=True, task_type=task_type,
    )

    features   = [c for c in df_enc.columns if c not in ("ID", target_hana)]
    n_features = len(features)

    hdf_train = create_dataframe_from_pandas(
        cc, df_enc, table_name, force=True, drop_exist_tab=True, primary_key="ID",
    )

    double_cols = [c for c in features if c not in str_hana]
    if double_cols:
        hdf_train = hdf_train.cast(double_cols, "DOUBLE")
    if task_type == "regression":
        hdf_train = hdf_train.cast(target_hana, "DOUBLE")

    return {
        "hdf_train":   hdf_train,
        "features":    features,
        "n_features":  n_features,
        "target_hana": target_hana,
        "label_maps":  label_maps,
        "string_cols": string_cols,
        "skip_cols":   skip_cols,
        "task_type":   task_type,
        "table_name":  table_name,
    }


def train_pal_hgbt(
    train_params: dict,
    param_grid: dict | None = None,
    cv_folds: int = DEFAULT_CV_FOLDS,
) -> dict:
    """Train a PAL HGBT model with hyperparameter tuning via GridSearchCV.

    Automatically selects UnifiedClassification (AUC-optimised) or
    UnifiedRegression (RMSE-optimised) based on train_params["task_type"].

    Args:
        train_params: Output of prepare_pal_hgbt_train_param.
        param_grid:   Hyperparameter grid; defaults to DEFAULT_PARAM_GRID.
        cv_folds:     Number of cross-validation folds.

    Returns:
        model_artifact dict with keys:
            gscv        — fitted GridSearchCV object
            best_params — dict of best hyperparameter values extracted from the model
            task_type   — passed through from train_params
    """
    _check_hana()
    if param_grid is None:
        param_grid = DEFAULT_PARAM_GRID

    task_type   = train_params["task_type"]
    hdf_train   = train_params["hdf_train"]
    features    = train_params["features"]
    target_hana = train_params["target_hana"]

    if task_type == "classification":
        estimator     = UnifiedClassification(func="HybridGradientBoostingTree")
        train_control = dict(fold_num=cv_folds, resampling_method="cv", random_state=42, ref_metric=["auc"])
        scoring       = "error_rate"
    else:
        # obj_func="quantile" is the only HGBT objective that supports prediction
        # intervals (LOWER_BOUND/UPPER_BOUND) at predict time; SCORE becomes a
        # median-style estimate. See apply_pal_hgbt (interval_type="prediction").
        estimator     = UnifiedRegression(func="HybridGradientBoostingTree", obj_func="quantile")
        train_control = dict(fold_num=cv_folds, resampling_method="cv", random_state=42, ref_metric=["rmse"])
        scoring       = "rmse"

    gscv = GridSearchCV(
        estimator=estimator,
        param_grid=param_grid,
        train_control=train_control,
        scoring=scoring,
    )
    t0 = time.perf_counter()
    gscv.fit(data=hdf_train, key="ID", label=target_hana, features=features, build_report=False)
    elapsed_train = time.perf_counter() - t0

    best_params: dict = {}
    try:
        for _, row in gscv.estimator.model_[2].collect().iterrows():
            k = row["PARAM_NAME"]
            if pd.notna(row["INT_VALUE"]):
                best_params[k] = int(row["INT_VALUE"])
            elif pd.notna(row["DOUBLE_VALUE"]):
                best_params[k] = float(row["DOUBLE_VALUE"])
            elif row["STRING_VALUE"] is not None:
                best_params[k] = row["STRING_VALUE"]
    except Exception:
        pass

    return {
        "gscv":          gscv,
        "best_params":   best_params,
        "elapsed_train": round(elapsed_train, 3),
        "task_type":     task_type,
    }


def save_pal_hgbt_model(model_artifact: dict, file_path: "Path | str") -> None:
    """Persist PAL HGBT best hyperparameters to a JSON file.

    Args:
        model_artifact: Output of train_pal_hgbt.
        file_path:      Destination path for the JSON file (parent dirs created
                        automatically).
    """
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(model_artifact["best_params"], f, indent=2, default=str)


def prepare_pal_hgbt_apply_param(
    df_test: pd.DataFrame,
    train_params: dict,
    cc: "ConnectionContext",
    table_name: str,
) -> dict:
    """Encode prediction data and upload it to HANA using the training label maps.

    Applies the same string encoding used during training so that categorical
    feature values map to the same integers.

    Args:
        df_test:      Prediction/test pandas DataFrame (no target column required).
        train_params: Output of prepare_pal_hgbt_train_param (supplies label_maps
                      and feature configuration).
        cc:           Open HANA ConnectionContext.
        table_name:   HANA table name for the uploaded test data.

    Returns:
        apply_params dict with keys:
            hdf_test   — HANA DataFrame ready for gscv.predict
            features   — feature column names (same order as training)
            n_rows     — number of rows in df_test
            task_type  — passed through from train_params
            table_name — for cleanup after prediction
    """
    _check_hana()
    label_maps  = train_params["label_maps"]
    string_cols = train_params["string_cols"]
    skip_cols   = train_params["skip_cols"]
    task_type   = train_params["task_type"]
    features    = train_params["features"]
    str_hana    = {_sanitize_col(c) for c in string_cols}

    df_enc = _encode_df(
        df_test, None, string_cols, skip_cols, label_maps,
        include_target=False, task_type=task_type,
    )

    cols_to_keep = ["ID"] + [c for c in features if c in df_enc.columns]
    df_enc = df_enc[cols_to_keep]

    hdf_test = create_dataframe_from_pandas(
        cc, df_enc, table_name, force=True, drop_exist_tab=True, primary_key="ID",
    )

    double_cols = [c for c in features if c not in str_hana and c in df_enc.columns]
    if double_cols:
        hdf_test = hdf_test.cast(double_cols, "DOUBLE")

    return {
        "hdf_test":   hdf_test,
        "features":   features,
        "n_rows":     len(df_test),
        "task_type":  task_type,
        "table_name": table_name,
    }


def apply_pal_hgbt(model_artifact: dict, apply_params: dict) -> dict:
    """Apply a trained PAL HGBT model to new data.

    Args:
        model_artifact: Output of train_pal_hgbt.
        apply_params:   Output of prepare_pal_hgbt_apply_param.

    Returns:
        dict with keys:
            df_preds            — DataFrame with columns:
                                  ID, prediction, confidence, confidence_interval
            elapsed_apply       — seconds spent in predict (float, 3 dp)
    """
    _check_hana()
    gscv      = model_artifact["gscv"]
    task_type = apply_params["task_type"]
    hdf_test  = apply_params["hdf_test"]
    features  = apply_params["features"]
    n_rows    = apply_params["n_rows"]

    t0 = time.perf_counter()
    if task_type == "classification":
        pred_hdf = gscv.predict(data=hdf_test, key="ID", features=features)
    else:
        # interval_type="prediction" adds LOWER_BOUND/UPPER_BOUND columns; only
        # honoured because the regressor was trained with obj_func="quantile".
        # GridSearchCV.predict forwards **kwargs to UnifiedRegression.predict.
        pred_hdf = gscv.predict(data=hdf_test, key="ID", features=features, interval_type="prediction")
    # predict() is eager: it executes PAL_UNIFIED_*_PREDICT and writes the result
    # table, so elapsed_apply measures the inference compute. .collect() below is
    # only the download of result rows to pandas and is deliberately excluded.
    elapsed_apply = time.perf_counter() - t0
    pred_pdf = pred_hdf.collect()

    pred_pdf.columns = [c.upper() for c in pred_pdf.columns]

    has_confidence = "CONFIDENCE" in pred_pdf.columns
    has_bounds     = "LOWER_BOUND" in pred_pdf.columns and "UPPER_BOUND" in pred_pdf.columns

    _EMPTY = (None, None, None)
    if task_type == "classification":
        pred_by_id: dict[int, tuple] = {
            int(row["ID"]): (
                str(row["SCORE"]),
                float(row["CONFIDENCE"]) if has_confidence and pd.notna(row["CONFIDENCE"]) else None,
                None,
            )
            for _, row in pred_pdf.iterrows()
        }
    else:
        pred_by_id = {
            int(row["ID"]): (
                float(row["SCORE"]) if pd.notna(row["SCORE"]) else None,
                None,
                [float(row["LOWER_BOUND"]), float(row["UPPER_BOUND"])]
                if has_bounds and pd.notna(row["LOWER_BOUND"]) and pd.notna(row["UPPER_BOUND"])
                else None,
            )
            for _, row in pred_pdf.iterrows()
        }

    records = [
        {
            "ID":                  seq_id,
            "prediction":          pred_by_id.get(seq_id, _EMPTY)[0],
            "confidence":          pred_by_id.get(seq_id, _EMPTY)[1],
            "confidence_interval": pred_by_id.get(seq_id, _EMPTY)[2],
        }
        for seq_id in range(n_rows)
    ]
    return {
        "df_preds":     pd.DataFrame(records),
        "elapsed_apply": round(elapsed_apply, 3),
    }
