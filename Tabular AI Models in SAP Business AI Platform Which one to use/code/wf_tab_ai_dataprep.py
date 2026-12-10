# Version: 08.12.2026
"""wf_tab_ai_dataprep.py — reusable data-preparation library for the Tabular AI benchmark.

Turns a source dataset (described by two metadata JSON files) into the standard
derived-data layout consumed by the benchmark workflow:

    test-<folder>/data/split-<pct>/<id>_train_<i>.csv     90% of the size-subsampled rows
    test-<folder>/data/split-<pct>/<id>_test_<i>.csv      10% holdout, with true target
    test-<folder>/data/split-<pct>/<id>_pred_<i>.csv      copy of test, target blanked
    test-<folder>/data/split-<pct>/<id>_splits_summary.csv per-size split metadata
    test-<folder>/data/<id>_splits_summary.csv             combined summary (all sizes)

Design principles
-----------------
* **Dataset-agnostic.** Everything here is driven by the two metadata files and works
  for both classification and regression. Put dataset-specific choices (outlier bounds,
  which context sizes to keep) in the notebook, not here.
* **Input format auto-detected.** Source CSVs differ across datasets (comma + decimal
  point + BOM, or semicolon + European decimal comma). `sniff_csv_format` figures it out.
* **Output format fixed.** Split files are always written semicolon-delimited with
  European decimal commas, because the downstream benchmark loader
  (``utils.load_csv`` / ``utils.parse_float``) reads that format unchanged.
* **Reproducible.** The size subsample uses a fixed seed; split ``i`` uses ``base_seed + i``.
  Target proportions are preserved at every step via stratification (on the class for
  classification, on quantile bins of the target for regression).

Run with the project interpreter, e.g. from a notebook:
    PYENV_VERSION=3.14_SAP_AI pyenv exec jupyter ...
See workflow-tab-ai-dataprep.md for the full workflow.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split

# ── Default parameters (override per-call from the notebook if needed) ───────────
DEFAULT_SIZE_FRACTIONS = [0.25, 0.50, 0.75, 1.00]  # "context sizes": fractions of source rows
DEFAULT_N_SPLITS       = 10     # reshuffles per size (each a different 90/10 draw)
DEFAULT_TEST_FRACTION  = 0.10   # holdout fraction within each split
DEFAULT_BASE_SEED      = 100    # split i uses seed = BASE_SEED + i
DEFAULT_SUBSAMPLE_SEED = 42     # fixed seed for the size subsampling (reproducible)
DEFAULT_STRATA_BINS    = 10     # regression only: quantile bins used for stratification

# Output CSV format — do NOT change; downstream loader expects semicolon + decimal comma.
OUT_SEP     = ";"
OUT_DECIMAL = ","


class MissingDatasetFilesError(FileNotFoundError):
    """Raised when the dataset folder is missing one of the three required files."""


# ── 1. Inputs: locate, validate, load ───────────────────────────────────────────
def load_json(path: Path) -> dict[str, Any]:
    """Read a JSON file (BOM-tolerant)."""
    with open(path, encoding="utf-8-sig") as f:
        return json.load(f)


def resolve_inputs(dataset_dir: str | Path, folder_name: str) -> dict[str, Any]:
    """Validate that ``dataset_dir`` holds the three required files and load metadata.

    Expects, inside ``dataset_dir``:
        <folder_name>-metadata.json
        <folder_name>-metadata-ml.json
        <the CSV named by the "file" key of the first metadata file>

    Returns a dict with keys: dataset_dir, metadata_path, metadata_ml_path, data_path,
    metadata, metadata_ml.

    Raises MissingDatasetFilesError (with a human-readable list of what is missing) if
    any required file is absent. Callers should let this propagate to stop the workflow.
    """
    dataset_dir = Path(dataset_dir).expanduser().resolve()
    meta_path    = dataset_dir / f"{folder_name}-metadata.json"
    meta_ml_path = dataset_dir / f"{folder_name}-metadata-ml.json"

    missing: list[str] = []
    if not dataset_dir.is_dir():
        raise MissingDatasetFilesError(
            f"Dataset folder does not exist: {dataset_dir}\n"
            f"Provide a valid folder name containing the three required files."
        )
    if not meta_path.is_file():
        missing.append(meta_path.name)
    if not meta_ml_path.is_file():
        missing.append(meta_ml_path.name)

    # The data file name lives inside the (possibly missing) description metadata.
    metadata: dict[str, Any] = {}
    data_path: Path | None = None
    if meta_path.is_file():
        metadata = load_json(meta_path)
        data_name = metadata.get("file")
        if not data_name:
            missing.append(f'"file" key inside {meta_path.name}')
        else:
            data_path = dataset_dir / data_name
            if not data_path.is_file():
                missing.append(f'{data_name} (dataset file referenced by "file")')
    else:
        missing.append(f"<data file> (name unknown — {meta_path.name} is missing)")

    if missing:
        raise MissingDatasetFilesError(
            f"Cannot start data preparation for '{folder_name}'.\n"
            f"Folder: {dataset_dir}\n"
            f"Missing required file(s):\n  - " + "\n  - ".join(missing) + "\n"
            f"Expected: {folder_name}-metadata.json, {folder_name}-metadata-ml.json, "
            f"and the CSV named by the \"file\" key."
        )

    return {
        "dataset_dir":     dataset_dir,
        "metadata_path":   meta_path,
        "metadata_ml_path": meta_ml_path,
        "data_path":       data_path,
        "metadata":        metadata,
        "metadata_ml":     load_json(meta_ml_path),
    }


# ── 2. Source CSV: auto-detect format and load ───────────────────────────────────
def sniff_csv_format(path: str | Path) -> dict[str, str]:
    """Detect delimiter, decimal separator and encoding of a source CSV.

    Heuristic (covers all benchmark datasets):
      * encoding — 'utf-8-sig' if a UTF-8 BOM is present, else 'utf-8'.
      * delimiter — ';' if the header contains more ';' than ',', else ','.
      * decimal — ',' when the delimiter is ';' (European style), else '.'.

    Returns {"sep": ..., "decimal": ..., "encoding": ...}. Override the result when a
    dataset does not follow the ';'⇒comma-decimal convention.
    """
    raw = Path(path).read_bytes()
    encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"
    text = raw.decode(encoding, errors="replace")
    header = next((ln for ln in text.splitlines() if ln.strip()), "")

    sep = ";" if header.count(";") > header.count(",") else ","
    decimal = "," if sep == ";" else "."
    return {"sep": sep, "decimal": decimal, "encoding": encoding}


def load_source(data_path: str | Path, fmt: dict[str, str] | None = None
                ) -> tuple[pd.DataFrame, dict[str, str]]:
    """Load the source file, auto-detecting its format from the extension.

    Parquet (``.parquet``/``.pq``) and Excel (``.xlsx``/``.xls``) are read directly;
    anything else is treated as a delimited text file and its CSV dialect is sniffed
    (unless ``fmt`` is given, which forces the CSV branch with that dialect).

    Returns (dataframe, format_info). ``format_info`` always carries a ``"format"`` key
    ("parquet" | "excel" | "csv"); for CSV it also carries the sniffed ``sep``/``decimal``/
    ``encoding``.
    """
    data_path = Path(data_path)
    suffix = data_path.suffix.lower()

    if fmt is None and suffix in (".parquet", ".pq"):
        return pd.read_parquet(data_path), {"format": "parquet"}
    if fmt is None and suffix in (".xlsx", ".xls"):
        return pd.read_excel(data_path), {"format": "excel"}

    fmt = fmt or sniff_csv_format(data_path)
    df = pd.read_csv(
        data_path, sep=fmt["sep"], decimal=fmt["decimal"], encoding=fmt["encoding"]
    )
    return df, {**fmt, "format": "csv"}


def validate_columns(df: pd.DataFrame, metadata_ml: dict[str, Any]) -> None:
    """Ensure the target/index/feature columns named in the ML metadata exist in df."""
    named: list[str] = []
    tgt = metadata_ml.get("target-column")
    if tgt:
        named.append(tgt)
    named += list(metadata_ml.get("index-columns", []))
    named += list(metadata_ml.get("feature-columns", []))

    missing = [c for c in named if c not in df.columns]
    if missing:
        raise ValueError(
            "Columns named in metadata-ml.json are absent from the data file:\n  "
            + ", ".join(missing)
            + f"\nAvailable columns: {list(df.columns)}"
        )


# ── 3. Target inspection (feeds the notebook's user-decision cells) ──────────────
def positive_label(series: pd.Series) -> Any:
    """Minority class label of a (classification) target — treated as the positive class."""
    return series.value_counts().index[-1]


def describe_target(df: pd.DataFrame, metadata_ml: dict[str, Any]) -> dict[str, Any]:
    """Summarise the target for display. Shape depends on task type.

    classification → {task, counts, n_classes, class_rates, minority_label,
                      minority_rate, (+ positive_label/positive_rate when binary)}
    regression     → {task, stats, iqr_fence, n_below_fence, n_above_fence}

    Works for binary and multi-class targets alike. ``minority_label`` is the rarest
    class; for a binary target the positive_label/positive_rate aliases are also set
    (the minority class is treated as positive, matching the original convention).
    """
    target = metadata_ml["target-column"]
    task = metadata_ml.get("task-type", "regression")
    s = df[target]

    if task == "classification":
        counts = s.value_counts()
        total = int(counts.sum())
        minority = counts.index[-1]
        result: dict[str, Any] = {
            "task": task,
            "target": target,
            "counts": counts,
            "n_classes": int(counts.size),
            "class_rates": {k: float(v / total) for k, v in counts.items()},
            "minority_label": minority,
            "minority_rate": float(counts.iloc[-1] / total),
        }
        if counts.size == 2:                     # binary: minority class == positive class
            result["positive_label"] = minority
            result["positive_rate"] = result["minority_rate"]
        return result

    q1, q3 = s.quantile([0.25, 0.75])
    iqr = q3 - q1
    lo, hi = q1 - 3 * iqr, q3 + 3 * iqr
    return {
        "task": task,
        "target": target,
        "stats": s.describe(),
        "iqr_fence": (float(lo), float(hi)),
        "n_below_fence": int((s < lo).sum()),
        "n_above_fence": int((s > hi).sum()),
    }


def apply_target_filter(df: pd.DataFrame, target_col: str,
                        lo: float | None, hi: float | None) -> tuple[pd.DataFrame, int]:
    """Return (filtered_df, n_removed) keeping rows with lo <= target <= hi.

    ``None`` on either bound disables that side. Intended for regression outlier/sentinel
    removal; set the bounds in the notebook based on the modeling notes and preview.
    """
    if lo is None and hi is None:
        return df, 0
    lo = -np.inf if lo is None else lo
    hi = np.inf if hi is None else hi
    kept = df[(df[target_col] >= lo) & (df[target_col] <= hi)]
    return kept, len(df) - len(kept)


def exclude_target_values(df: pd.DataFrame, target_col: str,
                          values: list[Any]) -> tuple[pd.DataFrame, int]:
    """Drop rows whose target is one of ``values`` — e.g. unlabeled 'to-predict' rows.

    Some raw source files bundle prediction placeholders (blank target, a sentinel such
    as '[PREDICT]', etc.) alongside the labeled training rows. These have no ground truth
    and must be removed before splitting. Inspect ``df[target_col].value_counts()`` in the
    notebook to find such values, then pass them here. Returns (filtered_df, n_removed).
    """
    if not values:
        return df, 0
    kept = df[~df[target_col].isin(values)]
    return kept, len(df) - len(kept)


# ── 4. Stratification + subsampling ──────────────────────────────────────────────
def make_strata(target: pd.Series, task_type: str,
                n_bins: int = DEFAULT_STRATA_BINS) -> pd.Series | None:
    """Stratification key: the target itself (classification) or quantile bins (regression).

    Returns None when stratification is not possible (too few distinct values / rows), in
    which case callers fall back to a plain random split.
    """
    if task_type == "classification":
        return target
    try:
        return pd.qcut(target, q=n_bins, duplicates="drop")
    except ValueError:
        return None


def _stratified_split(df: pd.DataFrame, *, target_col: str, task_type: str,
                      strata_bins: int, **split_kwargs) -> tuple[pd.DataFrame, pd.DataFrame]:
    """train_test_split stratified on the target, with an actionable error on tiny classes."""
    strata = make_strata(df[target_col], task_type, strata_bins)
    try:
        return train_test_split(
            df, stratify=strata if strata is not None else None, **split_kwargs
        )
    except ValueError as e:
        if "least populated" in str(e) or "too few" in str(e):
            raise ValueError(
                f"Stratified split failed: a class in '{target_col}' has fewer than 2 rows. "
                f"This usually means the source file bundles unlabeled 'to-predict' rows "
                f"(blank or sentinel target such as '[PREDICT]'). Inspect "
                f"df['{target_col}'].value_counts() and drop them with "
                f"exclude_target_values() before preparing splits.\nOriginal error: {e}"
            ) from e
        raise


def subsample(df: pd.DataFrame, frac: float, target_col: str, task_type: str,
              seed: int = DEFAULT_SUBSAMPLE_SEED,
              strata_bins: int = DEFAULT_STRATA_BINS) -> pd.DataFrame:
    """Stratified subsample keeping ``frac`` of the rows (returns df unchanged if frac>=1)."""
    if frac >= 1.0:
        return df
    size_df, _ = _stratified_split(
        df, target_col=target_col, task_type=task_type, strata_bins=strata_bins,
        train_size=frac, random_state=seed,
    )
    return size_df


# ── 5. Writing splits ────────────────────────────────────────────────────────────
def _write_csv(df: pd.DataFrame, path: Path, blank_target: str | None = None) -> None:
    """Write a split file in the fixed downstream format (semicolon + decimal comma).

    If ``blank_target`` is given, that column is blanked (NaN → "") to produce a pred file.
    """
    if blank_target is not None:
        df = df.copy()
        df[blank_target] = np.nan
    df.to_csv(path, sep=OUT_SEP, decimal=OUT_DECIMAL, index=False, na_rep="")


def prepare_splits(
    df: pd.DataFrame,
    *,
    out_data_dir: str | Path,
    dataset_id: str,
    task_type: str,
    target_col: str,
    size_fractions: list[float] = DEFAULT_SIZE_FRACTIONS,
    n_splits: int = DEFAULT_N_SPLITS,
    test_fraction: float = DEFAULT_TEST_FRACTION,
    base_seed: int = DEFAULT_BASE_SEED,
    subsample_seed: int = DEFAULT_SUBSAMPLE_SEED,
    strata_bins: int = DEFAULT_STRATA_BINS,
    verbose: bool = True,
) -> pd.DataFrame:
    """Generate the full derived-data tree and return the combined splits summary.

    For each fraction in ``size_fractions`` it creates ``data/split-<pct>/`` with
    ``n_splits`` reshuffled train/test/pred files (a per-size summary too), then writes a
    combined summary at the ``data/`` root. All columns are kept in the files; downstream
    excludes index/target from model inputs as needed.

    Target proportions are preserved: the size subsample and each split are stratified
    (on the class for classification, on quantile bins for regression).
    """
    out_data_dir = Path(out_data_dir)
    out_data_dir.mkdir(parents=True, exist_ok=True)
    # All classes present in the full dataset — used to flag any missing from a test fold
    # (binary or multi-class).
    all_classes = list(df[target_col].unique()) if task_type == "classification" else []

    all_rows: list[dict[str, Any]] = []
    for frac in size_fractions:
        pct = int(round(frac * 100))
        size_dir = out_data_dir / f"split-{pct}"
        size_dir.mkdir(parents=True, exist_ok=True)

        size_df = subsample(df, frac, target_col, task_type, subsample_seed, strata_bins)
        if verbose:
            print(f"── size {pct:3d}% : {len(size_df):6d} rows → {size_dir.name}/")

        size_rows: list[dict[str, Any]] = []
        for i in range(1, n_splits + 1):
            seed = base_seed + i
            train_df, test_df = _stratified_split(
                size_df, target_col=target_col, task_type=task_type,
                strata_bins=strata_bins, test_size=test_fraction, random_state=seed,
            )

            _write_csv(train_df, size_dir / f"{dataset_id}_train_{i}.csv")
            _write_csv(test_df,  size_dir / f"{dataset_id}_test_{i}.csv")
            _write_csv(test_df,  size_dir / f"{dataset_id}_pred_{i}.csv",
                       blank_target=target_col)

            rec: dict[str, Any] = {
                "size_pct": pct, "split": i, "seed": seed,
                "train_rows": len(train_df), "test_rows": len(test_df),
            }
            if task_type == "classification":
                vc = test_df[target_col].value_counts()
                per_class = {c: int(vc.get(c, 0)) for c in all_classes}
                rec["min_class_in_test"] = min(per_class.values())
                rec["classes_in_test"] = int(sum(n > 0 for n in per_class.values()))
            size_rows.append(rec)
            all_rows.append(rec)

            if verbose:
                extra = (f"  min_class_in_test={rec['min_class_in_test']}"
                         f" ({rec['classes_in_test']}/{len(all_classes)} classes)"
                         if task_type == "classification" else "")
                print(f"    split {i:2d}: train={len(train_df):6d}  "
                      f"test={len(test_df):5d}  seed={seed}{extra}")

        pd.DataFrame(size_rows).to_csv(
            size_dir / f"{dataset_id}_splits_summary.csv", index=False
        )

    summary = pd.DataFrame(all_rows)
    summary_path = out_data_dir / f"{dataset_id}_splits_summary.csv"
    summary.to_csv(summary_path, index=False)
    if verbose:
        # Show a path relative to the working dir so logs never leak absolute
        # paths above the repo; fall back to the file name if not under cwd.
        try:
            shown = summary_path.relative_to(Path.cwd())
        except ValueError:
            shown = summary_path.name
        print(f"\nCombined summary → {shown}")
    return summary


# ── 6. Suitability review (imbalanced / small datasets) ──────────────────────────
def suitability_report(summary: pd.DataFrame, task_type: str, *,
                       min_pos: int = 1, warn_pos: int = 3,
                       min_test_rows: int = 100) -> list[dict[str, Any]]:
    """Flag context sizes whose splits may yield unreliable metrics.

    Returns one record per size with a 'level' of "ok" | "warn" | "drop" and a reason.
    The notebook presents these to the user, who decides which sizes to keep. Rules:
      classification — rarest class absent from any test fold ⇒ drop; consistently
                       scarce (≤ warn_pos) ⇒ warn. Covers binary and multi-class
                       (the metric is the smallest per-class count over all classes).
      regression     — test_rows < min_test_rows ⇒ warn (metrics noisy on tiny holdouts).
    """
    reports: list[dict[str, Any]] = []
    cls_col = "min_class_in_test"
    for pct, grp in summary.groupby("size_pct"):
        level, reason = "ok", "metrics should be reliable"
        if task_type == "classification":
            min_p = int(grp[cls_col].min())
            if min_p <= 0:
                level, reason = "drop", "a class is missing from at least one test fold — per-class metrics undefined"
            elif min_p <= min_pos:
                level, reason = "warn", f"rarest class has as few as {min_p} row(s) in a test fold — precision/recall/F1/AUC unreliable"
            elif min_p <= warn_pos:
                level, reason = "warn", f"only {min_p} rows of the rarest class in the smallest test fold — metrics will be noisy"
        else:
            min_t = int(grp["test_rows"].min())
            if min_t < min_test_rows:
                level, reason = "warn", f"test folds as small as {min_t} rows — RMSE/MAE may vary widely across splits"
        reports.append({"size_pct": int(pct), "level": level, "reason": reason})
    return reports


# ── 7. Convenience helpers ───────────────────────────────────────────────────────
def default_dataset_id(folder_name: str, strip_task_prefix: bool = False) -> str:
    """File-name prefix for the split files. By default this is the folder name itself
    (e.g. 'c-payment-late'). Set strip_task_prefix=True to drop a leading 'c-'/'r-'."""
    if strip_task_prefix and (folder_name.startswith("c-") or folder_name.startswith("r-")):
        return folder_name[2:]
    return folder_name


def modeling_notes(metadata_ml: dict[str, Any]) -> str:
    """Return the free-text modeling-notes (empty string if none)."""
    return (metadata_ml.get("modeling-notes") or "").strip()
