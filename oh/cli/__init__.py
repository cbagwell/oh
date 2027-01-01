"""Command line interface for `oh`."""

from . import auth, budget, conv, dev, resources, sandbox, status, usage, workspace  # noqa: F401
from .common import UsageError, add_global_flags, main
from .conv import validate_start_flags  # noqa: F401  (re-exported for tests)

add_global_flags(main)

__all__ = ["main", "UsageError", "validate_start_flags"]
