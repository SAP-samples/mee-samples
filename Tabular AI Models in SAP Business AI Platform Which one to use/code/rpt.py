# Version: 08.12.2026
"""
Shared helpers for calling SAP RPT models via AI Core.

Provides:
  prepare_rpt_payload  — build the API request payload from a pandas DataFrame
  call_rpt             — call an RPT model and return an enriched response payload
  dataframe_rpt_response — convert the response payload into a predictions DataFrame
"""

import time

import pandas as pd
import requests

from cross_model import load_ai_core_creds, get_ai_core_token as _get_token, load_model_limits

# ── Model registry ─────────────────────────────────────────────────────────────
# MODELS lists the RPT models this library handles. Their capability limits live
# centrally in tab-ai-model-limits.json (loaded into MODEL_LIMITS below) — add a
# new model's limits there and append its name here. Deployment IDs are read from
# the environment (see cross_model._AI_CORE_DEPLOYMENT_ENV and .env), looked up in
# call_rpt. sap-rpt-1.6 (base) and sap-rpt-1.6-large are the two RPT variants used
# in the benchmark; sap-rpt-1.6-large additionally supports a "deep" context mode
# (see context_mode in rpt_payload_schema).
MODELS: list[str] = [
    "sap-rpt-1.6",
    "sap-rpt-1.6-large",
]

MODEL_LIMITS: dict[str, dict] = load_model_limits(MODELS)


# ── Public functions ───────────────────────────────────────────────────────────

def rpt_payload_schema(
    target_columns: list[dict],
    index_column: str,
    feature_columns: dict,
    explanations: dict | None = None,
    context_mode: str | None = None,
) -> dict:
    """Build the data-agnostic part of an RPT payload — everything except the rows.

    This skeleton is identical for every context split and (with the current API)
    for every RPT model: it depends only on the dataset schema, not on the data
    rows or the chosen model. Add the per-split rows with ``rpt_payload_rows`` (or
    call ``prepare_rpt_payload`` to build schema + rows in one step).

    Args:
        target_columns: List of target column config dicts, e.g.:
                        [{"name": "PRICE", "prediction_placeholder": "?",
                          "task_type": "regression"}]
        index_column:   Name of the row-identifier column; tracked for the response
                        DataFrame (not itself a schema column).
        feature_columns: Schema dict for feature columns, e.g.:
                        {"AGE": {"dtype": "numeric"}, "HOUSING": {"dtype": "string"}}
        explanations:   Optional explanations config forwarded verbatim into
                        prediction_config.explanations (RPT 1.5 feature), e.g.:
                        {"top-column-scores": "5", "top_relevant_context_rows": "3"}
        context_mode:   Optional prediction_config.context_mode value. Only
                        ``sap-rpt-1.6-large`` honours it; accepted values are
                        "default" (the API default — identical to omitting it) and
                        "deep". "deep" raises prediction accuracy at the cost of
                        higher latency and is recommended only when more than ~8000
                        context rows are available. When None the key is omitted
                        entirely (so other models never receive it).

    Returns:
        Skeleton dict with prediction_config, data_schema, parse_data_types and the
        metadata field _index_column_name. Merge the output of rpt_payload_rows into
        it to obtain a payload ready for call_rpt.
    """
    data_schema = dict(feature_columns)
    for tc in target_columns:
        dtype = "string" if tc.get("task_type") == "classification" else "numeric"
        data_schema[tc["name"]] = {"dtype": dtype}

    prediction_config: dict = {"target_columns": target_columns}
    if explanations is not None:
        prediction_config["explanations"] = explanations
    if context_mode is not None:
        prediction_config["context_mode"] = context_mode

    return {
        "prediction_config": prediction_config,
        "data_schema": data_schema,
        "parse_data_types": "false",
        "_index_column_name": index_column,
    }


