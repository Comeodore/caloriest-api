# caloriest-api

The backend of the Caloriest iOS app: it finds foods and their nutrition, keeps shared recipes and recipe
photos, and holds the accounts and their data (diary, foods, recipes, weights). FastAPI and Postgres in one
container behind Cloudflare.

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

An app that sends `X-Caloriest-Contract: 2` or higher gets VARUS products, and a `defaultServingG` only when it is a
real serving. Without the header the answers are those that apps released before December 2026 can read: they
fail on an unknown `source`, so VARUS is not even asked for them. New fields are added for both. For the sync the number is
the version of `app/tables.py`: contract 3 knows received recipes, and contract 2 is still served.

## Routes

A caller is a session (`Authorization: Bearer cal_...`), which `POST /v1/session` gives. Food lookups also take
`X-Admin-Token`. Any other bearer token is of a build of the app from before December 2026, which signed in
elsewhere: it hears 426 `app_too_old` on every route.

| Route | Answer |
|---|---|
| `GET /v1/search?q=&page=` | products by name; pages count from 0 |
| `GET /v1/product?slug=` | one product, fresh from its shop, or the stored one if the shop does not answer |
| `GET /v1/barcode/{code}` | the product behind a barcode or a Novus scale label |
| `GET /v1/ai?q=&refresh=` | a dish of a restaurant, else Gemini by name; answers are kept, `refresh=true` asks again |
| `GET /v1/image/{slug}` | product photo, public, kept on disk |

User data needs the bearer token of its owner; reading a photo or a snapshot of an older app needs only its address.

| Route | Answer |
|---|---|
| `POST /v1/recipe-invite` | a link to recipes in the list of the caller, received ones too, for 30 days |
| `GET /v1/recipe-invite/{token}`, `POST /v1/recipe-invite/{token}/accept` | what the link invites to; the caller receives it |
| `POST /v1/recipe-share`, `GET /v1/recipe-share/{token}`, `DELETE /v1/recipe-share` | snapshots of apps with contract 2, for 30 days |
| `POST /v1/recipe-image`, `GET`/`DELETE /v1/recipe-image/{id}`, `DELETE /v1/recipe-image` | recipe photos, JPEG, 5 MB, 500 per user |
| `POST /v1/recipe-image/{id}/copy` | the caller's own copy of a photo, for a recipe that an app with contract 2 imports |
| `DELETE /v1/account` | deletes everything of the caller; needs a sign-in from the last 10 minutes |

Errors are JSON with a stable `error` or `reason`: `unauthorized`, `rate_limited`
(with `Retry-After`), `sources_unavailable`, `unavailable`, `timeout`, `invalid_payload`, `payload_too_large`,
`no_macros` (with the name and what else is known).

A shared recipe is one recipe that several people see. Whoever received it has rows of his own, and `app/following.py` writes
them in the transaction of the author's change; only the author changes it. When the author deletes it or leaves, it becomes
the receiver's own.

The accounts and the sync. `app/sync.py` lists every request and answer; `tests/phone.py` is the
other side of it.

| Route | Answer |
|---|---|
| `POST /v1/session` | Sign in with Apple: `{identityToken, code, nonce, localUser}`. One session per account |
| `POST /v1/session/confirm` | the same person is at the phone, before an account is deleted |
| `DELETE /v1/session` | sign out |
| `POST /v1/changes` | one change of the user, 2 MB |
| `GET /v1/data?epoch=&knownRevision=` | everything of the user, or 204 when the phone has it |
| `POST /v1/data` | the whole copy of a phone, after the server was restored from a backup, 50 MB |

A session hears its errors as `{"code": ...}` on every route: 401 `session_ended`, `invalid_token`,
`reauth_required`, `apple_refused`; 409 `stale`, `epoch_changed`, `server_behind`, `replace_not_allowed`,
`different_apple_account`, `photo_in_use`; 410 `account_deleted`; 413 and 422 `refused` with a `reason`; 426
`app_too_old`; 503 `unavailable`, `apple_unavailable`, `deletion_incomplete`. The checks of a body come before
the owner is known and keep the older form: 413 `invalid_size`, 415 `jpeg_only`, 429 `image_quota_exceeded`.

Others: `GET /healthz` (503 when the database does not answer), `GET /v1/status`, the universal links
(`/.well-known/apple-app-site-association`, `/r/{token}`), and with the `X-Admin-Token` header
`/docs`, `/openapi.json`, `/v1/backfill/emoji` and its `/status`.

The emoji job runs by itself once a night between 02:00 and 06:00 Kyiv time, and before it a clean-up: old
questions without an answer, answers of Gemini that no remembered question and no product of a user leads to,
changes applied more than 90 days ago, and photo files without a row, which wait 30 days in `aside/`. When most files have no row it moves none and says so in the log: look whether this is the
right database, then `python -m app.photos /data/images/recipe --even-most`.

