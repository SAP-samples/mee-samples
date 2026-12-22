# Version: 08.12.2026
"""
Workflow helpers for the run-models workflow (workflow-tab-ai-run-models.md).

Dataset-agnostic utilities for:
  - Loading dataset metadata from tabular-ai/datasets/<folder>/
  - Discovering available context splits and split numbers
  - Loading train/pred CSVs
  - Building output file paths (predictions + models)
  - Saving prediction CSVs
  - Deterministic reshuffling of DataFrames
  - Building RPT/TabPFN schema dicts from metadata
  - Running each model across all splits (RunCtx + runner functions)
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from rpt import (
    prepare_rpt_payload, rpt_payload_schema, rpt_payload_rows,
    call_rpt, dataframe_rpt_response, check_rpt_limits,
    MODEL_LIMITS as RPT_MODEL_LIMITS,
)
from tabpfn import (
    prepare_tabpfn_payload, tabpfn_payload_schema, tabpfn_payload_data,
    call_tabpfn, dataframe_tabpfn_response, check_tabpfn_limits,
    MODEL_LIMITS as TABPFN_MODEL_LIMITS,
)
from pal_hgbt import (
    prepare_pal_hgbt_train_param, train_pal_hgbt, save_pal_hgbt_model,
    prepare_pal_hgbt_apply_param, apply_pal_hgbt, check_pal_hgbt_limits,
    connect as pal_connect,
)
from apl_xgb import (
    prepare_apl_xgb_train_param, train_apl_xgb, save_apl_xgb_model,
    prepare_apl_xgb_apply_param, apply_apl_xgb, check_apl_xgb_limits,
    connect as apl_connect,
)
from cross_model import load_model_limits


# ── Metadata ──────────────────────────────────────────────────────────────────

def load_ml_metadata(datasets_dir: "Path | str", dataset_folder: str) -> dict:
    """Load <folder>-metadata-ml.json from <datasets_dir>/<folder>/dataset/."""
    path = Path(datasets_dir) / dataset_folder / "dataset" / f"{dataset_folder}-metadata-ml.json"
    with open(path) as f:
        return json.load(f)


def load_full_metadata(datasets_dir: "Path | str", dataset_folder: str) -> dict:
    """Load <folder>-metadata.json from <datasets_dir>/<folder>/dataset/."""
    path = Path(datasets_dir) / dataset_folder / "dataset" / f"{dataset_folder}-metadata.json"
    with open(path) as f:
        return json.load(f)


def derive_string_cols(full_metadata: dict, feature_cols: list[str]) -> set[str]:
    """Return feature columns that are categorical strings, derived from full metadata.

    Looks for datatype=="string" or kind=="category" in the metadata columns list.
    """
    string_cols: set[str] = set()
    for col_info in full_metadata.get("columns", []):
        name = col_info.get("name", "")
        if name not in feature_cols:
            continue
        if col_info.get("datatype") == "string" or col_info.get("kind") == "category":
            string_cols.add(name)
    return string_cols


def derive_text_cols(full_metadata: dict, feature_cols: list[str]) -> set[str]:
    """Return feature columns that are free text, derived from full metadata.

    A column is free text when its metadata ``kind`` is "text" (e.g. drug-enforcement
    ``reason_for_recall`` / ``product_description``, used-car-prices ``name``). This is
    a subset of ``derive_string_cols`` (every "text" column is also datatype "string").

    The distinction drives per-model handling downstream:
      - RPT:        text and categorical are both sent as dtype "string" (no change).
      - TabPFN:     categorical columns are marked via categorical_features_indices;
                    text columns are left unmarked for the endpoint's text path.
      - PAL / APL:  text columns are excluded (classical trees cannot use free text;
                    label-encoding a near-unique string is noise).
    """
    text_cols: set[str] = set()
    for col_info in full_metadata.get("columns", []):
        name = col_info.get("name", "")
        if name in feature_cols and col_info.get("kind") == "text":
            text_cols.add(name)
    return text_cols


# ── Data discovery ─────────────────────────────────────────────────────────────

def discover_context_splits(data_dir: "Path | str") -> list[str]:
    """Return sorted list of context split subfolder names (e.g. ['split-25', 'split-50']).

    Excludes reshuffled subfolders (those ending in '-reshuffled').
    Sorted by the numeric context percentage.
    """
    data_dir = Path(data_dir)
    if not data_dir.is_dir():
        return []

    def pct_key(name: str) -> int:
        try:
            return int(name.split("-")[1])
        except (IndexError, ValueError):
            return 0

    return sorted(
        [
            d.name for d in data_dir.iterdir()
            if d.is_dir()
            and d.name.startswith("split-")
            and not d.name.endswith("-reshuffled")
        ],
        key=pct_key,
    )


def discover_split_numbers(split_dir: "Path | str", dataset: str) -> list[int]:
    """Return sorted list of split numbers found via <dataset>_train_<N>.csv files."""
    split_dir = Path(split_dir)
    nums: set[int] = set()
    for f in split_dir.glob(f"{dataset}_train_*.csv"):
        try:
            nums.add(int(f.stem.rsplit("_", 1)[1]))
        except (IndexError, ValueError):
            pass
    return sorted(nums)


# ── Data loading ───────────────────────────────────────────────────────────────

def load_split_files(
    data_dir: "Path | str",
    context_split: str,
    dataset: str,
    split_num: int,
    decimal: str = ".",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load train and pred CSVs for a given context split and split number.

    Returns (df_train, df_pred). Files are semicolon-delimited.
    """
    split_dir = Path(data_dir) / context_split
    df_train = pd.read_csv(
        split_dir / f"{dataset}_train_{split_num}.csv", sep=";", decimal=decimal
    )
    df_pred = pd.read_csv(
        split_dir / f"{dataset}_pred_{split_num}.csv", sep=";", decimal=decimal
    )
    return df_train, df_pred


# ── Output path construction ──────────────────────────────────────────────────

