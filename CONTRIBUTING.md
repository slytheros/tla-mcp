# Contributing to TLA+ MCP Server

Thank you for your interest in contributing to the TLA+ MCP Server project!

## Development Setup

1. **Prerequisites**:
   - Python 3.12 or later
   - Java 17 (for TLA+ tooling)
   - uv package manager

2. **Clone and setup**:
   ```bash
   git clone <repository-url>
   cd tla-mcp
   uv sync
   ```

3. **Run tests**:
   ```bash
   uv run pytest
   uv run ruff check .
   ```

## Code Style

- Use Ruff for code formatting and linting: `uv run ruff format . && uv run ruff check .`
- Follow existing patterns in the codebase
- Add type hints to all public functions
- Write docstrings for classes and complex functions

## Testing

- Unit tests go in `tests/unit/`
- Integration tests go in `tests/integration/`
- Contract tests go in `tests/contract/`
- Test fixtures go in `tests/fixtures/`

Run specific test categories:
```bash
uv run pytest tests/unit/
uv run pytest tests/integration/
uv run pytest tests/contract/
```

## Architecture Principles

1. **Domain purity**: Core domain types have no external dependencies
2. **Adapter isolation**: External tools (SANY, TLC, TLAPS) are isolated behind adapters
3. **Policy ownership**: Application logic owns business rules, not adapters
4. **Deterministic identities**: Symbol IDs are stable within snapshots

## Commit Messages

Use conventional commit format:
- `feat:` - New features
- `fix:` - Bug fixes  
- `docs:` - Documentation changes
- `test:` - Test additions or modifications
- `chore:` - Maintenance tasks

Example: `feat: add semantic index with SQLite storage`

## Questions?

Open an issue for discussion or reach out to the maintainers.
