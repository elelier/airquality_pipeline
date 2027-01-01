"""Corre las pruebas de la Edge Function resend-webhook (TypeScript) con Node."""

from pathlib import Path
import shutil
import subprocess

import pytest

TEST_FILE = Path(__file__).resolve().parent.parent / "supabase/functions/resend-webhook/handler.test.ts"


def _node_supports_strip_types() -> bool:
    # --experimental-strip-types existe desde Node 22.6.
    if shutil.which("node") is None:
        return False
    version = subprocess.run(["node", "--version"], capture_output=True, text=True).stdout.strip().lstrip("v")
    major, minor, *_ = (int(part) for part in version.split("."))
    return (major, minor) >= (22, 6)


@pytest.mark.skipif(not _node_supports_strip_types(), reason="Hace falta Node 22.6 o más")
def test_resend_webhook_handler():
    result = subprocess.run(
        ["node", "--experimental-strip-types", "--no-warnings", "--test", str(TEST_FILE)],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
