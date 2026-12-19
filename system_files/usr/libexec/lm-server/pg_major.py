"""pg_major: moves a Postgres container's data to a newer major version by
dump and restore -- for image_sources.py, which follows a source naming one.

A quadlet opts in with

    Label=lm-server.migrate=postgres
    Environment=PGDATA=/var/lib/postgresql/data

PGDATA must be the target of a Volume= of its own, and set: Postgres 18+
images default to /var/lib/postgresql/<major>/docker, so without it every
major would look in another folder. upgrade(), with the services running on
the old image:

  1. checks the free space (twice the data, plus 1 GiB), the new image's
     extensions, then stops the services using the database (its pod, or its
     unit and what requires it)
  2. a throw-away container of the old image on the data folder (no network)
     dumps the roles and every database (pg_dumpall --roles-only, pg_dump
     --create) into <folder>.pg<old>-<time>/dump. An extension the new image
     doesn't have is dropped first if nothing uses it (pgvecto.rs, `vectors`,
     after Immich moved to VectorChord); if something does, it stops here
  3. the data folder moves to <folder>.pg<old>-<time>/data, an empty one
     takes its place; a throw-away container of the new image initialises it
     and restores the dumps from the dump folder, mounted read-only (psql -f,
     ON_ERROR_STOP: any error stops it), then ANALYZE. Not through `podman
     exec -i`: conmon writes container stdin non-blocking and drops what
     doesn't fit ("Failed to write to fd container stdin: Resource
     temporarily unavailable"), so a big dump arrives with holes
  4. the drop-in naming the new image is written, the services start, and
     the database must accept connections

On any failure everything is put back (folder, drop-in) and the services
start again on the old image. A failed upgrade to an image isn't retried
until its marker, /var/lib/lm-server/pg-upgrade/<container>.failed, is
removed (or the source names another image): otherwise every update would
stop the service again for nothing. <folder>.pg<old>-<time> stays after a
successful one, the old cluster as it was plus its dump: delete it once the
new one works.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

LABEL = "lm-server.migrate"
STATE = "/var/lib/lm-server/pg-upgrade"
READY_TIMEOUT = 900
DUMP_MOUNT = "/lm-server-dump"
# Immich's restore guide: pg_dump empties search_path, and then the vector
# types and operators (in public) aren't found when its indexes are rebuilt.
# Applied as the dump is written, so the kept dump restores as it is.
SEARCH_PATH = (
    b"SELECT pg_catalog.set_config('search_path', '', false);",
    b"SELECT pg_catalog.set_config('search_path', 'public, pg_catalog', true);",
)


def log(msg):
    print(f"lm-server: {msg}", file=sys.stderr, flush=True)


def run(*cmd, timeout=300):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def sh(*cmd, timeout=300):
    """stdout of cmd, or RuntimeError with its stderr."""
    r = run(*cmd, timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:4])}: {(r.stderr or r.stdout).strip()[-1500:]}")
    return r.stdout


def major(image):
    """Postgres major of an image: its tag's part before the first "-" (14 of
    14-vectorchord0.4.3-pgvectors0.2.0), or None."""
    tag = image.split("@", 1)[0].rpartition(":")[2]
    head = tag.split("-", 1)[0]
    return int(head) if head.isdigit() else None


def marker(container):
    return os.path.join(STATE, f"{container}.failed")


def failed_before(container, image):
    """The image an earlier upgrade of the container failed to, if it's this one."""
    try:
        with open(marker(container), encoding="utf-8") as f:
            return f.readline().strip() == image
    except OSError:
        return False