def make_pred_output_path(
    test_dir: "Path | str",
    context_split: str,
    dataset: str,
    split_num: int,
    model_tag: str,
    reshuffled: bool = False,
) -> Path:
    """Return the output path for a predictions CSV.

    Structure: test_dir/test-predictions/<context_split>[-reshuffled]/<model_tag>/
               <dataset>_predicted_<split_num>.csv
    """
    subfolder = f"{context_split}-reshuffled" if reshuffled else context_split
    return (
        Path(test_dir) / "test-predictions" / subfolder / model_tag
        / f"{dataset}_predicted_{split_num}.csv"
    )


def make_metadata_output_path(
    test_dir: "Path | str",
    context_split: str,
    dataset: str,
    split_num: int,
    model_tag: str,
    reshuffled: bool = False,
) -> Path:
    """Return the output path for run metadata JSON (mirrors make_pred_output_path)."""
    subfolder = f"{context_split}-reshuffled" if reshuffled else context_split
    return (
        Path(test_dir) / "test-predictions" / subfolder / model_tag
        / f"{dataset}_metadata_{split_num}.json"
    )


def make_model_output_path(
    test_dir: "Path | str",
    context_split: str,
    dataset: str,
    model_tag: str,
    split_num: int,
    reshuffled: bool = False,
) -> Path:
    """Return the output path for a saved classical ML model artifact.

    Structure: test_dir/test-models/<context_split>[-reshuffled]/
               <dataset>_<model_tag>_<split_num>.json
    """
    subfolder = f"{context_split}-reshuffled" if reshuffled else context_split
    return (
        Path(test_dir) / "test-models" / subfolder
        / f"{dataset}_{model_tag}_{split_num}.json"
    )


# ── Saving predictions ─────────────────────────────────────────────────────────

def save_predictions_csv(
    df_pred: pd.DataFrame,
    df_predictions: pd.DataFrame,
    index_col: "str | None",
    target_col: str,
    out_path: "Path | str",
) -> None:
    """Save predictions back onto the pred DataFrame as a semicolon-delimited CSV.

    Args:
        df_pred:       Original prediction DataFrame (defines row order and columns).
        df_predictions: DataFrame from a model response, with a 'prediction' column.
                        For foundation models, also contains index_col for alignment.
                        For classical ML (PAL/APL), sequential by position.
        index_col:     Column used for alignment if present in df_predictions.
                       Pass None to use positional alignment (PAL/APL).
        target_col:    Target column in df_pred to overwrite with predictions.
        out_path:      Output file path; parent dirs are created automatically.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df_out = df_pred.copy()
    if index_col and index_col in df_predictions.columns:
        pred_map = dict(zip(df_predictions[index_col], df_predictions["prediction"]))
        df_out[target_col] = df_out[index_col].map(pred_map)
    else:
        df_out[target_col] = df_predictions["prediction"].values
    df_out.to_csv(out_path, sep=";", index=False)


def save_run_metadata(
    out_path: "Path | str",
    data: dict,
) -> None:
    """Save per-run metadata as JSON alongside the predictions CSV."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(data, f, indent=2, default=str)


# ── Reshuffling ────────────────────────────────────────────────────────────────

def reshuffle_seed(split_num: int, context_pct: int) -> int:
    """Return the deterministic shuffle seed for a reshuffling probe."""
    return split_num * 1000 + context_pct + 50000


def shuffle_dataframe(df: pd.DataFrame, seed: int) -> pd.DataFrame:
    """Return a copy of df with rows shuffled using the given seed."""
    return df.sample(frac=1, random_state=seed).reset_index(drop=True)


def context_pct_from_split(context_split: str) -> int:
    """Extract the numeric percentage from a context split name like 'split-75'."""
    try:
        return int(context_split.split("-")[1])
    except (IndexError, ValueError):
        return 0


def largest_feasible_split(feasible_splits: list[str]) -> "str | None":
    """Return the context split name with the largest percentage, or None."""
    if not feasible_splits:
        return None
    return max(feasible_splits, key=context_pct_from_split)


# ── Resume helpers ─────────────────────────────────────────────────────────────

def _resolve_skip_existing(n_existing: int, label: str, overwrite: bool) -> bool:
    """Decide whether to skip existing result files, non-interactively.

    Returns True when existing files should be skipped (``overwrite=False``) and
    False when they will be re-run and overwritten (``overwrite=True``). Prints a
    note when any result files already exist so the choice is visible in the log.
    """
    if n_existing > 0:
        action = "clearing & re-running" if overwrite else "skipping"
        print(f"\n  *** Found {n_existing} existing result file(s) for {label} — {action}")
    return not overwrite


def _clear_existing_outputs(
    ctx: "RunCtx",
    model_tag: str,
    scenarios: "list[tuple[str | None, int]]",
    *,
    reshuffled: bool = False,
    has_model: bool = False,
) -> int:
    """Delete existing output files for the given scenarios (used by overwrite=True).

    ``scenarios`` is a list of ``(context_split, split_num)`` pairs; entries whose
    context_split is None (no feasible split) are ignored.

    Why this exists: ``overwrite=True`` overwrites each scenario's files in place as
    the loop reaches them — it does NOT clear outputs up front. If a re-run over an
    already-populated results directory is interrupted, the not-yet-reached scenarios
    keep their STALE files from the previous run. A later ``overwrite=False`` resume
    then sees those files, prints SKIP, and silently leaves the old predictions in
    place. Clearing the in-scope outputs before an overwrite run restores the
    invariant "a prediction file exists  ⇔  that scenario was computed in this run",
    which is what makes ``overwrite=False`` a correct resume.

    Removes the predictions CSV, the run metadata JSON, and (when ``has_model``) the
    saved model artifact. Returns the number of files removed.
    """
    removed = 0
    for ctx_split, split_num in scenarios:
        if ctx_split is None:
            continue
        paths = [
            make_pred_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag, reshuffled=reshuffled
            ),
            make_metadata_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag, reshuffled=reshuffled
            ),
        ]
        if has_model:
            paths.append(
                make_model_output_path(
                    ctx.test_folder, ctx_split, ctx.dataset, model_tag, split_num, reshuffled=reshuffled
                )
            )
        for p in paths:
            try:
                if p.exists():
                    p.unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def _ok_line(response: dict) -> str:
    """Return the runner's success line, annotated when the call was batched.

    ICL responses (call_rpt / call_tabpfn) carry ``num_query_batches`` and
    ``query_batch_size``; when the query rows were split across more than one
    API call, surface that in the console (e.g. "OK (3 batches × 512)").
    """
    n = response.get("num_query_batches", 1)
    if n and n > 1:
        return f"OK ({n} batches × {response.get('query_batch_size')})"
    return "OK"


