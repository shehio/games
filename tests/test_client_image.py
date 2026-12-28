"""The client image must contain every package client.main imports."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_client_starts_from_only_the_copied_packages(tmp_path):
    for line in (ROOT / "client" / "Dockerfile").read_text().splitlines():
        parts = line.split()
        if parts[:1] == ["COPY"] and len(parts) == 3 and parts[2].startswith("/app/"):
            shutil.copytree(ROOT / parts[1], tmp_path / Path(parts[2]).relative_to("/app"))
    r = subprocess.run(
        [sys.executable, "-c", "import client.main"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
