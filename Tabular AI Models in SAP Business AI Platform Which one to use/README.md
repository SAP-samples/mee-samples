# Which Tabular AI Model Should You Use? — Reproducible Benchmark

A small, self-contained Python pipeline that puts SAP's tabular-prediction models
side by side on the **same dataset** — accuracy, consistency, speed, and the data
you send (the cost input) — and reproduces the charts from the companion blog post.

It compares six model variants:

| Variant | Tag | What it is | Runs on |
|---|---|---|---|
| `sap-rpt-1.6` (base) | `rpt-1.6` | RPT foundation model, in-context learning | SAP AI Core |
| `sap-rpt-1.6-large` | `rpt-1.6-large` | RPT foundation model, larger tables | SAP AI Core |
| `sap-rpt-1.6-large` (deep context) | `rpt-1.6-large-deep` | same model, *deep context* mode | SAP AI Core |
| `sap-tabpfn-3.5-plus` | `tabpfn-3.5-plus` | TabPFN foundation model | SAP AI Core |
| APL XGBoost | `apl_xgb` | HANA Automated Predictive Library | SAP HANA Cloud |
| PAL HGBT | `pal_hgbt` | HANA Predictive Analysis Library | SAP HANA Cloud |

The foundation models (RPT, TabPFN) need **no training** — you send your rows and get
predictions from a service call. APL and PAL run **inside SAP HANA Cloud**, where the
data lives. The whole point of this repo: **point it at your own CSV and get the same
charts for your data.**

> Scope: classification (binary and multiclass) and regression. Time-series
> forecasting is out of scope.

---

## Repository layout

```
public/
├── README.md
├── requirements.txt
├── .env.example                  # connectivity template — copy to .env
├── 1_prepare_data.ipynb          # source dataset → train/test/pred splits
├── 2_run_models.ipynb            # run the six variants over every split
├── 3_evaluate_and_chart.ipynb    # compute KPIs and draw the blog's charts
├── code/                         # supporting libraries (imported by the notebooks)
│   ├── cross_model.py                # connectivity + shared encoding helpers
│   ├── wf_tab_ai_dataprep.py         # splitting / stratification / subsampling
│   ├── wf_tab_ai_run_models.py       # orchestration across models and splits
│   ├── wf_tab_ai_evaluate_models.py  # KPI computation and aggregation
│   ├── wf_tab_ai_benchmark_models.py # tables and charts
│   ├── rpt.py / tabpfn.py            # SAP AI Core foundation-model clients
│   ├── pal_hgbt.py / apl_xgb.py      # SAP HANA Cloud model clients
│   └── tab-ai-model-limits.json      # per-model capacity limits
└── <dataset>/                    # one folder per dataset (the four used in the blog)
    ├── dataset/                      # source data + the two metadata files (committed)
    ├── test-data/                    # splits written by notebook 1   (created at run time)
    ├── test-predictions/             # predictions + run metadata (nb 2, created at run time)
    ├── test-kpis/                    # KPI JSONs           (notebook 3, created at run time)
    └── test-models/                  # saved PAL/APL models (nb 2, created at run time)
```

The three dataset folders are `bank-marketing` (binary, ~41K rows), `drug-enforcement`
(multiclass, ~4.5K rows, free text), and `used-car-prices` (regression, ~186K rows).
Only each folder's `dataset/` subfolder is committed; the `test-*` subfolders are
created and updated when you run the notebooks.

---

## Prerequisites

- Python 3.10+
- A reachable **SAP HANA Cloud** instance (for APL/PAL), and/or
- **SAP AI Core** (service plan *extended*) with the RPT / TabPFN models deployed.

You can run **only the models you have access to** — e.g. just the foundation models,
or just the HANA models. The others simply raise on their cell, which you skip.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

---

## Connectivity

No credentials live in the repo. Copy the template and fill in your own values:

```bash
cp .env.example .env
```

`.env` is read automatically at runtime (it is git-ignored). Settings:

| Group | Variables | Used by |
|---|---|---|
| HANA Cloud | `HANA_HOST`, `HANA_PORT`, `HANA_USER`, `HANA_PASSWORD` | APL, PAL |
| AI Core auth | `AICORE_BASE_URL`, `AICORE_AUTH_URL`, `AICORE_CLIENT_ID`, `AICORE_CLIENT_SECRET`, `AICORE_RESOURCE_GROUP` | RPT, TabPFN |
| AI Core deployments | `AICORE_DEPLOYMENT_SAP_RPT_1_6`, `AICORE_DEPLOYMENT_SAP_RPT_1_6_LARGE`, `AICORE_DEPLOYMENT_SAP_TABPFN_3_5_PLUS` | RPT, TabPFN |

