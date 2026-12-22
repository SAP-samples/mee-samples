# Version: 08.12.2026
"""
Shared helpers for calling SAP TabPFN models via AI Core.

Provides:
  prepare_tabpfn_payload    — encode a pandas DataFrame into X_train/y_train/X_test matrices
  call_tabpfn               — call a TabPFN deployment and return an enriched response payload
  dataframe_tabpfn_response — convert the response payload into a predictions DataFrame
"""

import time

import pandas as pd
import requests

from cross_model import (
    load_ai_core_creds,
    get_ai_core_token as _get_token,
    load_model_limits,
    _build_label_maps,
)

# ── Model registry ─────────────────────────────────────────────────────────────
# MODELS lists the TabPFN models this library can call. Its deployment id is read
# from the environment (see cross_model._AI_CORE_DEPLOYMENT_ENV and .env), and its
# capability limits live centrally in tab-ai-model-limits.json (loaded into
# MODEL_LIMITS below). call_tabpfn looks the deployment up at call time.
MODELS: list[str] = [
    "sap-tabpfn-3.5-plus",
]

MODEL_LIMITS: dict[str, dict] = load_model_limits(MODELS)


# ── Encoding helpers ───────────────────────────────────────────────────────────

def _columnarize_features(
    df: pd.DataFrame,
    feature_columns: list[str],
    categorical_columns: set[str],
    text_columns: set[str],
    label_maps: dict[str, dict[str, int]],
) -> dict[str, list]:
    """Build a columnar dict {column: [values]} with per-role encoding.

    Each feature column is encoded by its role (identical for train and test):
      - categorical  -> integer label code via ``label_maps`` (missing -> None).
        Categoricals are sent as INTEGERS: the SAP TabPFN endpoint processes
        raw-string categorical columns ~10x slower even when they are flagged
        categorical, so integer codes marked via categorical_features_indices are
        the fast, lossless representation.
      - text         -> RAW string kept verbatim (missing -> None) so the endpoint
        applies its own text handling (SAP Help: TabPFN-3.5 Plus text columns).
      - numeric      -> float (European decimal comma handled; missing -> None).

    Column order follows ``feature_columns`` and is identical for train and test.
    """
    columns: dict[str, list] = {}
    for col in feature_columns:
        if col not in df.columns:
            columns[col] = [None] * len(df)
            continue
        series = df[col]
        if col in categorical_columns:
            cmap = label_maps.get(col, {})
            columns[col] = [None if pd.isna(v) else cmap.get(str(v), -1) for v in series]
        elif col in text_columns:
            columns[col] = [None if pd.isna(v) else str(v) for v in series]
        else:
            vals = []
            for v in series:
                if pd.isna(v):
                    vals.append(None)
                else:
                    try:
                        vals.append(float(str(v).replace(",", ".")))
                    except (ValueError, TypeError):
                        # Non-numeric value in a column declared numeric → send as string.
                        vals.append(str(v))
            columns[col] = vals
    return columns


# ── Public functions ───────────────────────────────────────────────────────────

