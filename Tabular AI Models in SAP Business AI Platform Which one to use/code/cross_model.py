# Version: 08.12.2026
"""
Cross-model helpers shared by the tabular-AI model libraries.

Connectivity
------------
All connectivity is read at runtime from environment variables, so no secrets
live in the repository. Copy ``.env.example`` to ``.env`` in the repo root (next
to the notebooks) and fill it in; it is loaded automatically. See the README
"Connectivity" section for the full list. Two groups of settings:

  * HANA Cloud (PAL + APL): HANA_HOST, HANA_PORT, HANA_USER, HANA_PASSWORD
  * SAP AI Core (RPT + TabPFN): AICORE_BASE_URL, AICORE_AUTH_URL,
    AICORE_CLIENT_ID, AICORE_CLIENT_SECRET, AICORE_RESOURCE_GROUP, plus one
    AICORE_DEPLOYMENT_* variable per deployed foundation model.

Provides:
  connect / _load_hana_creds          — HANA Cloud connection + credential loading
  _sanitize_col / _build_label_maps /
  _encode_df                          — shared encoding helpers (HANA models)
  load_ai_core_creds / get_ai_core_token — SAP AI Core auth (RPT + TabPFN)
  full_dataframe_rpt_response         — extend a predictions DataFrame with inputs/actuals
"""

import hashlib
import json
import os
import re
from pathlib import Path

import pandas as pd
import requests

try:  # optional: loads the .env file if present. Falls back to a tiny parser below.
    from dotenv import find_dotenv, load_dotenv
    _DOTENV_AVAILABLE = True
except ImportError:
    find_dotenv = load_dotenv = None
    _DOTENV_AVAILABLE = False

try:
    from hana_ml.dataframe import ConnectionContext, create_dataframe_from_pandas
    _HANA_AVAILABLE = True
except ImportError:
    ConnectionContext = None
    create_dataframe_from_pandas = None
    _HANA_AVAILABLE = False


# ── Connectivity (from environment / .env) ───────────────────────────────────────
MODEL_LIMITS_PATH = Path(__file__).resolve().parent / "tab-ai-model-limits.json"

# HANA limits (delimited) identifiers to 127 characters (error 286).
_HANA_MAX_IDENTIFIER_LEN = 127

# AI Core deployment ids: model name → the environment variable holding its id.
# A foundation model is callable only once its variable is set; to enable another
# deployed model, add a line here and the matching variable in your .env.
_AI_CORE_DEPLOYMENT_ENV = {
    "sap-rpt-1.6":         "AICORE_DEPLOYMENT_SAP_RPT_1_6",
    "sap-rpt-1.6-large":   "AICORE_DEPLOYMENT_SAP_RPT_1_6_LARGE",
    "sap-tabpfn-3.5-plus": "AICORE_DEPLOYMENT_SAP_TABPFN_3_5_PLUS",
}

_dotenv_loaded = False


def _ensure_env_loaded() -> None:
    """Load the .env file once so its settings reach ``os.environ``.

    Searches the working directory and its parents (so it works whether a notebook
    runs from the repo root or a subfolder). A real environment variable always wins
    over the file. Runs fine without python-dotenv via a minimal built-in parser.
    """
    global _dotenv_loaded
    if _dotenv_loaded:
        return
    if _DOTENV_AVAILABLE:
        load_dotenv(find_dotenv(usecwd=True))
    else:
        here = Path.cwd()
        for folder in (here, *here.parents):
            candidate = folder / ".env"
            if candidate.is_file():
                for line in candidate.read_text().splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
                break
    _dotenv_loaded = True


def _require_env(name: str) -> str:
    """Return a required environment setting, with an actionable error when missing."""
    _ensure_env_loaded()
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(
            f"Missing connectivity setting '{name}'. Copy .env.example to .env and "
            f"fill it in (see the README 'Connectivity' section)."
        )
    return val


