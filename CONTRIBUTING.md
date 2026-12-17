# Contributing to VoidCode

Welcome, and thank you for your interest in contributing to VoidCode! VoidCode is an open-source, local-first coding agent runtime, and we welcome contributions ranging from bug fixes and documentation improvements to new features and test coverage.

## Getting Started

### Prerequisites

- **Python**: Version 3.14
- **uv**: Fast Python package installer and resolver
- **mise**: (Recommended) Polyglot toolchain and task runner

### Environment Setup

1. Clone the repository:
   ```bash
   git clone https://github.com/lei-jia-xing/voidcode.git
   cd voidcode
   ```

2. Install toolchain versions and Python dependencies:
   ```bash
   mise install
   uv sync --extra dev --extra syntax --extra browser
   ```

3. Install pre-commit hooks (optional but recommended):
   ```bash
   uv run pre-commit install
   ```

## Development Workflow

### Useful Commands

Common development tasks are configured in `mise.toml`:

```bash
# Code Quality
mise run lint            # Check Python code with Ruff
mise run format          # Format Python code with Ruff
mise run typecheck       # Static typecheck with ty
mise run audit:dead-code # Review unused code candidates with Vulture

# Testing
mise run test            # Run unit and integration tests
mise run test:coverage   # Run tests with terminal coverage
mise run bench:perf      # Measure offline CLI, Core, search, SQLite and TUI workloads
mise run build:sandbox   # Optional native helper for system isolation

# Full Verification
mise run check           # Run lint, typecheck, and Python tests
mise run pre-commit      # Run all pre-commit hooks
```

See [performance measurements](./docs/testing.md#performance-measurements)
for baselines and profiling. To run the optional isolation tests, follow
the [sandbox setup](./docs/configuration.md#sandbox) before running pytest.

The dead-code audit is opt-in. Review its findings before deleting code:
plugin entry points, callbacks, and other dynamically used names may look unused.
A report with findings exits nonzero without affecting `mise run check`.

## Contribution Guidelines

- **Architecture & Design**: Before making structural changes, read the [Architecture Overview](./docs/architecture.md) to understand ownership boundaries between the core, the SDK, the plugin runtime, and the bundled plugins.
- **Coding Standards**: See [Coding Standards](./docs/coding-standards.md) for detailed style rules, typing expectations, and error handling principles.
- **Testing**: Review the [Testing Policy](./docs/testing.md). Add or update tests for any observable behavior changes.
- **Commit Messages**: Follow the [Conventional Commits](./docs/coding-standards.md#commit-conventions) specification (`feat(core): ...`, `fix(plugins): ...`).

## Pull Request Process

1. Create a descriptive branch from `master` (`git checkout -b feat/my-feature`).
2. Implement your changes with accompanying tests and documentation.
3. Verify that `mise run check` and `mise run pre-commit` pass cleanly.
4. Submit a Pull Request clearly explaining the motivation, changes made, and verification steps exercised.
