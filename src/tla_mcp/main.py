"""Compatibility entry point for the console script and Python callers."""

from tla_mcp.composition import WorkspaceService
from tla_mcp.service import Response

__all__ = ["Response", "WorkspaceService", "main"]


def main() -> int:
    from tla_mcp.cli import main as cli_main
    return cli_main()


if __name__ == '__main__':
    raise SystemExit(main())
