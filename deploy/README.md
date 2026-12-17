# Deploying the demo to Cloud Run

Two Cloud Run services in one Google Cloud project, created with Terraform:

| Service | Command | What it serves |
| --- | --- | --- |
| `rebote-store` | `ucp-store` | The demo store: MCP at `/ucp/mcp`, business profile at `/.well-known/ucp` |
| `rebote-web` | `ucp-web` | The public chat page and the agent, which calls Gemini on Vertex AI |

Both scale to zero and run on at most one instance. The demo data lives in memory, so it resets
whenever the store restarts.

## Cost

Meant to run on the [Google Cloud free trial](https://cloud.google.com/free) (300 USD of credit
for 91 days, no automatic charges):

- **Cloud Run, Artifact Registry and Cloud Build** stay within their free tiers at demo traffic.
- **Gemini on Vertex AI** is paid from the credit. The chat page caps messages per day
  (`messages_per_day`, 300 by default) and per visitor per minute, and the agent caps turns and
  model calls per conversation, so a public link cannot run up the bill. At the measured
  cost per conversation (see [the evals](../README.md#evals)), the cap keeps it to cents a day.
- **Budget alert (optional):** set `billing_account` to get emails at 50 %, 90 % and 100 % of
  `budget_amount`. Budgets only notify; the caps are what bound the spend.

The Gemini API free tier (AI Studio keys) may not be used for an app offered to other people, so
the deployed agent uses Vertex AI with a service account instead of an API key.

## Steps

You need the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) and
[Terraform](https://developer.hashicorp.com/terraform/install) ≥ 1.9.

1. Create a project on a personal account with the free trial, and sign in:

   ```bash
   gcloud auth login
   gcloud auth application-default login
   gcloud config set project YOUR_PROJECT_ID
   ```

2. Configure Terraform:

   ```bash
   cd deploy/terraform
   cp terraform.tfvars.example terraform.tfvars   # set project_id
   terraform init
   ```

3. Check that the agent's model is offered on Vertex AI in Model Garden, and set `gemini_model`
   if you want another one.

4. Create the APIs and the image repository first, then build and push the image with Cloud Build
   (no Docker needed locally):

   ```bash
   terraform apply -target=google_project_service.apis -target=google_artifact_registry_repository.images
   gcloud builds submit ../.. --tag "$(terraform output -raw image)"
   ```

   If `terraform output` is not available yet, the tag is
   `REGION-docker.pkg.dev/PROJECT_ID/rebote/app:v1`.

5. Create everything else:

   ```bash
   terraform apply
   terraform output chat_url
   ```

6. To ship a new version, build with a new tag and apply with it:

   ```bash
   gcloud builds submit ../.. --tag REGION-docker.pkg.dev/PROJECT_ID/rebote/app:v2
   terraform apply -var image_tag=v2
   ```

## Turning it off

`terraform destroy` removes both services, the service accounts and the image repository. To stop
paying for anything at all, shut down the project.

## Trying it locally with Docker

```bash
docker build -t rebote .
docker run --rm -p 8080:8080 rebote ucp-store
docker run --rm -p 8000:8080 --env-file .env -e STORE_MCP_URL=http://host.docker.internal:8080/ucp/mcp rebote
```

Then open http://localhost:8000.
