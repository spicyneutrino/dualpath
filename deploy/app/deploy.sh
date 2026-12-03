#!/usr/bin/env bash
# Deploy the DualPath synthetic AWS dev application stack (Cognito Managed Login + HTTP API + API/Worker Lambdas + DynamoDB + S3 + SQS).
# Usage: AWS_PROFILE=dualpath AWS_REGION=us-east-1 deploy/app/deploy.sh [env-name]
# Set DUALPATH_WEB_FRONTEND=workspace to build and serve the counselor workspace.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_NAME="${1:-dualpath-dev}"
REGION="${AWS_REGION:-us-east-1}"
PROFILE="${AWS_PROFILE:?Set AWS_PROFILE=dualpath}"
# Cloud share of the project $10 cap: 10 minus local ledger spend (`dualpath spend`) minus any earlier cloud spend.
CLOUD_BUDGET_USD="${CLOUD_BUDGET_USD:?Set CLOUD_BUDGET_USD to the remaining project allocation}"
WEB_FRONTEND="${DUALPATH_WEB_FRONTEND:-legacy}"
case "$WEB_FRONTEND" in
  legacy|workspace) ;;
  *) echo "DUALPATH_WEB_FRONTEND must be legacy or workspace." >&2; exit 2 ;;
esac

ACCOUNT="$(aws sts get-caller-identity --profile "$PROFILE" --region "$REGION" --query Account --output text)"
ARTIFACT_BUCKET="${ENV_NAME}-artifacts-${ACCOUNT}-${REGION}"
ECR_REPO="${ENV_NAME}-worker"
IMAGE_TAG="latest"
IMAGE_URI="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com/${ECR_REPO}:${IMAGE_TAG}"
API_ZIP="${ROOT}/.cache/deploy/api.zip"
APPROVAL_DIR="${ROOT}/deploy/app/.staged-approvals"

echo "== 1/6 Stage ONLY approved synthetic pilot cloud-approval manifests =="
rm -rf "$APPROVAL_DIR" && mkdir -p "$APPROVAL_DIR"
uv run python - "$ROOT" "$APPROVAL_DIR/approved.json" <<'PY'
import json, sys
from pathlib import Path
root, out = Path(sys.argv[1]), Path(sys.argv[2])
shas, svcs = set(), set()
for candidate in [
    *sorted((root / "docs" / "pilot" / "rendered").glob("*/cloud-approved.json")),
    *sorted((root / "data" / "synthetic" / "v1" / "variants").glob("*/pages/cloud-approved.json")),
    *sorted((root / "data" / "synthetic" / "pilot1" / "variants").glob("*/pages/cloud-approved.json")),
]:
    if not candidate.is_file():
        continue
    data = json.loads(candidate.read_text())
    # Only include bedrock-approved synthetic pilot pages (never data/original/ or data/cloud/).
    if "bedrock" in data.get("services", []):
        shas.update(data.get("page_sha256", []))
        svcs.add("bedrock")
Path(out).write_text(json.dumps({
    "services": sorted(svcs),
    "page_sha256": sorted(shas),
    "note": "Staged approved synthetic pilot1 pages for Bedrock Nova Lite dev deployment only.",
}, indent=2) + "\n")
print(f"Staged {len(shas)} approved synthetic page hashes for {sorted(svcs)}")
PY

echo "== 2/6 Build lightweight API Lambda ZIP =="
API_ZIP_ARGS=("$API_ZIP")
if [[ "$WEB_FRONTEND" == workspace ]]; then
  API_ZIP_ARGS+=(--workspace)
fi
uv run python "$ROOT/deploy/app/build_api_zip.py" "${API_ZIP_ARGS[@]}"
ZIP_SHA="$(sha256sum "$API_ZIP" | awk '{print $1}')"
API_S3_KEY="api-${ZIP_SHA:0:12}.zip"

echo "== 3/6 Ensure private artifact S3 bucket & ECR repository =="
if ! aws s3api head-bucket --bucket "$ARTIFACT_BUCKET" --profile "$PROFILE" --region "$REGION" 2>/dev/null; then
  aws s3api create-bucket --bucket "$ARTIFACT_BUCKET" --profile "$PROFILE" --region "$REGION" >/dev/null
  aws s3api put-public-access-block --bucket "$ARTIFACT_BUCKET" --profile "$PROFILE" --region "$REGION" \
    --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  aws s3api put-bucket-encryption --bucket "$ARTIFACT_BUCKET" --profile "$PROFILE" --region "$REGION" \
    --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
