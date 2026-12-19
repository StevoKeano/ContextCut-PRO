"""Regression tests ensuring qdrant_proxy_final/ resolves runtime files to the repo root."""

from pathlib import Path
import re

import qdrant_proxy_final.legacy as legacy

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "qdrant_proxy_final"


def test_legacy_runtime_paths_point_to_repo_root():
    """Module-level runtime paths must resolve to the repo root, not qdrant_proxy_final/."""
    assert Path(legacy._DEFAULT_WORKSPACE).resolve() == REPO_ROOT
    assert Path(legacy._env_path).resolve() == REPO_ROOT / ".env"

    for attr in ("_CREDS_PATH", "_SESSIONS_DB", "_SESSIONS_JSON", "SESSIONS_DB", "SESSIONS_JSON"):
        if hasattr(legacy, attr):
            val = Path(getattr(legacy, attr)).resolve()
            assert val.parent == REPO_ROOT, f"{attr} resolved inside {val.parent}, expected {REPO_ROOT}"


def test_no_single_parent_dunder_file_in_package():
    """Guard against Path(__file__).parent or os.path.dirname(__file__) inside qdrant_proxy_final/."""
    bad_patterns = [
        # Path(__file__).parent NOT followed by .parent
        re.compile(r"Path\(__file__\)(?:\.resolve\(\))?\.parent(?!\.parent)"),
        # os.path.dirname(os.path.abspath(__file__)) NOT wrapped in another os.path.dirname(
        re.compile(r"(?<!os\.path\.dirname\()os\.path\.dirname\(os\.path\.abspath\(__file__\)\)"),
        # bare os.path.dirname(__file__)
        re.compile(r"os\.path\.dirname\(__file__\)"),
    ]

    offenders = []
    for py_file in sorted(PKG_DIR.glob("*.py")):
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for pat in bad_patterns:
                if pat.search(line):
                    offenders.append(f"{py_file.name}:{lineno}: {stripped}")

    assert not offenders, (
        "Found __file__ paths resolving inside qdrant_proxy_final/ instead of repo root:\n"
        + "\n".join(offenders)
    )
