#!/usr/bin/env python3
"""Write a relocatable root start.sh for an existing offline application."""
import argparse
import os
from pathlib import Path
import shlex
import sys
import tempfile


def write_launcher(workspace, app, command, replace):
    workspace = workspace.resolve(strict=True)
    project = (workspace / app).resolve(strict=True)
    workdir = project.relative_to(workspace)
    if not project.is_dir():
        raise ValueError("--app must name an application directory")
    if not command:
        vite = project / "node_modules/vite/bin/vite.js"
        if not (project / "index.html").is_file() or not vite.is_file():
            raise ValueError("local Vite or index.html missing; finish scaffold/install or pass --exec")
        command = ["node", "node_modules/vite/bin/vite.js", "--host", "0.0.0.0",
                   "--port", "3000", "--strictPort"]
    launcher = workspace / "start.sh"
    if launcher.exists() and not replace:
        raise FileExistsError("start.sh already exists; inspect it, or explicitly pass --replace")
    source = (
        '#!/usr/bin/env bash\n'
        'set -euo pipefail\n'
        'cd -- "$(dirname -- "${BASH_SOURCE[0]}")"\n'
        f'cd -- {shlex.quote(str(workdir))}\n'
        f'exec {shlex.join(command)}\n'
    )
    with tempfile.NamedTemporaryFile(mode="w", dir=workspace, prefix=".launcher-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(source)
            stream.flush()
            temporary.chmod(0o755)
            if replace:
                temporary.replace(launcher)
            else:
                os.link(temporary, launcher)
        finally:
            temporary.unlink(missing_ok=True)
    return launcher


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path("/workspace"))
    parser.add_argument("--app", default=".", help="application directory relative to workspace")
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--exec", dest="command", nargs=argparse.REMAINDER,
                        help="offline server argv; must bind port 3000")
    args = parser.parse_args()
    try:
        if Path(args.app).is_absolute() or args.command == []:
            raise ValueError("use a relative --app and supply argv after --exec")
        launcher = write_launcher(args.workspace, args.app, args.command, args.replace)
    except (OSError, ValueError) as exc:
        print(f"launcher: {exc}", file=sys.stderr)
        return 1
    print(launcher)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
