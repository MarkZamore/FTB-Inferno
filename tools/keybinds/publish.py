"""Publish reviewed launcher settings over the current public payload."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen
from uuid import uuid4
from zipfile import ZipFile

from build_preset import ROOT, OUTPUT

sys.path.insert(0, str(ROOT / "tools"))
from prepare_author_release import OPTIONS, apply_setting, verify
from stage_shader_update import archive, match, pin

REPO = "MarkZamore/FTB-Inferno"
BASE = f"https://github.com/{REPO}/releases/download/pack-latest/"
PRESET = "launcher/controls-preset.txt"
LABELS = {PRESET: "controls-preset", OPTIONS: "options-default"}


def command(*args):
    return subprocess.check_output(args, cwd=ROOT).decode().strip()


def download(name):
    with urlopen(f"{BASE}{name}?qa={uuid4()}", timeout=45) as response:
        return response.read()


def json_bytes(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode()


def stage(previous, revision, when, settings, old_library):
    manifest = json.loads(previous)
    if (manifest["packId"], manifest["minecraftVersion"], manifest["loader"]) != (
            "minecraft-12", "1.18.2", {"type": "forge", "version": "40.2.34"}):
        raise ValueError("Unexpected source platform")
    with ZipFile(io.BytesIO(match(old_library, manifest["library"]))) as bundle:
        card = json.loads(bundle.read("library.json"))
        if card["revision"] != manifest["revision"] or card["id"] != manifest["packId"]:
            raise ValueError("Library revision mismatch")
        card["revision"] = revision
        library = archive({"library.json": json_bytes(card), "preview.jpg": bundle.read("preview.jpg")})
    library_pin = pin(library)
    library_name = f"library-{library_pin['sha256']}.zip"
    assets = []
    payloads = {library_name: library}
    for row in manifest["assets"]:
        if set(row["covers"]) & settings.keys():
            if len(row["covers"]) != 1:
                raise ValueError("Launcher settings share an archive with other files")
        else:
            assets.append(row)
    for path, data in settings.items():
        payload = archive({path: data})
        payload_pin = pin(payload)
        name = f"r-{payload_pin['sha256'][:12]}-{LABELS[path]}.zip"
        assets.append({"name": name, "kind": "zipRoot", "covers": [path], **payload_pin})
        payloads[name] = payload
    files = [row for row in manifest["files"] if row["path"] not in settings]
    files.extend({"path": path, **pin(data)} for path, data in settings.items())
    if sorted(row["path"] for row in files) != sorted(path for row in assets for path in row["covers"]):
        raise ValueError("Incomplete asset coverage")
    manifest.update(revision=revision, generatedAtUtc=when,
                    library={"name": library_name, "revision": revision, **library_pin},
                    files=sorted(files, key=lambda row: row["path"]),
                    assets=sorted(assets, key=lambda row: row["name"]))
    return json_bytes(manifest), payloads


def preview_publisher(repository):
    """Check local prerequisites before upload. CI verifies the catalog in a separate job."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        return lambda digest: None
    override = os.environ.get("LANMINECRAFT_ROOT")
    root = Path(override).resolve() if override else next(
        (p.parent for p in Path(__file__).resolve().parents if p.name == "LocalSources"), None)
    if root is None or not (root / "tools/catalog_previews.py").is_file():
        raise RuntimeError("Set LANMINECRAFT_ROOT to the launcher checkout containing tools/catalog_previews.py")

    def publish_preview(digest):
        subprocess.run([sys.executable, "-B", str(root / "tools/catalog_previews.py"),
                        "--publish", "--repo", repository.split("/")[-1],
                        "--expected-sha256", digest], cwd=root, check=True)

    return publish_preview


def publish():
    sync = preview_publisher(REPO)
    revision = command("git", "rev-parse", "HEAD")
    when = command("git", "show", "-s", "--format=%cI", revision)
    previous = download("pack-manifest.json")
    manifest = json.loads(previous)
    base = manifest["revision"]
    required = (ROOT / OPTIONS).read_bytes()
    author_options = b""
    old_options = next((row for row in manifest["files"] if row["path"] == OPTIONS), None)
    if old_options is not None:
        asset, = (row for row in manifest["assets"] if OPTIONS in row["covers"])
        with ZipFile(io.BytesIO(match(download(asset["name"]), asset))) as bundle:
            author_options = match(bundle.read(OPTIONS), old_options)
    settings = {PRESET: OUTPUT.read_bytes(), OPTIONS: apply_setting(author_options, required)}
    if base == revision and all({"path": path, **pin(data)} in manifest["files"]
                                for path, data in settings.items()):
        sync(pin(previous)["sha256"])
        print("Launcher settings already published")
        return
    result, assets = stage(previous, revision, when, settings, download(manifest["library"]["name"]))
    verify(json.loads(result), assets.__getitem__, settings[OPTIONS])
    with TemporaryDirectory() as tmp:
        for name, data in assets.items():
            path = Path(tmp) / name
            path.write_bytes(data)
            listed = json.loads(command("gh", "release", "view", "pack-latest", "-R", REPO, "--json", "assets"))
            if not any(row["name"] == name for row in listed["assets"]):
                command("gh", "release", "upload", "pack-latest", str(path), "-R", REPO)
            match(download(name), pin(data))
        current = command("git", "ls-remote", "origin", "refs/heads/main").split()[0]
        if current != revision:
            raise ValueError("A newer source revision is available")
        if download("pack-manifest.json") != previous:
            raise ValueError("Public manifest changed while staging")
        tag = command("git", "ls-remote", "origin", "refs/tags/pack-latest").split()[0]
        if tag not in (base, revision):
            raise ValueError("Release tag changed while staging")
        if tag != revision:
            command("git", "push", f"--force-with-lease=refs/tags/pack-latest:{base}",
                    "origin", f"{revision}:refs/tags/pack-latest")
        command("gh", "release", "edit", "pack-latest", "--target", revision, "-R", REPO)
        path = Path(tmp) / "pack-manifest.json"
        path.write_bytes(result)
        command("gh", "release", "upload", "pack-latest", str(path), "--clobber", "-R", REPO)
    for attempt in range(6):
        if download("pack-manifest.json") == result:
            sync(pin(result)["sha256"])
            print("Published", revision, {path: pin(data) for path, data in settings.items()})
            return
        time.sleep(5)
    raise ValueError("Public manifest did not match the candidate")


if __name__ == "__main__":
    publish()
