"""JobOps: job pipeline agent (Phase 1)."""

from importlib.metadata import version

__version__ = version("jobops")


def main() -> None:
    """Entry point for the `jobops` command."""
    print(f"jobops {__version__}")