def rpt_payload_rows(
    df_dataset: pd.DataFrame,
    target_columns: list[dict],
    index_column: str,
    feature_columns: dict,
) -> dict:
    """Build the data-dependent part of an RPT payload: rows + query index values.

    Rows where the first target column is NaN/None become query rows (placeholder
    inserted). All other rows become context rows (actual target value used).
    Columns not in feature_columns or target_columns are excluded.

    Args:
        df_dataset:     DataFrame containing context rows (known targets) and/or
                        query rows (NaN targets).
        target_columns: Target column config dicts (as for rpt_payload_schema).
        index_column:   Row-identifier column; excluded from the payload rows but
                        collected into _query_index_values for the response.
        feature_columns: Schema dict for feature columns.

    Returns:
        {"rows": [...], "_query_index_values": [...]} — merge into an
        rpt_payload_schema skeleton to obtain a full payload for call_rpt.
    """
    target_col_names = {tc["name"] for tc in target_columns}
    placeholder_by_target = {tc["name"]: tc["prediction_placeholder"] for tc in target_columns}

    # Target dtypes, to coerce target values the way the schema declares them.
    target_dtype = {
        tc["name"]: ("string" if tc.get("task_type") == "classification" else "numeric")
        for tc in target_columns
    }

    included_cols = set(feature_columns.keys()) | target_col_names

    first_target = target_columns[0]["name"]

    rows: list[dict] = []
    query_index_values: list = []

    for _, row in df_dataset.iterrows():
        is_query = (
            pd.isna(row[first_target])
            if first_target in df_dataset.columns
            else True
        )

        if is_query and index_column in df_dataset.columns:
            query_index_values.append(row[index_column])

        row_dict: dict = {}
        for col in included_cols:
            if col not in df_dataset.columns:
                continue
            val = row[col]

            if col in target_col_names:
                if pd.isna(val):
                    row_dict[col] = placeholder_by_target.get(col, "?")
                elif target_dtype[col] == "string":
                    row_dict[col] = str(val)
                else:
                    row_dict[col] = float(str(val).replace(",", "."))
            else:
                if pd.isna(val):
                    row_dict[col] = ""
                elif feature_columns[col]["dtype"] == "string":
                    row_dict[col] = str(val)
                else:
                    try:
                        row_dict[col] = float(str(val).replace(",", "."))
                    except (ValueError, TypeError):
                        row_dict[col] = str(val)

        rows.append(row_dict)

    return {"rows": rows, "_query_index_values": query_index_values}


def prepare_rpt_payload(
    df_dataset: pd.DataFrame,
    target_columns: list[dict],
    index_column: str,
    feature_columns: dict,
    explanations: dict | None = None,
    context_mode: str | None = None,
) -> dict:
    """Build a full RPT API request payload (schema + rows) from a pandas DataFrame.

    Thin composition of ``rpt_payload_schema`` (the data-agnostic skeleton) and
    ``rpt_payload_rows`` (the per-dataset rows); see those for argument details
    (including ``context_mode``, the sap-rpt-1.6-large "default"/"deep" knob).
    Metadata fields prefixed with '_' are consumed by call_rpt /
    dataframe_rpt_response and not sent to the API.
    """
    schema = rpt_payload_schema(
        target_columns, index_column, feature_columns, explanations, context_mode
    )
    rows = rpt_payload_rows(df_dataset, target_columns, index_column, feature_columns)
    return {**schema, **rows}


