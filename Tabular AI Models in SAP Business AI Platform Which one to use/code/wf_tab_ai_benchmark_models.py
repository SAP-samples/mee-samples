# Version: 08.12.2026
"""
wf_tab_ai_benchmark_models.py — reusable benchmarking library for the
tabular-AI benchmark-models workflow (workflow-tab-ai-benchmark-models.md).

Usage: import from a Jupyter notebook — all dataset-specific constants stay
in the notebook.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import numpy as np
import pandas as pd
from matplotlib.lines import Line2D


# ── Matplotlib style ───────────────────────────────────────────────────────────

# Slide-friendly defaults: large fonts, clean grid, high-contrast palette.
SLIDE_STYLE = {
    "figure.facecolor": "white",
    "axes.facecolor": "white",
    "axes.grid": True,
    "grid.color": "#E0E0E0",
    "grid.linestyle": "--",
    "grid.linewidth": 0.7,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "font.size": 12,
    "axes.titlesize": 14,
    "axes.labelsize": 13,
    "xtick.labelsize": 11,
    "ytick.labelsize": 11,
    "legend.fontsize": 11,
    "figure.dpi": 120,
}

# Model display order, colors and markers. Populated per run by configure_models()
# from the notebook's MODELS config — they start empty so no model lineup is
# hardcoded here. Any model left without an explicit color/marker falls back to the
# cycles below.
MODEL_ORDER: list[str] = []
MODEL_COLORS: dict[str, str] = {}
MODEL_MARKERS: dict[str, str] = {}

# Fallback cycles for models configured without an explicit color/marker.
_DEFAULT_COLOR_CYCLE = [
    "#1f77b4", "#ff7f0e", "#2ca02c", "#d62728", "#9467bd",
    "#8c564b", "#e377c2", "#7f7f7f", "#bcbd22", "#17becf",
]
_DEFAULT_MARKER_CYCLE = ["o", "s", "^", "D", "P", "X", "*", "v", "<", ">", "p", "h"]


def configure_models(models: dict | list | None) -> list[str]:
    """
    Select which models appear in tables/plots and set their color + marker.

    `models` accepts:
      * None            — leave the configuration unchanged and return the models
                          already configured (empty until first configured).
      * list[str]       — subset + order; colors/markers fall back to the cycles above.
      * dict[str, dict] — ordered mapping model -> {"color": ..., "marker": ...}.
                          Omit either key to let it fall back to the cycles.

    The order of the keys/items is the legend and plot order. Mutates
    MODEL_ORDER / MODEL_COLORS / MODEL_MARKERS in place so every existing plot
    and table picks up the configuration. Returns the ordered model list.
    """
    if models is None:
        return list(MODEL_ORDER)

    if isinstance(models, dict):
        order = list(models.keys())
        specs = models
    else:
        order = list(models)
        specs = {}

    MODEL_ORDER[:] = order
    for i, m in enumerate(order):
        spec   = specs.get(m) or {}
        color  = spec.get("color")  or MODEL_COLORS.get(m)  or _DEFAULT_COLOR_CYCLE[i % len(_DEFAULT_COLOR_CYCLE)]
        marker = spec.get("marker") or MODEL_MARKERS.get(m) or _DEFAULT_MARKER_CYCLE[i % len(_DEFAULT_MARKER_CYCLE)]
        MODEL_COLORS[m]  = color
        MODEL_MARKERS[m] = marker
    return order


def filter_models(df: pd.DataFrame, models: dict | list | None = None) -> pd.DataFrame:
    """
    Return `df` limited to the configured models (and nothing else).
    If `models` is None, or `df` is empty, the frame is returned unchanged.
    """
    if df is None or df.empty or models is None:
        return df
    wanted = list(models.keys()) if isinstance(models, dict) else list(models)
    return df[df["model"].isin(wanted)].copy()

REGRESSION_KPIS      = ["mae", "rmse", "r2", "mape", "median_ae", "pearson_r", "adj_r2", "explained_variance"]
CLASSIFICATION_KPIS  = ["accuracy", "balanced_accuracy", "f1", "precision", "recall", "mcc", "auc"]
PERFORMANCE_KPIS_REG  = ["rmse", "mae", "r2"]       # primary subset for slides
PERFORMANCE_KPIS_CLS  = ["f1", "balanced_accuracy", "mcc"]

TIMING_KPIS    = ["elapsed_s"]
CONTEXT_KPIS   = ["cells_to_predict", "context_cells"]

# Higher-is-better (True) or lower-is-better (False)
KPI_DIRECTION = {
    "mae": False, "rmse": False, "mse": False, "mape": False,
    "median_ae": False, "max_ae": False,
    "r2": True, "adj_r2": True, "explained_variance": True, "pearson_r": True,
    "accuracy": True, "balanced_accuracy": True, "f1": True,
    "precision": True, "recall": True, "mcc": True, "auc": True,
}

CTX_SIZE_ORDER = [25, 50, 75, 100]   # canonical ordering for plots


# ── Data loading ───────────────────────────────────────────────────────────────

def load_kpi_split_file(predictions_dir: Path, ctx_split: str) -> dict[str, Any]:
    """
    Load predictions/kpi-{ctx_split}.json.
    Returns {model_tag: {kpi_key: value, ...}, ...}.
    """
    path = Path(predictions_dir) / f"kpi-{ctx_split}.json"
    if not path.exists():
        return {}
    with open(path) as f:
        return json.load(f)


def load_all_kpi_data(predictions_dir: Path) -> pd.DataFrame:
    """
    Walk every kpi-split-*.json file in predictions_dir and return a flat DataFrame.

    Columns: ctx_split, context_size, is_reshuffled, model, n_splits,
             + all KPI mean/std columns.
    """
    predictions_dir = Path(predictions_dir)
    rows = []
    for kpi_file in sorted(predictions_dir.glob("kpi-split-*.json")):
        ctx_split = kpi_file.stem[len("kpi-"):]          # e.g. "split-50-reshuffled"
        data = json.loads(kpi_file.read_text())
        ctx_size = _parse_context_size(ctx_split)
        is_reshuffled = "reshuffled" in ctx_split
        for model, stats in data.items():
            row = {
                "ctx_split":    ctx_split,
                "context_size": ctx_size,
                "is_reshuffled": is_reshuffled,
                "model":        model,
            }
            row.update(stats)
            rows.append(row)

    df = pd.DataFrame(rows)
    if df.empty:
        return df

    # Normalise column types
    if "context_size" in df.columns:
        df["context_size"] = pd.to_numeric(df["context_size"], errors="coerce")
    return df


def load_per_split_kpi_data(predictions_dir: Path) -> pd.DataFrame:
    """
    Load the per-run KPI files (*_kpi_N.json) across all models and splits into
    a flat DataFrame with one row per (ctx_split, model, split_num).

    Columns: ctx_split, context_size, is_reshuffled, model, split_num,
             + all raw KPI columns.
    """
    predictions_dir = Path(predictions_dir)
    rows = []
    for ctx_dir in sorted(predictions_dir.iterdir()):
        if not ctx_dir.is_dir():
            continue
        ctx_split = ctx_dir.name
        ctx_size = _parse_context_size(ctx_split)
        is_reshuffled = "reshuffled" in ctx_split
        for model_dir in sorted(ctx_dir.iterdir()):
            if not model_dir.is_dir():
                continue
            model = model_dir.name
            for kpi_file in sorted(model_dir.glob("*_kpi_*.json")):
                m = re.search(r"_kpi_(\d+)\.json$", kpi_file.name)
                if not m:
                    continue
                split_num = int(m.group(1))
                data = json.loads(kpi_file.read_text())
                row = {
                    "ctx_split":    ctx_split,
                    "context_size": ctx_size,
                    "is_reshuffled": is_reshuffled,
                    "model":        model,
                    "split_num":    split_num,
                }
                row.update(data)
                rows.append(row)

    df = pd.DataFrame(rows)
    if not df.empty and "context_size" in df.columns:
        df["context_size"] = pd.to_numeric(df["context_size"], errors="coerce")
    return df


# ── Helpers ────────────────────────────────────────────────────────────────────

def _parse_context_size(ctx_split: str) -> int | None:
    """Extract the integer context size from a split name like 'split-75-reshuffled'."""
    m = re.search(r"split-(\d+)", ctx_split)
    return int(m.group(1)) if m else None


def _ordered_models(models: list[str]) -> list[str]:
    """Return models sorted by MODEL_ORDER; unknowns appended at end."""
    known = [m for m in MODEL_ORDER if m in models]
    extra = sorted(set(models) - set(MODEL_ORDER))
    return known + extra


def _kpi_label(kpi: str) -> str:
    labels = {
        "mae": "MAE", "rmse": "RMSE", "mse": "MSE", "mape": "MAPE (%)",
        "median_ae": "Median AE", "max_ae": "Max AE",
        "r2": "R²", "adj_r2": "Adj R²", "explained_variance": "Explained Variance",
        "pearson_r": "Pearson r",
        "accuracy": "Accuracy", "balanced_accuracy": "Balanced Accuracy",
        "f1": "F1", "precision": "Precision", "recall": "Recall",
        "mcc": "MCC", "auc": "AUC",
        "elapsed_s": "Elapsed (s)", "cells_to_predict": "Cells to Predict",
        "context_cells": "Context Cells",
    }
    return labels.get(kpi, kpi)


def _apply_slide_style():
    plt.rcParams.update(SLIDE_STYLE)


def detect_task_type(df: pd.DataFrame) -> str:
    """Infer task type from the first non-null task_type value in df."""
    if "task_type" in df.columns:
        vals = df["task_type"].dropna().unique()
        if len(vals):
            return str(vals[0])
    # Fallback: check which KPIs are present
    if "rmse_mean" in df.columns or "rmse" in df.columns:
        return "regression"
    return "classification"


def primary_kpis(task_type: str, full: bool = False) -> list[str]:
    """Return the relevant KPI list for a task type."""
    if task_type == "regression":
        return REGRESSION_KPIS if full else PERFORMANCE_KPIS_REG
    return CLASSIFICATION_KPIS if full else PERFORMANCE_KPIS_CLS


# ── Summary tables ─────────────────────────────────────────────────────────────

def make_context_size_table(
    df: pd.DataFrame,
    kpis: list[str] | None = None,
    task_type: str | None = None,
) -> pd.DataFrame:
    """
    Build a wide pivot table: rows = models, columns = (kpi, context_size).
    Uses only non-reshuffled rows.  Values are the _mean columns.
    """
    df = df[~df["is_reshuffled"]].copy()
    if task_type is None:
        task_type = detect_task_type(df)
    if kpis is None:
        kpis = primary_kpis(task_type, full=True)

    ctx_sizes = sorted(df["context_size"].dropna().unique())
    models = _ordered_models(df["model"].unique().tolist())

    cols = pd.MultiIndex.from_product([kpis, ctx_sizes], names=["KPI", "Context %"])
    result = pd.DataFrame(index=models, columns=cols, dtype=float)
    result.index.name = "Model"

    for kpi in kpis:
        col = f"{kpi}_mean"
        if col not in df.columns:
            continue
        for ctx in ctx_sizes:
            sub = df[df["context_size"] == ctx]
            for model in models:
                val = sub.loc[sub["model"] == model, col]
                if not val.empty:
                    result.loc[model, (kpi, ctx)] = round(float(val.iloc[0]), 4)

    return result


def make_model_vs_context_table(
    df: pd.DataFrame,
    kpi: str,
    task_type: str | None = None,
) -> pd.DataFrame:
    """
    Compact table: rows = models, columns = context sizes.
    Shows mean (std) for a single KPI.  Non-reshuffled only.
    """
    df = df[~df["is_reshuffled"]].copy()
    ctx_sizes = sorted(df["context_size"].dropna().unique())
    models = _ordered_models(df["model"].unique().tolist())

    col_mean = f"{kpi}_mean"
    col_std  = f"{kpi}_std"
    if col_mean not in df.columns:
        raise KeyError(f"Column '{col_mean}' not found in DataFrame.")

    table = pd.DataFrame(index=models, columns=[str(int(c)) for c in ctx_sizes])
    table.index.name = "Model \\ Context %"
    for ctx in ctx_sizes:
        sub = df[df["context_size"] == ctx]
        for model in models:
            row = sub[sub["model"] == model]
            if row.empty:
                continue
            mean = row[col_mean].iloc[0]
            std  = row[col_std].iloc[0] if col_std in row.columns else None
            if pd.notna(mean):
                val = f"{mean:.4f}"
                if std is not None and pd.notna(std):
                    val += f" ±{std:.4f}"
                table.loc[model, str(int(ctx))] = val
    return table


def make_timing_table(df: pd.DataFrame) -> pd.DataFrame:
    """
    Table of elapsed_s_mean, cells_to_predict_mean, context_cells_mean
    per model × context size (non-reshuffled only).
    """
    kpis = ["elapsed_s", "cells_to_predict", "context_cells"]
    df = df[~df["is_reshuffled"]].copy()
    ctx_sizes = sorted(df["context_size"].dropna().unique())
    models = _ordered_models(df["model"].unique().tolist())

    rows = []
    for model in models:
        for ctx in ctx_sizes:
            sub = df[(df["model"] == model) & (df["context_size"] == ctx)]
            if sub.empty:
                continue
            row = {"Model": model, "Context %": int(ctx)}
            for kpi in kpis:
                col = f"{kpi}_mean"
                if col in sub.columns:
                    v = sub[col].iloc[0]
                    row[_kpi_label(kpi)] = round(float(v), 2) if pd.notna(v) else None
            row["Cost"] = ""
            rows.append(row)
    return pd.DataFrame(rows)


def make_split_variability_table(
    df_runs: pd.DataFrame,
    kpi: str,
    ctx_split: str | None = None,
    task_type: str | None = None,
) -> pd.DataFrame:
    """
    Per-split table: rows = models, columns = split numbers.
    If ctx_split is None, uses the non-reshuffled split with the highest context size.
    """
    df_runs = df_runs[~df_runs["is_reshuffled"]].copy()
    if ctx_split is None:
        max_ctx = df_runs["context_size"].max()
        df_runs = df_runs[df_runs["context_size"] == max_ctx]
    else:
        df_runs = df_runs[df_runs["ctx_split"] == ctx_split]

    models   = _ordered_models(df_runs["model"].unique().tolist())
    splits   = sorted(df_runs["split_num"].unique())

    table = pd.DataFrame(index=models, columns=[str(s) for s in splits])
    table.index.name = f"Model (kpi={kpi})"
    for model in models:
        for s in splits:
            sub = df_runs[(df_runs["model"] == model) & (df_runs["split_num"] == s)]
            if sub.empty or kpi not in sub.columns:
                continue
            v = sub[kpi].iloc[0]
            table.loc[model, str(s)] = round(float(v), 4) if pd.notna(v) else None
    return table


def make_reshuffle_comparison_table(
    df: pd.DataFrame,
    kpis: list[str] | None = None,
    task_type: str | None = None,
) -> pd.DataFrame:
    """
    Compare original vs reshuffled split-100 for each model and KPI.
    Columns: model, kpi, original, reshuffled, delta.
    """
    if task_type is None:
        task_type = detect_task_type(df)
    if kpis is None:
        kpis = primary_kpis(task_type, full=True)

    df_orig  = df[(df["context_size"] == 100) & ~df["is_reshuffled"]]
    df_resh  = df[(df["context_size"] == 100) &  df["is_reshuffled"]]
    models   = _ordered_models(df["model"].unique().tolist())

    rows = []
    for model in models:
        o = df_orig[df_orig["model"] == model]
        r = df_resh[df_resh["model"] == model]
        for kpi in kpis:
            col = f"{kpi}_mean"
            if col not in df.columns:
                continue
            o_val = float(o[col].iloc[0]) if not o.empty and col in o.columns and pd.notna(o[col].iloc[0]) else None
            r_val = float(r[col].iloc[0]) if not r.empty and col in r.columns and pd.notna(r[col].iloc[0]) else None
            delta = None
            if o_val is not None and r_val is not None:
                delta = round(r_val - o_val, 4)
            rows.append({
                "Model": model,
                "KPI": _kpi_label(kpi),
                "Original": round(o_val, 4) if o_val is not None else None,
                "Reshuffled": round(r_val, 4) if r_val is not None else None,
                "Delta (Resh - Orig)": delta,
            })
    return pd.DataFrame(rows)


# ── Charts — Context Size Effect ───────────────────────────────────────────────

def plot_kpi_vs_context(
    df: pd.DataFrame,
    kpi: str,
    ax: plt.Axes | None = None,
    title: str | None = None,
    figsize: tuple = (8, 5),
) -> plt.Figure:
    """
    Line chart: x = context_size, y = kpi mean, error band = ±std.
    One line per model.  Non-reshuffled data only.
    """
    _apply_slide_style()
    df = df[~df["is_reshuffled"]].copy()
    col_mean = f"{kpi}_mean"
    col_std  = f"{kpi}_std"
    if col_mean not in df.columns:
        raise KeyError(f"'{col_mean}' not in DataFrame")

    if ax is None:
        fig, ax = plt.subplots(figsize=figsize)
    else:
        fig = ax.figure

    models = _ordered_models(df["model"].unique().tolist())
    for model in models:
        sub = df[df["model"] == model].sort_values("context_size")
        x   = sub["context_size"].values
        y   = sub[col_mean].values
        err = sub[col_std].values if col_std in sub.columns else np.zeros_like(y)
        color  = MODEL_COLORS.get(model, "#666666")
        marker = MODEL_MARKERS.get(model, "o")
        ax.plot(x, y, marker=marker, color=color, label=model, linewidth=2, markersize=8)
        ax.fill_between(x, y - err, y + err, alpha=0.12, color=color)

    ax.set_xlabel("Context Size (%)")
    ax.set_ylabel(_kpi_label(kpi))
    ax.set_xticks(sorted(df["context_size"].dropna().unique()))
    ax.set_title(title or f"{_kpi_label(kpi)} vs Context Size")
    ax.legend(loc="best", framealpha=0.9)
    fig.tight_layout()
    return fig


def plot_kpi_vs_context_grid(
    df: pd.DataFrame,
    kpis: list[str] | None = None,
    task_type: str | None = None,
    ncols: int = 3,
    figsize_per: tuple = (7, 4.5),
) -> plt.Figure:
    """
    Grid of line charts (one per KPI), x = context size, for slide overview.
    """
    _apply_slide_style()
    if task_type is None:
        task_type = detect_task_type(df)
    if kpis is None:
        kpis = primary_kpis(task_type)

    kpis = [k for k in kpis if f"{k}_mean" in df.columns]
    nrows = (len(kpis) + ncols - 1) // ncols
    fig, axes = plt.subplots(nrows, ncols, figsize=(figsize_per[0] * ncols, figsize_per[1] * nrows))
    axes = np.array(axes).flatten()

    for i, kpi in enumerate(kpis):
        plot_kpi_vs_context(df, kpi, ax=axes[i])

    # Build a shared legend
    legend_handles = [
        Line2D([0], [0], color=MODEL_COLORS.get(m, "#666"), marker=MODEL_MARKERS.get(m, "o"),
               linewidth=2, markersize=8, label=m)
        for m in _ordered_models(df["model"].unique().tolist())
    ]
    fig.legend(handles=legend_handles, loc="lower center", ncol=4,
               bbox_to_anchor=(0.5, -0.03), framealpha=0.9)

    for j in range(len(kpis), len(axes)):
        axes[j].set_visible(False)

    fig.suptitle("KPI vs Context Size — All Models", fontsize=16, y=1.02)
    fig.tight_layout()
    return fig


def plot_heatmap_context_vs_model(
    df: pd.DataFrame,
    kpi: str,
    task_type: str | None = None,
    figsize: tuple = (9, 4),
) -> plt.Figure:
    """
    Heatmap: rows = models, columns = context sizes.
    Color encodes the KPI mean.  Non-reshuffled only.
    """
    _apply_slide_style()
    df = df[~df["is_reshuffled"]].copy()
    col = f"{kpi}_mean"
    if col not in df.columns:
        raise KeyError(f"'{col}' not in DataFrame")

    ctx_sizes = sorted(df["context_size"].dropna().unique())
    models    = _ordered_models(df["model"].unique().tolist())
    matrix    = np.full((len(models), len(ctx_sizes)), np.nan)

    for ci, ctx in enumerate(ctx_sizes):
        for mi, model in enumerate(models):
            sub = df[(df["model"] == model) & (df["context_size"] == ctx)]
            if not sub.empty and pd.notna(sub[col].iloc[0]):
                matrix[mi, ci] = sub[col].iloc[0]

    higher_is_better = KPI_DIRECTION.get(kpi, True)
    cmap = "RdYlGn" if higher_is_better else "RdYlGn_r"

    fig, ax = plt.subplots(figsize=figsize)
    im = ax.imshow(matrix, cmap=cmap, aspect="auto")
    plt.colorbar(im, ax=ax, label=_kpi_label(kpi))

    ax.set_xticks(range(len(ctx_sizes)))
    ax.set_xticklabels([f"{int(c)}%" for c in ctx_sizes])
    ax.set_yticks(range(len(models)))
    ax.set_yticklabels(models)
    ax.set_xlabel("Context Size")
    ax.set_title(f"{_kpi_label(kpi)} — Context Size × Model")

    for mi in range(len(models)):
        for ci in range(len(ctx_sizes)):
            v = matrix[mi, ci]
            if not np.isnan(v):
                ax.text(ci, mi, f"{v:.3f}", ha="center", va="center",
                        fontsize=10, color="black")
    fig.tight_layout()
    return fig


# ── Charts — Timing & Context ──────────────────────────────────────────────────

def plot_timing_bars(
    df: pd.DataFrame,
    kpi: str = "elapsed_s",
    figsize: tuple = (10, 5),
) -> plt.Figure:
    """
    Grouped bar chart: x = model, groups = context sizes, y = KPI mean.
    Error bars = ±std.  Non-reshuffled only.
    """
    _apply_slide_style()
    df = df[~df["is_reshuffled"]].copy()
    col_mean = f"{kpi}_mean"
    col_std  = f"{kpi}_std"
    if col_mean not in df.columns:
        raise KeyError(f"'{col_mean}' not in DataFrame")

    ctx_sizes = sorted(df["context_size"].dropna().unique())
    models    = _ordered_models(df["model"].unique().tolist())
    n_groups  = len(ctx_sizes)
    width     = 0.7 / n_groups
    x         = np.arange(len(models))

    fig, ax = plt.subplots(figsize=figsize)
    ctx_colors = plt.cm.Blues(np.linspace(0.35, 0.9, n_groups))

    for i, ctx in enumerate(ctx_sizes):
        sub = df[df["context_size"] == ctx]
        vals = []
        errs = []
        for model in models:
            row = sub[sub["model"] == model]
            if row.empty:
                vals.append(0)
                errs.append(0)
            else:
                vals.append(float(row[col_mean].iloc[0]) if pd.notna(row[col_mean].iloc[0]) else 0)
                e = row[col_std].iloc[0] if col_std in row.columns and not row.empty else 0
                errs.append(float(e) if pd.notna(e) else 0)

        offset = (i - n_groups / 2 + 0.5) * width
        ax.bar(x + offset, vals, width, yerr=errs, label=f"ctx={int(ctx)}%",
               color=ctx_colors[i], capsize=4, error_kw={"linewidth": 1.5})

    ax.set_xticks(x)
    ax.set_xticklabels(models, rotation=25, ha="right")
    ax.set_ylabel(_kpi_label(kpi))
    ax.set_title(f"{_kpi_label(kpi)} by Model and Context Size")
    ax.legend(loc="upper right", framealpha=0.9)
    fig.tight_layout()
    return fig


def plot_context_cells_scatter(
    df: pd.DataFrame,
    figsize: tuple = (8, 5),
) -> plt.Figure:
    """
    Scatter: x = context_cells_mean, y = elapsed_s_mean.
    One point per (model, context_size).  Non-reshuffled only.
    """
    _apply_slide_style()
    df = df[~df["is_reshuffled"]].copy()
    fig, ax = plt.subplots(figsize=figsize)

    models = _ordered_models(df["model"].unique().tolist())
    for model in models:
        sub = df[df["model"] == model].sort_values("context_size")
        x   = sub.get("context_cells_mean", sub.get("context_rows_sampled_mean"))
        y   = sub.get("elapsed_s_mean")
        if x is None or y is None:
            continue
        color  = MODEL_COLORS.get(model, "#666")
        marker = MODEL_MARKERS.get(model, "o")
        ax.scatter(x, y, color=color, marker=marker, s=100, label=model, zorder=3)
        for ctx, xi, yi in zip(sub["context_size"].values, x.values, y.values):
            ax.annotate(f"{int(ctx)}%", (xi, yi), textcoords="offset points",
                        xytext=(5, 4), fontsize=8, color=color)

    ax.set_xlabel("Context Cells")
    ax.set_ylabel("Elapsed Time (s)")
    ax.set_title("Elapsed Time vs Context Cells")
    ax.legend(loc="upper left", framealpha=0.9, ncol=2)
    fig.tight_layout()
    return fig


# ── Charts — Split Variability ─────────────────────────────────────────────────

def plot_split_boxplot(
    df_runs: pd.DataFrame,
    kpi: str,
    ctx_split: str | None = None,
    figsize: tuple = (10, 5),
) -> plt.Figure:
    """
    Box-plot of KPI distribution across 10 splits for each model.
    If ctx_split is None, uses highest non-reshuffled context size.
    """
    _apply_slide_style()
    df_runs = df_runs[~df_runs["is_reshuffled"]].copy()
    if ctx_split is None:
        max_ctx = df_runs["context_size"].max()
        df_runs = df_runs[df_runs["context_size"] == max_ctx]
        ctx_label = f"ctx={int(max_ctx)}%"
    else:
        df_runs = df_runs[df_runs["ctx_split"] == ctx_split]
        ctx_label = ctx_split

    if kpi not in df_runs.columns:
        raise KeyError(f"'{kpi}' not found in per-run data")

    models = _ordered_models(df_runs["model"].unique().tolist())
    data   = [df_runs.loc[df_runs["model"] == m, kpi].dropna().values for m in models]

    fig, ax = plt.subplots(figsize=figsize)
    bp = ax.boxplot(data, patch_artist=True, notch=False, vert=True,
                    medianprops=dict(color="black", linewidth=2))
    for patch, model in zip(bp["boxes"], models):
        patch.set_facecolor(MODEL_COLORS.get(model, "#aaa"))
        patch.set_alpha(0.7)

    ax.set_xticks(range(1, len(models) + 1))
    ax.set_xticklabels(models, rotation=25, ha="right")
    ax.set_ylabel(_kpi_label(kpi))
    ax.set_title(f"{_kpi_label(kpi)} Across 10 Splits — {ctx_label}")
    fig.tight_layout()
    return fig


def plot_split_lines(
    df_runs: pd.DataFrame,
    kpi: str,
    ctx_split: str | None = None,
    figsize: tuple = (10, 5),
) -> plt.Figure:
    """
    Line chart: x = split_num, y = kpi value per model.
    Shows individual split trajectories.
    """
    _apply_slide_style()
    df_runs = df_runs[~df_runs["is_reshuffled"]].copy()
    if ctx_split is None:
        max_ctx = df_runs["context_size"].max()
        df_runs = df_runs[df_runs["context_size"] == max_ctx]
        ctx_label = f"ctx={int(max_ctx)}%"
    else:
        df_runs = df_runs[df_runs["ctx_split"] == ctx_split]
        ctx_label = ctx_split

    if kpi not in df_runs.columns:
        raise KeyError(f"'{kpi}' not found in per-run data")

    models = _ordered_models(df_runs["model"].unique().tolist())
    splits = sorted(df_runs["split_num"].unique())

    fig, ax = plt.subplots(figsize=figsize)
    for model in models:
        sub = df_runs[df_runs["model"] == model].sort_values("split_num")
        x   = sub["split_num"].values
        y   = sub[kpi].values
        color  = MODEL_COLORS.get(model, "#666")
        marker = MODEL_MARKERS.get(model, "o")
        ax.plot(x, y, marker=marker, color=color, label=model, linewidth=1.8,
                markersize=7, alpha=0.85)

    ax.set_xlabel("Split Number")
    ax.set_ylabel(_kpi_label(kpi))
    ax.set_xticks(splits)
    ax.set_title(f"{_kpi_label(kpi)} per Split — {ctx_label}")
    ax.legend(loc="best", framealpha=0.9)
    fig.tight_layout()
    return fig


def plot_split_std_bars(
    df: pd.DataFrame,
    kpis: list[str] | None = None,
    task_type: str | None = None,
    ctx_split_name: str | None = None,
    figsize: tuple = (10, 5),
) -> plt.Figure:
    """
    Horizontal bar chart of KPI std across models — to visualise consistency.
    """
    _apply_slide_style()
    if task_type is None:
        task_type = detect_task_type(df)
    if kpis is None:
        kpis = primary_kpis(task_type)
    if ctx_split_name is None:
        max_ctx = df["context_size"].max()
        df = df[(df["context_size"] == max_ctx) & ~df["is_reshuffled"]]
    else:
        df = df[df["ctx_split"] == ctx_split_name]

    kpis = [k for k in kpis if f"{k}_std" in df.columns]
    models = _ordered_models(df["model"].unique().tolist())

    n_kpis = len(kpis)
    fig, axes = plt.subplots(1, n_kpis, figsize=figsize, sharey=True)
    if n_kpis == 1:
        axes = [axes]

    for ax, kpi in zip(axes, kpis):
        col = f"{kpi}_std"
        vals = []
        for model in models:
            sub = df[df["model"] == model]
            v = float(sub[col].iloc[0]) if not sub.empty and col in sub.columns and pd.notna(sub[col].iloc[0]) else 0
            vals.append(v)
        colors = [MODEL_COLORS.get(m, "#aaa") for m in models]
        ax.barh(models, vals, color=colors, alpha=0.85)
        ax.set_title(_kpi_label(kpi))
        ax.set_xlabel("Std Dev")

    fig.suptitle("KPI Std Dev Across Splits — Model Consistency", fontsize=14)
    fig.tight_layout()
    return fig


# ── Charts — Reshuffle Effect ──────────────────────────────────────────────────

def plot_reshuffle_comparison(
    df: pd.DataFrame,
    kpis: list[str] | None = None,
    task_type: str | None = None,
    figsize: tuple = (12, 5),
) -> plt.Figure:
    """
    Grouped bar chart: original vs reshuffled split-100 for each model per KPI.
    """
    _apply_slide_style()
    if task_type is None:
        task_type = detect_task_type(df)
    if kpis is None:
        kpis = primary_kpis(task_type)
    kpis = [k for k in kpis if f"{k}_mean" in df.columns]

    df_orig = df[(df["context_size"] == 100) & ~df["is_reshuffled"]]
    df_resh = df[(df["context_size"] == 100) &  df["is_reshuffled"]]
    models  = _ordered_models(
        list(set(df_orig["model"].unique()) | set(df_resh["model"].unique()))
    )

    n_kpis = len(kpis)
    ncols   = min(n_kpis, 3)
    nrows   = (n_kpis + ncols - 1) // ncols
    fig, axes = plt.subplots(nrows, ncols,
                             figsize=(figsize[0], figsize[1] * nrows))
    axes = np.array(axes).flatten()

    for i, kpi in enumerate(kpis):
        ax  = axes[i]
        col = f"{kpi}_mean"
        x   = np.arange(len(models))
        w   = 0.35

        orig_vals = []
        resh_vals = []
        for model in models:
            o = df_orig[df_orig["model"] == model]
            r = df_resh[df_resh["model"] == model]
            ov = float(o[col].iloc[0]) if not o.empty and col in o.columns and pd.notna(o[col].iloc[0]) else 0
            rv = float(r[col].iloc[0]) if not r.empty and col in r.columns and pd.notna(r[col].iloc[0]) else 0
            orig_vals.append(ov)
            resh_vals.append(rv)

        ax.bar(x - w/2, orig_vals, w, label="Original", color="#4878d0", alpha=0.85)
        ax.bar(x + w/2, resh_vals, w, label="Reshuffled", color="#ee854a", alpha=0.85)
        ax.set_xticks(x)
        ax.set_xticklabels(models, rotation=30, ha="right")
        ax.set_title(_kpi_label(kpi))
        ax.set_ylabel("")
        if i == 0:
            ax.legend(loc="upper right", framealpha=0.9)

    for j in range(n_kpis, len(axes)):
        axes[j].set_visible(False)

    fig.suptitle("Original vs Reshuffled (split-100) — All Models", fontsize=15, y=1.02)
    fig.tight_layout()
    return fig


def plot_reshuffle_delta(
    df: pd.DataFrame,
    kpis: list[str] | None = None,
    task_type: str | None = None,
    figsize: tuple = (10, 5),
) -> plt.Figure:
    """
    Horizontal diverging bar chart: delta = reshuffled - original per model.
    Green = improvement, red = regression.
    """
    _apply_slide_style()
    if task_type is None:
        task_type = detect_task_type(df)
    if kpis is None:
        kpis = primary_kpis(task_type)
    kpis = [k for k in kpis if f"{k}_mean" in df.columns]

    df_orig = df[(df["context_size"] == 100) & ~df["is_reshuffled"]]
    df_resh = df[(df["context_size"] == 100) &  df["is_reshuffled"]]
    models  = _ordered_models(
        list(set(df_orig["model"].unique()) | set(df_resh["model"].unique()))
    )

    n_kpis = len(kpis)
    fig, axes = plt.subplots(1, n_kpis, figsize=(figsize[0], figsize[1]), sharey=True)
    if n_kpis == 1:
        axes = [axes]

    for ax, kpi in zip(axes, kpis):
        col  = f"{kpi}_mean"
        hib  = KPI_DIRECTION.get(kpi, True)
        deltas = []
        for model in models:
            o = df_orig[df_orig["model"] == model]
            r = df_resh[df_resh["model"] == model]
            ov = float(o[col].iloc[0]) if not o.empty and col in o.columns and pd.notna(o[col].iloc[0]) else None
            rv = float(r[col].iloc[0]) if not r.empty and col in r.columns and pd.notna(r[col].iloc[0]) else None
            deltas.append((rv - ov) if ov is not None and rv is not None else 0)

        colors = [
            ("#2ca02c" if (d > 0 and hib) or (d < 0 and not hib) else "#d62728")
            for d in deltas
        ]
        ax.barh(models, deltas, color=colors, alpha=0.85)
        ax.axvline(0, color="black", linewidth=1)
        ax.set_title(_kpi_label(kpi))
        ax.set_xlabel("Δ (Resh − Orig)")

    fig.suptitle("Reshuffle Effect — Delta per Model", fontsize=14)
    fig.tight_layout()
    return fig


# ── Slide recommendation helper ────────────────────────────────────────────────

def print_slide_recommendations(task_type: str) -> None:
    """Print which charts/tables to include in slides and why."""
    rec = {
        "regression": [
            ("INCLUDE", "plot_kpi_vs_context_grid (primary KPIs: RMSE, MAE, R²)",
             "Shows the main finding at a glance — how accuracy improves with more context."),
            ("INCLUDE", "plot_heatmap_context_vs_model (RMSE)",
             "Dense, high-information chart — easy to rank models and sizes in one slide."),
            ("INCLUDE", "make_model_vs_context_table (RMSE)",
             "Exact numbers for RMSE with std; compact enough for one slide."),
            ("INCLUDE", "plot_timing_bars (elapsed_s)",
             "Shows cost vs quality tradeoff; key for practical adoption decisions."),
            ("REDUCE",  "make_context_size_table (all KPIs)",
             "Too wide for a slide — use only in appendix or as a backup table."),
            ("REDUCE",  "plot_kpi_vs_context individual plots (MAPE, median_ae, max_ae)",
             "Secondary metrics; mention in text if they confirm the main story."),
            ("SKIP",    "plot_context_cells_scatter",
             "Useful for debugging but not a primary message for an audience."),
            ("INCLUDE", "plot_split_boxplot (best ctx, RMSE)",
             "Demonstrates stability of results across splits — builds confidence."),
            ("REDUCE",  "plot_split_lines",
             "Supplement to box-plot; skip if boxplot already shown."),
            ("INCLUDE", "plot_reshuffle_delta (primary KPIs)",
             "Diverging bar is the clearest way to show reshuffle impact per model."),
            ("REDUCE",  "plot_reshuffle_comparison (side-by-side bars)",
             "More detail than delta plot; move to appendix unless the audience wants it."),
        ],
        "classification": [
            ("INCLUDE", "plot_kpi_vs_context_grid (F1, Balanced Accuracy, MCC)",
             "Primary message: how classification quality scales with context."),
            ("INCLUDE", "plot_heatmap_context_vs_model (F1)",
             "Compact model × context comparison — ideal for one slide."),
            ("INCLUDE", "make_model_vs_context_table (F1)",
             "Exact numbers; concise enough for slide."),
            ("INCLUDE", "plot_timing_bars (elapsed_s)",
             "Efficiency view — critical for deployment decisions."),
            ("REDUCE",  "plot_kpi_vs_context (Precision, Recall separately)",
             "Merge into F1 story; show only if class imbalance is discussed."),
            ("INCLUDE", "plot_split_boxplot (best ctx, F1)",
             "Split variance is the key reliability argument."),
            ("INCLUDE", "plot_reshuffle_delta (F1, balanced_accuracy)",
             "Most direct view of reshuffle sensitivity."),
        ],
    }
    lines = rec.get(task_type, [])
    for tag, item, reason in lines:
        symbol = {"INCLUDE": "✓", "REDUCE": "~", "SKIP": "✗"}.get(tag, "?")
        print(f"  {symbol} [{tag}]  {item}")
        print(f"         → {reason}")
        print()
