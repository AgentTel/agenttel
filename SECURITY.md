# Security Policy

## Reporting a vulnerability

Please report vulnerabilities privately, not in a public issue or pull request.
Use GitHub's private vulnerability reporting: open the **Security** tab of this
repository and choose **Report a vulnerability**.

Include what you found, how to reproduce it, and the version or commit you
tested. We'll acknowledge your report and agree on a fix and a disclosure date
with you. We credit reporters in the security advisory unless you ask us not
to.

## Supported versions

AgentTel is pre-1.0. Security fixes land on `main` and in the next release;
older releases are not patched. Until there is a release, run `main`.

## Secrets

AgentTel does not ship with shared default secrets. On first start:

| Secret | If you set it | If you leave it unset |
|--------|---------------|------------------------|
| `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `CLICKHOUSE_PASSWORD` (the stores, with Docker Compose) | Used as is, each on its own. | A random password is generated for that store and kept in a file on a Docker volume. See [Store passwords](#store-passwords). |
| `JWT_SECRET_KEY` (signs login tokens) | Used as is. It must be at least 32 bytes (`openssl rand -hex 32` gives 64); a shorter or blank one, or a known placeholder such as `change-me-in-production`, is refused at startup. | A random secret is generated, stored in the `platform_secrets` table and reused on every restart and by every worker. |
| `DEFAULT_ADMIN_PASSWORD` (first `admin` account) | Used for the `admin` account, which is created only when no users exist yet. It must have at least 12 characters, not one character repeated, and at most 72 bytes; a weaker one, or `admin`, is refused at startup. | A random password is generated and printed once in the backend log. If it's lost, `docker compose exec backend agenttel reset-password admin` sets and prints a new one. |

Authentication is on by default (`AUTH_ENABLED=true`). Turn it off only for
local development.

The LLM API key you save in Settings is encrypted at rest with a key derived
from `JWT_SECRET_KEY`. If you change `JWT_SECRET_KEY` later, existing logins
end and the saved LLM key can no longer be decrypted, so enter it again in
Settings. Installs upgrading from a version that used a placeholder secret
are migrated automatically: the key is decrypted with the old placeholder and
re-encrypted with the new secret.

Anyone who can read the database, or a dump of it, can read the generated JWT
secret and with it decrypt the saved LLM key, so treat database access and
backups as sensitive. To keep the secret outside the database, set
`JWT_SECRET_KEY` yourself in `.env` (for example `openssl rand -hex 32`).
Set it before the first start.
Notification channel secrets are stored unencrypted: Slack webhook URLs,
webhook headers and signing secrets, an email channel's SMTP password, and a
PagerDuty channel's integration key.

**AWS Secrets Manager.** `JWT_SECRET_KEY` and `LLM_API_KEY` can be a Secrets
Manager ARN (`arn:aws:secretsmanager:…`), and so can `DATABASE_URL`,
`REDIS_URL` and `CLICKHOUSE_ADMIN_PASSWORD` outside Docker Compose. The backend
fetches each one with boto3 when it starts, so it needs AWS credentials, which
Docker Compose doesn't pass it. An ARN that can't be fetched stops startup,
with an error naming the setting and why.

**Tool arguments and answers.** What the audit log and approval requests keep of
an external MCP tool call's arguments and answer is redacted, but redaction is
best effort, like an error tracker's scrubbing: it can't recognise every shape a
secret takes. Keep secrets in the MCP server's own configuration, not in tool
arguments.

### Store passwords

`docker compose up` runs a one-shot `secrets-init` service
(`deploy/secrets/init.sh`) before Postgres, Redis and ClickHouse start. There is
nothing to run yourself. For each password, separately, the first of these that
applies:

1. It's set in `.env` or the environment: that value.
2. There's a password on file already: it's kept, through restarts and through
   containers being removed and recreated.
3. The store's volume has data but there's no password on file: the install is
   from before passwords were generated, so it keeps the old shared default
   rather than being locked out, and says so with a `WARNING` in
   `docker compose logs secrets-init` on every start.
4. Otherwise a new random password.

Each password is a file on its own volume (`postgres-secret`, `redis-secret`,
`clickhouse-secret`), mounted read-only only into the services that use it. The
files are readable by root and one group: the backend and ingest run non-root in
that group, and the stores read theirs as root before dropping to their own user.
Ingest has no ClickHouse admin password. Generated passwords aren't in
`docker inspect` or any log. To see one:

```bash
docker compose exec postgres cat /run/secrets/postgres/password    # likewise redis, clickhouse
```

**To change a password, or to move off an old default:** Postgres keeps its
password in its data, so change it there first. Redis and ClickHouse need only
the second step.

```bash
docker compose exec postgres psql -U agenttel -d agenttel -c '\password agenttel'   # asks for it twice
# In .env: POSTGRES_PASSWORD=<new>, REDIS_PASSWORD=<new>, CLICKHOUSE_PASSWORD=<new>
docker compose up -d    # restarts what uses them
```

A value later taken out of `.env` stays on file, so the store keeps working.
Changing `POSTGRES_PASSWORD` without the `ALTER USER` leaves the backend unable
to log in.

**Backups.** The `postgres-backup` service writes dumps to `./backups` on the
host. `docker compose down -v` leaves them there, so delete them by hand when
you want them gone. [README.md](README.md#back-up-restore-upgrade) has the
steps to restore one, into the same install or a new one. A `pg_dump` backup
holds no store password, so the install it's restored into keeps its own
[store passwords](#store-passwords) (`POSTGRES_PASSWORD`, `REDIS_PASSWORD` and
`CLICKHOUSE_PASSWORD`). Anything connecting to Postgres over the network needs
the password of the install it connects to. Everything in the database comes
from the dump, including accounts and their passwords, ingest keys, the
passwords of the ClickHouse ingest and reader users, notification channel
secrets, and the saved LLM key and, unless you set `JWT_SECRET_KEY` yourself,
the JWT secret that decrypts it. In a new install, the quickstart key is made
again at start, and the dump's one is revoked. An install with
`JWT_SECRET_KEY` set in `.env` keeps using that instead of the dump's JWT
secret. If the JWT secret after a restore isn't the one the dump was made
with, the saved LLM key can no longer be decrypted, so enter it again in
Settings. Keep a dump as carefully as the database. A copied
Postgres volume is different: it keeps the password it was made with, and
without its password file `secrets-init` falls back to the old default and the
backend can't log in. Keep the password somewhere safe if you copy volumes, and
set `POSTGRES_PASSWORD` to it on the new machine.

**A lost password volume.** With nothing on file, a store that has data goes to
its old default, and the `WARNING` above appears. Redis and ClickHouse keep
working on it, so set a new password for each as above. Postgres still expects
the password it had, so the backend can't log in. Set a new one over the local
socket, which needs no password, then put it in `.env`:

```bash
docker compose exec postgres psql -U agenttel -d agenttel -c '\password agenttel'   # asks for it twice
# In .env: POSTGRES_PASSWORD=<new>
docker compose up -d
```

`docker compose down -v` deletes these volumes with the data, and the next start
generates new passwords.

## Accounts

- **Sign-up is off** (`SIGNUP_ENABLED=false`). An admin adds teammates in
  **Settings → Team**, which shows each new account's generated password once.
  Turn sign-up on only for multi-tenant hosting: every sign-up creates a new
  tenant on your server.
- **Failed sign-ins are limited however many arrive at once.** Each attempt
  is counted before its password is checked, in one step, so requests sent
  at once get no more tries than the same requests one after another. A
  count lasts 15 minutes from its first attempt. Refused attempts get 429
  with `Retry-After` and no password check.
  - **An account is paced.** Past 10 attempts at one account from any
    clients (its username and email count as one), each attempt sets a time
    the next may not come before: half a second after it, doubling, at most
    4 seconds. So an account gets about 225 guesses in 15 minutes however
    many addresses send them. A person who waits a few seconds and types the
    right password signs in, unless someone is guessing without pause: they
    can take each opening first, and the real user gets 429 while they do.
  - **A client** (its address, read through `TRUSTED_PROXIES`; an IPv6
    address by its /64) gets at most 4 password checks running at once in
    each process, so it can't fill the 50 places every sign-in needs, and
    100 attempts in 15 minutes on any accounts. One account from one client
    gets 10. None of these touch another client: a right password from
    another address still works. Behind a proxy that isn't in
    `TRUSTED_PROXIES`, everyone is that proxy's one address and shares them.
  - A right password forgets the account's counts from every client, and
    takes its own attempt off the client's count. A password change forgets
    the account's counts too. `agenttel reset-password` forgets them in Redis
    and says so; without Redis it can't reach the backend's own memory and
    says that instead (those counts clear when the backend restarts); with a
    Redis that doesn't answer it exits with 2.
  - A name nobody has is counted by the lookup's own rule. A username can't
    have an `@` and an email always has one, so a name with an `@` is an
    email, ignoring capitals and spaces, and one without is a username,
    exactly as typed. (A user made before usernames refused an `@` can still
    have one.) One thing the counts can tell: someone who fails at a
    username until it's refused, then tries an email, learns whether the two
    are one account, and so that it exists.
  - With Redis, every instance shares the counts and paces by Redis's clock.
    Without it, or while it doesn't answer, each process counts on its own.
- **Requests without a login are limited to 600 a minute for each client,**
  sign-in and sign-up included, so one client can't use up everyone's.
- **Sign-up is limited to 5 an hour for each client,** and a client that sends
  60 unknown ingest keys in a minute gets 429, for the rest of that minute,
  for any key the ingest process hasn't seen in the last minute. These limits count a
  request under the address it came from. `X-Forwarded-For` is believed only from a
  proxy listed in `TRUSTED_PROXIES` (host names, addresses or CIDRs), read
  from the right, so what a client writes to the left of the address its
  proxy saw is never read; `*` and a `/0` are ignored. The backend and the
  ingest service each read `TRUSTED_PROXIES`, and docker-compose.yml gives
  both the same list: the bundled `frontend`. A proxy you put in front of AgentTel has to
  be added to it, and has to set or append the header itself; otherwise
  everyone behind it shares one count. Compose publishes port 3000 on
  127.0.0.1 only, so a proxy on the host reaches nginx from the Docker
  network's gateway: people get their own limit once you add that gateway's
  address. That also believes the header from anyone who can reach port 8000,
  or ingest's 4318, on the host, so it's safe only while both are published on
  127.0.0.1 and the host's users are trusted. Outside Docker, uvicorn itself already believes
  the header from 127.0.0.1 and ::1; that doesn't change.
- **A read-only demo is off** (`READ_ONLY_DEMO=false`). Turned on, anyone who
  can open the web app is a viewer of the install's own tenant, without
  signing in. Every request that would change something is refused, except
  signing in and telemetry ingest; the agents carry on. It needs
  `AUTH_ENABLED=true`. Turn it on only for an install whose data you mean to
  show.
- Anyone signed in can change their own password (the key icon next to
  **Sign out**). With shell access to the host,
  `docker compose exec backend agenttel reset-password <username>` sets a new one.
  Either way, every sign-in made with the old password ends: its login tokens
  and live sockets are refused. The tab that changed it carries on with a new
  token. The user's API keys keep working, as they don't depend on the
  password: delete them (`DELETE /api/auth/api-keys/{id}`), or deactivate the
  user, to cut those off too.
- Roles: **viewer** reads, **operator** also approves agent actions, **admin**
  also manages the team and settings. An API key can't have a higher role than
  its owner, and is capped by the owner's current role, so demoting a user also
  demotes their keys.
- An admin manages only their own tenant. Listing tenants, suspending them and
  setting their request rate limits needs an admin of the install's own
  (`default`) tenant, and so does changing or testing the LLM settings: one
  provider, base URL and key for the whole install, and the base URL decides
  where the key is sent.
- **A suspended tenant is shut out.** Its users can't sign in, and their login
  tokens, API keys and ingest keys get 403, until it's resumed. Its open live
  sockets close, and its agents stop. Another instance applies a suspension
  within 10 seconds. The install's own tenant can't be suspended.

## TLS

Compose serves plain HTTP on 127.0.0.1:3000. For anyone on another machine,
put your own TLS proxy in front of port 3000 and keep 3000 on 127.0.0.1. Have
the proxy send `Strict-Transport-Security: max-age=31536000; includeSubDomains`,
so a browser never falls back to HTTP; the bundled nginx doesn't, as it serves
plain HTTP. Add the proxy to `TRUSTED_PROXIES` (see [Accounts](#accounts)).