# ── Schema builders ────────────────────────────────────────────────────────────

def build_rpt_feature_columns(feature_cols: list[str], string_cols: set[str]) -> dict:
    """Build the feature_columns dict required by prepare_rpt_payload."""
    return {
        col: {"dtype": "string" if col in string_cols else "numeric"}
        for col in feature_cols
    }


def build_rpt_target_columns(target_col: str, task_type: str) -> list[dict]:
    """Build the target_columns list required by prepare_rpt_payload."""
    return [{"name": target_col, "prediction_placeholder": "?", "task_type": task_type}]


# ── Run context ────────────────────────────────────────────────────────────────

@dataclass
class RunCtx:
    """Bundle of dataset-specific state passed to every model runner."""
    test_folder: Path
    dataset: str
    context_splits: list[str]
    split_nums: list[int]
    target_col: str
    task_type: str
    index_col: str
    feature_cols: list[str]
    string_cols: set[str]
    text_cols: set[str] = field(default_factory=set)


def rebuild_feasible(model_tag: str, ctx: RunCtx) -> "dict[int, list[str]]":
    """Reconstruct a model's feasibility map from prediction files already on disk.

    The runners (``run_rpt``, ``run_tabpfn``, ``run_pal_hgbt``,
    ``run_apl_xgb``) return a ``feasible`` map (split_num → list
    of feasible context splits) that the reshuffled probes consume. A restarted
    kernel loses that variable, and re-running the model just to regenerate it can
    be very slow. Those runners append a context split to the map exactly when
    they write its predictions CSV, so scanning for the main-run predictions
    (``reshuffled=False``) rebuilds the identical map without any model calls.

    Returns the same shape and meaning as the live runners; order within each
    list is irrelevant since ``largest_feasible_split`` selects by percentage.
    Example::

        rpt_1_6_large_feasible = rebuild_feasible(MODEL_TAGS["sap-rpt-1.6-large"], ctx)
    """
    feasible: dict[int, list[str]] = {}
    for split_num in ctx.split_nums:
        for ctx_split in ctx.context_splits:
            if make_pred_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag
            ).exists():
                feasible.setdefault(split_num, []).append(ctx_split)
    return feasible


# ── Payload skeletons (data-agnostic) ───────────────────────────────────────────

def build_rpt_skeleton(
    ctx: RunCtx,
    explanations: dict | None = None,
    context_mode: str | None = None,
) -> dict:
    """Build the RPT payload skeleton (schema only, no rows) from the run context.

    This is the data-agnostic part of the payload: it depends only on the dataset
    schema (target, index, feature columns), not on the data rows or the chosen
    model, so it is identical for every context split and every RPT model. The
    runner completes it per split with ``rpt_payload_rows``. Display it to see the
    request shape every RPT model will share.

    ``context_mode`` sets prediction_config.context_mode; only sap-rpt-1.6-large
    honours it ("default" or "deep"), so build the skeleton for that model with
    ``context_mode="deep"`` and leave it None (omitted) for every other model.
    """
    return rpt_payload_schema(
        build_rpt_target_columns(ctx.target_col, ctx.task_type),
        ctx.index_col,
        build_rpt_feature_columns(ctx.feature_cols, ctx.string_cols),
        explanations,
        context_mode,
    )


def build_tabpfn_skeleton(ctx: RunCtx) -> dict:
    """Build the TabPFN payload skeleton (task_config + metadata, no matrices).

    The data-agnostic part of a TabPFN payload: task_config (task, tabpfn_config
    incl. categorical feature indices, predict_params) plus the metadata naming
    the target/index columns. It depends only on the dataset schema, so it is the
    same for every context split. The runner completes it per split with
    ``tabpfn_payload_data``.
    """
    return tabpfn_payload_schema(
        target_column=ctx.target_col,
        index_column=ctx.index_col,
        feature_columns=ctx.feature_cols,
        string_columns=ctx.string_cols,
        text_columns=ctx.text_cols,
        task=ctx.task_type,
    )


# ── Feasibility preview ──────────────────────────────────────────────────────────

