# caloriest-api

Food-data proxy for the Caloriest iOS app. FastAPI, deployed on the mini-PC behind
`caloriest-api.comeodore.services` (Cloudflare TLS). Firestore stays the system of
record for user data; this service is read-only food data + recipe-share tokens.

## Sources (rev 2.0 — 2026-07)

- **zakaz.ua** (`stores-api.zakaz.ua`) — branded/packaged products, nutrition inline,
  real EAN barcodes. Primary for search and barcodes. `app/zakaz.py`.
- **Silpo** (`sf-ecom-api.silpo.ua`) — complements zakaz with Silpo own-brand goods.
  Text search only (no EAN); nutrition via per-product detail (N+1, enriched for
  top-K at search time). `app/silpo.py`.
- **VARUS** (`varus.ua`) — packaged, own-brand and weighed goods, found by name, barcode
  or article. Only for apps that send `X-Caloriest-Contract: 2`: older ones cannot read the
  source, so they never get it, stored products included. `app/varus.py`.
- **Gemini** (`app/gemini.py`) — Google-Search-grounded fallback for anything the
  retailers miss (incl. barcode fallback) + serving/emoji enrichment.
- **TK** (`tablycjakalorijnosti.com.ua) — REMOVED in rev 2.0. Homemade/cooked food is
  handled by the app's Recipes feature or by Gemini.

## Endpoints (`/v1`, all require `Authorization: Bearer <Firebase ID token>` or `X-Admin-Token`)

- `GET /v1/search?q=&page=` — parallel zakaz + Silpo + VARUS fan-out, deduped (see `app/merge.py`).
  Items carry a provenance slug: `zakaz:<ean>` / `silpo:<id>` / `varus:<sku>`. Search persists nothing —
  a product lands in Postgres only when picked (`/v1/product`) or scanned (`/v1/barcode`).
- `GET /v1/product?slug=` — routes by slug prefix; live retailer fetch, persists the pick.
- `GET /v1/barcode/{ean}` — zakaz store fan-out → VARUS → stored products → Open Food Facts → Gemini fallback → `404 {found:false}`.
- `GET /v1/ai?q=` — Gemini grounded lookup, cached (`gemini_queries` alias).
- `POST/GET/DELETE /v1/recipe-share[/{token}]` — recipe sharing (Postgres, 30-day TTL).
- `POST/GET/DELETE /v1/recipe-image[/{id}]` — recipe photos; `POST /v1/recipe-image/{id}/copy` keeps a copy for the caller.
- `DELETE /v1/account` — everything of the caller: Firestore, photos, shares. Bearer only, signed in within 10 minutes.
- `GET /.well-known/apple-app-site-association`, `GET /r/{token}` — Universal Links.

## Dedupe

Same product across the shops (e.g. Schweppes) is collapsed by barcode or by a normalised
`brand + name` key with packaging tokens stripped (`app/text.dedup_key`). On conflict zakaz
wins, then Silpo, then VARUS; items only one shop has (own brands) are kept.

## Deploy

    ./deploy.sh          # rsync + docker build + recreate container 'caloriest-api'

Deploys to `/root/caloriest-api` on the mini-PC (`.env` + `firebase-adc.json` live there,
excluded from rsync + git), tags the previous image `:prev` for rollback, and preserves
the published host port (`9995→9999`). Rollback: `docker tag caloriest-api:prev caloriest-api:latest` then re-run.

## Config (`.env`)

`DATABASE_URL`, `GEMINI_API_KEY`, `ADMIN_TOKEN`, `FIREBASE_PROJECT_ID`, plus optional
`ZAKAZ_SEARCH_STORE`, `ZAKAZ_BARCODE_STORES`, `SILPO_BRANCH_ID`, `SILPO_ENRICH_TOP_K`,
`VARUS_SEARCH_LIMIT` (see `app/config.py`).
