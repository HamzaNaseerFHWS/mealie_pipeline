# Running the pipeline in Docker

This is a separate Docker Compose project (`recipe-pipeline`) with two services:

- **`inbox`**: the Telegram inbox bot (`inbox_bot/`). It queues the links you share to it.
- **`pipeline`**: `mp inbox-worker`. It takes those links through the pipeline into Mealie and tells the bot how each one went.

Mealie's own compose project is not touched. The pipeline reaches Mealie only through its REST API and token.

All commands below run from the repository root.

## First start

1. Create the folders the compose file mounts, and the settings file:

   ```
   mkdir -p deploy/secrets deploy/imports
   cp deploy/.env.example deploy/.env
   ```

   Fill in `deploy/.env`. It is git-ignored and never goes into the image:
   - `TELEGRAM_BOT_TOKEN`
   - `INBOX_API_TOKEN` (any long random string)
   - `MEALIE_TOKEN`
   - on the laptop only, `MEALIE_URL` (see [Testing on the laptop](#testing-on-the-laptop)).

2. Log in with your Google AI Pro account: [Antigravity (`agy`) login](#antigravity-agy-login).
3. Optional: put `cookies.txt` in `deploy/secrets/` for Instagram and Facebook links that need a login (see [Instagram and Facebook cookies](#instagram-and-facebook-cookies)).
4. Build and start:

   ```
   docker compose -f deploy/compose.yml up -d --build
   ```

5. Check it:

   ```
   docker compose -f deploy/compose.yml exec pipeline mp doctor
   ```

   "Mealie reachable" and "agy CLI" must be OK. "Playwright Chrome" is OK unless you built with `WITH_CHROME=false`. The "session" lines are warnings until `secrets/cookies.txt` exists.

6. The first time, message the bot in Telegram: it replies with your chat id. Put the id in `TELEGRAM_CHAT_ID` in `deploy/.env` (comma-separated for two people), then `docker compose -f deploy/compose.yml up -d` again.

## Everyday use

| What | Command |
|---|---|
| Start | `docker compose -f deploy/compose.yml up -d` |
| Stop | `docker compose -f deploy/compose.yml stop` (the worker finishes the item in progress, up to 10 min) |
| Logs | `docker compose -f deploy/compose.yml logs -f pipeline` (or `inbox`) |
| Update after `git pull` | `docker compose -f deploy/compose.yml up -d --build` |
| One cycle by hand | `docker compose -f deploy/compose.yml exec pipeline mp inbox-worker --once` |
| Status / report | `docker compose -f deploy/compose.yml exec pipeline mp status` (and `mp report`) |
| Any `mp` command | `docker compose -f deploy/compose.yml exec pipeline mp <command>` |

Build without Google Chrome (about 350 MB smaller) by setting `WITH_CHROME=false` in `deploy/.env` and rebuilding. Pages that need JavaScript (link-in-bio lists, blocked pages) are then reported instead of read. Chrome is only available for x86-64 machines.

## Where the data lives

| Volume / folder | Mounted at | Holds |
|---|---|---|
| `pipeline-data` (volume) | `/workspace` | `pipeline.db`, `data/` (web pages, subtitles, inbox state), `work/`, `reports/`, `logs/` |
| `inbox-data` (volume) | `/data` in `inbox` | `inbox.db`, the bot's queue |
| `gemini-login` (volume) | `/home/mp/.gemini` | the Antigravity CLI (`agy`) Google OAuth login and settings |
| `deploy/imports/` (folder) | `/workspace/imports` | Instagram/Facebook data exports for `mp import-instagram` / `mp import-facebook` |
| `deploy/secrets/` (folder) | `/workspace/secrets` | `cookies.txt` for yt-dlp; git-ignored |

`config/` and `prompts/` come from the image, so an update brings the new ones. To change them, mount your own folder over `/workspace/config`.

Volumes survive `down`, `up`, and image rebuilds. Only `docker compose down -v` deletes them, so don't use `-v`.

### Backing up `pipeline-data`

```
docker compose -f deploy/compose.yml stop pipeline
```

```
docker run --rm -v recipe-pipeline_pipeline-data:/workspace -v "$PWD":/backup busybox tar czf /backup/pipeline-data-$(date +%F).tgz -C /workspace .
```

```
docker compose -f deploy/compose.yml start pipeline
```

To restore, run the same `docker run` with `tar xzf /backup/<file>.tgz -C /workspace` against an empty volume. Back up `inbox-data` the same way (`recipe-pipeline_inbox-data`, mounted at `/data`).

## Antigravity (`agy`) login

The pipeline calls `agy` (Google Antigravity CLI) on your **Google AI Pro subscription**. It never uses an API key (`mp doctor` fails if `GEMINI_API_KEY` or `GOOGLE_API_KEY` is set). The login is stored in the `gemini-login` volume (`/home/mp/.gemini`), so it survives restarts and image rebuilds.

Log in once inside the container:

```
docker compose -f deploy/compose.yml run --rm pipeline agy login --no-browser
```

Open the printed URL on any device, sign in with your Google AI Pro account, and paste the authorization code back into the terminal.

**Check the login, also after a full restart:**

```
docker compose -f deploy/compose.yml run --rm pipeline agy login --status
docker compose -f deploy/compose.yml run --rm pipeline agy -p "say ok" --output-format json
```

When the login expires, `agy` fails. Extraction then fails for the links on their way, and the bot replies "failed" with the reason; `mp retry` runs them again. Run `agy login --no-browser` again to fix it.

## Instagram and Facebook cookies

The container has no Chrome login window (`mp login` needs one). Export the cookies on the laptop instead: `mp login instagram` (and `facebook`) writes `secrets/cookies.txt`. Copy that file to `deploy/secrets/cookies.txt` on the PC. yt-dlp sends it with every request while the file exists. When it expires, Instagram links fail with "login needed (refresh secrets/cookies.txt)": log in on the laptop again and copy the new file over.

On Linux the container runs as uid 1000, so make the folders writable for it:

```
sudo chown -R 1000:1000 deploy/secrets deploy/imports
```

## Running on the Mealie PC from the registry (no build, no source)

GitHub Actions (`.github/workflows/build-images.yml`) builds both images on every push to `main` that
changes the code, and pushes them to GHCR as `ghcr.io/hamzanaseerfhws/mealie_pipeline-pipeline` and
`...-inbox` (`:latest` and `:<commit>`). The Mealie PC only pulls them.

**Once, on GitHub:** after the first workflow run, open the repo's *Packages*, and for each image check
that it is **private** and that this repository has access. Create a personal access token (classic)
with only the `read:packages` scope; that is what the Mealie PC logs in with.

**On the Mealie PC** (Linux, Docker with Compose; nothing else to install):

1. Make a folder, e.g. `~/recipe-pipeline`, and put two files in it: `deploy/compose.yml` (copy it as
   `compose.yml`) and your `.env` (copy `deploy/.env.example`, fill it in; leave `MEALIE_URL` empty so the
   default `http://host.docker.internal:9000` is used). Create the two folders the compose file mounts: `mkdir secrets imports`.
2. Log in to the registry once: `echo <token> | docker login ghcr.io -u <github-user> --password-stdin`.
3. Start: `docker compose pull && docker compose up -d`.
4. Check: `docker compose exec pipeline mp doctor`.

**Update:** `docker compose pull && docker compose up -d`. To go back, set `PIPELINE_IMAGE` and
`INBOX_IMAGE` in `.env` to an older `:<commit>` tag.

Mealie's port 9000 must be published on the PC for `host.docker.internal` to reach it; if Mealie is only
on a private Docker network, set `MEALIE_URL` to an address that works from outside it.

## Testing on the laptop

The same compose file works on Docker Desktop for Windows. Two differences:

- Mealie is on the other PC. Set `MEALIE_URL` in `deploy/.env` to its Tailscale address: `http://mealie.taildce5a6.ts.net:9000`. If the container cannot resolve that name, use the PC's Tailscale IP (`tailscale ip -4` on the Mealie PC), for example `http://100.x.y.z:9000`.
- Run only one bot per Telegram token. Stop the bot on the Mealie PC while you test the laptop's, or use a second test bot from @BotFather.

Then:

```
docker compose -f deploy/compose.yml up -d --build
```

```
docker compose -f deploy/compose.yml exec pipeline mp doctor
```

Send the bot a recipe link: it should reply with the Mealie link within a few minutes.
