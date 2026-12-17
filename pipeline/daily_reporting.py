import os


def refresh_tracker(env: str | None, *, dry_run: bool) -> int:
    """Refresh the cumulative workbook and return the exporter's status, or 0 on dry run."""
    if dry_run:
        return 0

    from outreach_tracker.__main__ import main

    # The exporter loads dotenv into the process; don't leak it to later stages.
    previous = dict(os.environ)
    try:
        return main([] if env is None else [f"--env={env}"])
    finally:
        for key in os.environ.keys() - previous.keys():
            del os.environ[key]
        os.environ.update(previous)
