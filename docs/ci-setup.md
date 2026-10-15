# Running crashops in GitHub Actions

Two workflows live in this repository and nothing is added to any app repository:

| workflow | when | what |
|---|---|---|
| `triage.yml` | daily 06:00 UTC, or by hand | reads Crashlytics, files/comments GitHub issues in each app repo |
| `fix.yml` | hourly at :17, or by hand | for open issues labelled `crashops:fix` with no linked PR: runs the agent with edits, the size gate and `verify`, opens a PR that says `Fixes #<n>` or comments why not, then swaps the label to `crashops:fix-attempted` |

Projects come from the committed `crashops.toml`. Each `repo = "owner/name"` is cloned
shallow at `base_branch` for the run; the token is read through `gh`, never written into a URL.

**Safe by default.** Scheduled runs are dry runs until the repository variable
`CRASHOPS_LIVE` is `true`. A manual run defaults to dry run too (`dry_run` input).
A dry run prints every issue, comment, label and PR it would create into the job
summary and writes nothing.

Add every value below in the GitHub UI: **Settings → Secrets and variables → Actions**.
Never paste a token into chat, an issue or a file.

## What to add

| name | kind | needed |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | secret | always |
| `CRASHOPS_GH_TOKEN` | secret | always |
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | variable | Google route A (recommended) |
| `GCP_SERVICE_ACCOUNT` | variable | Google route A |
| `GCP_SA_KEY` | secret | Google route B, only if route A is not set up |
| `CRASHOPS_LIVE` | variable | set to `true` when the dry runs look right |

## 1. Claude

On your Mac, signed in to the Claude subscription that should pay for CI:

```bash
claude setup-token
```

Copy the printed token into the secret `CLAUDE_CODE_OAUTH_TOKEN`. Do not add
`ANTHROPIC_API_KEY`; with it present, `claude -p` would bill the API instead.

## 2. GitHub token for the app repositories

The workflow's own `GITHUB_TOKEN` only reaches this repository, so a second token
is needed for the app repos.

Fine-grained personal access token (github.com → Settings → Developer settings →
Fine-grained tokens → Generate):

- **Resource owner:** `AppNation` (an org owner may need to approve the request).
- **Repository access:** only the app repositories in `crashops.toml`
  (today: `AppNation/reverse_image_search`).
- **Repository permissions:** Contents: Read and write · Issues: Read and write ·
  Pull requests: Read and write · Metadata: Read-only (automatic).
- **Expiration:** the longest your org allows; put a reminder in the calendar.

Save it as the secret `CRASHOPS_GH_TOKEN`. A GitHub App installation token with
the same permissions works too; mint it in a step and export it as `GH_TOKEN`.

## 3. Google (Crashlytics)

The examples use the Firebase project of `reverse-image-search`. Repeat the
`add-iam-policy-binding` line for every other Firebase project in `crashops.toml`.

```bash
PROJECT_ID=reverse-image-search-65343b
SA=crashops-ci@$PROJECT_ID.iam.gserviceaccount.com

gcloud services enable firebasecrashlytics.googleapis.com \
  iamcredentials.googleapis.com sts.googleapis.com --project "$PROJECT_ID"

gcloud iam service-accounts create crashops-ci \
  --project "$PROJECT_ID" --display-name "crashops CI"

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member "serviceAccount:$SA" --role roles/firebasecrashlytics.admin
```

`firebasecrashlytics.admin` (not viewer) is needed because crashops writes a
Crashlytics note when it files an issue.

### Route A — workload identity federation (no key to leak)

```bash
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format 'value(projectNumber)')

gcloud iam workload-identity-pools create github \
  --project "$PROJECT_ID" --location global --display-name "GitHub Actions"

gcloud iam workload-identity-pools providers create-oidc crashops \
  --project "$PROJECT_ID" --location global --workload-identity-pool github \
  --issuer-uri https://token.actions.githubusercontent.com \
  --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository" \
  --attribute-condition "assertion.repository == 'batuhankirli-appnation/crashops'"

gcloud iam service-accounts add-iam-policy-binding "$SA" \
  --project "$PROJECT_ID" --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/github/attribute.repository/batuhankirli-appnation/crashops"

echo "projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/github/providers/crashops"
```

Variables: `GCP_WORKLOAD_IDENTITY_PROVIDER` = the echoed path, `GCP_SERVICE_ACCOUNT` = `$SA`.

### Route B — a service account key

Only if route A is not possible:

```bash
gcloud iam service-accounts keys create key.json --iam-account "$SA"
```

Paste the whole JSON into the secret `GCP_SA_KEY`, then delete `key.json`.
Route A wins whenever `GCP_WORKLOAD_IDENTITY_PROVIDER` is set.

## 4. First runs

1. **Actions → triage → Run workflow**, `dry_run` ticked. Read the job summary:
   it lists every issue that would be filed, with full bodies.
2. Same for **fix** once an issue carries `crashops:fix` (it prints the would-be
   PR or the rejection).
3. When both look right, add the variable `CRASHOPS_LIVE` = `true`. From then on
   the schedules write for real.

## Troubleshooting

- **`firebase auth` fails in doctor:** the Google auth step did not run; check the
  variables or the `GCP_SA_KEY` secret.
- **`cannot read branch … of AppNation/…`:** `CRASHOPS_GH_TOKEN` lacks access to
  that repository, or the org has not approved the token.
- **Crashlytics calls return permission errors:** confirm the API is enabled and the
  role is bound in *that* Firebase project.
