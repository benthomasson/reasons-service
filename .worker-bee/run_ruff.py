"""Run ruff from the workspace-local install (binary not allowlisted directly)."""

import os
import subprocess
import sys

ruff = os.path.abspath(".worker-bee/rufflib/bin/ruff")

if __name__ == "__main__":
    result = subprocess.run([ruff, *sys.argv[1:]])
    sys.exit(result.returncode)
