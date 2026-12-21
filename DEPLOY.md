## 11.1 — Frontend on Azure Static Web Apps

- **Resource:** `bike-frontend` (Free, Region: West Europe)  
- **Branch:** `main`  
- **Artifact:** verified `dist` built by GitHub Actions • **API:** *(empty)*
- **URL:** https://icy-dune-080042c1e.3.azurestaticapps.net  
- **Notes:** SPA fallback via `staticwebapp.config.json` prevents 404 on deep links.
- The workflow runs frontend typecheck, tests, lint, one demo build (`VITE_USE_SAMPLE=1`),
  copies the Static Web Apps config into `dist`, and scans that artifact before upload.
- The upload reuses the checked `dist` without asking Azure to build the app again.
- **Before live release:** the frontend upload does not depend on Backend CI. Add and verify
  the required backend/frontend revision relationship before enabling live routing.

### Historical URLs

- `kind-river-099ad551e.2.azurestaticapps.net` (previous SWA hostname)

## 11.4 — Test Updates via Pull Request

Updates are tested through **pull requests**.  
Each PR triggers GitHub Actions → Azure SWA builds a **temporary preview environment**.  
The preview URL is shown in the PR checks and disappears after the PR is merged.