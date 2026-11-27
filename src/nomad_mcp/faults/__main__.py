"""`uv run python -m nomad_mcp.faults`: replay every fault on every trip, write the reports, exit non-zero on any failure."""

from nomad_mcp.faults.report import main

if __name__ == "__main__":
    raise SystemExit(main())