def _preview_feasibility(
    check: "Callable[[pd.DataFrame, list[dict]], tuple[bool, str, dict]]",
    target_columns: list[dict],
    ctx: RunCtx,
) -> pd.DataFrame:
    """Build a per-context-split feasibility table for an ICL model.

    For each (context_split, split_num) it loads the split, derives the shape the
    model would see (context rows, query rows, columns), runs ``check`` and records
    whether that split fits the model — and if not, why. The result lets the user
    see, before running, which context sizes are feasible and the reason any are
    not (e.g. too many columns or context rows for the model's limits).

    Args:
        check:          Callable (df_combined, target_columns) -> (ok, reason,
                        details), already bound to the model's limits. ``reason``
                        is empty when ok, else names the first limit exceeded;
                        ``details`` (one entry per test) is discarded here.
        target_columns: Target config dicts, passed through to ``check``.
        ctx:            Run context (defines the splits and the index column).

    Returns:
        DataFrame with one row per (context_split, split_num) and columns
        [context_split, split_num, context_rows, query_rows, columns, status,
        reason], where status is "RUN" (fits) or "SKIP" (does not fit).
    """
    records: list[dict] = []
    for ctx_split in ctx.context_splits:
        for split_num in ctx.split_nums:
            try:
                df_train, df_pred = load_split_files(
                    ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
                )
            except FileNotFoundError:
                records.append({
                    "context_split": ctx_split, "split_num": split_num,
                    "context_rows": None, "query_rows": None, "columns": None,
                    "status": "MISSING", "reason": "split files not found",
                })
                continue
            df_combined = pd.concat([df_train, df_pred], ignore_index=True)
            n_columns = sum(1 for c in df_combined.columns if c != ctx.index_col)
            ok, reason, _ = check(df_combined, target_columns)
            records.append({
                "context_split": ctx_split,
                "split_num":     split_num,
                "context_rows":  len(df_train),
                "query_rows":    len(df_pred),
                "columns":       n_columns,
                "status":        "RUN" if ok else "SKIP",
                "reason":        reason,
            })
    return pd.DataFrame(records)


def preview_rpt_feasibility(limits: "dict | None", ctx: RunCtx) -> pd.DataFrame:
    """Per-context-split feasibility table for an RPT model (see _preview_feasibility).

    ``limits`` is the model's limit dict (e.g. RPT_MODEL_LIMITS.get(model)) or None
    when the model has no limits defined — in which case every split is feasible.
    """
    target_columns = build_rpt_target_columns(ctx.target_col, ctx.task_type)
    return _preview_feasibility(
        lambda df, tcs: check_rpt_limits(limits, df, tcs, {ctx.index_col}),
        target_columns, ctx,
    )


def preview_tabpfn_feasibility(limits: "dict | None", ctx: RunCtx) -> pd.DataFrame:
    """Per-context-split feasibility table for a TabPFN model (see _preview_feasibility).

    ``limits`` is the model's limit dict (e.g. TABPFN_MODEL_LIMITS.get(model)) or
    None when the model has no limits defined — in which case every split is
    feasible.
    """
    target_columns = [{"name": ctx.target_col, "task_type": ctx.task_type}]
    return _preview_feasibility(
        lambda df, tcs: check_tabpfn_limits(limits, df, tcs, {ctx.index_col}),
        target_columns, ctx,
    )


# ── Feasibility across all models ────────────────────────────────────────────────

# Dispatch each model defined in tab-ai-model-limits.json to its family's limit
# check, keyed by model-name prefix. The check differs by family because the models
# consume the split differently:
#   - RPT and TabPFN are in-context-learning models: they see the combined
#     context+query frame and split it by NaN target, so the check is given
#     df_combined (frame="combined").
#   - PAL HGBT and APL XGBoost train on the context rows alone (df_pred is predicted
#     separately), so their check is given df_train (frame="train").
_MODEL_FEASIBILITY_DISPATCH: tuple[tuple[str, Callable, str], ...] = (
    ("sap-rpt",    check_rpt_limits,      "combined"),
    ("sap-tabpfn", check_tabpfn_limits,   "combined"),
    ("pal",        check_pal_hgbt_limits, "train"),
    ("apl",        check_apl_xgb_limits,  "train"),
)


def _model_feasibility_check(model: str) -> "tuple[Callable | None, str]":
    """Return (limit-check fn, frame) for a model by name prefix.

    ``frame`` is "combined" (ICL models check context+query together) or "train"
    (HANA models check the training frame alone). Returns (None, "") when the
    model's family is unknown (its column is reported as "n/a").
    """
    for prefix, check, frame in _MODEL_FEASIBILITY_DISPATCH:
        if model.startswith(prefix):
            return check, frame
    return None, ""


def preview_models_feasibility(
    ctx: RunCtx,
    models: "list[str] | None" = None,
) -> pd.DataFrame:
    """Feasibility table across *all* models for every context split.

    One consolidated view (replacing the per-model feasibility tables): for each
    (context_split, split_num) it loads the split once, derives the shape the models
    would see (context/training rows, query rows, columns), then runs every model's
    own limit check against that shape. The result shows, before any run, which
    models fit each context size — and, when one does not, why.

    Each model is routed to its family's limit check (RPT / TabPFN / PAL / APL) by
    name prefix, with its limits read from the central tab-ai-model-limits.json. RPT
    and TabPFN are checked on the combined context+query frame (they split it by NaN
    target); PAL and APL are checked on the context (training) frame alone.

    Args:
        ctx:    Run context (defines the splits, target, task, index column).
        models: Model names to test; defaults to every model defined in
                tab-ai-model-limits.json.

    Returns:
        DataFrame with one row per (context_split, split_num): the shape columns
        [context_split, split_num, context_rows, query_rows, columns] followed by
        one column per model holding "RUN" (fits), "SKIP (<reason>)" (does not fit),
        or "MISSING" (split files absent).
    """
    model_limits = load_model_limits(models)
    model_names = list(model_limits) if models is None else models

    # Target config accepted by every family's check (name + task_type); RPT reads
    # only these keys from each entry, so this one shape works for all four.
    target_columns = [{"name": ctx.target_col, "task_type": ctx.task_type}]

    records: list[dict] = []
    for ctx_split in ctx.context_splits:
        for split_num in ctx.split_nums:
            record: dict = {"context_split": ctx_split, "split_num": split_num}
            try:
                df_train, df_pred = load_split_files(
                    ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
                )
            except FileNotFoundError:
                record.update(context_rows=None, query_rows=None, columns=None)
                record.update({m: "MISSING" for m in model_names})
                records.append(record)
                continue

            df_combined = pd.concat([df_train, df_pred], ignore_index=True)
            n_columns = sum(1 for c in df_combined.columns if c != ctx.index_col)
            record.update(
                context_rows=len(df_train),
                query_rows=len(df_pred),
                columns=n_columns,
            )
            for model in model_names:
                check, frame = _model_feasibility_check(model)
                if check is None:
                    record[model] = "n/a"
                    continue
                df_for_check = df_train if frame == "train" else df_combined
                ok, reason, _ = check(
                    model_limits.get(model), df_for_check, target_columns, {ctx.index_col}
                )
                record[model] = "RUN" if ok else f"SKIP ({reason})"
            records.append(record)
    return pd.DataFrame(records)


