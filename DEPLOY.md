## 11.1 — Frontend on Azure Static Web Apps

- **Resource:** `bike-frontend` (Free, Region: West Europe)  
- **Branch:** `main`  
- **Artifact:** verified `dist` built by GitHub Actions • **API:** *(empty)*
- **URL:** https://icy-dune-080042c1e.3.azurestaticapps.net  
- **Notes:** SPA fallback via `staticwebapp.config.json` prevents 404 on deep links.
- The workflow runs frontend typecheck, tests, lint, one demo build (`VITE_USE_SAMPLE=1`),
  copies the Static Web Apps config into `dist`, and scans that artifact before upload.
- The upload reuses the checked `dist` without asking Azure to build the app again.
- On a push to `main`, the Azure workflow calls Backend CI for that same commit;
  frontend build and production upload proceed only if the called workflow succeeds.
  Backend CI checks its checkout against `GITHUB_SHA` and includes its existing
  typecheck, tests, image build, and container checks. PR previews do not wait for it.
- **Pending GitHub Actions verification:** in an isolated test repository or branch with
  equivalent `main` triggers and a non-production Azure target, deliberately fail a
  backend check and confirm the production upload job is skipped; then restore the
  check and verify a successful run. Do not use the real production environment.
- Before enabling live routing, verify this gate and the backend/frontend revision
  relationship in GitHub Actions.

### Historical URLs

- `kind-river-099ad551e.2.azurestaticapps.net` (previous SWA hostname)

## 11.4 — Test Updates via Pull Request

Updates are tested through **pull requests**.  
Each PR triggers GitHub Actions → Azure SWA builds a **temporary preview environment**.  
The preview URL is shown in the PR checks and disappears after the PR is merged.