def call_rpt(rpt_model: str, rpt_payload: dict) -> dict:
    """Call an RPT model and return an enriched response payload.

    Separates context rows from query rows by detecting the placeholder value,
    then batches query rows and sends each batch (prepended with all context rows)
    to the AI Core inference endpoint.

    Args:
        rpt_model:   Model name, must be a key in MODEL_LIMITS (e.g. "sap-rpt-1.5").
        rpt_payload: Request payload from prepare_rpt_payload.

    Returns:
        response_payload (dict) with keys:
            predictions          — list of per-row prediction dicts from the API
            last_status          — status dict from the final batch
            worst_status         — status dict with the highest code across all batches
                                   (code 0=ok, 1=warning); useful when batching
            metadata             — aggregated metadata (num_columns, num_rows,
                                   num_predictions, num_query_rows) across all batches
            elapsed_time         — wall-clock seconds summed over all batch calls
            num_query_batches    — number of API calls made (query rows / query_batch_size)
            query_batch_size     — max query rows per batch (the model's max_query_rows)
            batch_sizes          — query rows actually sent in each batch, in order
            num_query_rows       — total query rows predicted across all batches
            <other API keys>     — any additional fields returned by the last batch response
            _query_index_values  — original index values for query rows
            _index_column_name   — name of the index column
            _target_columns      — list of target column names
    """
    if rpt_model not in MODEL_LIMITS:
        raise ValueError(f"Unknown model '{rpt_model}'. Available: {list(MODEL_LIMITS)}")

    max_query = MODEL_LIMITS[rpt_model]["max_query_rows"]

    creds = load_ai_core_creds()
    deployments = creds.get("deployments", {})
    if rpt_model not in deployments:
        raise ValueError(
            f"No deployment configured for '{rpt_model}'. Set its "
            f"AICORE_DEPLOYMENT_* variable in .env. Available: {list(deployments)}"
        )
    deployment_id = deployments[rpt_model]
    token = _get_token(creds)
    url = f"{creds['base_url']}/inference/deployments/{deployment_id}/predict"

    # Extract metadata (not forwarded to the API)
    query_index_values = rpt_payload.get("_query_index_values", [])
    index_column_name = rpt_payload.get("_index_column_name", "index")
    target_col_names = [tc["name"] for tc in rpt_payload["prediction_config"]["target_columns"]]

    first_target = rpt_payload["prediction_config"]["target_columns"][0]["name"]
    placeholder = rpt_payload["prediction_config"]["target_columns"][0]["prediction_placeholder"]

    all_rows = rpt_payload.get("rows", [])
    context_rows = [r for r in all_rows if r.get(first_target) != placeholder]
    query_rows = [r for r in all_rows if r.get(first_target) == placeholder]

    base_payload = {
        k: v for k, v in rpt_payload.items()
        if k not in ("rows", "_query_index_values", "_index_column_name")
    }

    all_predictions: list[dict] = []
    last_status: dict = {}
    worst_status: dict = {}
    agg_metadata: dict = {
        "num_columns": 0,
        "num_rows": 0,
        "num_predictions": 0,
        "num_query_rows": 0,
    }
    # Fields handled explicitly; everything else is passed through from the last batch.
    _HANDLED = {"predictions", "status", "metadata"}
    last_result: dict = {}
    batch_sizes: list[int] = []  # query rows sent per API call (for metadata)

    t0 = time.perf_counter()
    for start in range(0, len(query_rows), max_query):
        batch = query_rows[start : start + max_query]
        batch_sizes.append(len(batch))
        payload = {**base_payload, "rows": context_rows + batch}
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
        result = r.json()
        last_result = result
        last_status = result.get("status", {})
        if last_status.get("code", 0) >= worst_status.get("code", 0):
            worst_status = last_status
        meta = result.get("metadata", {})
        agg_metadata["num_columns"] = meta.get("num_columns", 0)
        agg_metadata["num_rows"] += meta.get("num_rows", 0)
        agg_metadata["num_predictions"] += meta.get("num_predictions", 0)
        agg_metadata["num_query_rows"] += meta.get("num_query_rows", 0)
        all_predictions.extend(result.get("predictions", []))
    elapsed = time.perf_counter() - t0

    extra = {k: v for k, v in last_result.items() if k not in _HANDLED}
    return {
        **extra,
        "predictions": all_predictions,
        "last_status": last_status,
        "worst_status": worst_status,
        "metadata": agg_metadata,
        "elapsed_time": round(elapsed, 3),
        "num_query_batches": len(batch_sizes),
        "query_batch_size": max_query,
        "batch_sizes": batch_sizes,
        "num_query_rows": len(query_rows),
        "_query_index_values": query_index_values,
        "_index_column_name": index_column_name,
        "_target_columns": target_col_names,
    }


