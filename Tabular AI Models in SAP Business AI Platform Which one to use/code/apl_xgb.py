# Version: 08.12.2026
"""
Shared helpers for training and applying SAP HANA APL XGBoost models.

Provides:
  prepare_apl_xgb_train_param  — encode training data and upload to HANA
  train_apl_xgb                — fit APL XGBoost and return the model artifact
  save_apl_xgb_model           — persist APL debrief info to a JSON file
  prepare_apl_xgb_apply_param  — encode prediction data and upload to HANA
  apply_apl_xgb                — apply the fitted model and return a predictions DataFrame
"""

import json
import logging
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
    from hana_ml.algorithms.apl.gradient_boosting_classification import (
        GradientBoostingBinaryClassifier,
        GradientBoostingClassifier,
    )
    from hana_ml.algorithms.apl.gradient_boosting_regression import GradientBoostingRegressor
    _APL_AVAILABLE = True
except ImportError:
    GradientBoostingBinaryClassifier = None
    GradientBoostingClassifier = None
    GradientBoostingRegressor = None
    _APL_AVAILABLE = False


# ── Model registry ─────────────────────────────────────────────────────────────
# This library handles the APL XGBoost model. Its capability limits live centrally
# in tab-ai-model-limits.json (loaded into MODEL_LIMITS below); check_apl_xgb_limits
# reads them to validate inputs before training. Edit the limits there, not here.
MODEL_NAME = "apl-xgb"

MODEL_LIMITS: dict[str, dict] = load_model_limits([MODEL_NAME])

_hana_df_logger = logging.getLogger("hana_ml.dataframe")


# ── Connection helpers ─────────────────────────────────────────────────────────

def _check_hana() -> None:
    _check_hana_base()
    if not _APL_AVAILABLE:
        raise ImportError("hana_ml APL algorithms are not available. Run: pip install hana_ml")


# ── APL debrief helper ─────────────────────────────────────────────────────────

def _get_apl_info(model, task_type: str) -> dict:
    """Extract validation metrics and variable contribution count from APL model."""
    info: dict = {}
    _prev = _hana_df_logger.level
    _hana_df_logger.setLevel(logging.CRITICAL)
    try:
        if task_type == "classification":
            indicators = "('AUC','Accuracy','Precision','Recall')"
        else:
            indicators = "('MAPE','RMSE','MAE')"
        perf_filter = (
            "\"Partition\" = 'Validation' "
            f"and \"Indicator\" in {indicators}"
        )
        perf = (
            model.get_debrief_report("ClassificationRegression_Performance")
                 .filter(perf_filter)
                 .collect()
        )
        for _, row in perf.iterrows():
            info[f"apl_val_{row['Indicator'].lower()}"] = float(row["Value"])
    except Exception:
        pass
    try:
        contrib = model.get_debrief_report(
            "ClassificationRegression_VariablesContribution"
        ).collect()
        info["apl_selected_variables"] = int((contrib["Contribution"] > 0).sum())
    except Exception:
        pass
    finally:
        _hana_df_logger.setLevel(_prev)
    return info


# ── Public functions ───────────────────────────────────────────────────────────

def check_apl_xgb_limits(
    apl_model: str | dict | None,
    df: pd.DataFrame,
    target_columns: list[dict],
    skip_cols: set[str] | None = None,
) -> tuple[bool, str, dict]:
    """Check whether training inputs fit within *all* of a model's limits (MODEL_LIMITS).

    All quantities are derived by *reading* ``df`` (never copied or mutated —
    the argument is just a reference), mirroring how prepare_apl_xgb_train_param
    interprets the same inputs: every column except ``skip_cols`` and the target
    becomes an input (feature) column, and the lone target is the label.

    APL XGBoost trains a single label per model, so the target (name and task_type)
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
        apl_model:      Either a model name (key in MODEL_LIMITS, e.g. "apl-xgb"),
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
    if apl_model is None:
        return True, "", {}  # no limits to enforce
    if isinstance(apl_model, dict):
        lim = apl_model
    elif apl_model not in MODEL_LIMITS:
        return True, "", {}  # no limits defined for this model → nothing to check
    else:
        lim = MODEL_LIMITS[apl_model]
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


def prepare_apl_xgb_train_param(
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
            hdf_train   — HANA DataFrame ready for model.fit
            features    — list of feature column names (HANA-sanitized)
            n_features  — number of feature columns
            target_hana — sanitized target column name
            label_maps  — encoding maps (pass to prepare_apl_xgb_apply_param)
            string_cols — passed through
            skip_cols   — passed through
            task_type   — passed through
            n_classes   — distinct target values (classification) or None; lets
                          train_apl_xgb pick the binary vs multiclass APL classifier
            table_name  — for cleanup after training
    """
    _check_hana()
    target_hana = _sanitize_col(target_col)
    label_maps  = _build_label_maps(df_train, string_cols)
    str_hana    = {_sanitize_col(c) for c in string_cols}

    n_classes = (
        int(df_train[target_col].dropna().nunique())
        if task_type == "classification"
        else None
    )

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
        "n_classes":   n_classes,
        "table_name":  table_name,
    }