# ── Runner helpers ───────────────────────────────────────────────────────────

# Response metadata keys NOT written to the per-run metadata JSON — the raw
# predictions and internal '_' bookkeeping go into the predictions CSV instead.
_RPT_PRED_KEYS = {"predictions", "_query_index_values", "_index_column_name", "_target_columns"}
_TABPFN_PRED_KEYS = {"prediction", "_query_index_values", "_index_column_name", "_target_column"}


def _begin_run(
    ctx: "RunCtx",
    model_tag: str,
    scenarios: "list[tuple[str | None, int]]",
    *,
    reshuffled: bool = False,
    has_model: bool = False,
    overwrite: bool = False,
) -> bool:
    """Shared run setup: report existing outputs and (if overwrite) clear them.

    ``scenarios`` is the list of ``(context_split, split_num)`` pairs this run will
    cover (a None context_split means "no feasible split" and is ignored). Counts how
    many already have a predictions file, prints the resume note, and on ``overwrite``
    deletes the in-scope outputs. Returns ``skip_existing`` — True to keep existing
    files (resume), False to recompute them.
    """
    n_existing = sum(
        1 for cs, sn in scenarios
        if cs is not None
        and make_pred_output_path(ctx.test_folder, cs, ctx.dataset, sn, model_tag, reshuffled=reshuffled).exists()
    )
    label = f"{model_tag} reshuffled" if reshuffled else model_tag
    skip_existing = _resolve_skip_existing(n_existing, label, overwrite)
    if overwrite:
        _clear_existing_outputs(ctx, model_tag, scenarios, reshuffled=reshuffled, has_model=has_model)
    return skip_existing


def _save_split_outputs(
    ctx: "RunCtx",
    model_tag: str,
    ctx_split: str,
    split_num: int,
    out_path: Path,
    df_train: pd.DataFrame,
    df_pred: pd.DataFrame,
    df_preds: pd.DataFrame,
    index_col: "str | None",
    extra_meta: dict,
    *,
    reshuffled: bool = False,
) -> None:
    """Write a split's predictions CSV and its run-metadata JSON.

    ``index_col`` aligns foundation-model predictions by id (None → positional, for
    PAL/APL). ``extra_meta`` is merged ahead of the always-present ``context_cells``
    / ``cells_to_predict`` counts.
    """
    save_predictions_csv(df_pred, df_preds, index_col, ctx.target_col, out_path)
    save_run_metadata(
        make_metadata_output_path(
            ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag, reshuffled=reshuffled
        ),
        {**extra_meta, "context_cells": len(df_train), "cells_to_predict": len(df_pred)},
    )


# ── RPT runners ────────────────────────────────────────────────────────────────

def run_rpt(
    rpt_model: str,
    model_tag: str,
    payload_skeleton: dict,
    limits: "dict | None",
    ctx: RunCtx,
    overwrite: bool = False,
) -> "dict[int, list[str]]":
    """Run one RPT model across all context splits and split numbers.

    Takes the data-agnostic ``payload_skeleton`` (from ``build_rpt_skeleton``) and
    the model's ``limits`` (from ``RPT_MODEL_LIMITS.get(rpt_model)``, or None), then
    completes the payload per split by merging in that split's rows and gating each
    split with the limit check.

    Returns a feasibility tracker: split_num → list of feasible context splits.
    """
    scenarios = [(cs, sn) for cs in ctx.context_splits for sn in ctx.split_nums]
    skip_existing = _begin_run(ctx, model_tag, scenarios, overwrite=overwrite)

    target_columns = build_rpt_target_columns(ctx.target_col, ctx.task_type)
    feature_columns = build_rpt_feature_columns(ctx.feature_cols, ctx.string_cols)

    feasible: dict[int, list[str]] = {}
    for ctx_split in ctx.context_splits:
        for split_num in ctx.split_nums:
            out_path = make_pred_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag
            )
            print(f"  {model_tag}  {ctx_split}  split {split_num:2d}", end="  ")
            if skip_existing and out_path.exists():
                print("SKIP")
                feasible.setdefault(split_num, []).append(ctx_split)
                continue

            df_train, df_pred = load_split_files(
                ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
            )
            df_combined = pd.concat([df_train, df_pred], ignore_index=True)
            ok, reason, _ = check_rpt_limits(limits, df_combined, target_columns, {ctx.index_col})
            if not ok:
                print(f"SKIPPED ({reason})")
                continue

            payload = {
                **payload_skeleton,
                **rpt_payload_rows(df_combined, target_columns, ctx.index_col, feature_columns),
            }
            response = call_rpt(rpt_model, payload)
            df_preds = dataframe_rpt_response(response)

            _save_split_outputs(
                ctx, model_tag, ctx_split, split_num, out_path, df_train, df_pred, df_preds,
                ctx.index_col, {k: v for k, v in response.items() if k not in _RPT_PRED_KEYS},
            )
            feasible.setdefault(split_num, []).append(ctx_split)
            print(_ok_line(response))
    return feasible