def load_model_limits(models: list[str] | None = None) -> dict[str, dict]:
    """Load per-model capability limits from the central tab-ai-model-limits.json.

    This is the single source of truth for every model's limits (RPT, TabPFN, …);
    each model library selects its own entries by passing its ``MODELS`` list. The
    file is a flat ``dict[str, dict]`` — add a new model's limits there and it
    becomes available to whichever library lists that model.

    Args:
        models: Model names to select. When None, the full map is returned.
                When given, only entries that exist for those models are returned.
                Models without limits defined are silently skipped (not every
                callable model is pre-checkable), so a library's ``MODELS`` may
                legitimately list more models than this file defines.

    Returns:
        {model_name: {limit_key: value, ...}} for the requested models that have
        limits defined (a subset of ``models``).
    """
    with open(MODEL_LIMITS_PATH) as f:
        all_limits = json.load(f)
    if models is None:
        return all_limits
    return {m: all_limits[m] for m in models if m in all_limits}


# ── HANA connection helpers ──────────────────────────────────────────────────────

def _check_hana() -> None:
    if not _HANA_AVAILABLE:
        raise ImportError("hana_ml is not installed. Run: pip install hana_ml")


def _load_hana_creds() -> dict:
    """Load HANA Cloud credentials from the environment.

    Reads HANA_HOST / HANA_PORT / HANA_USER / HANA_PASSWORD from ``.env`` or the
    process environment.
    """
    return {
        "host":     _require_env("HANA_HOST"),
        "port":     _require_env("HANA_PORT"),
        "user":     _require_env("HANA_USER"),
        "password": _require_env("HANA_PASSWORD"),
    }


def connect() -> "ConnectionContext":
    """Open a HANA Cloud connection using credentials from the environment."""
    _check_hana()
    h = _load_hana_creds()
    return ConnectionContext(
        address=h["host"],
        port=int(h["port"]),
        user=h["user"],
        password=h["password"],
        encrypt=True,
        sslValidateCertificate=True,
    )


# ── Encoding helpers (HANA models) ───────────────────────────────────────────────

def _sanitize_col(name: str) -> str:
    # Normalise to a PAL/HANA-safe identifier charset [A-Z0-9_]. Beyond cosmetic
    # spaces/hyphens/dots, this is required for correctness: PAL serialises column
    # names into a single-quote-delimited AFLLANG parameter string at fit time, so
    # an apostrophe in a name (e.g. French "L'ORIGINE") terminates that string
    # early and the engine fails with error 34011 "Inconsistent calculation model
    # / AFLLANG Syntax error". Mapping every non-alphanumeric char to "_" also
    # covers parentheses, slashes, commas, colons, question marks, etc.
    s = re.sub(r"[^0-9A-Za-z_]", "_", str(name)).upper()
    # HANA rejects an empty delimited identifier ("" → sql syntax error 257).
    # Some datasets carry an unnamed column; fall back to a stable,
    # collision-unlikely placeholder so the upload DDL stays valid.
    if not s:
        return "UNNAMED_COL"
    # HANA caps identifiers at 127 chars (error 286 "identifier is too long").
    # Some datasets carry free-text column headers up to ~230 chars. Truncate
    # to fit, appending a short deterministic hash of the full sanitized name so
    # distinct long names — which often share a long common prefix/suffix — stay
    # unique after truncation. Names within the limit are returned unchanged.
    if len(s) > _HANA_MAX_IDENTIFIER_LEN:
        digest = hashlib.md5(s.encode("utf-8")).hexdigest()[:8]
        s = s[: _HANA_MAX_IDENTIFIER_LEN - 9] + "_" + digest
    return s


def _build_label_maps(df: pd.DataFrame, string_cols: set[str]) -> dict[str, dict[str, int]]:
    """Build integer label maps for categorical columns from the training DataFrame."""
    maps: dict[str, dict[str, int]] = {}
    for col in string_cols:
        if col in df.columns:
            unique_vals = sorted(df[col].dropna().astype(str).unique())
            maps[col] = {v: i for i, v in enumerate(unique_vals)}
    return maps


