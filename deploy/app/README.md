# DualPath AWS Application Deployment (`deploy/app/`)

Prepared, linted, and tested offline — **not deployed yet** (requires explicit human approval for resource creation,
packaged API zip + ECR worker container image, and Hub data-handling confirmation before real student packets).

## Architecture (zero provisioned capacity, easy teardown)
- **Authentication:** Amazon Cognito User Pool (admin-provisioned counselor accounts, email login, PKCE SPA client)
  + API Gateway HTTP API v2 `DefaultAuthorizer: CognitoJwt`. No unauthenticated routes; `X-Actor` is never used.
- **Storage:** Private S3 bucket (`AES256`, all four `PublicAccessBlock` flags `true`, 30-day dev lifecycle) +
  on-demand (`PAY_PER_REQUEST`) DynamoDB table for case snapshots and audit history.
- **Compute:** Lightweight Python 3.12 API Lambda (`dualpath.lambda_handler.api_handler`) + SQS queue + container-image
  Worker Lambda (`dualpath.lambda_handler.worker_handler`) scoped to approved Bedrock Nova Lite and Textract calls.

## Prerequisites before deploying
1. Build and push the worker container image (PyMuPDF + Pillow + Tesseract) to an approved ECR repository.
2. Package the lightweight API zip to an approved S3 deployment prefix.
3. Obtain explicit approval to deploy `deploy/app/template.yaml` and confirm Hub data-handling policy before uploading
   any non-synthetic student packet.
4. Teardown: empty `PacketBucket`, then `aws cloudformation delete-stack --stack-name <name>` and verify zero leftovers.