def run_rpt_reshuffled(
    rpt_model: str,
    model_tag: str,
    feasible_by_split: "dict[int, list[str]]",
    ctx: RunCtx,
    context_mode: str | None = None,
    overwrite: bool = False,
) -> None:
    """Run reshuffled probe for one RPT model at the largest feasible context split.

    ``context_mode`` is forwarded to ``prepare_rpt_payload`` (sap-rpt-1.6-large only;
    "default"/"deep", None → omitted). Pass the same value used for the main run.
    """
    scenarios = [(largest_feasible_split(feasible_by_split.get(sn, [])), sn) for sn in ctx.split_nums]
    skip_existing = _begin_run(ctx, model_tag, scenarios, reshuffled=True, overwrite=overwrite)

    for split_num in ctx.split_nums:
        ctx_split = largest_feasible_split(feasible_by_split.get(split_num, []))
        if ctx_split is None:
            print(f"  {model_tag}  split {split_num:2d}  SKIPPED (no feasible context)")
            continue
        pct  = context_pct_from_split(ctx_split)
        seed = reshuffle_seed(split_num, pct)
        out_path = make_pred_output_path(
            ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag, reshuffled=True
        )
        print(f"  {model_tag}  {ctx_split}-reshuffled  split {split_num:2d}  seed={seed}", end="  ", flush=True)
        if skip_existing and out_path.exists():
            print("SKIP")
            continue

        df_train, df_pred = load_split_files(
            ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
        )
        df_train_shuf = shuffle_dataframe(df_train, seed)
        df_combined   = pd.concat([df_train_shuf, df_pred], ignore_index=True)

        payload = prepare_rpt_payload(
            df_combined,
            build_rpt_target_columns(ctx.target_col, ctx.task_type),
            ctx.index_col,
            build_rpt_feature_columns(ctx.feature_cols, ctx.string_cols),
            context_mode=context_mode,
        )
        response = call_rpt(rpt_model, payload)
        df_preds = dataframe_rpt_response(response)

        _save_split_outputs(
            ctx, model_tag, ctx_split, split_num, out_path, df_train, df_pred, df_preds,
            ctx.index_col, {k: v for k, v in response.items() if k not in _RPT_PRED_KEYS},
            reshuffled=True,
        )
        print(_ok_line(response))


# ── TabPFN runners ─────────────────────────────────────────────────────────────

def run_tabpfn(
    tabpfn_model: str,
    model_tag: str,
    payload_skeleton: dict,
    limits: "dict | None",
    ctx: RunCtx,
    overwrite: bool = False,
) -> "dict[int, list[str]]":
    """Run one TabPFN model across all context splits and split numbers.

    Takes the data-agnostic ``payload_skeleton`` (from ``build_tabpfn_skeleton``)
    and the model's ``limits`` (from ``TABPFN_MODEL_LIMITS.get(tabpfn_model)``, or
    None), then completes the payload per split by merging in that split's matrices
    and gating each split with the limit check.

    Returns a feasibility tracker: split_num → list of feasible context splits.
    """
    scenarios = [(cs, sn) for cs in ctx.context_splits for sn in ctx.split_nums]
    skip_existing = _begin_run(ctx, model_tag, scenarios, overwrite=overwrite)

    target_columns = [{"name": ctx.target_col, "task_type": ctx.task_type}]
    feasible: dict[int, list[str]] = {}

    for ctx_split in ctx.context_splits:
        for split_num in ctx.split_nums:
            out_path = make_pred_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag
            )
            print(f"  {model_tag}  {ctx_split}  split {split_num:2d}", end="  ", flush=True)
            if skip_existing and out_path.exists():
                print("SKIP")
                feasible.setdefault(split_num, []).append(ctx_split)
                continue

            df_train, df_pred = load_split_files(
                ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
            )
            df_combined = pd.concat([df_train, df_pred], ignore_index=True)
            ok, reason, _ = check_tabpfn_limits(limits, df_combined, target_columns, {ctx.index_col})
            if not ok:
                print(f"SKIPPED ({reason})")
                continue

            payload = {
                **payload_skeleton,
                **tabpfn_payload_data(
                    df_combined,
                    target_column=ctx.target_col,
                    index_column=ctx.index_col,
                    feature_columns=ctx.feature_cols,
                    string_columns=ctx.string_cols,
                    text_columns=ctx.text_cols,
                    task=ctx.task_type,
                ),
            }
            response = call_tabpfn(tabpfn_model, payload)
            df_preds = dataframe_tabpfn_response(response)

            _save_split_outputs(
                ctx, model_tag, ctx_split, split_num, out_path, df_train, df_pred, df_preds,
                ctx.index_col, {k: v for k, v in response.items() if k not in _TABPFN_PRED_KEYS},
            )
            feasible.setdefault(split_num, []).append(ctx_split)
            print(_ok_line(response))
    return feasible


def run_tabpfn_reshuffled(
    tabpfn_model: str,
    model_tag: str,
    feasible_by_split: "dict[int, list[str]]",
    ctx: RunCtx,
    overwrite: bool = False,
) -> None:
    """Run reshuffled probe for one TabPFN model at the largest feasible context split."""
    scenarios = [(largest_feasible_split(feasible_by_split.get(sn, [])), sn) for sn in ctx.split_nums]
    skip_existing = _begin_run(ctx, model_tag, scenarios, reshuffled=True, overwrite=overwrite)

    for split_num in ctx.split_nums:
        ctx_split = largest_feasible_split(feasible_by_split.get(split_num, []))
        if ctx_split is None:
            print(f"  {model_tag}  split {split_num:2d}  SKIPPED (no feasible context)")
            continue
        pct  = context_pct_from_split(ctx_split)
        seed = reshuffle_seed(split_num, pct)
        out_path = make_pred_output_path(
            ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag, reshuffled=True
        )
        print(f"  {model_tag}  {ctx_split}-reshuffled  split {split_num:2d}  seed={seed}", end="  ", flush=True)
        if skip_existing and out_path.exists():
            print("SKIP")
            continue

        df_train, df_pred = load_split_files(
            ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
        )
        df_train_shuf = shuffle_dataframe(df_train, seed)
        df_combined   = pd.concat([df_train_shuf, df_pred], ignore_index=True)

        payload = prepare_tabpfn_payload(
            df_combined,
            target_column=ctx.target_col,
            index_column=ctx.index_col,
            feature_columns=ctx.feature_cols,
            string_columns=ctx.string_cols,
            text_columns=ctx.text_cols,
            task=ctx.task_type,
        )
        response = call_tabpfn(tabpfn_model, payload)
        df_preds = dataframe_tabpfn_response(response)

        _save_split_outputs(
            ctx, model_tag, ctx_split, split_num, out_path, df_train, df_pred, df_preds,
            ctx.index_col, {k: v for k, v in response.items() if k not in _TABPFN_PRED_KEYS},
            reshuffled=True,
        )
        print(_ok_line(response))


