"""Run git with sandbox-safe config (global gitconfig unreadable)."""

import os
import subprocess
import sys

os.environ["GIT_CONFIG_GLOBAL"] = os.path.abspath(".worker-bee/gitconfig-global")
os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"

if __name__ == "__main__":
    result = subprocess.run(["git", *sys.argv[1:]])
    sys.exit(result.returncode)
