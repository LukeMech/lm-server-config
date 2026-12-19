#!/usr/bin/python3
"""image_sources.py [--apply]: containers whose image is the one a file upstream names.

A quadlet opts in with a label on its container:

    Label=lm-server.source=https://github.com/immich-app/immich/releases/download/{immich-server}/docker-compose.yml

{<container>} is the version (org.opencontainers.image.version) that container
runs now, so e.g. Immich's database follows the release of the Immich server
that auto-update brought in. The image is the first `image:` in that file of
the same repository as the container's (its tag; a digest there is dropped).
A different major -- the tag's part before the first "-", e.g. Postgres 14 --
needs its data moved: a container labelled lm-server.migrate=postgres gets a
newer major by dump and restore (pg_major.py: the service stops meanwhile, and
on any failure is put back as it was); any other is left as it is, with a
warning. A version set in lm-server.toml (`versions = { ... }`, a drop-in of
its own) wins over the source.

Without --apply: what each such container runs and what its source names.
--apply: a container behind its source gets the source's image as a quadlet
drop-in, /etc/containers/systemd/<unit>.d/image-source.conf, pulled before
its service is restarted.
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import urllib.request

import pg_major

LABEL = "lm-server.source"
DROPIN = "image-source.conf"
VERSION_LABELS = ("org.opencontainers.image.version", "version")
IMAGE_LINE = re.compile(r"""^\s*image:\s*["']?([^\s"'#]+)""", re.M)


def run(*cmd, timeout=300):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def split(image):
    """repo, tag of an image reference (a digest dropped)."""
    image = image.split("@", 1)[0]
    repo, _, tag = image.rpartition(":")
    if not repo or "/" in tag:
        return image, "latest"
    return repo, tag


def versions(items):
    """{container name: version its image is labelled with} of the containers
    (dicts with container, image_id) -- read like `lm-server containers` does."""
    ids = sorted({c["image_id"] for c in items if c.get("image_id")})
    out = run("podman", "image", "inspect", *ids, timeout=60) if ids else None
    labels = {}
    if out is not None and out.stdout.strip():
        for data in json.loads(out.stdout) or []:
            for i in ids:
                if data.get("Id", "").startswith(i) or i.startswith(data.get("Id") or "-"):
                    labels[i] = data.get("Labels") or data.get("Config", {}).get("Labels") or {}
    result = {}
    for c in items:
        lab = labels.get(c.get("image_id"), {})
        result[c["container"]] = next((lab[k] for k in VERSION_LABELS if lab.get(k)), "")
    return result


def resolve(template, vers):
    """The source URL with {<container>} filled in, or raise if one isn't known."""
    def fill(m):
        if not vers.get(m.group(1)):
            raise RuntimeError(f"version of {m.group(1)} unknown (no such container, or its image has no version label)")
        return vers[m.group(1)]
    return re.sub(r"\{([^}]+)\}", fill, template)


def wanted(url, image):
    """The image of the same repository that the file at url names."""
    with urllib.request.urlopen(url, timeout=30) as r:
        text = r.read().decode()
    repo, tag = split(image)
    for ref in IMAGE_LINE.findall(text):
        r_repo, r_tag = split(ref)
        if r_repo == repo:
            return f"{repo}:{r_tag}"
    raise RuntimeError(f"no {repo} image in the source")


def pinned(unit):
    """The container's image is set in lm-server.toml (a drop-in other than ours)."""
    d = f"/etc/containers/systemd/{unit.removesuffix('.service')}.container.d"
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".conf") and n != DROPIN)
    except OSError:
        return False
    for n in names:
        with open(os.path.join(d, n), encoding="utf-8") as f:
            if re.search(r"^Image=", f.read(), re.M):
                return True
    return False


