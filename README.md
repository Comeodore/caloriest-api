# caloriest-api

The backend of the Caloriest iOS app: it finds foods and their nutrition, and keeps shared recipes and
recipe photos. FastAPI and Postgres in one container behind Cloudflare. The app's own data (diary, foods,
recipes, weights) lives in Firestore; this service only touches it in the nightly emoji job and when an
account is deleted.

## Sources

| Source | Used for | Slug | Code |
|---|---|---|---|
| zakaz.ua | search in one store, barcodes in six chains | `zakaz:<ean>` | `app/zakaz.py` |
| Silpo | search; its barcodes are remembered, so its goods can be scanned later | `silpo:<id>` | `app/silpo.py` |
| VARUS | search, barcodes; only for contract 2 | `varus:<sku>` | `app/varus.py` |
| Open Food Facts | barcodes, mostly imported goods | `off:<ean>` | `app/off.py` |
| Dishes of McDonald's, typed in by hand from its site | questions by name that would go to Gemini | `gemini-mcdonald-s-<name>` | `app/restaurants.py` |
| Gemini with Google Search | whatever the others do not have | `gemini-<name>` | `app/gemini.py` |

A scan goes through zakaz, VARUS, the shop products already stored, Open Food Facts and Gemini, in this
order. A shop that knows the product but not its nutrition passes the name on, and Gemini is asked by name.
`app/lookup.py` holds the whole order, `app/merge.py` joins search results: the same barcode or the same
brand and name is one product.

Gemini only copies: the numbers as printed, what they refer to, and the words of the page that show both. The service
converts them to 100 g and answers "not found" when a number, the weight of the portion or the scanned digits are not in
those words, or when the kcal and the kJ of one label disagree.

Two rules shape the answers:

- **Wrong numbers are worse than none.** Energy has to fit the macronutrients (`app/nutrition.py`), with room
  for alcohol, fibre and sweeteners, and 100 g of a product cannot hold more than 100 g of them. A product whose
  numbers do not add up counts as one without numbers. A stored answer of Gemini is checked again before it is served.
- **"Not found" and "did not answer" are different.** A late or failed source never becomes "not found":
  the answer says `partial: true`, or 503 when no source answered, and nothing is remembered.

The retailers' APIs are the ones their own sites use. They can change without notice. Ask them only when a
user searches or scans.

## Contract

An app that sends `X-Caloriest-Contract: 2` gets VARUS products, and a `defaultServingG` only when it is a
real serving. Without the header the answers are those that apps released before December 2026 can read: they
fail on an unknown `source`, so VARUS is not even asked for them. New fields are added for both.

## Routes

Food lookups need `Authorization: Bearer <Firebase ID token>` or `X-Admin-Token`.

| Route | Answer |
|---|---|
| `GET /v1/search?q=&page=` | products by name; pages count from 0 |
| `GET /v1/product?slug=` | one product, fresh from its shop, or the stored one if the shop does not answer |
| `GET /v1/barcode/{code}` | the product behind a barcode or a Novus scale label |
| `GET /v1/ai?q=&refresh=` | a dish of a restaurant, else Gemini by name; answers are kept, `refresh=true` asks again |
| `GET /v1/image/{slug}` | product photo, public, kept on disk |

User data needs the bearer token of its owner; reading a shared recipe or a photo needs only its address.

| Route | Answer |
|---|---|
| `POST /v1/recipe-share`, `GET /v1/recipe-share/{token}`, `DELETE /v1/recipe-share` | recipes shared for 30 days |
| `POST /v1/recipe-image`, `GET`/`DELETE /v1/recipe-image/{id}`, `DELETE /v1/recipe-image` | recipe photos, JPEG, 5 MB, 500 per user |
| `POST /v1/recipe-image/{id}/copy` | the caller's own copy of a photo, for an imported recipe |
| `DELETE /v1/account` | deletes everything of the caller: Firestore, photos, shares; needs a sign-in from the last 10 minutes |

Errors are JSON with a stable `error` or `reason`: `unauthorized`, `reauth_required`, `rate_limited`
(with `Retry-After`), `sources_unavailable`, `unavailable`, `timeout`, `invalid_payload`, `payload_too_large`,
`no_macros` (with the name and what else is known).

Others: `GET /healthz` (503 when the database does not answer), `GET /v1/status`, the universal links
(`/.well-known/apple-app-site-association`, `/r/{token}`), and with the `X-Admin-Token` header
`/docs`, `/openapi.json`, `/v1/backfill/emoji`, `/v1/backfill/images` and their `/status`.

The emoji job runs by itself once a night between 02:00 and 06:00 Kyiv time. The image job runs only by hand.

## Development

    ./test.sh                          # everything, in Docker with a throwaway Postgres
    ./test.sh tests/test_lookups.py    # arguments go to pytest
    tests/deploy_test.sh               # deploy.sh against the local Docker

Tests never reach the network: retailers, Firebase and Gemini are faked, and an undescribed request fails
the test. `requirements.txt` lists the direct dependencies, `requirements.lock` every installed version; the
image installs the lock file.

## Deploy

    HOST=user@server ./deploy.sh                   # the committed HEAD
    HOST=user@server ./deploy.sh images            # what can be started again
    HOST=user@server ./deploy.sh rollback [tag]    # the previous image, or the named one

The new image first answers `/healthz` beside the running container and is swapped in only then. If it fails
after the swap, the old container comes back by itself. A rollback does not undo schema changes, which is why
they only ever add. `.env` and `firebase-adc.json` stay on the server and are never copied.

## Settings (`.env`)

Required: `DATABASE_URL`, `GEMINI_API_KEY`, `ADMIN_TOKEN`, `GOOGLE_APPLICATION_CREDENTIALS`. Everything else
has a default in `app/config.py`. `GEMINI_MODEL` has to be Gemini 3 or newer: older ones cannot
search and answer in a fixed form at once. It also has to support `GEMINI_THINKING_LEVEL`.
