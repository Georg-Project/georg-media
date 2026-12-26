# SPDX-License-Identifier: AGPL-3.0-only
"""Build a zero-dependency AWS Lambda zip for Dial-a-Sermon."""

import argparse
import zipfile
from pathlib import Path


def build_zip(root: Path, output: Path) -> int:
    source = root / "src" / "georg"
    package = source / "dial_a_sermon"
    files = [source / "__init__.py", *sorted(package.glob("*.py"))]
    if len(files) < 2:
        raise FileNotFoundError("dial_a_sermon package not found")
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(root / "src").as_posix())
    return len(files)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("dist/dial-a-sermon.zip"))
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    count = build_zip(args.root, args.output)
    print(f"wrote {args.output} with {count} Python files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