# ── PAL HGBT runners ───────────────────────────────────────────────────────────

def run_pal_hgbt(ctx: RunCtx, overwrite: bool = False) -> "dict[int, list[str]]":
    """Train and apply PAL HGBT across all context splits and split numbers.

    Opens its own HANA Cloud connection (``pal_connect``) and closes it on exit.
    """
    model_tag = "pal_hgbt"
    table_px  = f"{ctx.dataset.upper().replace('-', '_')}_RUN"
    target_columns = [{"name": ctx.target_col, "task_type": ctx.task_type}]
    scenarios = [(cs, sn) for cs in ctx.context_splits for sn in ctx.split_nums]
    skip_existing = _begin_run(ctx, model_tag, scenarios, has_model=True, overwrite=overwrite)
    feasible: dict[int, list[str]] = {}

    cc = pal_connect()
    try:
        for ctx_split in ctx.context_splits:
            for split_num in ctx.split_nums:
                out_path = make_pred_output_path(
                    ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag
                )
                print(f"  {model_tag}  {ctx_split}  split {split_num:2d}", end="  ", flush=True)
                if skip_existing and out_path.exists():
                    print("SKIP")
                    feasible.setdefault(split_num, []).append(ctx_split)
                    continue

                df_train, df_pred = load_split_files(
                    ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
                )
                ok, reason, _ = check_pal_hgbt_limits("pal-hgbt", df_train, target_columns, {ctx.index_col})
                if not ok:
                    print(f"SKIPPED ({reason})")
                    continue

                train_params = prepare_pal_hgbt_train_param(
                    df_train, ctx.target_col, ctx.string_cols - ctx.text_cols, {ctx.index_col} | ctx.text_cols,
                    ctx.task_type, cc,
                    table_name=f"{table_px}_TRAIN_{ctx_split.upper().replace('-', '_')}_{split_num}",
                )
                model_artifact = train_pal_hgbt(train_params)

                model_path = make_model_output_path(
                    ctx.test_folder, ctx_split, ctx.dataset, model_tag, split_num
                )
                save_pal_hgbt_model(model_artifact, model_path)

                apply_params = prepare_pal_hgbt_apply_param(
                    df_pred, train_params, cc,
                    table_name=f"{table_px}_PRED_{ctx_split.upper().replace('-', '_')}_{split_num}",
                )
                apply_result = apply_pal_hgbt(model_artifact, apply_params)

                _save_split_outputs(
                    ctx, model_tag, ctx_split, split_num, out_path, df_train, df_pred,
                    apply_result["df_preds"], None,
                    {"elapsed_train": model_artifact["elapsed_train"],
                     "elapsed_apply": apply_result["elapsed_apply"]},
                )
                feasible.setdefault(split_num, []).append(ctx_split)
                print("OK")
    finally:
        cc.close()
    return feasible


def run_pal_reshuffled(
    feasible_by_split: "dict[int, list[str]]",
    ctx: RunCtx,
    overwrite: bool = False,
) -> None:
    """Run reshuffled probe for PAL HGBT at the largest feasible context split.

    Opens its own HANA Cloud connection (``pal_connect``) and closes it on exit.
    """
    model_tag = "pal_hgbt"
    table_px  = f"{ctx.dataset.upper().replace('-', '_')}_RUN_SHUF"

    scenarios = [(largest_feasible_split(feasible_by_split.get(sn, [])), sn) for sn in ctx.split_nums]
    skip_existing = _begin_run(ctx, model_tag, scenarios, reshuffled=True, has_model=True, overwrite=overwrite)

    cc = pal_connect()
    try:
        for split_num in ctx.split_nums:
            ctx_split = largest_feasible_split(feasible_by_split.get(split_num, []))
            if ctx_split is None:
                continue
            pct  = context_pct_from_split(ctx_split)
            seed = reshuffle_seed(split_num, pct)
            out_path = make_pred_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag, reshuffled=True
            )
            print(f"  {model_tag}  {ctx_split}-reshuffled  split {split_num:2d}  seed={seed}", end="  ", flush=True)
            if skip_existing and out_path.exists():
                print("SKIP")
                continue

            df_train, df_pred = load_split_files(
                ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
            )
            df_train_shuf = shuffle_dataframe(df_train, seed)

            train_params = prepare_pal_hgbt_train_param(
                df_train_shuf, ctx.target_col, ctx.string_cols - ctx.text_cols, {ctx.index_col} | ctx.text_cols,
                ctx.task_type, cc,
                table_name=f"{table_px}_{split_num}",
            )
            model_artifact = train_pal_hgbt(train_params)

            model_path = make_model_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, model_tag, split_num, reshuffled=True
            )
            save_pal_hgbt_model(model_artifact, model_path)

            apply_params = prepare_pal_hgbt_apply_param(
                df_pred, train_params, cc,
                table_name=f"{table_px}_PRED_{split_num}",
            )
            apply_result = apply_pal_hgbt(model_artifact, apply_params)

            _save_split_outputs(
                ctx, model_tag, ctx_split, split_num, out_path, df_train, df_pred,
                apply_result["df_preds"], None,
                {"elapsed_train": model_artifact["elapsed_train"],
                 "elapsed_apply": apply_result["elapsed_apply"]},
                reshuffled=True,
            )
            print("OK")
    finally:
        cc.close()


# ── APL XGB runners ────────────────────────────────────────────────────────────

