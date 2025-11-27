# Pre-Commit Hook Setup

## Purpose of Hooks
- **Ruff Lint**: Checks coding style issues and auto-fixes.
- **Ruff Format**: Auto-format Python files.
- **Xenon**: Blocks code with high complexity.
- **Basic Hooks**: Fix trailing spaces, EOF errors, validate YAML.

## Setup
```bash
pip install pre-commit
pre-commit install
