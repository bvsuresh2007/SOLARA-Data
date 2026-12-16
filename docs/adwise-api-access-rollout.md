# Securing the dashboard API + giving AdWise read access

**Goal:** stop the backend answering anyone on the internet, and give AdWise its
own key — without any downtime for the dashboard.

Today the backend (`solara-backend`) answers `/api/*` with **no authentication**.
The dashboard works because the browser calls the backend directly and is let
through by a trusted `Origin` header — which a non-browser client can spoof, so
it protects nothing (reads **and** the write endpoints are open).

This change closes that in three decoupled layers:

| Layer | What it does |
|---|---|
| **Backend key** (`app/auth.py`) | `/api/*` accepts a key via `X-API-Key` / `Bearer`. Already present; dormant until `DASHBOARD_API_KEYS` is set. |
| **`REQUIRE_API_KEY` flag** | `false` (default) = browser `Origin` is still allowed (safe during rollout). `true` = Origin allowance dropped; **every** `/api` call needs a key. |
| **Frontend proxy** (`app/api/backend/[...path]`) | The browser now calls same-origin `/api/backend/*`. The proxy checks the Google (@solara.in) session, then calls the backend with the key. The browser never holds the key or the backend URL. |

**Merging the PR is safe on its own.** With no secrets set, `DASHBOARD_API_KEYS`
is empty → auth stays disabled → nothing changes. Security only switches on when
you complete the steps below.

---

## Step 1 — generate two keys and store them as GitHub secrets

Keys never need to appear in chat or in code. Generate locally and pipe straight
into the repo's secrets (needs `gh auth login` once):

```powershell
$fe = python -c "import secrets; print(secrets.token_urlsafe(32))"
$aw = python -c "import secrets; print(secrets.token_urlsafe(32))"
gh secret set DASHBOARD_API_KEYS --repo bvsuresh2007/SOLARA-Data --body "frontend:$fe,adwise:$aw"
gh secret set BACKEND_API_KEY   --repo bvsuresh2007/SOLARA-Data --body "$fe"
# Keep $aw to send to Pavan in Step 4. (BACKEND_URL is already wired from the
# existing NEXT_PUBLIC_API_URL secret in deploy.yml.)
Write-Host "AdWise key (send to Pavan securely): $aw"
```

- `frontend:$fe` — the dashboard's own key; `BACKEND_API_KEY` must equal `$fe`.
- `adwise:$aw` — AdWise's key; attributable and individually revocable in logs.

## Step 2 — deploy (grace mode, no downtime)

Merge the PR to `main`. `deploy.yml` redeploys both services:
- backend gets `DASHBOARD_API_KEYS` + `REQUIRE_API_KEY=false`,
- frontend gets `BACKEND_URL` + `BACKEND_API_KEY` and starts proxying.

The dashboard keeps working throughout (grace mode: the keyed proxy path **and**
the old Origin path both succeed).

## Step 3 — verify, then enforce

Verify grace mode first:
```powershell
# Dashboard: sign in, open Sales Analytics — should load normally.
# Backend logs should show:  API access by key owner 'frontend'
# (still open in grace mode — expected until we enforce:)
curl https://solara-backend-goe6h2dneq-el.a.run.app/api/metadata/portals   # 200
```

Then flip enforcement on (dashboard + AdWise keep working, public stops):
```powershell
# Fast path — no image rebuild:
gcloud run services update solara-backend --region asia-south1 `
  --update-env-vars REQUIRE_API_KEY=true
# Make it stick across future deploys:
gh variable set REQUIRE_API_KEY --repo bvsuresh2007/SOLARA-Data --body "true"
```

Confirm it took:
```powershell
curl https://solara-backend-goe6h2dneq-el.a.run.app/api/metadata/portals   # now 401
# Dashboard (signed in) still loads. Keyed call still works:
curl -H "X-API-Key: <frontend-or-adwise-key>" `
  https://solara-backend-goe6h2dneq-el.a.run.app/api/metadata/portals       # 200
```

## Step 4 — hand AdWise its key

Send Pavan **only the AdWise key** (`$aw` from Step 1), out of band (not WhatsApp):
- Header: `X-API-Key: <adwise-key>`  (or `Authorization: Bearer <adwise-key>`)
- Endpoints AdWise reads are unchanged (`/api/sales/daily`, `/api/inventory/current`, …).

## Rollback (instant)

```powershell
# Re-open to the browser Origin grace path:
gcloud run services update solara-backend --region asia-south1 --update-env-vars REQUIRE_API_KEY=false
# Or fully disable auth (back to today):
gcloud run services update solara-backend --region asia-south1 --update-env-vars DASHBOARD_API_KEYS=
```

## Revoke / rotate a single consumer

Edit `DASHBOARD_API_KEYS` to drop or change that `label:key` entry and redeploy
(or `gcloud run services update ... --update-env-vars DASHBOARD_API_KEYS=...`).
Rotating `frontend:` also means updating `BACKEND_API_KEY` to match.

## Notes

- The write endpoints (`/api/uploads/*`, `/api/imports/*`,
  `/api/metadata/portal-mappings`) are covered by the same key, so after Step 3
  they are no longer open; the dashboard's upload/mapping UI still works because
  it goes through the authenticated proxy.
- `NEXT_PUBLIC_API_URL` is now legacy — the browser no longer calls the backend
  directly. It is left in place to avoid build churn.
