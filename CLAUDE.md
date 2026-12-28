# caloriest-api

The server of the Caloriest iOS app, FastAPI and Postgres. It finds foods and their nutrition, and holds the accounts,
their synced data, recipe photos and shared recipes. The repository is public: no secrets, key ids, host names or open
weaknesses in code, commits or this file.

## How we work

- **Nothing here is final.** Any rule or decision in this file can be challenged: research current best practice on
  the web, agree the change with the owner, then rewrite the line in place. No history, no dates, no "was / now": the
  file always reads as if it had been this way from the start. The code is the truth; a line that stopped being true is
  rewritten or removed in the same change.
- **Agents with clean contexts do the work.** The main session (latest Fable, high effort) plans, briefs, reviews and
  integrates. Every piece of implementation, review and testing goes to a fresh agent (latest Opus, xhigh effort) with
  a self-contained brief; independent pieces run in parallel.
- **One feature, one commit.** Work in progress is amended into the feature's commit, never stacked as fix-up commits.
  Split into two or three commits only when the pieces differ in meaning and the split makes the history clearer.
  Conventional Commits: `<type>: <imperative summary>` in 72 characters or less, then a line or two of why.
- **Done means shipped.** Once the owner accepts a feature: commit, push to `main`, then deploy with
  `HOST=<server> ./deploy.sh` and check the changed route in production. Nothing is pushed or shipped before that.
- **Language.** Everything written is in English. Chat with the owner, his questions and their buttons included, is in
  Russian.
- **Clean up.** Stop the processes and simulators you started, delete scratch files, and never touch uncommitted work
  that is not yours. No plan, decision, review or notes files in the repository: this file is the only document.

## Commands

```sh
./test.sh                         # all tests, in Docker with a throwaway Postgres
./test.sh tests/test_lookups.py   # arguments go to pytest
SIMULATOR_RUNS=3000 ./test.sh tests/test_simulator.py -s   # after a change of the sync
tests/deploy_test.sh              # after a change of deploy.sh, on the local Docker
tests/serve.sh 8787               # the service with a fake Apple, for the tests of the app
HOST=<server> ./deploy.sh         # the committed HEAD
HOST=<server> ./deploy.sh rollback [tag]   # the previous image, or one that `./deploy.sh images` lists
```

- A new behaviour or a fixed bug that a user would feel comes with a test; no tests that hunt trifles. Tests never
  reach the network: a request without a fake fails.
- The image installs `requirements.lock` only: a new dependency goes there and into `requirements.txt`.

## Product rules

- **Wrong numbers are worse than none.** Never invent, average or guess nutrition. Numbers that do not add up
  (`app/nutrition.py`) count as missing. Gemini only copies what a page prints; the code checks and calculates.
- **"Not found" and "the source is down" are different answers.** The second is never stored or sent as the first.
- Retailers are asked only for what a user does: no crawling, no way around bot protection.
- Check a new source on several different products first: ATB, for one, prints the same dummy numbers for all.
- Gemini answers found with Google Search stay in the shared `products` table and are served to every user: settled.
- Do not build ahead of need: no cache server, queue or layer that the load does not ask for.
- Comments and docstrings are rare: only where one is critically needed, for a trap or a reason the code cannot
  show. Rename before you comment.

## Contract with the app

- The app sends the contract it was built for in `X-Caloriest-Contract`. A changed or removed field, status, source or
  slug is agreed with the owner first.
- An app below `OLDEST`, or without the header, hears 426 `app_too_old` on every route of the app but the pictures, and
  nothing it sends is applied. A lookup with `X-Admin-Token` needs no contract.
- Contract 3 is TestFlight builds 44 to 47.
- The number is the version of `app/tables.py`, whose docstring has the rules for changing a synced field. Above
  `CONTRACT` the sync answers 503, so the server ships a new number before the app does.
- Routes: `/openapi.json` with `X-Admin-Token`. Sync requests and answers: the docstring of `app/sync.py`;
  `tests/phone.py` is the reference for the app's side and changes with them.

## Data

- A write of a synced row locks the user's row in `users` first and raises its `revision` last, SQL by hand too:
  otherwise no phone downloads it.
- A received recipe is rows of the receiver that follow the author's. Only `app/following.py` writes them, in the
  transaction of the author's change. When the author deletes the recipe or the account, it becomes the receiver's own.
- No user ids, share tokens, keys or bodies in log lines. An error whose text can hold a user's data is logged by type.

## Migrations

- `deploy.sh` applies the numbered files of `migrations/`, never the service itself: after a dump and before the new
  image is tried. With a pending file it needs `DB_CONTAINER=<container of Postgres>`. A rollback changes no schema.
- So a file has to work with the image of the release before it. What that image uses is dropped one release later.
- An applied file is never edited, comments included: its checksum is compared. The next file corrects a mistake.

## Production

- It holds real user data, and the host runs other services. Apart from shipping an accepted feature it is read only
  without a direct request from the owner: no restarts. Never print `.env`, `.env.migrate` or `apple-key.p8`; they live
  only on the server.
- Settings to provide: `DATABASE_URL`, `GEMINI_API_KEY`, `ADMIN_TOKEN`, `APPLE_TEAM_ID`, `APPLE_KEY_ID`. Without
  the first the service does not start, without another that part is off. `GEMINI_MODEL` has to be Gemini 3 or newer:
  older ones cannot search and fill in a JSON schema at once.
- `deploy.sh` clears `REMOTE_DIR` of all but the code, the secrets and `images/`, and keeps five `*.dump` files under
  `BACKUP_DIR`. A dump that has to last goes under neither.
- Restore a backup only with `ops/restore.sh`: after a plain `pg_restore` the phones lose what they already sent.