`app/emoji.py` is the one place that chooses the emoji of a product or a recipe. One prompt serves both. An answer
is one emoji of a closed list of food emoji, or null: nothing fits. Anything else, also an emoji that is not of the
list, is a failure, of which nothing is kept and after which the question is asked again. An answer is kept in the
table `emoji_picks`, so the same thing has the same emoji in every account and Gemini is asked once for it. A recipe
is asked about with its main ingredients. A new `PROMPT_VERSION` there makes every kept answer count as absent.

`emoji_picks` is the service's own: it is not synced and no phone sees it. Its key is a hash of what was asked, the
name and the brand of a product, or the name and the main ingredients of a recipe. So it stores no word that a user
typed and names no account. The key is no secret: whoever guesses a name can compute it. A row belongs to no account
and stays when the account that led to it is deleted.

The lookup asks for the emoji of a product that Gemini found and that has no picture, and waits
`EMOJI_TIMEOUT_SECONDS` at most. Without an answer by then the product is answered without an emoji; the answer that
comes later is still kept. The dishes of `app/restaurants.py` keep the emoji typed there.

The emoji job (`app/backfill.py`) works on the accounts in Postgres. A product gets an emoji while it has neither an
emoji nor a picture. A recipe always has the emoji chosen for its name and main ingredients, also when that is none:
no app lets the user choose it, so one that arrives with another emoji, or is renamed, is corrected. The job looks at
an account `BACKFILL_AFTER_CHANGE_SECONDS` after a phone wrote a product or a recipe of it, and at all of them once a
night. A row is written only while it is still as the job read it, and the revision of its account goes up, so the
phones download it like any other change. It never changes a number, and leaves received recipes alone: they have what
their author has. After a restore from a backup it writes nothing
to an account until a phone wrote to it. An account that cannot be read is an error of the run, which goes on.

`POST /v1/backfill/emoji?force=true` gives every product without a picture the chosen emoji too, whatever it has; the
kept answers are still used. That replaces the emoji that a phone gave to a product and the one typed for a restaurant
dish that somebody saved, and it sets an emoji to none where nothing fits. With `&dry_run=true` a run chooses and
keeps the answers and counts what it would write, but writes no row of a user; the real run after it finds every
answer kept. `emoji_picks` shows only hashes, so the answers are reviewed in the rows of the accounts after a run.
`BACKFILL_ENABLED=false` turns off the nightly start and the look after a change; `BACKFILL_GEMINI_MODEL` (empty:
`GEMINI_MODEL`), `BACKFILL_DELAY_SECONDS` and `BACKFILL_MAX_PER_RUN` are the model that chooses, the pause between two
questions and the most questions of one run (0: no limit).

## Development

    ./test.sh                          # everything, in Docker with a throwaway Postgres
    ./test.sh tests/test_lookups.py    # arguments go to pytest
    SIMULATOR_RUNS=3000 ./test.sh tests/test_simulator.py -s   # a phone against the server, more random runs
    tests/deploy_test.sh               # deploy.sh against the local Docker
    tests/serve.sh 8787                # the service with a fake Apple, for the tests of the app

Tests never reach the network: retailers, Apple and Gemini are faked, and an undescribed request fails
the test. `requirements.txt` lists the direct dependencies, `requirements.lock` every installed version; the
image installs the lock file.

## Deploy

    HOST=user@server ./deploy.sh                   # the committed HEAD
    HOST=user@server ./deploy.sh images            # what can be started again
    HOST=user@server ./deploy.sh rollback [tag]    # the previous image, or the named one

The new image first answers `/healthz` beside the running container and is swapped in only then. If it fails
after the swap, the old container comes back by itself. `.env` and `apple-key.p8` stay on the server
and are never copied.

### The schema

`migrations/` holds it as numbered SQL files, `app/migrate.py` applies them, and only `deploy.sh` runs that: after a
dump (`DB_CONTAINER=<container of Postgres>` is needed for it) and before the new image is tried. Then the old image runs
on the new schema, and a rollback does too, so a file has to work with the image of the release before it. What an old
image still uses is dropped one release later. An applied file is never edited, a mistake is corrected by the next one.

## Settings (`.env`)

Required: `DATABASE_URL`, `GEMINI_API_KEY`, `ADMIN_TOKEN`. Everything else
has a default in `app/config.py`. `GEMINI_MODEL` has to be Gemini 3 or newer: older ones cannot
search and answer in a fixed form at once. It also has to support `GEMINI_THINKING_LEVEL`.

Sign in with Apple needs `APPLE_TEAM_ID`, `APPLE_KEY_ID` and the key as `apple-key.p8` beside `.env`, mode 600.
`deploy.sh` mounts it read-only where `APPLE_KEY_FILE` looks for it, and `APPLE_BUNDLE_ID` is the app's. Without
them the service runs, says so in its first log lines, and answers 503 `apple_unavailable` to a sign-in.
