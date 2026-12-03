#!/usr/bin/env bash
# Tear down the DualPath AWS dev application stack cleanly and verify zero leftovers.
# Usage: AWS_PROFILE=dualpath AWS_REGION=us-east-1 deploy/app/teardown.sh [env-name]
set -euo pipefail

ENV_NAME="${1:-dualpath-dev}"
REGION="${AWS_REGION:-us-east-1}"
PROFILE="${AWS_PROFILE:?Set AWS_PROFILE=dualpath}"
ACCOUNT="$(aws sts get-caller-identity --profile "$PROFILE" --region "$REGION" --query Account --output text)"
PACKET_BUCKET="${ENV_NAME}-packets-${ACCOUNT}-${REGION}"
ARTIFACT_BUCKET="${ENV_NAME}-artifacts-${ACCOUNT}-${REGION}"
ECR_REPO="${ENV_NAME}-worker"

echo "Emptying S3 packet bucket ${PACKET_BUCKET} (if present)..."
aws s3 rm "s3://${PACKET_BUCKET}" --recursive --profile "$PROFILE" --region "$REGION" 2>/dev/null || true

echo "Deleting CloudFormation stack ${ENV_NAME}..."
aws cloudformation delete-stack --stack-name "$ENV_NAME" --profile "$PROFILE" --region "$REGION"
aws cloudformation wait stack-delete-complete --stack-name "$ENV_NAME" --profile "$PROFILE" --region "$REGION"

echo "Cleaning artifact bucket ${ARTIFACT_BUCKET} and ECR repo ${ECR_REPO}..."
aws s3 rm "s3://${ARTIFACT_BUCKET}" --recursive --profile "$PROFILE" --region "$REGION" 2>/dev/null || true
aws s3api delete-bucket --bucket "$ARTIFACT_BUCKET" --profile "$PROFILE" --region "$REGION" 2>/dev/null || true
aws ecr delete-repository --repository-name "$ECR_REPO" --force --profile "$PROFILE" --region "$REGION" 2>/dev/null || true

# The spend ledger table is retained on stack deletion so cloud spend history survives redeploys.
# Delete it only when the whole environment is retired: KEEP_LEDGER=0 deploy/app/teardown.sh
if [[ "${KEEP_LEDGER:-1}" == "0" ]]; then
  aws dynamodb delete-table --table-name "${ENV_NAME}-spend" --profile "$PROFILE" --region "$REGION" >/dev/null 2>&1 || true
fi

echo "Verifying leftovers (each line should be empty or None):"
aws lambda list-functions --profile "$PROFILE" --region "$REGION" --query "Functions[?starts_with(FunctionName, '${ENV_NAME}')].FunctionName" --output text
aws dynamodb list-tables --profile "$PROFILE" --region "$REGION" --query "TableNames[?starts_with(@, '${ENV_NAME}')]" --output text
aws sqs list-queues --queue-name-prefix "$ENV_NAME" --profile "$PROFILE" --region "$REGION" --query QueueUrls --output text
aws s3api list-buckets --profile "$PROFILE" --region "$REGION" --query "Buckets[?starts_with(Name, '${ENV_NAME}')].Name" --output text
aws cognito-idp list-user-pools --max-results 60 --profile "$PROFILE" --region "$REGION" --query "UserPools[?starts_with(Name, '${ENV_NAME}')].Id" --output text
aws logs describe-log-groups --log-group-name-prefix "/aws/lambda/${ENV_NAME}" --profile "$PROFILE" --region "$REGION" --query "logGroups[].logGroupName" --output text

echo "Cleanup complete. Remaining non-deleted stacks:"
aws cloudformation list-stacks --profile "$PROFILE" --region "$REGION" \
  --query "StackSummaries[?StackStatus!='DELETE_COMPLETE'].[StackName,StackStatus]" --output table
