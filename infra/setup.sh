#!/usr/bin/env bash
# Idempotent GCP setup for the stock forecasting POC. Reads config/base.yaml.
set -euo pipefail
cd "$(dirname "$0")/.."
export CLOUDSDK_PYTHON="${CLOUDSDK_PYTHON:-$(command -v python)}"  # bq wrapper needs a python3.12 on PATH (Windows)

cfg() { python -c "import yaml,sys; print(yaml.safe_load(open('config/base.yaml'))['$1'])"; }
PREFIX=$(cfg service_prefix)
PROJECT=$(cfg project); REGION=$(cfg region); BQ_LOC=$(cfg bq_location)
DATASET=$(cfg dataset); BUCKET=$(cfg bucket); REPO=$(cfg artifact_repo)
SERVICES=(ui orchestrator data-steward forecaster stock-planner transport)
AGENTS=(data-steward forecaster stock-planner transport)

gcloud config set project "$PROJECT" >/dev/null
echo "== APIs (enable only what is missing)"
NEEDED=(run cloudbuild artifactregistry aiplatform bigquery storage iam iamcredentials)
ENABLED=$(gcloud services list --enabled --format="value(config.name)")
for api in "${NEEDED[@]}"; do
  echo "$ENABLED" | grep -qx "$api.googleapis.com" || { echo "enabling $api"; gcloud services enable "$api.googleapis.com" || echo "WARNING: cannot enable $api"; }
done

echo "== Bucket gs://$BUCKET"
gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://$BUCKET" --location="$REGION" --uniform-bucket-level-access

echo "== Dataset $DATASET ($BQ_LOC)"
bq --project_id="$PROJECT" show "$DATASET" >/dev/null 2>&1 || \
  bq --project_id="$PROJECT" --location="$BQ_LOC" mk -d "$DATASET"

echo "== Artifact Registry $REPO"
gcloud artifacts repositories describe "$REPO" --location="$REGION" >/dev/null 2>&1 || \
  gcloud artifacts repositories create "$REPO" --repository-format=docker --location="$REGION"

echo "== Service accounts + roles"
for s in "${SERVICES[@]}"; do
  SA="$PREFIX$s@$PROJECT.iam.gserviceaccount.com"
  gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
    gcloud iam service-accounts create "$PREFIX$s" --display-name="stockpoc $s"
done
FAILED=()
# IAM bindings are non-fatal: the caller may lack setIamPolicy; failures are listed at the end.
try() { "$@" >/dev/null 2>&1 || FAILED+=("$*"); }
bind_project() { try gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$1" --role="$2" --condition=None; }
bind_bucket()  { try gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --member="serviceAccount:$1" --role="$2"; }
for s in orchestrator data-steward forecaster stock-planner transport; do
  SA="$PREFIX$s@$PROJECT.iam.gserviceaccount.com"
  bind_project "$SA" roles/bigquery.jobUser
  bind_project "$SA" roles/bigquery.dataEditor      # TODO narrow to dataset-level once tables exist
  bind_bucket  "$SA" roles/storage.objectAdmin
done
# Vertex AI (Gemini): everything with an LLM
for s in orchestrator data-steward forecaster stock-planner transport; do
  bind_project "$PREFIX$s@$PROJECT.iam.gserviceaccount.com" roles/aiplatform.user
done
# Orchestrator signs download URLs for output/ objects with its own SA
try gcloud iam service-accounts add-iam-policy-binding "${PREFIX}orchestrator@$PROJECT.iam.gserviceaccount.com" \
  --member="serviceAccount:${PREFIX}orchestrator@$PROJECT.iam.gserviceaccount.com" \
  --role=roles/iam.serviceAccountTokenCreator
# UI uploads raw files to the bucket
bind_bucket "${PREFIX}ui@$PROJECT.iam.gserviceaccount.com" roles/storage.objectAdmin
# run.invoker is bound per service at deploy time (infra/deploy.sh): orchestrator -> 4 agents, ui -> orchestrator.
if [ ${#FAILED[@]} -gt 0 ]; then
  echo "WARNING: ${#FAILED[@]} IAM binding(s) failed (need an IAM admin to run them):"; printf '  %s
' "${FAILED[@]}"
fi
echo "Done."