def run_apl_xgb(ctx: RunCtx, binary_classifier: bool = True, overwrite: bool = False) -> "dict[int, list[str]]":
    """Train and apply APL XGB across all context splits and split numbers.

    Opens its own HANA Cloud connection (``apl_connect``) and closes it on exit.

    ``binary_classifier`` is forwarded to ``train_apl_xgb``: True (default) uses
    GradientBoostingBinaryClassifier for 2-class targets, False forces the
    multiclass GradientBoostingClassifier. Targets with >2 classes always use the
    multiclass estimator regardless.
    """
    model_tag = "apl_xgb"
    table_px  = f"{ctx.dataset.upper().replace('-', '_')}_APLRUN"
    target_columns = [{"name": ctx.target_col, "task_type": ctx.task_type}]
    scenarios = [(cs, sn) for cs in ctx.context_splits for sn in ctx.split_nums]
    skip_existing = _begin_run(ctx, model_tag, scenarios, has_model=True, overwrite=overwrite)
    feasible: dict[int, list[str]] = {}

    cc_apl = apl_connect()
    try:
        for ctx_split in ctx.context_splits:
            for split_num in ctx.split_nums:
                out_path = make_pred_output_path(
                    ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag
                )
                print(f"  {model_tag}  {ctx_split}  split {split_num:2d}", end="  ", flush=True)
                if skip_existing and out_path.exists():
                    print("SKIP")
                    feasible.setdefault(split_num, []).append(ctx_split)
                    continue

                df_train, df_pred = load_split_files(
                    ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
                )
                ok, reason, _ = check_apl_xgb_limits("apl-xgb", df_train, target_columns, {ctx.index_col})
                if not ok:
                    print(f"SKIPPED ({reason})")
                    continue

                train_params = prepare_apl_xgb_train_param(
                    df_train, ctx.target_col, ctx.string_cols - ctx.text_cols, {ctx.index_col} | ctx.text_cols,
                    ctx.task_type, cc_apl,
                    table_name=f"{table_px}_TRAIN_{ctx_split.upper().replace('-', '_')}_{split_num}",
                )
                model_artifact = train_apl_xgb(train_params, binary_classifier=binary_classifier)

                model_path = make_model_output_path(
                    ctx.test_folder, ctx_split, ctx.dataset, model_tag, split_num
                )
                save_apl_xgb_model(model_artifact, model_path)

                apply_params = prepare_apl_xgb_apply_param(
                    df_pred, train_params, cc_apl,
                    table_name=f"{table_px}_PRED_{ctx_split.upper().replace('-', '_')}_{split_num}",
                )
                apply_result = apply_apl_xgb(model_artifact, apply_params)

                _save_split_outputs(
                    ctx, model_tag, ctx_split, split_num, out_path, df_train, df_pred,
                    apply_result["df_preds"], None,
                    {"elapsed_train": model_artifact["elapsed_train"],
                     "elapsed_apply": apply_result["elapsed_apply"]},
                )
                feasible.setdefault(split_num, []).append(ctx_split)
                print("OK")
    finally:
        cc_apl.close()
    return feasible


def run_apl_reshuffled(
    feasible_by_split: "dict[int, list[str]]",
    ctx: RunCtx,
    binary_classifier: bool = True,
    overwrite: bool = False,
) -> None:
    """Run reshuffled probe for APL XGB at the largest feasible context split.

    Opens its own HANA Cloud connection (``apl_connect``) and closes it on exit.
    ``binary_classifier`` is forwarded to ``train_apl_xgb`` (see run_apl_xgb).
    """
    model_tag = "apl_xgb"
    table_px  = f"{ctx.dataset.upper().replace('-', '_')}_APLRUN_SHUF"

    scenarios = [(largest_feasible_split(feasible_by_split.get(sn, [])), sn) for sn in ctx.split_nums]
    skip_existing = _begin_run(ctx, model_tag, scenarios, reshuffled=True, has_model=True, overwrite=overwrite)

    cc_apl = apl_connect()
    try:
        for split_num in ctx.split_nums:
            ctx_split = largest_feasible_split(feasible_by_split.get(split_num, []))
            if ctx_split is None:
                continue
            pct  = context_pct_from_split(ctx_split)
            seed = reshuffle_seed(split_num, pct)
            out_path = make_pred_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, split_num, model_tag, reshuffled=True
            )
            print(f"  {model_tag}  {ctx_split}-reshuffled  split {split_num:2d}  seed={seed}", end="  ", flush=True)
            if skip_existing and out_path.exists():
                print("SKIP")
                continue

            df_train, df_pred = load_split_files(
                ctx.test_folder / "test-data", ctx_split, ctx.dataset, split_num
            )
            df_train_shuf = shuffle_dataframe(df_train, seed)

            train_params = prepare_apl_xgb_train_param(
                df_train_shuf, ctx.target_col, ctx.string_cols - ctx.text_cols, {ctx.index_col} | ctx.text_cols,
                ctx.task_type, cc_apl,
                table_name=f"{table_px}_{split_num}",
            )
            model_artifact = train_apl_xgb(train_params, binary_classifier=binary_classifier)

            model_path = make_model_output_path(
                ctx.test_folder, ctx_split, ctx.dataset, model_tag, split_num, reshuffled=True
            )
            save_apl_xgb_model(model_artifact, model_path)

            apply_params = prepare_apl_xgb_apply_param(
                df_pred, train_params, cc_apl,
                table_name=f"{table_px}_PRED_{split_num}",
            )
            apply_result = apply_apl_xgb(model_artifact, apply_params)

            _save_split_outputs(
                ctx, model_tag, ctx_split, split_num, out_path, df_train, df_pred,
                apply_result["df_preds"], None,
                {"elapsed_train": model_artifact["elapsed_train"],
                 "elapsed_apply": apply_result["elapsed_apply"]},
                reshuffled=True,
            )
            print("OK")
    finally:
        cc_apl.close()
