# Secrets from Infisical

Optional. Darkroom can fetch its secrets from your own [Infisical](https://infisical.com) each time the container starts, so they aren't kept in `.env` or in the container's settings. Without the credential file below nothing changes: the container starts as it always has and never contacts Infisical.

You need a machine identity in Infisical with Universal Auth, a client secret for it, and read access to the one project, environment and folder that hold Darkroom's secrets. Give it nothing else, and make one for each app.

**What it costs.** Every process in the container runs as the one user that has to read the credential file, and the file stays mounted while Darkroom runs. So the browser worker with its Chrome, and Syncthing, can read it, just as they can already read the secret key in `/data`: whatever takes over one of them can read everything that identity can. That is why the identity should be able to read Darkroom's folder and nothing else ([SECURITY.md](../../SECURITY.md)).

## Setting it up

1. **Write the credential file** with a text editor, named `infisical`, outside the folders mapped to `/data` and `/photos`:

   ```ini
   INFISICAL_UNIVERSAL_AUTH_CLIENT_ID=the client id
   INFISICAL_UNIVERSAL_AUTH_CLIENT_SECRET=the client secret
   ```

   The container runs as user 99, so that user has to be able to read it, and nobody else should (if you built the image with another `PUID`, use that one):

   ```sh
   sudo chown 99:100 infisical && sudo chmod 0400 infisical
   ```

2. **Mount it** at `/run/secrets/infisical` and say where your Infisical is.

   With Docker Compose, put the file beside `docker-compose.yml` and add these lines to the `darkroom` service, next to the ones it has:

   ```yaml
   services:
     darkroom:
       environment:
         INFISICAL_DOMAIN: https://infisical.example.com
         INFISICAL_PROJECT_ID: the project's id
       volumes:
         - ./infisical:/run/secrets/infisical:ro
   ```

   On Unraid the template has no entry for it, because Docker makes a folder where a mounted file is missing, so an entry nobody filled in could stop the container. Put the file on a disk or pool, for example at `/mnt/user/appdata/darkroom-infisical/infisical` (not on the flash drive, which can't give it to user 99), edit the container and choose **Add another Path, Port, Variable, Label or Device**: once for a **Path** with the container path `/run/secrets/infisical`, that file as the host path and **Read Only** as the access mode, and once for each **Variable**, `INFISICAL_DOMAIN` and `INFISICAL_PROJECT_ID`.

   | Variable | Default | What it does |
   | --- | --- | --- |
   | `INFISICAL_DOMAIN` | | Your Infisical's address, for example `https://infisical.example.com`. Required with the file |
   | `INFISICAL_PROJECT_ID` | | The id of the project that holds Darkroom's secrets. Required with the file |
   | `INFISICAL_ENVIRONMENT` | `prod` | The environment's slug |
   | `INFISICAL_SECRET_PATH` | `/` | The folder in it. Folders below it aren't read |

   They do nothing without the file. The container is on the host's network, where the names of other containers don't resolve, so give an address the host can reach. Use an `https://` address unless Infisical is on the same host: the credential is sent to it.

3. **Start it** (`docker compose up -d`, or Apply on Unraid). The log says how many secrets were read, never which or what.

A secret in Infisical has the name of the variable it sets, such as `DARKROOM_SECRET_KEY`, `DATABASE_URL`, `PGPASSWORD`, `OIDC_CLIENT_SECRET`, `IMMICH_ADMIN_KEY` or `RESEND_API_KEY` (sealed, as in [alerts-email.md](alerts-email.md)), and wins over a variable of the same name on the container. `PATH`, `HOME` and names starting with `PYTHON`, `LD_` or `INFISICAL_` are ignored, and only the app gets Darkroom's secrets: the init starts the browser worker, the remote viewer and Syncthing without them, and hands a name Darkroom doesn't know to nobody. Keep `DARKROOM_HOST` and `TZ` as ordinary variables. A secret you change in Infisical takes effect at the next restart of the container.

## Moving an existing install

The order matters: `DARKROOM_SECRET_KEY` opens what Darkroom has sealed, and a different one can't read it.

1. Stop the container and back up the appdata folder, and the database if it is PostgreSQL ([Backup and restore](one-container.md#backup-and-restore)).
2. Copy the values you use now into Infisical under the same names, exactly as they are and without any quotes around them: `DARKROOM_SECRET_KEY` and `DATABASE_URL` first, then the others, such as `OIDC_CLIENT_SECRET` and `IMMICH_ADMIN_KEY`. If you never set `DARKROOM_SECRET_KEY`, your key is the file `secret-key` in the appdata folder: leave it there, and don't add a key to Infisical. If you never set `DATABASE_URL`, your database is `darkroom.db` there: leave it unset.
3. Mount the credential file and start Darkroom as above, with the old variables still in place. Check that the log says the secrets were read, and that your people, accounts and saved Immich keys are still there.
4. Remove the old variables from `.env` (on Unraid, empty them in the container's settings) and recreate the container. The lines under `environment:` in `docker-compose.yml` can stay: a value Infisical has wins over the empty one they pass. `POSTGRES_PASSWORD` stays in `.env` if you use the Compose file's `postgres` service, which doesn't read Infisical.

To go back, put the variables back and remove the mount.

## When Infisical can't be reached

Darkroom never starts without its secrets. It keeps trying, waiting up to a minute between tries, and starts by itself once Infisical answers. Until then nothing in the container runs, so after a few minutes Docker shows it as unhealthy. A running Darkroom doesn't need Infisical until its next restart.

| The log says | Look at |
| --- | --- |
| No usable answer from Infisical | Whether Infisical is running, `INFISICAL_DOMAIN`, and that the container can reach it |
| answered the sign-in with HTTP 401 or 403 | The client id and secret in the credential file. After changing it, run `docker compose up -d --force-recreate darkroom`, or restart the container on Unraid |
| answered the request for secrets with HTTP 403 or 404 | `INFISICAL_PROJECT_ID`, the environment, the path, and what the machine identity may read |
| has no secrets to use | The environment and the path |
| Darkroom didn't start | The rest of that line: a setting or a file to correct. The container stops; if Docker starts it again, it says the same until you do |

Two more checks keep a missing secret from looking like an empty Darkroom:

- **No `DATABASE_URL` in Infisical or on the container.** Darkroom then uses `darkroom.db` in the data folder, as without Infisical, and the log says so. If the data folder is empty, this is a new install, and the log says that. If the folder is in use but has no Darkroom database in it, Darkroom doesn't start, since it would open an empty one: add `DATABASE_URL` to Infisical. A new install whose first start was cut short can end up there too: set `DATABASE_URL` to `sqlite:////data/darkroom.db`. If you moved from SQLite to PostgreSQL, take the old `darkroom.db` out of the data folder, or a missing `DATABASE_URL` opens that one.
- **No `DARKROOM_SECRET_KEY` and no `secret-key` file.** A new install makes its own key, as always. When something is already sealed, the app refuses to start rather than make a new key, and says so in the log ([runbook](../runbook.md#the-secret-key)).

## Running commands

A command given to a new container (`docker compose run`) fetches the secrets by itself. `docker compose exec`, `docker exec` and Unraid's console start a command beside the running app, without them, so put `python with_secrets.py` in front of the `python run.py` that these pages name:

```sh
docker compose exec darkroom python with_secrets.py python run.py check-config
```

Without it, a command that needs `DATABASE_URL` from Infisical looks for the database in the data folder instead and finds none.