Each `AICORE_DEPLOYMENT_*` is the deployment ID of that model in your AI Core tenant;
a foundation model is only callable once its ID is set. To add another deployed
model, add a line to `_AI_CORE_DEPLOYMENT_ENV` in
[`code/cross_model.py`](code/cross_model.py) and the matching variable to `.env`.

---

## How to run

Open the three notebooks in order. Each has a single `DATASET_FOLDER` at the top.

1. **`1_prepare_data.ipynb`** — reads the source dataset and writes the splits to
   `<dataset>/test-data/`: four context sizes (25 / 50 / 75 / 100 %) × 10 random
   90/10 splits each, all stratified and seeded.
2. **`2_run_models.ipynb`** — runs the six variants over every feasible split and
   writes predictions + timing to `<dataset>/test-predictions/` (and saved PAL/APL
   models to `<dataset>/test-models/`). Resumable and idempotent (existing
   predictions are skipped). Includes the reshuffle test.
3. **`3_evaluate_and_chart.ipynb`** — computes KPIs into `<dataset>/test-kpis/` and
   draws the six comparisons: accuracy, learning curves, split stability, reshuffle
   effect, timing, and the cells sent (the cost input).

> **Cost / time note.** A full run is 6 variants × up to 4 sizes × 10 splits (+ the
> reshuffle), and the foundation-model calls consume AI Core Capacity Units. Larger
> datasets cost more — the default Bank Marketing is ~41K rows and Used Car Prices
> ~186K — so start small: run a subset of models or fewer context sizes first.

### Bring your own dataset

Create `<your-dataset>/dataset/` with three files, then set `DATASET_FOLDER` in all
three notebooks:

- **`<name>-metadata.json`** — describes the file and its columns:
  ```json
  {
    "file": "your-data.csv",
    "columns": [
      {"name": "id",      "datatype": "int",    "kind": "id"},
      {"name": "price",   "datatype": "float",  "kind": "number"},
      {"name": "brand",   "datatype": "string", "kind": "category"},
      {"name": "comment", "datatype": "string", "kind": "text"}
    ]
  }
  ```
  `kind` drives how each model sees a column: `category` → label-encoded (PAL/APL)
  and flagged categorical (foundation models); `text` → raw text to RPT/TabPFN,
  dropped for the tree models; `id` → row identifier, never a feature.
- **`<name>-metadata-ml.json`** — the task spec:
  ```json
  {
    "task-type": "regression",
    "target-column": "price",
    "index-columns": ["id"],
    "feature-columns": ["brand", "comment", ...],
    "modeling-notes": "Free-text guidance shown in notebook 1."
  }
  ```
- the source file named by `"file"` (CSV or Parquet; CSV dialect is auto-detected).

The source CSV/Parquet can be comma- or semicolon-delimited — the loader sniffs it.

---

## Model configuration

How each model was configured for the benchmark. The foundation models are called
as a service with the JSON payloads below (schema built from your dataset); the HANA
models are configured through the `hana-ml` Python client.

### RPT (`sap-rpt-1.6`, `sap-rpt-1.6-large`, deep context)

Called via SAP AI Core. The request is the dataset schema plus the rows (context rows
carry the true target; query rows carry the placeholder `"?"`). Query rows are batched
at `max_query_rows` and the full context is re-sent per batch.

```jsonc
{
  "prediction_config": {
    "target_columns": [
      {"name": "<target>", "prediction_placeholder": "?", "task_type": "regression"}
    ],
    "context_mode": "deep"          // ONLY for the deep-context variant; omitted otherwise
  },
  "data_schema": {                   // one entry per feature + the target
    "<feature>": {"dtype": "numeric"},
    "<category>": {"dtype": "string"}
  },
  "parse_data_types": "false"
}
```

- `context_mode` is honoured only by `sap-rpt-1.6-large`: `"default"` (omitted) vs
  `"deep"` (reasons over more context; higher accuracy on large tables, higher
  latency and cost).
- base vs large is the same model — large just accepts bigger tables.

### TabPFN (`sap-tabpfn-3.5-plus`)

Called via SAP AI Core. The request is a small `task_config` plus the
`X_train` / `y_train` / `X_test` matrices (built from the splits). Categorical columns
are integer-encoded and flagged (the fast path); free-text columns are sent as raw
strings. `X_test` is batched to fit the model's total-cell limit, re-sending the
training rows each call.