def tabpfn_payload_schema(
    target_column: str,
    index_column: str,
    feature_columns: list[str],
    string_columns: set[str] | None = None,
    text_columns: set[str] | None = None,
    task: str = "classification",
    tabpfn_config: dict | None = None,
    predict_params: dict | None = None,
) -> dict:
    """Build the data-agnostic part of a TabPFN payload — task_config + metadata.

    TabPFN's request is mostly data (the X_train/y_train/X_test matrices), so the
    skeleton is small: the task_config block (task, tabpfn_config incl. categorical
    feature indices, predict_params) plus the '_' metadata that names the
    target/index columns. It depends only on the dataset schema (column order and
    which columns are categorical), not on the data rows, so it is identical for
    every context split. Add the matrices with ``tabpfn_payload_data`` (or call
    ``prepare_tabpfn_payload`` to build task_config + matrices in one step).

    Args:
        target_column:   Name of the target/label column.
        index_column:    Row-identifier column; tracked for the response DataFrame.
        feature_columns: Ordered list of feature column names (order fixes the
                         categorical_features_indices positions).
        string_columns:  Feature columns sent as raw strings (categorical + free
                         text). Those not in ``text_columns`` are marked categorical
                         via tabpfn_config.categorical_features_indices.
        text_columns:    Subset of ``string_columns`` that is free text (kind
                         "text"); left unmarked so the endpoint applies its own text
                         handling. Empty (default) → every string column is treated
                         as categorical (fast path).
        task:            "classification" or "regression".
        tabpfn_config:   Optional overrides merged into tabpfn_config.
        predict_params:  Optional overrides for predict_params. Defaults to
                         {"output_type": "probas"} for classification and
                         {"output_type": "quantiles", "quantiles": [0.1, 0.5, 0.9]}
                         for regression.

    Returns:
        Skeleton dict with task_config and the metadata fields _index_column_name,
        _target_column, _task. Merge the output of tabpfn_payload_data into it to
        obtain a payload ready for call_tabpfn.
    """
    string_columns = string_columns or set()
    text_columns = text_columns or set()

    if predict_params is None:
        if task == "classification":
            predict_params = {"output_type": "probas"}
        else:
            predict_params = {"output_type": "quantiles", "quantiles": [0.1, 0.5, 0.9]}

    cfg: dict = {"n_estimators": 8}
    if tabpfn_config:
        cfg.update(tabpfn_config)

    # Mark the declared CATEGORICAL columns (string columns that are NOT free text)
    # via categorical_features_indices, and leave the free-text columns
    # (``text_columns``) unmarked so the endpoint applies its own text handling to
    # them. Marking categoricals matters for speed: omitting the indices forces the
    # endpoint into an expensive per-column auto-detection path (~10x slower, even on
    # numeric/low-cardinality tables). Indices are positions within ``feature_columns``
    # and are identical for every context split. ``text_columns`` empty (the default)
    # marks every string column as categorical (the fast path).
    cat_indices = [
        i for i, col in enumerate(feature_columns)
        if col in string_columns and col not in text_columns
    ]
    if cat_indices:
        cfg["categorical_features_indices"] = cat_indices

    return {
        "task_config": {
            "task": task,
            "tabpfn_config": cfg,
            "predict_params": predict_params,
        },
        "_index_column_name": index_column,
        "_target_column":     target_column,
        "_task":              task,
    }


def tabpfn_payload_data(
    df_dataset: pd.DataFrame,
    target_column: str,
    index_column: str,
    feature_columns: list[str],
    string_columns: set[str] | None = None,
    text_columns: set[str] | None = None,
    task: str = "classification",
) -> dict:
    """Build the data-dependent part of a TabPFN payload: the matrices.

    Rows with a known target become X_train/y_train; rows with a NaN target become
    X_test. Feature columns are encoded per role: CATEGORICAL columns
    (``string_columns`` minus ``text_columns``) are label-encoded to integers (fast
    path — raw-string categoricals are ~10x slower on the endpoint); TEXT columns
    (``text_columns``) are kept as raw strings for the endpoint's text handling;
    all other columns are numeric floats.

    Args:
        df_dataset:      DataFrame with context rows (known targets) and/or query
                         rows (NaN targets).
        target_column:   Target/label column; NaN marks query rows.
        index_column:    Row-identifier column; excluded from features but collected
                         into _query_index_values for the response.
        feature_columns: Ordered list of feature column names to include.
        string_columns:  All string-valued feature columns (categorical + text).
        text_columns:    Subset of ``string_columns`` that is free text (raw strings);
                         the rest of ``string_columns`` is label-encoded. Empty
                         (default) → every string column is label-encoded categorical.
        task:            "classification" or "regression".

    Returns:
        {"X_train", "y_train", "X_test", "_query_index_values", "_classes"} — merge
        into a tabpfn_payload_schema skeleton to obtain a full payload for call_tabpfn.
    """
    string_columns = string_columns or set()
    text_columns = text_columns or set()
    categorical_columns = string_columns - text_columns

    df_context = df_dataset[df_dataset[target_column].notna()].copy()
    df_query   = df_dataset[df_dataset[target_column].isna()].copy()

    # Categorical columns are label-encoded to integers (fast); text columns are sent
    # as raw strings (text path). Label maps are fit on the whole frame (context +
    # query) so train/test share a stable, consistent encoding — TabPFN is
    # transductive and sees both matrices together. y_train is sent as raw class
    # labels / floats.
    label_maps = _build_label_maps(df_dataset, categorical_columns)
    X_train = _columnarize_features(df_context, feature_columns, categorical_columns, text_columns, label_maps)
    X_test  = _columnarize_features(df_query,   feature_columns, categorical_columns, text_columns, label_maps)

    if task == "classification":
        classes  = sorted(df_context[target_column].dropna().astype(str).unique())
        y_train: dict | list = {target_column: [str(v) for v in df_context[target_column]]}
    else:
        classes  = []
        y_train = {
            target_column: [float(str(v).replace(",", ".")) for v in df_context[target_column]]
        }

    query_index_values: list = (
        df_query[index_column].tolist()
        if index_column in df_query.columns
        else list(range(len(df_query)))
    )

    return {
        "X_train": X_train,
        "y_train": y_train,
        "X_test":  X_test,
        "_query_index_values": query_index_values,
        "_classes":            classes,
    }


