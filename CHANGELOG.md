# Changelog

Every release of the Life Dashboard Stack and what changed in it. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). What a major version keeps stable is in [docs/compatibility.md](docs/compatibility.md).

## [Unreleased]

### Added

- How long a workout was going, without its pauses. `dash.workouts` has `active_minutes`, from the optional `active_duration_seconds` of [protocol 1.5](https://github.com/owen282000/life-dashboard-protocol/blob/1.5.0/CHANGELOG.md), `/api/workouts` and the MCP tool `workouts` return it, and the Workouts table in the Activity dashboard has an **Active** column. `minutes` keeps the pauses in it. It is empty for a workout stored before the app sends the field, and for one whose app does not know the pauses. The view picks the column up at the next start. Asked for in [life-dashboard-companion-app#316](https://github.com/owen282000/life-dashboard-companion-app/issues/316).

### Fixed

- When `PUBLIC_URL` goes through a reverse proxy or a tunnel, the pairing block in the log and from `python pairing.py` now says to open the `/pair` page on the machine's local IP address, and the installer prints that address for an `https://` one. They named only the public address, where the page answers `not found` on purpose because it shows the signing secret. Reported in [life-dashboard-ha#140](https://github.com/owen282000/life-dashboard-ha/discussions/140).

## [1.3.1] - 2026-12-07

### Fixed

- `/api/catalog`, `/api/sync` and `/api/days` answer in under a second instead of timing out at 15 s on a stack with millions of stored records. The data and sync views no longer count, min and max the whole `records` table on every call: the receiver keeps a per-day rollup behind them (migration 005), updated by every payload it stores and counted again from `records` at every start, with the views. On a stack with millions of records a start takes a few seconds longer for it. `/api/days` reads resting heart rate through the type and time index instead of aggregating every measurement type first. The JSON, the limits and the per-install scoping are unchanged, and nothing needs sending again from the phone. Thanks to @aingelmo for the rollup that makes catalog, sync and days fast on large databases ([#69](https://github.com/owen282000/life-dashboard-stack/pull/69)).

### Changed

- A change you make to `records` yourself, such as removing the sample phones with the `DELETE` in the setup guide, reaches **Data and sync**, `/api/catalog` and `/api/sync` at the next start of the receiver, which is why that `DELETE` now comes with a restart. What the phones send shows up right away, as before.
- An install that only ever sent test pings without a `source` is no longer listed in `/api/phones` and `dash.installs`. Such a payload names no platform, so it is no payload source of the install; records sent without a `source` are still listed, under `unknown`.
- Postgres 18.7 in the db image, and on Kubernetes CloudNativePG's `postgresql:18.7-standard-trixie` as the default of `postgres.cnpg.imageName`, which CloudNativePG rolls out one instance at a time.
- Grafana 13.3.2.

## [1.3.0] - 2026-11-29

### Fixed

- A night's hours asleep no longer count the same time twice. The stages of a night were added up as they came, so an app that writes one asleep sample over the whole night next to its stages gave a night of 13 hours where the phone showed 8. They are now laid on one timeline first, on which every moment counts once and the most specific stage has it: deep, REM, light, asleep, then awake. `dash.sleep_stages` has that timeline, so the stages in **Latest night by stage** no longer overlap either.
- An iPhone's time in bed that was sent before the stages of the same night is no longer taken for the night itself, with the hours in bed as hours asleep. A session without stages that overlaps one with stages is never the main session.
- When one app wrote a night more than once, as Samsung Health does, the version with stages speaks for the night instead of the one that claims the most sleep. A session that names no source keeps all its stages instead of none.
- All of this is in the views, so the nights you already stored show the right hours from the first start after the upgrade, and there is nothing to send again from the phone. Reported in [life-dashboard-ha#101](https://github.com/owen282000/life-dashboard-ha/discussions/101).
- The sample data has such nights for the iPhone: an asleep sample over the whole night next to the stages, and the time in bed as a session of its own.

### Added

- Calories and distance per workout. The Android app from 1.36.0 and the iPhone app from 1.15.0 send `kcal` (active energy) and `meters` (distance) with an `exercise` session; `dash.workouts` shows them as `active_kcal` and `distance_m`, and `/api/workouts` and the MCP tool `workouts` return `active_kcal` and `distance_km`, with both totals in the tool's summary. In the Activity dashboard the Workouts table has a Calories and a Distance column, and two new panels, Workout calories per week and Workout distance per week, show both by activity. A workout without the fields, and every workout stored before, has them empty; nothing else changes, and the views pick the columns up at the next start.
- An iPhone's Activity rings. The iPhone app sends them from 1.15.0 as `activity_rings`, one item per day without a record ID, and until now the receiver skipped them. It stores one row per phone and date, and a newer payload replaces the day. The view `dash.ring_days` has the progress and the goal of the Move, Exercise and Stand ring, `GET /api/rings` and the MCP tool `activity_rings` return them, and the Activity dashboard shows each ring per day against its goal.
- Floors, elevation, wheelchair pushes and daylight per day, from the daily totals the Android app sends from 1.36.0 and the iPhone app from 1.15.0: `dash.activity_days` has `floors`, `elevation_m`, `wheelchair_pushes` and `daylight_min`, `/api/days` and the `daily_summary` tool carry them, and the Activity dashboard has the panels **Floors per day** and **Daylight per day**.
- An iPhone's walking speed, step length, asymmetry, double support and steadiness, and its wrist temperature during sleep, in `dash.measurements` and `dash.measurement_days`, from the iPhone app 1.15.0.
- Thirteen metrics for `/api/series`, `/api/trend` and the `trend` tool: `floors`, `elevation_m`, `wheelchair_pushes`, `daylight_min`, `move_kcal`, `ring_exercise_min`, `stand_h`, `wrist_temperature`, `walking_speed`, `walking_step_length`, `walking_asymmetry`, `walking_double_support` and `walking_steadiness`. The catalog (`/api/catalog`, `data_catalog`) says which of them a phone has data for, and gives the days of its rings.
- An iPhone's breathing disturbances, Apple Health's figure for how often breathing was interrupted during sleep (Apple Watch, iOS 18 and later). The iPhone app sends one `breathing_disturbances` record per night from 1.15.0; it is a measure in `dash.measurements` and `dash.measurement_days` on the date you woke up, in events per hour of sleep, the metric `breathing_disturbances` for `/api/series`, `/api/trend` and the `trend` tool, in the catalog, and the panel **Breathing disturbances** in the Sleep dashboard. The sample data has them for the iPhone.
- The sample data has floors for both phones, elevation for the Android phone, and rings, daylight, the walking measures and wrist temperature for the iPhone.

### Changed

- The pairing page, the pairing code in the terminal and `install.sh` call the app Life Dashboard, the name the apps now use themselves. The README gives the store prices.
- The receiver and the MCP server run on Python 3.15.2, with psycopg 3.3.9.

## [1.2.3] - 2026-11-20

### Fixed

- `install.sh` no longer stalls on a `COMPOSE_FILE` in the shell it runs from, say one left from working in a clone of this repository, which made Compose look for `docker-compose.build.yml` in the install folder. It leaves that setting out and says so; a `COMPOSE_FILE` in the install folder's `.env` still counts.
- When `up` fails, `install.sh` only says a port is in use when Compose said so. Otherwise it points at Compose's own output instead.
- In the overview dashboard the Days column of "Last 7 days vs the 28 before" is wide enough for `7/7, 28/28`.

### Changed

- How to upgrade is clearer: the README and [docs/operations.md](docs/operations.md#upgrading) start with the installer's `--upgrade` line and say what it keeps, and every release's notes now end with an Upgrade part next to Install.

## [1.2.2] - 2026-11-20

### Changed

- The receiver and the MCP server run on Python 3.15.0.
- psycopg 3.3.8 in the receiver and the MCP server.
- Grafana 13.3.1.

## [1.2.1] - 2026-11-01

### Security

- The database image takes in Alpine's latest packages when it is built, which fixes CVE-2026-111497 in `brotli-libs` and CVE-2026-92392 in `libcurl`.
- Grafana 13.3.0.

## [1.2.0] - 2026-10-22

### Security

- A new stack is no longer open by default. A `docker compose up` without `install.sh` used to start a receiver that stored unsigned payloads from anyone who could reach it, with a Grafana `admin` password of `lifedash` and the read-only database roles on `lifedash-ro` and `lifedash-dash-ro`, all on every network interface. Now a new install, meaning a database the receiver never set up and an empty Grafana volume, starts only with `WEBHOOK_SECRET` set and with `GRAFANA_PASSWORD`, `GRAFANA_DB_PASSWORD` and `DASH_DB_PASSWORD` of your own. Until then the receiver and Grafana stop with a line in their log that names the setting. `install.sh` and the Helm chart already set all of them, so nothing changes there.
- A stack that already has its data starts as before, with the `.env` it has, as [docs/compatibility.md](docs/compatibility.md#the-environment-variables) promises for 1.x. Without a secret it keeps storing unsigned payloads and saying so at every start; `doctor` reports that as a failure and an old default password as a warning.
- `ALLOW_UNSIGNED=1` is the way to start a new stack without a secret on purpose. `.env.example` no longer carries the old passwords, and says how to keep Grafana or the MCP server on the machine itself (`GRAFANA_PORT=127.0.0.1:3000`). The receiver stays on every interface, since the phones reach it over your network.
- The demo in the README and in [docs/install.md](docs/install.md#try-it-without-a-phone) writes a `.env` with its own secret and passwords first; its Grafana password is `demo-admin`.

## [1.1.2] - 2026-10-17

### Changed

- The pairing block, in the receiver's log, from `python pairing.py` and from the installer, names the `/pair` page by its full address, such as `http://192.168.1.10:8080/pair?label=<label>`, built from `PUBLIC_URL`, and says when it needs `&token=`. With `PAIRING_PAGE=0`, as on Kubernetes by default and under a rootless engine, it points to `python pairing.py <label>` instead. The installer's summary lists the page under **Pairing**.

### Fixed

- The apps' pairing test now reports the stack as confirmed. The iPhone app said "Delivered, but the Life Dashboard integration did not answer" after pairing with the stack, because it counts a test ping as confirmed only when the answer names the request's signature, as the Home Assistant integration's answer does. With `WEBHOOK_SECRET` set, the receiver now answers every payload it takes with `life_dashboard` (`receiver` and `version`) and `writeback.in_reply_to`, signed with a key derived from the secret, in the same way. It announces no write-back protocol, so the apps still take no measurements from it, and a refusal or a receiver without a secret answers as before. [docs/compatibility.md](docs/compatibility.md#the-payloads-the-receiver-accepts) has the format.

## [1.1.1] - 2026-10-17

### Security

- The receiver and MCP server images are built on Alpine (`python:3.14.8-alpine`) instead of Debian (`python:3.14.8-slim`), and no longer carry pip. Trivy found 48 high-severity vulnerabilities in each 1.1.0 image: 44 in Debian packages the stack never uses, such as util-linux, with no fix available, and 4 in the packages pip bundles, such as urllib3. In the new images it finds none, of any severity, and the download shrinks from 54 to 28 MB for the receiver and from 67 to 42 MB for the MCP server. Python, the commands such as `python pairing.py` and `python doctor.py`, and the healthchecks stay the same; a shell in these containers is `sh`, not `bash`.
- The Grafana image drops the data source plugins that Grafana bundles and the stack does not use (Prometheus, Loki, Tempo, Jaeger, Zipkin, Pyroscope, Elasticsearch, InfluxDB, MySQL, Microsoft SQL Server, OpenTSDB and Google Cloud Monitoring), which removes 52 of its 60 known high vulnerabilities. The 8 left are in Grafana itself and in its PostgreSQL plugin, and go with a Grafana update. Added one of those data sources by hand? [Another data source in Grafana](docs/operations.md#another-data-source-in-grafana) says how to get it back.
- The db image drops the official Postgres image's `gosu`, built with an old Go and the source of all its 25 known critical and high vulnerabilities, for Alpine's `su-exec`. The image now has none, and starts as before.

### Changed

- On Artifact Hub, the chart starts with the phone: its description and README name the Android and iPhone apps first, with where to get them and the How it works diagram, and its links list the apps and the Home Assistant integration.

## [1.1.0] - 2026-10-17

### Added

- A one-line install: `curl -fsSL https://github.com/owen282000/life-dashboard-stack/releases/latest/download/install.sh | sh`. The POSIX `sh` script, attached to every release, checks for Docker with Compose or Podman, fetches the compose file and `env.example` of its own release, writes `.env` with a random `WEBHOOK_SECRET`, random passwords and, with `--with-api` or `--with-mcp`, random tokens, proposes this machine's address as `PUBLIC_URL` and its time zone, starts the stack, waits until it answers and shows the pairing code. It asks only when there is a terminal, and `--yes` and environment variables make it run unattended. Run again, it keeps `.env`; `--upgrade` moves a folder to a newer release. `sh install.sh` works from a clone too. [docs/install.md](docs/install.md#with-one-line) explains every option.
- `install.sh --env-only` prints a ready `.env` and the address of the matching `docker-compose.yml`, without Docker or Podman, for Synology Container Manager, Portainer, Unraid, TrueNAS SCALE and other platforms that take a pasted compose file. [On a NAS or in Portainer](docs/install.md#on-a-nas-or-in-portainer) has the steps.
- A doctor: `install.sh doctor` checks the containers, their health, the published ports, the receiver, Grafana's login, the MCP server and the disk from the host, then runs `python doctor.py` in the receiver, which checks the settings, the database and its migrations, `grafana_ro` and `dash_ro`, the API, and when each phone last sent data. Every check is a `PASS`, `WARN` or `FAIL` line with the fix. `doctor.py` runs on Kubernetes too, through `kubectl exec`. [Troubleshooting](docs/operations.md#troubleshooting) lists the checks.
- Podman support: the installer and the doctor work with Podman 4.7 or newer, with podman-compose 1.5 or newer or Docker Compose as the provider, rootless included. [Podman](docs/install.md#podman) has what to know.
- Two MCP tools, so a model knows what it can ask before it asks. `data_catalog` lists per phone every type of data that is stored, with its records, the apps that wrote it and its first and last day, and per tool what has data: the `daily_summary` fields, the days of `sleep_nights`, `workouts` and `screen_time`, and every `trend` metric. `sync_status` says when each phone last sent a payload, and per type and writing app when the newest record arrived, how regularly it usually does and whether it went quiet: a daily type after 2 days without a record, a weekly one after 14. Both take an optional `phone`. The server now has eight read-only tools.
- `/api/catalog` and `/api/sync` give the same in the read-only API.
- The views `dash.data_types` (per phone and type: records, windows, sources, first and last day, and the cadence and `quiet` above) and `dash.data_sources` (the same per writing app, counting the windows of series sent per time window too), described in [docs/views.md](docs/views.md#data-and-sync). `grafana_ro` and `dash_ro` can read them.
- The MCP server is listed in the official [MCP Registry](https://registry.modelcontextprotocol.io) as `io.github.owen282000/life-dashboard`: `server.json` describes the image over stdio on the stack's Docker network, the MCP image carries the label the registry checks, and each release publishes the new version. It reads the stack's database, so it still needs a running stack.
- The Helm chart is on [Artifact Hub](https://artifacthub.io/packages/search?repo=life-dashboard), with its category, the four images, links, screenshots of the dashboards and each version's changes from this changelog. Each release also pushes `charts/artifacthub-repo.yml` to the chart's repository, which makes it a verified publisher there.

### Changed

- The API and the MCP server switch off Postgres's JIT for their connections. Their queries take milliseconds, and compiling one took longer than running it.

### Fixed

- The healthchecks of the receiver and the MCP server in `docker-compose.yml` work under Podman with Docker Compose as its provider, which split their Python line on its spaces, so the receiver never turned healthy and Grafana never started. Docker runs the same check as before.

## [1.0.1] - 2026-10-16

### Security

- Grafana 13.2.4, which fixes four security issues (CVE-2026-15577, CVE-2026-33374, CVE-2026-93294 and CVE-2026-95502). With Docker Compose, set `LIFEDASH_VERSION=1.0.1` (or `1`) in `.env` and run `docker compose pull && docker compose up -d`; on Kubernetes, `helm upgrade` to chart 1.0.1.

## [1.0.0] - 2026-10-16

The first release with a version number. Until now you installed the stack from a clone of the repository and Docker built it on your machine. From this release on, every part is published as an image for amd64 and arm64, so installing and upgrading needs one `docker-compose.yml` and a `.env`, or the Helm chart on Kubernetes. It also brings pairing with a QR code, a read-only API, and an MCP server for the AI model you choose.

### Added

- Three images on GHCR, each for amd64 and arm64: `life-dashboard-receiver` (with the sample data script for the demo), `life-dashboard-grafana` (with the data source and the six dashboards built in) and `life-dashboard-db` (Postgres 18 with the guard for an old Postgres 16 volume, and the upgrade script). Every image carries build provenance and an SBOM.
- `LIFEDASH_VERSION` in `.env` picks the version of the images. Empty means the version of your `docker-compose.yml`; `1` follows every 1.x release.
- `docker-compose.build.yml` builds the images from a clone instead of pulling them.
- [docs/compatibility.md](docs/compatibility.md) says what stays the same within a major version: the payloads, the database, the `dash` views, `grafana_ro`, the settings and the ports.
- Each release has `docker-compose.yml` and `env.example` attached.
- The receiver prints a pairing QR code in its log at startup, with the link and the URL and secret to type by hand. Life Dashboard Companion scans it like the Home Assistant integration's code. Set `PUBLIC_URL` to the address your phone reaches the receiver on; `PAIRING_LOG=0` hides the block.
- `/pair` shows the same code as a page, only to your own network and not through a reverse proxy, or with `?token=` matching `PAIRING_TOKEN`. `?label=` gives each phone its own code. `PAIRING_PAGE=0` switches it off.
- Without `WEBHOOK_SECRET` there is no pairing code, because the apps refuse one; the log and the page suggest a new random secret.
- A read-only JSON API under `/api/` on the receiver's port, off until `API_TOKEN` is set: `phones`, `days`, `sleep`, `workouts`, `screen-time`, `series` and `trend`, with the token as a bearer token, ranges of up to 400 days and at most 5,000 rows per answer. [docs/api.md](docs/api.md) describes every endpoint.
- An optional MCP server, so a model you choose can read your history: a fourth image, `life-dashboard-mcp`, started with `--profile mcp` on port 8090 (`MCP_PORT`). It has six read-only tools (`list_phones`, `daily_summary`, `sleep_nights`, `workouts`, `trend`, `screen_time`) on the same queries as the API, and no tool that writes or takes SQL. Streamable HTTP needs `MCP_TOKEN` as a bearer token; stdio serves Claude Desktop on the same machine. [docs/mcp.md](docs/mcp.md) has the setup, also for a local model through Ollama.
- `dash_ro`, a database user that can only read the `dash` views, with read-only sessions and a 15-second statement timeout. The API and the MCP server read through it, never as the database owner. Its password is `DASH_DB_PASSWORD`.
- A Helm chart for Kubernetes, `charts/life-dashboard`, for Helm 3 and 4 on Kubernetes 1.29 or later: the receiver, Grafana with the six dashboards and the optional MCP server, with Postgres as a CloudNativePG `Cluster` (the default, with managed roles for `grafana_ro` and `dash_ro`, optional synchronous replication, backups to object storage through the Barman Cloud plugin, and restores), a bundled StatefulSet, or an external database. Secrets come from an existing Secret or are generated once and kept, each pod gets only the ones it uses, and the pods restart only when one really changes. The pods meet the `restricted` Pod Security Standard. The pairing block and `/pair` are off, Ingress and Gateway API routes send only `/webhook` to the receiver unless you open more, and the optional NetworkPolicies cover the database pods too, with DNS limited to the cluster DNS. `helm test` checks the receiver, the dashboards, the data source, the API and the MCP server. [docs/kubernetes.md](docs/kubernetes.md) explains it. Each release publishes the chart, with the release's version, to `oci://ghcr.io/owen282000/charts/life-dashboard`.
- `python pairing.py [label]` in the receiver's container prints the pairing block for one phone on demand, such as through `kubectl exec`, with the log block and the page both off.

### Changed

- `docker-compose.yml` uses the published images and no longer mounts files from the repository. The dashboards now live in the Grafana image under `/etc/grafana/dashboards`, so an upgrade brings the new ones along.
- `tools/upgrade-postgres.sh` also runs without a clone, from the folder with `docker-compose.yml`. The db image has a copy, and the guard's message says how to get it.
- On a Postgres where the receiver's user may not create or alter roles, such as CloudNativePG's app user, the receiver uses `grafana_ro` and `dash_ro` as they exist, says so in its log, and still grants them their reads. A user with `CREATEROLE` but no superuser, as on most managed Postgres services, creates them and sets their passwords as long as it created them itself. With Docker Compose nothing changes: it creates them and sets their passwords as before.
- The receiver image runs as user 65534 instead of root, like the MCP image, and both name the user by number. Docker Compose needs no change.

### Fixed

- A wrong password, a user that may not log in or a database that doesn't exist stops the receiver at once with the server's own message, instead of two minutes of waiting and `database unreachable`. While the database is out of reach, the log says why, once per reason.
- Each payload connects to Postgres with a 5-second timeout, so during a failover a request fails fast and the app sends it again, instead of hanging for half a minute.
- On `SIGTERM`, as in `docker stop` or a rollout, the receiver stops taking connections and gives the requests in flight up to 10 seconds to finish, so no payload is cut off halfway.
- On Postgres 16 and later, a database owner with `CREATEROLE` but no superuser, as on most managed Postgres services, can now create `grafana_ro` and `dash_ro`: the receiver names only the role attributes that user holds itself, which is all Postgres lets it name.

### Already in the stack

Everything the stack did before it had version numbers, now part of 1.0.0:

- A receiver that takes signed payloads (`X-Signature`, HMAC-SHA256) from the Android app 1.23.0 and the iOS app 1.6.0 at `/webhook/<label>`, one label per phone. It keeps every payload in a ledger, applies a payload that arrives twice once, never lets a late payload overwrite a newer one, applies the deletions the app reports, stores series sent per time window, and turns away bodies over 32 MB.
- Postgres 18 with one `records` table for every record type, and the `dash` schema of views that turns records into days, nights, hours and apps in your `TZ`, documented in [docs/views.md](docs/views.md). Numbered migrations run at every start.
- Grafana 13.2 with six dashboards in a **Life Dashboard** folder: the overview as the home page, Activity, Sleep, Heart and body, Screen time and Data and sync, with a **Phone** picker on each. Grafana reads through `grafana_ro`, a user that can only `SELECT`.
- `--profile demo`, which posts 60 days of made-up data for an Android phone and an iPhone through the real receiver.
- A guard that refuses to start Postgres 18 while the data is still in the Postgres 16 volume of earlier versions, and `tools/upgrade-postgres.sh`, which moves it over with a dump and a restore and leaves the old volume untouched.
- A day's totals and screen time replace the older figure for that day instead of adding a row.
- The pinned versions of Postgres, Grafana, Python and the receiver's packages are kept current by Dependabot, and CI runs the receiver's tests against a real Postgres.

[Unreleased]: https://github.com/owen282000/life-dashboard-stack/compare/1.3.1...HEAD
[1.3.1]: https://github.com/owen282000/life-dashboard-stack/compare/1.3.0...1.3.1
[1.3.0]: https://github.com/owen282000/life-dashboard-stack/compare/1.2.3...1.3.0
[1.2.3]: https://github.com/owen282000/life-dashboard-stack/compare/1.2.2...1.2.3
[1.2.2]: https://github.com/owen282000/life-dashboard-stack/compare/1.2.1...1.2.2
[1.2.1]: https://github.com/owen282000/life-dashboard-stack/compare/1.2.0...1.2.1
[1.2.0]: https://github.com/owen282000/life-dashboard-stack/compare/1.1.2...1.2.0
[1.1.2]: https://github.com/owen282000/life-dashboard-stack/compare/1.1.1...1.1.2
[1.1.1]: https://github.com/owen282000/life-dashboard-stack/compare/1.1.0...1.1.1
[1.1.0]: https://github.com/owen282000/life-dashboard-stack/compare/1.0.1...1.1.0
[1.0.1]: https://github.com/owen282000/life-dashboard-stack/compare/1.0.0...1.0.1
[1.0.0]: https://github.com/owen282000/life-dashboard-stack/releases/tag/1.0.0