def du(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def dependents(unit):
    """The units to stop so nothing uses the database: its pod, or the unit
    and what requires it."""
    binds = sh("systemctl", "show", "-p", "BindsTo", "--value", unit).split()
    pods = [u for u in binds if u.endswith("-pod.service")]
    if pods:
        return pods
    return sh("systemctl", "show", "-p", "RequiredBy", "--value", unit).split() + [unit]


def extensions(image):
    """Extensions the image has (its .control files), or None if unknown."""
    r = run("podman", "run", "--rm", "--network", "none", "--entrypoint", "sh", image,
            "-c", 'ls "$(pg_config --sharedir)/extension"', timeout=300)
    if r.returncode:
        return None
    return {n[:-len(".control")] for n in r.stdout.split() if n.endswith(".control")}


class Pg:
    """A throw-away Postgres container on a data folder, without network."""

    def __init__(self, name, image, data, pgdata, env, user, dumps=None):
        """dumps: a folder to mount read-only at DUMP_MOUNT, for restore()."""
        self.name, self.user = name, user
        fd, self.envfile = tempfile.mkstemp(prefix="lm-server-pg-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(f"{k}={v}\n" for k, v in env.items())
        mounts = ["-v", f"{data}:{pgdata}:Z"]
        if dumps:
            mounts += ["-v", f"{dumps}:{DUMP_MOUNT}:ro,Z"]
        try:
            run("podman", "rm", "-f", "--ignore", name, timeout=120)
            sh("podman", "run", "-d", "--name", name, "--network", "none", "--shm-size", "256m",
               "--env-file", self.envfile, "-e", f"PGDATA={pgdata}", *mounts,
               image, timeout=1800)
            wait_ready(name, user, own=True)
        except BaseException:
            self.close()
            raise

    def query(self, sql, db="postgres"):
        return sh("podman", "exec", self.name, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                  "-U", self.user, "-d", db, "-c", sql).strip()

    def dump(self, path, *cmd, skip=None):
        """cmd's output into path, line by line (bytes: any encoding), without
        the lines skip matches and with SEARCH_PATH applied."""
        with open(path, "wb") as f, tempfile.TemporaryFile() as err:
            p = subprocess.Popen(("podman", "exec", self.name, *cmd),
                                 stdout=subprocess.PIPE, stderr=err)
            for line in p.stdout:
                if skip is None or not skip(line):
                    f.write(line.replace(*SEARCH_PATH))
            if p.wait():
                err.seek(0)
                raise RuntimeError(f"{cmd[0]}: {err.read().decode(errors='replace').strip()[-1500:]}")

    def restore(self, path):
        """Restores a dump from the mounted dump folder (any error stops it)."""
        r = run("podman", "exec", "-u", "root", self.name, "psql", "-Xq", "-v", "ON_ERROR_STOP=1",
                "-U", self.user, "-d", "postgres", "-f", f"{DUMP_MOUNT}/{os.path.basename(path)}",
                timeout=None)
        if r.returncode:
            raise RuntimeError(f"restoring {os.path.basename(path)}: {r.stderr.strip()[-1500:]}")

    def close(self):
        run("podman", "stop", "-t", "300", self.name, timeout=600)
        run("podman", "rm", "-f", "--ignore", self.name, timeout=120)
        try:
            os.unlink(self.envfile)
        except OSError:
            pass


def wait_ready(name, user, own=False):
    """Until the container's Postgres runs for real. During initialisation the
    entrypoint's temporary server listens on no address: that one doesn't count."""
    deadline = time.monotonic() + READY_TIMEOUT
    while True:
        r = run("podman", "exec", name, "psql", "-XAtq", "-U", user, "-d", "postgres",
                "-c", "SHOW listen_addresses", timeout=60)
        if r.returncode == 0 and r.stdout.strip():
            return
        if own and run("podman", "inspect", "-f", "{{.State.Running}}", name).stdout.strip() != "true":
            logs = run("podman", "logs", "--tail", "20", name).stderr.strip()
            raise RuntimeError(f"Postgres in {name} exited: {logs[-1500:]}")
        if time.monotonic() > deadline:
            raise RuntimeError(f"Postgres in {name} not ready after {READY_TIMEOUT}s")
        time.sleep(3)


def upgrade(c, image, dropin, text):
    """Moves container c (dict: container, image, image_id, unit) to image, a
    newer Postgres major, and writes text to its drop-in. RuntimeError, with
    everything put back, if it fails."""
    name, old, new = c["container"], major(c["image"]), major(image)
    data_c = json.loads(sh("podman", "container", "inspect", name))[0]
    env = dict(e.split("=", 1) for e in data_c["Config"]["Env"] if "=" in e)
    pgdata = env.get("PGDATA", "")
    data = next((m["Source"] for m in data_c.get("Mounts") or []
                 if m.get("Destination") == pgdata and m.get("Type") == "bind"), None)
    if not data:
        raise RuntimeError(f"PGDATA ({pgdata or 'unset'}) is not a Volume= of its own -- set it in the quadlet")
    data = data.rstrip("/")
    user = env.get("POSTGRES_USER") or "postgres"
    pg_env = {k: v for k, v in env.items() if k.startswith("POSTGRES_")}

    size = du(data)
    free = shutil.disk_usage(os.path.dirname(data)).free
    if free < 2 * size + (1 << 30):
        raise RuntimeError(f"not enough space next to {data} for the upgrade: "
                           f"{free >> 20} MiB free, {(2 * size + (1 << 30)) >> 20} MiB needed")
    have = extensions(image)
    units = dependents(c["unit"])
    keep = f"{data}.pg{old}-{time.strftime('%Y%m%dT%H%M%S')}"
    log(f"{name}: Postgres {old} -> {new} (dump and restore, the old cluster kept in {keep}); stopping {' '.join(units)}")

    moved = switched = False
    prev = None
    pg = None
    try:
        sh("systemctl", "stop", *units, timeout=900)
        os.mkdir(keep, 0o700)
        os.mkdir(os.path.join(keep, "dump"), 0o700)

        pg = Pg(f"lm-server-pg{old}-dump", c["image_id"], data, pgdata, pg_env, user)
        dbs = pg.query("SELECT datname FROM pg_database WHERE NOT datistemplate"
                       " AND datname <> 'postgres' ORDER BY 1").splitlines()
        for db in dbs:
            used = set(pg.query("SELECT extname FROM pg_extension", db).splitlines())
            for ext in sorted(used - have) if have is not None else ():
                r = run("podman", "exec", pg.name, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                        "-U", user, "-d", db, "-c", f'DROP EXTENSION "{ext}"')
                if r.returncode:
                    raise RuntimeError(f"database {db} uses the extension {ext}, which {image} doesn't have: "
                                       f"{r.stderr.strip()[-500:]}")
                log(f"{name}: {db}: dropped the extension {ext} (unused, not in Postgres {new})")
        # The superuser already exists in the new cluster (from the environment).
        own = re.compile(rb'^(CREATE|ALTER) ROLE "?' + re.escape(user.encode()) + rb'"?[ ;]')
        dumps = [os.path.join(keep, "dump", "roles.sql")]
        pg.dump(dumps[0], "pg_dumpall", "-U", user, "--roles-only", skip=own.match)
        for i, db in enumerate(dbs):
            dumps.append(os.path.join(keep, "dump", f"{i:02d}-{re.sub(r'[^A-Za-z0-9_.-]', '_', db)}.sql"))
            pg.dump(dumps[-1], "pg_dump", "-U", user, "--create", "-d", db)
            log(f"{name}: dumped {db} ({os.path.getsize(dumps[-1]) >> 20} MiB)")
        pg.close()
        pg = None

        os.rename(data, os.path.join(keep, "data"))
        moved = True
        os.mkdir(data, 0o700)
        # Its superuser comes from the environment, as on a fresh install;
        # no POSTGRES_DB: the dumps create the databases.
        pg = Pg(f"lm-server-pg{new}-restore", image, data, pgdata, dict(pg_env, POSTGRES_DB="postgres"), user,
                dumps=os.path.join(keep, "dump"))
        for path in dumps:
            pg.restore(path)
            log(f"{name}: restored {os.path.basename(path)}")
        sh("podman", "exec", pg.name, "vacuumdb", "-q", "-U", user, "--all", "--analyze-only", timeout=None)
        pg.close()
        pg = None

        try:
            with open(dropin, encoding="utf-8") as f:
                prev = f.read()
        except FileNotFoundError:
            prev = None
        os.makedirs(os.path.dirname(dropin), exist_ok=True)
        with open(dropin, "w", encoding="utf-8") as f:
            f.write(text)
        switched = True
        sh("systemctl", "daemon-reload", timeout=300)
        run("systemctl", "reset-failed", *units, c["unit"])
        sh("systemctl", "start", *units, c["unit"], timeout=1800)
        wait_ready(name, user)
    except BaseException as ex:
        log(f"{name}: upgrade to Postgres {new} failed: {ex} -- putting Postgres {old} back")
        if pg is not None:
            pg.close()
        problems = rollback(c["unit"], units, data, keep, new, moved, switched, dropin, prev)
        try:
            os.makedirs(STATE, exist_ok=True)
            with open(marker(name), "w", encoding="utf-8") as f:
                f.write(f"{image}\n{ex}\n")
        except OSError:
            pass
        msg = f"upgrade to Postgres {new} failed ({ex}); "
        msg += ("back on Postgres " + str(old)) if not problems else ("ROLLBACK INCOMPLETE: " + "; ".join(problems))
        raise RuntimeError(msg + f" -- not tried again until {marker(name)} is removed") from None

    try:
        os.unlink(marker(name))
    except OSError:
        pass
    log(f"{name}: now on Postgres {new}. The old cluster and its dump are in {keep}: delete it once all is well")


def rollback(unit, units, data, keep, new, moved, switched, dropin, prev):
    """Folder and drop-in as they were, the services started. The steps that failed."""
    problems = []

    def step(what, *cmd, **kw):
        try:
            sh(*cmd, **kw)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as ex:
            problems.append(f"{what}: {ex}")

    if moved or switched:
        step("stop", "systemctl", "stop", *units, unit, timeout=900)
    if switched:
        try:
            if prev is None:
                os.unlink(dropin)
            else:
                with open(dropin, "w", encoding="utf-8") as f:
                    f.write(prev)
        except OSError as ex:
            problems.append(f"drop-in {dropin}: {ex}")
        step("daemon-reload", "systemctl", "daemon-reload")
    if moved:
        try:
            if os.path.exists(data):
                os.rename(data, os.path.join(keep, f"data-pg{new}-failed"))
            os.rename(os.path.join(keep, "data"), data)
        except OSError as ex:
            problems.append(f"data folder (the old one is {keep}/data): {ex}")
    elif os.path.isdir(keep):
        shutil.rmtree(keep, ignore_errors=True)  # only a partial dump: the data never moved
    run("systemctl", "reset-failed", *units, unit)
    step("start", "systemctl", "start", *units, unit, timeout=1800)
    for p in problems:
        log(f"error: rollback: {p}")
    return problems