def prepare_tabpfn_payload(
    df_dataset: pd.DataFrame,
    target_column: str,
    index_column: str,
    feature_columns: list[str],
    string_columns: set[str] | None = None,
    text_columns: set[str] | None = None,
    task: str = "classification",
    tabpfn_config: dict | None = None,
    predict_params: dict | None = None,
) -> dict:
    """Build a full TabPFN API request payload (task_config + matrices).

    Thin composition of ``tabpfn_payload_schema`` (the data-agnostic skeleton) and
    ``tabpfn_payload_data`` (the per-dataset matrices); see those for argument
    details. ``text_columns`` (a subset of ``string_columns``) is forwarded to the
    schema so free-text columns are left unmarked while the rest are flagged
    categorical. Metadata keys prefixed with '_' are consumed by call_tabpfn /
    dataframe_tabpfn_response and not sent to the API.
    """
    schema = tabpfn_payload_schema(
        target_column, index_column, feature_columns, string_columns, text_columns,
        task, tabpfn_config, predict_params,
    )
    data = tabpfn_payload_data(
        df_dataset, target_column, index_column, feature_columns, string_columns,
        text_columns, task,
    )
    return {**schema, **data}


def call_tabpfn(
    tabpfn_model: str,
    tabpfn_payload: dict,
) -> dict:
    """Call a TabPFN deployment and return an enriched response payload.

    Args:
        tabpfn_model:   Model name, must have a deployment configured in .env
                        (e.g. "sap-tabpfn-3.5-plus").
        tabpfn_payload: Request payload from prepare_tabpfn_payload.

    Returns:
        response_payload (dict) with all keys returned by the API (e.g. prediction,
        model, version, metadata, …) plus internal metadata keys prefixed with '_':
            prediction           — raw prediction array from the API;
                                   row-major [[p_c0, p_c1, ...], ...] for classification,
                                   column-major [all_p10, all_p50, all_p90] for regression.
                                   When batched (see below) this is the predictions of
                                   every batch concatenated back into one array.
            elapsed_time         — wall-clock seconds summed over all batch calls
            batch_elapsed_s      — per-batch wall time, in order
                                   (length == num_query_batches); its sum is
                                   elapsed_time
            num_query_batches    — number of API calls made over the X_test rows
            query_batch_size     — max X_test rows sent per batch
            batch_sizes          — X_test rows actually sent in each batch, in order
            num_query_rows       — total X_test rows predicted across all batches
            <other API keys>     — any additional fields returned by the last batch
            _query_index_values  — original index values for query rows
            _index_column_name   — name of the index column
            _target_column       — name of the target column
            _task                — "classification" or "regression"
            _classes             — sorted list of class labels (classification) or []

    Batching: TabPFN has no query-row limit, but the whole request must fit the
    model's ``table_size`` (total cells = rows × columns). When X_train + X_test
    would exceed it, X_test is split into batches sized so each call's
    ``(n_train + batch) × n_cols`` fits, and the model is applied once per batch
    (X_train/y_train re-sent every call). Class ordering is stable across batches
    because X_train is identical, so classification probabilities align. Models
    without limits defined (e.g. "sap-tabpfn-3") always make a single call.
    """
    creds = load_ai_core_creds()
    deployments = creds.get("deployments", {})
    if tabpfn_model not in deployments:
        raise ValueError(
            f"No deployment configured for '{tabpfn_model}'. Set its "
            f"AICORE_DEPLOYMENT_* variable in .env. Available: {list(deployments)}"
        )
    deployment_id = deployments[tabpfn_model]

    token = _get_token(creds)
    url = f"{creds['base_url']}/inference/deployments/{deployment_id}/predict"

    api_payload = {k: v for k, v in tabpfn_payload.items() if not k.startswith("_")}
    task = tabpfn_payload.get("_task", "classification")

    # Split X_test into batches so each call fits the model's table_size cap.
    # X_train/X_test are columnar dicts {col: [values]}, so the row count is a
    # column's length and a batch slices the same row window from every column.
    X_train = tabpfn_payload.get("X_train", {})
    X_test  = tabpfn_payload.get("X_test", {})

    def _n_rows(col_dict: dict) -> int:
        return len(next(iter(col_dict.values()))) if col_dict else 0

    n_train = _n_rows(X_train)
    n_test  = _n_rows(X_test)
    n_cols  = len(X_test) or len(X_train)

    lim = MODEL_LIMITS.get(tabpfn_model)
    table_size = lim.get("table_size") if lim else None
    if table_size and n_test and n_cols and (n_train + n_test) * n_cols > table_size:
        batch_size = max(1, table_size // n_cols - n_train)
    else:
        batch_size = max(1, n_test)  # single call (no limits, or table already fits)
    starts = list(range(0, n_test, batch_size)) or [0]

    pred_rows: list = []   # classification: row-major rows accumulated across batches
    pred_cols: list = []   # regression: column-major quantile lists, extended per batch
    batch_sizes: list[int] = []
    last_json: dict = {}
    batch_elapsed_s: list[float] = []  # wall time per batch

    for start in starts:
        # Slice the same row window from every column.
        chunk = {col: vals[start : start + batch_size] for col, vals in X_test.items()}
        batch_sizes.append(_n_rows(chunk))
        payload = {**api_payload, "X_test": chunk}

        t_batch = time.perf_counter()
        r = requests.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {token}",
                "AI-Resource-Group": creds["resource_group"],
            },
        )
        if not r.ok:
            print(f"  HTTP {r.status_code}: {r.text[:300]}")
            r.raise_for_status()
        batch_elapsed_s.append(round(time.perf_counter() - t_batch, 3))
        last_json = r.json()
        raw = last_json.get("prediction", [])

        if task == "classification":
            pred_rows.extend(raw)
        else:
            if not pred_cols:
                pred_cols = [list(col) for col in raw]
            else:
                for i, col in enumerate(raw):
                    if i < len(pred_cols):
                        pred_cols[i].extend(col)
    elapsed = sum(batch_elapsed_s)

    prediction = pred_rows if task == "classification" else pred_cols
    return {
        **last_json,
        "prediction":          prediction,
        "elapsed_time":        round(elapsed, 3),
        "batch_elapsed_s":     batch_elapsed_s,
        "num_query_batches":   len(batch_sizes),
        "query_batch_size":    batch_size,
        "batch_sizes":         batch_sizes,
        "num_query_rows":      n_test,
        "_query_index_values": tabpfn_payload.get("_query_index_values", []),
        "_index_column_name":  tabpfn_payload.get("_index_column_name", "index"),
        "_target_column":      tabpfn_payload.get("_target_column", ""),
        "_task":               task,
        "_classes":            tabpfn_payload.get("_classes", []),
    }


