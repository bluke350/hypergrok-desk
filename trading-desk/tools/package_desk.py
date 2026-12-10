#!/usr/bin/env python3
"""Package the desk so it can move to another machine with its evidence intact.

The bundle carries the desk folder, a release pin naming the exact tag and commit the
desk was built from, a SHA-256 manifest of every file, and restore instructions. The
pinned checkout is not bundled: it is reproducible from the tag, and the pin plus the
manifest let the destination prove it restored the same bytes.

  python3 tools/package_desk.py
  python3 tools/package_desk.py --verify dist/desk-<stamp>.tar.gz

Exit codes: 0 ok, 1 verification failed, 2 inputs unusable.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import tarfile
import tempfile
from pathlib import Path

TAG = "v1.10.2"
PINNED_COMMIT = "e9f32dd8ea58749780257cb688b5765762ff61e7"
REPO_URL = "https://github.com/galleonlabs/hypergrok-trading-desk.git"
SKIP = {"dist", "__pycache__", ".git", "paper-state.json", "paper-state.tmp", "paper-server.log"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def collect(desk_root: Path) -> tuple[list[Path], list[Path]]:
    dirs: list[Path] = []
    files: list[Path] = []
    for path in sorted(desk_root.rglob("*")):
        rel = path.relative_to(desk_root)
        if any(part in SKIP for part in rel.parts):
            continue
        (dirs if path.is_dir() else files).append(path)
    return dirs, files


def build(desk_root: Path, out_dir: Path) -> Path:
    dirs, files = collect(desk_root)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"desk-{stamp}.tar.gz"

    pin = {
        "release_tag": TAG,
        "commit": PINNED_COMMIT,
        "repository": REPO_URL,
        "clone": f"git clone --depth 1 --branch {TAG} {REPO_URL} hypergrok",
        "packaged": stamp,
        "desk_root_basename": desk_root.name,
    }
    restore = f"""# Restore this desk

1. Clone the pinned release and verify it:

   ```bash
   mkdir -p /workspace && cd /workspace
   {pin['clone']}
   cd hypergrok
   git rev-parse HEAD          # must be {PINNED_COMMIT}
   bash scripts/check.sh
   ```

2. Extract the bundle and keep `desk/` beside the pinned checkout:

   ```bash
   tar -xzf desk-<stamp>.tar.gz
   mv desk /workspace/trading-desk        # or leave it as desk/ next to hypergrok/
   ```

3. Verify the restored bytes from the bundle root, before trusting them. The
   manifest paths are relative to that root and start with `desk/`:

   ```bash
   sha256sum -c MANIFEST.sha256
   python3 hypergrok/scripts/desk_doctor.py --desk-root desk
   python3 desk/tools/check_all.py
   ```

   If you rename `desk/` to `trading-desk/`, run the manifest check first or
   regenerate it, then pass the new path to `--desk-root` and `--desk`.

4. `desk/tools/role_pass.py` and `desk/tools/verify_native.py` default to
   `../hypergrok` for the checkout; use `--checkout` if your layout differs.

The desk record, risk limits, journal and manual cards travel in `desk/`.
The exchange approval gate travels too: if it was unverified when packaged, it
restores unverified, and the desk stays research-only.
"""

    with tarfile.open(target, "w:gz") as archive:
        for directory in dirs:
            archive.add(directory, arcname=str(Path("desk") / directory.relative_to(desk_root)))
        for path in files:
            archive.add(path, arcname=str(Path("desk") / path.relative_to(desk_root)))

        manifest_lines = [
            f"{sha256_file(path)}  desk/{path.relative_to(desk_root).as_posix()}"
            for path in files
        ]
        payloads = {
            "release-pin.json": json.dumps(pin, indent=2) + "\n",
            "RESTORE.md": restore,
            "MANIFEST.sha256": "\n".join(sorted(manifest_lines, key=lambda l: l.split("  ", 1)[1])) + "\n",
        }
        for name, text in payloads.items():
            data = text.encode("utf-8")
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = int(dt.datetime.now().timestamp())
            import io

            archive.addfile(info, io.BytesIO(data))

    print(f"bundle: {target}")
    print(f"size:   {target.stat().st_size:,} bytes")
    print(f"sha256: {sha256_file(target)}")
    print(f"files:  {len(files)} + release pin, manifest and restore notes")
    return target


def verify(bundle: Path) -> int:
    if not bundle.is_file():
        print(f"FAIL: {bundle} not found", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with tarfile.open(bundle, "r:gz") as archive:
            archive.extractall(root)
        manifest = root / "MANIFEST.sha256"
        pin_path = root / "release-pin.json"
        if not manifest.is_file() or not pin_path.is_file():
            print("FAIL: bundle lacks MANIFEST.sha256 or release-pin.json", file=sys.stderr)
            return 2
        pin = json.loads(pin_path.read_text(encoding="utf-8"))
        if pin.get("release_tag") != TAG or pin.get("commit") != PINNED_COMMIT:
            print(f"FAIL: release pin is {pin.get('release_tag')} {pin.get('commit')}", file=sys.stderr)
            return 1
        bad = []
        checked = 0
        for line in manifest.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            expected, rel = line.split("  ", 1)
            path = root / rel
            checked += 1
            if not path.is_file() or sha256_file(path) != expected:
                bad.append(rel)
        print(f"pin:      {pin['release_tag']} @ {pin['commit']}")
        print(f"files:    {checked} checked, {len(bad)} mismatched")
        for rel in bad:
            print(f"  MISMATCH {rel}")
        required = ["desk.md", "risk-limits.md", "journal", "proposals"]
        for name in required:
            if not (root / "desk" / name).exists():
                bad.append(f"missing {name}")
                print(f"  MISSING  {name}")
        print(f"result:   {'PASS' if not bad else 'FAIL'}")
        return 0 if not bad else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--desk-root", default=str(Path(__file__).resolve().parents[1])
    )
    parser.add_argument("--out", default=None)
    parser.add_argument("--verify", default=None)
    args = parser.parse_args(argv)

    if args.verify:
        return verify(Path(args.verify).resolve())

    desk_root = Path(args.desk_root).resolve()
    if not (desk_root / "desk.md").is_file():
        print(f"FAIL: {desk_root} has no desk.md", file=sys.stderr)
        return 2
    out_dir = Path(args.out).resolve() if args.out else desk_root / "dist"
    build(desk_root, out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