```jsonc
{
  "task_config": {
    "task": "classification",                 // or "regression"
    "tabpfn_config": {
      "n_estimators": 8,
      "categorical_features_indices": [ ... ]  // positions of the categorical features
    },
    "predict_params": {"output_type": "probas"}
    // regression: {"output_type": "quantiles", "quantiles": [0.1, 0.5, 0.9]}
  }
}
```

### APL XGBoost (`apl_xgb`)

SAP HANA Automated Predictive Library, via `hana-ml`. Fully automated — no grid
search; APL does its own feature selection and tuning.

| Setting | Value |
|---|---|
| Estimator (binary) | `GradientBoostingBinaryClassifier` |
| Estimator (multiclass) | `GradientBoostingClassifier` |
| Estimator (regression) | `GradientBoostingRegressor` |
| `variable_auto_selection` | `True` |
| `eval_metric` (regression) | `RMSE` |

Categorical features are label-encoded before upload; the index column is excluded.

### PAL HGBT (`pal_hgbt`)

SAP HANA Predictive Analysis Library, Hybrid Gradient Boosting Tree, via `hana-ml`.
Lightly tuned with a small `GridSearchCV` (PAL ships 100+ algorithms — this is one,
with minimal tuning).

| Setting | Value |
|---|---|
| Estimator | `UnifiedClassification` / `UnifiedRegression`, `func="HybridGradientBoostingTree"` |
| Regression objective | `obj_func="quantile"` (enables prediction intervals) |
| Grid: `learning_rate` | `[0.05, 0.1, 0.2]` |
| Grid: `n_estimators` | `[50, 100, 200]` |
| Grid: `max_depth` | `[4, 6]` |
| Cross-validation | 3-fold, `random_state=42` |
| Scoring | `error_rate` (classification) · `rmse` (regression) |

### Capacity limits

Checked before each run (see [`code/tab-ai-model-limits.json`](code/tab-ai-model-limits.json));
a split that exceeds a model's limit is skipped.

| Model | Max context / training rows | Max query/batch | Max columns | Max classes |
|---|--:|--:|--:|--:|
| `sap-rpt-1.6` | 2,048 | 512 | 250 | 256 |
| `sap-rpt-1.6-large` | 65,536 | 512 | 256 | 5,000 |
| `sap-tabpfn-3.5-plus` | 1,000,000 | table ≤ 2×10⁸ cells | 2,000 | 160 |
| `apl_xgb` | 2,000,000 | — | 1,000 | 1,000 |
| `pal_hgbt` | 2,000,000 | — | 1,000 | 1,000 |

---

## Scoring

- **Classification:** macro precision / recall / F1 for both binary and multiclass
  (every class weighted equally — imbalance-aware), plus accuracy, balanced accuracy
  and MCC. Macro-F1 is the headline.
- **Regression:** R² (headline), RMSE, MAE, MAPE, median AE, and prediction-interval
  coverage where the model provides intervals.

Each model is shown at the context size that gave it its best headline metric.

---

## Datasets

| Folder | Task | Size | Source |
|---|---|---|---|
| `bank-marketing` | Classification (binary) | ~41K rows, 20 features | [UCI Bank Marketing](https://archive.ics.uci.edu/dataset/222/bank+marketing) |
| `drug-enforcement` | Classification (multiclass) | ~4.5K rows, free text | [HF STRABLE / openFDA](https://huggingface.co/datasets/inria-soda/STRABLE-benchmark) |
| `used-car-prices` | Regression | ~186K rows | [Kaggle eBay Kleinanzeigen](https://www.kaggle.com/datasets/sijovm/used-cars-data-from-ebay-kleinanzeigen) |

Each folder's `dataset/` subfolder holds the two metadata files and the single source
file the pipeline reads; the splits, predictions, KPIs and models are regenerated into
that dataset's `test-*` subfolders.

---

## Documentation

- [SAP AI Core — RPT-1.6](https://help.sap.com/docs/sap-ai-core/generative-ai/sap-rpt-1-6)
- [SAP HANA Automated Predictive Library (APL)](https://help.sap.com/docs/apl)
- [SAP HANA Predictive Analysis Library (PAL)](https://help.sap.com/docs/hana-cloud-database/sap-hana-cloud-sap-hana-database-predictive-analysis-library/sap-hana-cloud-sap-hana-database-predictive-analysis-library-pal)
- [Python Machine Learning Client for SAP HANA (`hana-ml`)](https://help.sap.com/doc/cd94b08fe2e041c2ba778374572ddba9/latest/en-US/index.html)
- [SAP AI Core Cost Calculator](https://ai-core-calculator.cfapps.eu10.hana.ondemand.com/)