def check_tabpfn_limits(
    tabpfn_model: str | dict | None,
    df: pd.DataFrame,
    target_columns: list[dict],
    skip_cols: set[str] | None = None,
) -> tuple[bool, str, dict]:
    """Check whether a dataset fits within *all* of a model's limits (MODEL_LIMITS).

    Mirrors check_rpt_limits in rpt.py. All quantities are derived by *reading*
    ``df`` (never copied or mutated — the argument is just a reference), the same
    way prepare_tabpfn_payload interprets the inputs: a row is a *query* row
    (X_test) when its first target column is NaN/absent, otherwise a *context*
    (training) row (X_train / y_train).

    Every test is evaluated (no early return) so the returned ``details`` dict
    reports the result of *all* applicable checks, in this order:
        training rows       — known-target (context) rows  vs max_training_rows
        target columns      — len(target_columns)          vs max_target_columns
        tasks               — each target's ``task_type`` is supported
        number of columns   — df columns, minus skip_cols  vs max_columns
        table size          — all rows × columns vs table_size. Batch-aware: only
                              the training-only footprint (training rows × columns)
                              is blocking, because call_tabpfn batches X_test so
                              each call fits. When the full table exceeds the cap
                              but training alone fits, this records the X_test batch
                              plan and does NOT fail the run.
        target classes      — distinct values of each       vs max_target_classes
                              classification target (max across targets; omitted
                              when no classification target is present)

    Note vs check_rpt_limits: TabPFN has no max_query_rows; its query rows (X_test)
    are instead bounded by the table_size (total-cell) cap, which call_tabpfn
    enforces by batching X_test. The signature and everything else are identical
    so the two can share a call site.

    Args:
        tabpfn_model:   Either a model name (key in MODEL_LIMITS), the model's limit
                        dict directly, or None. A name not in MODEL_LIMITS and None
                        both mean "no limits to enforce" → (True, "", {}). Note that
                        "sap-tabpfn-3" has no limits defined yet, so passing its name
                        yields (True, "", {}).
        df:             Dataset with context and/or query rows. Read-only; not copied.
        target_columns: Target config dicts (as for check_rpt_limits), e.g.
                        [{"name": "PRICE", "task_type": "regression"}]. TabPFN
                        predicts a single target, but the list form keeps the
                        signature identical to check_rpt_limits.
        skip_cols:      Optional set of columns to exclude from the column count
                        (e.g. the index column — not part of the feature matrix).
                        Defaults to None (every df column counts toward max_columns).

    Returns:
        (ok, reason, details):
            ok      — True iff every *blocking* test passed; the table_size cap is
                      only blocking for the training-only footprint (X_test is
                      batched), so a table that exceeds it solely via query rows
                      still returns ok=True. False means skip this run.
            reason  — the first failing test as "<key>: <value>", or "" when ok.
            details — one entry per applicable test, numeric tests formatted as
                      "<value> (max <limit>)" for both pass and fail; the table
                      size entry shows the X_test batch plan when batching applies.
        When no limits apply (unknown model name, or None) returns (True, "", {}).
    """
    if tabpfn_model is None:
        return True, "", {}  # no limits to enforce
    if isinstance(tabpfn_model, dict):
        lim = tabpfn_model
    elif tabpfn_model not in MODEL_LIMITS:
        return True, "", {}  # no limits defined for this model → nothing to check
    else:
        lim = MODEL_LIMITS[tabpfn_model]
    if not target_columns:
        return False, "no target_columns provided", {}

    skip_cols = skip_cols or set()
    details: dict = {}
    failures: list[str] = []

    def _record_num(key: str, value: int, limit: int) -> None:
        details[key] = f"{value} (max {limit})"
        if value > limit:
            failures.append(f"{key}: {details[key]}")

    # Split rows the same way prepare_tabpfn_payload does.
    first_target = target_columns[0]["name"]
    if first_target in df.columns:
        n_query_rows = int(df[first_target].isna().sum())
    else:
        n_query_rows = len(df)
    n_training_rows = len(df) - n_query_rows

    _record_num("training rows", n_training_rows, lim["max_training_rows"])
    _record_num("target columns", len(target_columns), lim["max_target_columns"])

    task_types = [tc.get("task_type") for tc in target_columns if tc.get("task_type") is not None]
    if task_types:
        requested = ", ".join(sorted(set(task_types)))
        details["tasks"] = f"{requested} (allowed: {', '.join(lim['tasks'])})"
        if any(t not in lim["tasks"] for t in task_types):
            failures.append(f"tasks: {details['tasks']}")

    n_columns = sum(1 for c in df.columns if c not in skip_cols)
    _record_num("number of columns", n_columns, lim["max_columns"])

    # table_size (total cells) is batch-aware: call_tabpfn splits X_test into
    # batches so each call fits. Batching cannot shrink the training rows, which
    # are re-sent every call — so only the training-only footprint is blocking.
    limit_cells = lim["table_size"]
    full_cells = len(df) * n_columns
    train_cells = n_training_rows * n_columns
    if train_cells > limit_cells:
        # Even one query row with the full context exceeds the cap → cannot batch.
        details["table size"] = f"{full_cells} (max {limit_cells})"
        failures.append(f"table size: {details['table size']}")
    elif full_cells > limit_cells and n_columns:
        # Batchable: size X_test so (n_train + batch) × n_cols fits.
        batch = max(1, limit_cells // n_columns - n_training_rows)
        n_batches = -(-n_query_rows // batch) if batch else 1  # ceil div
        details["table size"] = (
            f"{full_cells} (max {limit_cells}; X_test batched "
            f"{batch}/batch → {n_batches} batch(es))"
        )
    else:
        details["table size"] = f"{full_cells} (max {limit_cells})"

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


def dataframe_tabpfn_response(response_payload: dict) -> pd.DataFrame:
    """Convert a TabPFN response payload into a predictions DataFrame.

    Mirrors the output schema of dataframe_rpt_response for easy model comparison:

        Classification:
            prediction          — predicted class label (string)
            confidence          — probability of the predicted class
            confidence_interval — None

        Regression (quantile output):
            prediction          — P50 point estimate
            confidence          — None
            confidence_interval — [P10, P90]

    Args:
        response_payload: Dict returned by call_tabpfn.

    Returns:
        df_predictions: DataFrame with columns
            [<index_column>, prediction, confidence, confidence_interval]
    """
    raw_prediction     = response_payload.get("prediction", [])
    query_index_values = response_payload.get("_query_index_values", [])
    index_column_name  = response_payload.get("_index_column_name", "index")
    task               = response_payload.get("_task", "classification")
    # Prefer the API's `class_labels` (the actual probability-column order) over the
    # locally computed `_classes`; fall back to `_classes` when absent.
    classes            = response_payload.get("class_labels") or response_payload.get("_classes", [])

    records: list[dict] = []

    if task == "classification":
        # row-major: prediction[i] = [p_class0, p_class1, ...]
        for i, probs in enumerate(raw_prediction):
            idx = query_index_values[i] if i < len(query_index_values) else i
            probs_f  = [float(p) for p in probs]
            best_idx = probs_f.index(max(probs_f))
            prediction = classes[best_idx] if best_idx < len(classes) else str(best_idx)
            records.append({
                index_column_name:     idx,
                "prediction":          prediction,
                "confidence":          probs_f[best_idx],
                "confidence_interval": None,
            })

    else:
        # column-major: prediction[0]=all_p10, prediction[1]=all_p50, prediction[2]=all_p90
        p10_list = [float(v) for v in raw_prediction[0]]
        p50_list = [float(v) for v in raw_prediction[1]]
        p90_list = [float(v) for v in raw_prediction[2]]
        for i, (p50, p10, p90) in enumerate(zip(p50_list, p10_list, p90_list)):
            idx = query_index_values[i] if i < len(query_index_values) else i
            records.append({
                index_column_name:     idx,
                "prediction":          p50,
                "confidence":          None,
                "confidence_interval": [p10, p90],
            })

    return pd.DataFrame(records)