fi
aws s3 cp "$API_ZIP" "s3://${ARTIFACT_BUCKET}/${API_S3_KEY}" --sse AES256 --profile "$PROFILE" --region "$REGION" >/dev/null

aws ecr describe-repositories --repository-names "$ECR_REPO" --profile "$PROFILE" --region "$REGION" >/dev/null 2>&1 || \
  aws ecr create-repository --repository-name "$ECR_REPO" --image-scanning-configuration scanOnPush=true \
    --encryption-configuration encryptionType=AES256 --profile "$PROFILE" --region "$REGION" >/dev/null

echo "== 4/6 Build & push Worker Lambda container image =="
aws ecr get-login-password --profile "$PROFILE" --region "$REGION" | \
  docker login --username AWS --password-stdin "${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com"
docker build --platform linux/amd64 --provenance=false --sbom=false \
  --build-arg GIT_COMMIT="$(git -C "$ROOT" rev-parse HEAD)" \
  -f "$ROOT/deploy/app/Dockerfile.worker" -t "$IMAGE_URI" "$ROOT"
docker push "$IMAGE_URI"
IMAGE_DIGEST="$(aws ecr describe-images --repository-name "$ECR_REPO" --image-ids imageTag="$IMAGE_TAG" \
  --profile "$PROFILE" --region "$REGION" --query 'imageDetails[0].imageDigest' --output text)"
PINNED_IMAGE="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com/${ECR_REPO}@${IMAGE_DIGEST}"

echo "== 5/6 Deploy CloudFormation stack ${ENV_NAME} =="
uvx cfn-lint "$ROOT/deploy/app/template.yaml"
aws cloudformation deploy \
  --profile "$PROFILE" --region "$REGION" \
  --template-file "$ROOT/deploy/app/template.yaml" \
  --stack-name "$ENV_NAME" \
  --capabilities CAPABILITY_NAMED_IAM CAPABILITY_AUTO_EXPAND \
  --no-fail-on-empty-changeset \
  --tags project=dualpath environment="$ENV_NAME" \
  --parameter-overrides \
    "EnvironmentName=${ENV_NAME}" \
    "ApiCodeBucket=${ARTIFACT_BUCKET}" \
    "ApiCodeKey=${API_S3_KEY}" \
    "WorkerImageUri=${PINNED_IMAGE}" \
    "CloudBudgetUsd=${CLOUD_BUDGET_USD}" \
    "DefaultExtractor=${DUALPATH_EXTRACTOR:-sonnet-4.6-tiled}" \
    "CoursesSchoolMap=${DUALPATH_COURSES_SCHOOLS:-}" \
    "WebFrontend=${WEB_FRONTEND}"

HTTP_URL="$(aws cloudformation describe-stacks --stack-name "$ENV_NAME" --profile "$PROFILE" --region "$REGION" \
  --query "Stacks[0].Outputs[?OutputKey=='HttpApiUrl'].OutputValue" --output text)"

echo "== 6/6 Bind Cognito Callback/Logout URLs to ${HTTP_URL}/ =="
aws cloudformation deploy \
  --profile "$PROFILE" --region "$REGION" \
  --template-file "$ROOT/deploy/app/template.yaml" \
  --stack-name "$ENV_NAME" \
  --capabilities CAPABILITY_NAMED_IAM CAPABILITY_AUTO_EXPAND \
  --no-fail-on-empty-changeset \
  --tags project=dualpath environment="$ENV_NAME" \
  --parameter-overrides \
    "EnvironmentName=${ENV_NAME}" \
    "ApiCodeBucket=${ARTIFACT_BUCKET}" \
    "ApiCodeKey=${API_S3_KEY}" \
    "WorkerImageUri=${PINNED_IMAGE}" \
    "CloudBudgetUsd=${CLOUD_BUDGET_USD}" \
    "DefaultExtractor=${DUALPATH_EXTRACTOR:-sonnet-4.6-tiled}" \
    "CoursesSchoolMap=${DUALPATH_COURSES_SCHOOLS:-}" \
    "WebFrontend=${WEB_FRONTEND}" \
    "CallbackUrl=${HTTP_URL}/" \
    "LogoutUrl=${HTTP_URL}/"

rm -rf "$APPROVAL_DIR"
echo "== Deployment outputs =="
aws cloudformation describe-stacks --stack-name "$ENV_NAME" --profile "$PROFILE" --region "$REGION" \
  --query 'Stacks[0].Outputs' --output table