def train_apl_xgb(
    train_params: dict,
    variable_auto_selection: bool = True,
    eval_metric_regression: str = "RMSE",
    binary_classifier: bool = True,
) -> dict:
    """Train an APL XGBoost model (automated — no GridSearchCV).

    Picks the APL estimator from train_params["task_type"] and, for classification,
    from the target's class count:
      * regression                 → GradientBoostingRegressor
      * classification, >2 classes → GradientBoostingClassifier (multiclass; the
                                      only option that supports >2 classes)
      * classification, ≤2 classes → GradientBoostingBinaryClassifier when
                                      ``binary_classifier`` is True (default), else
                                      GradientBoostingClassifier.

    The binary-only GradientBoostingBinaryClassifier cannot fit a >2-class target,
    so multiclass targets always use GradientBoostingClassifier regardless of the
    flag. Keep ``binary_classifier=True`` to use the dedicated binary estimator on
    2-class problems; set it False to route binary targets through the multiclass
    estimator too (e.g. to compare the two on the same binary dataset).

    Args:
        train_params:              Output of prepare_apl_xgb_train_param (its
                                   ``n_classes`` drives the classifier choice).
        variable_auto_selection:   Enable APL variable auto-selection.
        eval_metric_regression:    Evaluation metric for regression ("RMSE", "MAE").
        binary_classifier:         Use GradientBoostingBinaryClassifier for 2-class
                                   targets (True, default); False forces the
                                   multiclass GradientBoostingClassifier.

    Returns:
        model_artifact dict with keys:
            model      — fitted APL model object
            apl_info   — debrief metrics extracted from the model, plus
                         ``apl_classifier`` naming the estimator class used
            task_type  — passed through from train_params
    """
    _check_hana()
    task_type   = train_params["task_type"]
    hdf_train   = train_params["hdf_train"]
    features    = train_params["features"]
    target_hana = train_params["target_hana"]
    n_classes   = train_params.get("n_classes")

    if task_type == "classification":
        # ≤2 classes (or unknown count) may use the binary estimator; >2 must use
        # the multiclass one. An unknown count defaults to binary only when the
        # caller still wants it, preserving the original behaviour.
        use_binary = binary_classifier and (n_classes is None or n_classes <= 2)
        if use_binary:
            model = GradientBoostingBinaryClassifier(
                variable_auto_selection=variable_auto_selection,
            )
        else:
            model = GradientBoostingClassifier(
                variable_auto_selection=variable_auto_selection,
            )
    else:
        model = GradientBoostingRegressor(
            eval_metric=eval_metric_regression,
            variable_auto_selection=variable_auto_selection,
        )

    t0 = time.perf_counter()
    model.fit(data=hdf_train, key="ID", label=target_hana, features=features, build_report=False)
    elapsed_train = time.perf_counter() - t0

    apl_info = _get_apl_info(model, task_type)
    apl_info["apl_classifier"] = type(model).__name__

    return {
        "model":         model,
        "apl_info":      apl_info,
        "elapsed_train": round(elapsed_train, 3),
        "task_type":     task_type,
    }


def save_apl_xgb_model(model_artifact: dict, file_path: "Path | str") -> None:
    """Persist APL XGBoost debrief info to a JSON file.

    Args:
        model_artifact: Output of train_apl_xgb.
        file_path:      Destination path for the JSON file (parent dirs created
                        automatically).
    """
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(model_artifact["apl_info"], f, indent=2, default=str)


def prepare_apl_xgb_apply_param(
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
        train_params: Output of prepare_apl_xgb_train_param (supplies label_maps
                      and feature configuration).
        cc:           Open HANA ConnectionContext.
        table_name:   HANA table name for the uploaded test data.

    Returns:
        apply_params dict with keys:
            hdf_test   — HANA DataFrame ready for model.predict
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


def apply_apl_xgb(model_artifact: dict, apply_params: dict) -> dict:
    """Apply a trained APL XGBoost model to new data.

    Args:
        model_artifact: Output of train_apl_xgb.
        apply_params:   Output of prepare_apl_xgb_apply_param.

    Returns:
        dict with keys:
            df_preds            — DataFrame with columns:
                                  ID, prediction, confidence, confidence_interval
            elapsed_apply       — seconds spent in predict (float, 3 dp)
    """
    _check_hana()
    model     = model_artifact["model"]
    task_type = apply_params["task_type"]
    hdf_test  = apply_params["hdf_test"]
    n_rows    = apply_params["n_rows"]

    t0 = time.perf_counter()
    pred_hdf = model.predict(data=hdf_test)
    # predict() is eager: it executes APL_APPLY_MODEL and writes the applyout
    # table, so elapsed_apply measures the inference compute. .collect() below is
    # only the download of result rows to pandas and is deliberately excluded.
    elapsed_apply = time.perf_counter() - t0
    pred_pdf = pred_hdf.collect()

    pred_pdf.columns = [c.upper() for c in pred_pdf.columns]

    # APL binary classifier returns a PROBABILITY column by default (confidence
    # of the predicted class); the regressor exposes neither probability nor
    # interval by default.
    has_probability = "PROBABILITY" in pred_pdf.columns

    _EMPTY = (None, None, None)
    if task_type == "classification":
        pred_by_id: dict[int, tuple] = {
            int(row["ID"]): (
                str(row["PREDICTED"]) if pd.notna(row["PREDICTED"]) else None,
                float(row["PROBABILITY"]) if has_probability and pd.notna(row["PROBABILITY"]) else None,
                None,
            )
            for _, row in pred_pdf.iterrows()
        }
    else:
        pred_by_id = {
            int(row["ID"]): (
                float(row["PREDICTED"]) if pd.notna(row["PREDICTED"]) else None,
                None,
                None,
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
        "df_preds":      pd.DataFrame(records),
        "elapsed_apply": round(elapsed_apply, 3),
    }
