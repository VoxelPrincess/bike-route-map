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
- On 2026-12-23, the `main` push of `3611d3a` ran that gate on the success path:
  `backend_checks` passed and the demo artifact was uploaded. The published site
  stayed in sample mode.

### #42 remaining before live routing

The published map stays in sample mode until these steps are done. CORS for
`https://icy-dune-080042c1e.3.azurestaticapps.net` is already on `main` in
`3611d3a`. The newest image tag is still `backend-image-d7328a9`, which predates
that commit.

1. Publish a backend image from `3611d3a` or a later `main` commit, deploy that
   revision, and confirm HTTPS, the revision SHA, traffic, and `ENABLE_ROUTE_API`.
2. From the published origin, confirm the browser may send `X-Route-Client` and
   read `Retry-After`. This check does not require a live ORS route. The map can
   stay in sample mode.
3. Before switching the published build to live mode, run the isolated gate
   failure test above. A red Backend CI run must skip the upload; after the
   failing check is restored, the test upload must succeed. Do not run this test
   against the production Static Web App.
4. Change the release build from `VITE_USE_SAMPLE=1` to a live build with
   `VITE_API_BASE` and `VITE_USE_SAMPLE=0`. Keep PR previews from calling the
   production API: preview origins are not allowed by backend CORS, and the
   current workflow uses one build for both previews and production.
5. Verify one agreed live route on the published map, then verify a return to
   sample mode.
6. Update the README and these notes with the verified live behavior, deployed
   versions, and the sample-mode rollback procedure.

### Historical URLs

- `kind-river-099ad551e.2.azurestaticapps.net` (previous SWA hostname)

## 11.4 — Test Updates via Pull Request

Updates are tested through **pull requests**.  
Each PR triggers GitHub Actions → Azure SWA builds a **temporary preview environment**.  
The preview URL is shown in the PR checks and disappears after the PR is merged.