def check_rpt_limits(
    rpt_model: str | dict | None,
    df: pd.DataFrame,
    target_columns: list[dict],
    skip_cols: set[str] | None = None,
) -> tuple[bool, str, dict]:
    """Check whether a dataset fits within *all* of a model's limits (MODEL_LIMITS).

    All quantities are derived by *reading* ``df`` (never copied or mutated — the
    argument is just a reference), mirroring how prepare_rpt_payload interprets
    the same inputs: a row is a *query* row when its first target column is
    NaN/absent, otherwise a *context* row.

    Every test is evaluated (no early return) so the returned ``details`` dict
    reports the result of *all* applicable checks, in this order:
        context rows        — known-target rows            vs max_context_rows
        query rows          — NaN-target rows; NON-blocking: call_rpt batches
                              them by max_query_rows, so this records the batch
                              plan ("<n> (max <q>/batch → <k> batch(es))") and
                              never fails the run on query-row count alone
        target columns      — len(target_columns)          vs max_target_columns
        tasks               — each target's ``task_type`` is supported
        number of columns   — df columns, minus skip_cols  vs max_columns
        target classes      — distinct values of each       vs max_target_classes
                              classification target (max across targets; omitted
                              when no classification target is present)

    Args:
        rpt_model:      Either a model name (key in MODEL_LIMITS), the model's limit
                        dict directly, or None. A name not in MODEL_LIMITS and None
                        both mean "no limits to enforce" → (True, "", {}).
        df:             Dataset with context and/or query rows. Read-only; not copied.
        target_columns: Target config dicts (as passed to prepare_rpt_payload),
                        e.g. [{"name": "PRICE", "task_type": "regression"}].
        skip_cols:      Optional set of columns to exclude from the column count
                        (e.g. the index column — not part of the sent schema).
                        Defaults to None (every df column counts toward max_columns).

    Returns:
        (ok, reason, details):
            ok      — True iff every *blocking* test passed (query rows are not
                      blocking — they are batched); False means skip this run.
            reason  — the first failing test as "<key>: <value>" (e.g.
                      "number of columns: 120 (max 100)"), or "" when ok.
            details — one entry per applicable test, numeric tests formatted as
                      "<value> (max <limit>)" for both pass and fail; the query
                      rows entry shows the batch plan instead.
        When no limits apply (unknown model name, or None) returns (True, "", {}).
    """
    if rpt_model is None:
        return True, "", {}  # no limits to enforce
    if isinstance(rpt_model, dict):
        lim = rpt_model
    elif rpt_model not in MODEL_LIMITS:
        return True, "", {}  # no limits defined for this model → nothing to check
    else:
        lim = MODEL_LIMITS[rpt_model]
    if not target_columns:
        return False, "no target_columns provided", {}

    skip_cols = skip_cols or set()
    details: dict = {}
    failures: list[str] = []

    def _record_num(key: str, value: int, limit: int) -> None:
        details[key] = f"{value} (max {limit})"
        if value > limit:
            failures.append(f"{key}: {details[key]}")

    # Split rows the same way prepare_rpt_payload does.
    first_target = target_columns[0]["name"]
    if first_target in df.columns:
        n_query_rows = int(df[first_target].isna().sum())
    else:
        n_query_rows = len(df)
    n_context_rows = len(df) - n_query_rows

    _record_num("context rows", n_context_rows, lim["max_context_rows"])
    # Query rows are NOT a blocking limit: call_rpt batches them by max_query_rows
    # and applies the model once per batch. Record the batch plan for visibility
    # but never fail the run on query-row count alone.
    max_query = lim["max_query_rows"]
    n_query_batches = -(-n_query_rows // max_query) if max_query else 1  # ceil div
    details["query rows"] = (
        f"{n_query_rows} (max {max_query}/batch → {n_query_batches} batch(es))"
    )
    _record_num("target columns", len(target_columns), lim["max_target_columns"])

    task_types = [tc.get("task_type") for tc in target_columns if tc.get("task_type") is not None]
    if task_types:
        requested = ", ".join(sorted(set(task_types)))
        details["tasks"] = f"{requested} (allowed: {', '.join(lim['tasks'])})"
        if any(t not in lim["tasks"] for t in task_types):
            failures.append(f"tasks: {details['tasks']}")

    n_columns = sum(1 for c in df.columns if c not in skip_cols)
    _record_num("number of columns", n_columns, lim["max_columns"])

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


def dataframe_rpt_response(response_payload: dict) -> pd.DataFrame:
    """Convert an RPT response payload into a predictions DataFrame.

    Args:
        response_payload: Dict returned by call_rpt.

    Returns:
        df_predictions: DataFrame with columns
            [<index_column>, prediction, confidence, confidence_interval]
        where <index_column> is the original row-identifier column name,
        confidence is the per-class score (classification) or None (regression),
        and confidence_interval is [lower, upper] (regression) or None (classification).
    """
    predictions = response_payload.get("predictions", [])
    query_index_values = response_payload.get("_query_index_values", [])
    index_column_name = response_payload.get("_index_column_name", "index")
    target_columns = response_payload.get("_target_columns", [])

    first_target = target_columns[0] if target_columns else None

    records: list[dict] = []
    for i, pred_entry in enumerate(predictions):
        idx = query_index_values[i] if i < len(query_index_values) else i

        if first_target and first_target in pred_entry:
            raw = pred_entry[first_target]
            entry = raw[0] if isinstance(raw, list) else raw
            prediction = entry.get("prediction")
            # API may use "score" (bankmarketing) or "confidence" (payment-late)
            confidence = entry.get("score") or entry.get("confidence")
            confidence_interval = entry.get("confidence_interval")
        else:
            prediction = None
            confidence = None
            confidence_interval = None

        records.append({
            index_column_name: idx,
            "prediction": prediction,
            "confidence": confidence,
            "confidence_interval": confidence_interval,
        })

    return pd.DataFrame(records)
