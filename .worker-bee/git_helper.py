"""Scratch helper: run git with a writable HOME so config reads don't fail."""
import os
import subprocess
import sys

import tempfile

_homedir = tempfile.mkdtemp(prefix="git-home-")
os.environ["HOME"] = _homedir
os.environ["GIT_CONFIG_GLOBAL"] = os.path.join(_homedir, "gitconfig")
os.environ["GIT_CONFIG_SYSTEM"] = os.devnull
open(os.environ["GIT_CONFIG_GLOBAL"], "w").close()

args = sys.argv[1:]
res = subprocess.run(
    ["git"] + args,
    cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    capture_output=True,
    text=True,
)
print(res.stdout)
if res.stderr:
    print("STDERR:", res.stderr, file=sys.stderr)
sys.exit(res.returncode)
