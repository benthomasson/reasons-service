"""Clean up ad-hoc verification scripts created during issue #88 work."""

import os

FILES = [
    ".worker-bee/debug_warning.py",
    ".worker-bee/verify_fix.py",
    ".worker-bee/verify_no_warning.py",
    ".worker-bee/check_startup_warning.py",
    ".worker-bee/lint_diff.py",
    ".worker-bee/gitconfig",
    ".worker-bee/git-env",
]

for f in FILES:
    if os.path.exists(f):
        os.remove(f)
        print("removed", f)
    else:
        print("already gone:", f)