def _encode_df(
    df: pd.DataFrame,
    target_col: str | None,
    string_cols: set[str],
    skip_cols: set[str],
    label_maps: dict[str, dict[str, int]],
    include_target: bool,
    task_type: str,
) -> pd.DataFrame:
    """Encode a pandas DataFrame into HANA-compatible format.

    String columns are integer label-encoded using label_maps. Columns in
    skip_cols (and the target when include_target=False) are excluded. A
    sequential integer ID column is prepended.
    """
    records = []
    for seq_id, (_, row) in enumerate(df.iterrows()):
        rec: dict = {"ID": seq_id}
        for col in df.columns:
            if col in skip_cols or col == target_col:
                continue
            hana_col = _sanitize_col(col)
            val = row[col]
            if col in string_cols:
                rec[hana_col] = label_maps.get(col, {}).get(
                    str(val) if pd.notna(val) else "", 0
                )
            else:
                try:
                    rec[hana_col] = float(str(val).replace(",", ".")) if pd.notna(val) else 0.0
                except (ValueError, TypeError):
                    rec[hana_col] = 0.0

        if include_target and target_col and target_col in df.columns:
            target_hana = _sanitize_col(target_col)
            val = row[target_col]
            if task_type == "classification":
                rec[target_hana] = str(val).strip() if pd.notna(val) else ""
            else:
                rec[target_hana] = float(str(val).replace(",", ".")) if pd.notna(val) else 0.0
        records.append(rec)

    result = pd.DataFrame(records)
    result["ID"] = result["ID"].astype(int)
    str_hana = {_sanitize_col(c) for c in string_cols}
    for hcol in str_hana:
        if hcol in result.columns:
            result[hcol] = result[hcol].astype(int)
    return result


# ── SAP AI Core helpers (RPT + TabPFN) ───────────────────────────────────────────

def load_ai_core_creds() -> dict:
    """Load SAP AI Core credentials and deployment ids from the environment.

    Reads AICORE_BASE_URL / AICORE_AUTH_URL / AICORE_CLIENT_ID /
    AICORE_CLIENT_SECRET / AICORE_RESOURCE_GROUP, and one AICORE_DEPLOYMENT_*
    variable per deployed model (see ``_AI_CORE_DEPLOYMENT_ENV``). Only models
    whose deployment variable is set appear in ``deployments``.

    Returns a dict shaped like the one the model libraries expect:
        {"base_url": ..., "auth_url": ..., "client_id": ..., "client_secret": ...,
         "resource_group": ..., "deployments": {"<model>": "<deployment_id>", ...}}
    """
    _ensure_env_loaded()
    deployments = {
        model: os.environ[env].strip()
        for model, env in _AI_CORE_DEPLOYMENT_ENV.items()
        if os.environ.get(env, "").strip()
    }
    return {
        "base_url":       _require_env("AICORE_BASE_URL"),
        "auth_url":       _require_env("AICORE_AUTH_URL"),
        "client_id":      _require_env("AICORE_CLIENT_ID"),
        "client_secret":  _require_env("AICORE_CLIENT_SECRET"),
        "resource_group": os.environ.get("AICORE_RESOURCE_GROUP", "").strip() or "default",
        "deployments":    deployments,
    }


def get_ai_core_token(creds: dict) -> str:
    """Fetch an OAuth2 client-credentials access token for SAP AI Core."""
    r = requests.post(
        creds["auth_url"],
        data={
            "grant_type": "client_credentials",
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    r.raise_for_status()
    return r.json()["access_token"]


# ── Prediction DataFrame assembly ────────────────────────────────────────────────

def full_dataframe_rpt_response(
    df_predictions: pd.DataFrame,
    df_dataset: pd.DataFrame,
    df_expected: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Extend df_predictions with all input variables and (optionally) actual targets.

    Detects the index column as the column in df_predictions that is not one of the
    standard prediction output columns, then joins df_dataset on that column.

    Args:
        df_predictions: DataFrame from dataframe_rpt_response, with columns
                        [<index_column>, prediction, confidence, confidence_interval].
        df_dataset:     Original input DataFrame with all feature columns and the
                        same index column.
        df_expected:    Optional DataFrame containing actual target values.  Must
                        include the same index column; any columns not already in the
                        result are appended.

    Returns:
        df_dataset_with_predictions: Inner join of df_dataset and df_predictions on
        the index column, optionally extended with actual target columns from
        df_expected.
    """
    prediction_cols = {"prediction", "confidence", "confidence_interval"}
    index_candidates = [c for c in df_predictions.columns if c not in prediction_cols]

    if not index_candidates:
        raise ValueError(
            "Cannot determine the index column from df_predictions. "
            "Expected at least one column besides prediction/confidence/confidence_interval."
        )

    index_col = index_candidates[0]

    df_result = df_dataset.merge(df_predictions, on=index_col, how="inner", suffixes=("", "_pred"))

    if df_expected is not None:
        new_cols = [c for c in df_expected.columns if c == index_col or c not in df_result.columns]
        df_result = df_result.merge(df_expected[new_cols], on=index_col, how="left")

    return df_result