def major_change(c):
    """For a source naming another major: "" if apply() moves the data there
    (sets c["migrate"]), else why it's left as it is."""
    old_tag, new_tag = split(c["image"])[1], split(c["wanted"])[1]
    if old_tag.split("-", 1)[0] == new_tag.split("-", 1)[0]:
        return ""
    if c["labels"].get(pg_major.LABEL) != "postgres":
        return f"source names {c['wanted']} -- another major, migrate by hand"
    old, new = pg_major.major(c["image"]), pg_major.major(c["wanted"])
    if old is None or new is None or new < old:
        return f"source names {c['wanted']} -- not a newer Postgres major than {old_tag}"
    if pg_major.failed_before(c["container"], c["wanted"]):
        return (f"upgrade to {c['wanted']} failed before (see the journal) -- "
                f"remove {pg_major.marker(c['container'])} to try again")
    c["migrate"] = True
    return ""


def check(items, fetch=True):
    """Fills in source/wanted/pinned/error/migrate of each container dict
    (container, image, image_id, unit, labels) that has a source. fetch=False:
    only the source's URL."""
    sourced = [c for c in items if (c.get("labels") or {}).get(LABEL)]
    if not sourced:
        return []
    vers = versions(items)
    for c in sourced:
        c["source"], c["wanted"], c["error"], c["migrate"] = "", "", "", False
        c["pinned"] = pinned(c["unit"])
        try:
            c["source"] = resolve(c["labels"][LABEL], vers)
            if fetch and not c["pinned"]:
                c["wanted"] = wanted(c["source"], c["image"])
                why = major_change(c)
                if why:
                    c["wanted"] = ""
                    raise RuntimeError(why)
        except (RuntimeError, OSError, ValueError) as ex:
            c["error"] = str(ex)
    return sourced


def containers():
    out = run("podman", "ps", "-a", "--format", "json", timeout=60)
    if out.returncode:
        raise RuntimeError(out.stderr.strip() or "podman ps failed")
    return [{
        "container": (c.get("Names") or [""])[0],
        "image": c.get("Image", ""),
        "image_id": c.get("ImageID", ""),
        "unit": (c.get("Labels") or {}).get("PODMAN_SYSTEMD_UNIT", ""),
        "labels": c.get("Labels") or {},
    } for c in json.loads(out.stdout or "[]")]


def apply(c):
    unit = c["unit"].removesuffix(".service")
    path = f"/etc/containers/systemd/{unit}.container.d/{DROPIN}"
    pull = run("podman", "pull", "-q", c["wanted"], timeout=1800)
    if pull.returncode:
        raise RuntimeError(f"pull {c['wanted']}: {pull.stderr.strip()}")
    text = f"# lm-server: the image {c['source']} names\n[Container]\nImage={c['wanted']}\n"
    if c["migrate"]:
        pg_major.upgrade(c, c["wanted"], path, text)  # restarts it too
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    for cmd in (("systemctl", "daemon-reload"), ("systemctl", "restart", c["unit"])):
        r = run(*cmd, timeout=1200)
        if r.returncode:
            raise RuntimeError(f"{' '.join(cmd)}: {r.stderr.strip()}")


def main(argv):
    do_apply = "--apply" in argv
    rc = 0
    if do_apply:
        # One at a time (podman-auto-update.service and a config sync): a
        # Postgres upgrade must not be started twice.
        lock = open("/run/lm-server-image-sources.lock", "w")
        fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        items = check(containers())
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as ex:
        print(f"lm-server: {ex}", file=sys.stderr)
        return 1
    for c in items:
        if c["pinned"]:
            print(f"{c['container']}: {c['image']} (set in lm-server.toml)")
        elif c["error"]:
            # Left as it is: a warning, not a failed update.
            print(f"lm-server: warning: {c['container']}: {c['error']}", file=sys.stderr)
        elif c["wanted"] == c["image"]:
            print(f"{c['container']}: {c['image']} (as its source)")
        elif not do_apply:
            how = " (new Postgres major: dump and restore)" if c["migrate"] else ""
            print(f"{c['container']}: {c['image']} -> {c['wanted']}{how} (source: {c['source']})")
        else:
            print(f"lm-server: {c['container']}: {c['image']} -> {c['wanted']}", file=sys.stderr)
            try:
                apply(c)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as ex:
                print(f"lm-server: {c['container']}: {ex}", file=sys.stderr)
                rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
