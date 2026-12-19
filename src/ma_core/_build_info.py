"""Build identity of this package. `setup.py` rewrites this module in the wheel with the git commit it was built from.

A source checkout keeps the placeholder below, so the build is unknown (`None`). Runtime code never asks git.
"""

BUILD_COMMIT = None
