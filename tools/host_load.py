"""Best-effort local load logging for pytest diagnostics."""

import logging
import os


def log_local_pytest_load(logger: logging.Logger, task: str) -> None:
    """Log the one-minute load average immediately before a local pytest run."""
    try:
        load = os.getloadavg()[0]
        cpus = (len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity")
                else os.cpu_count())
        if cpus and cpus > 0:
            logger.info("local pytest preflight: task=%s load %.2f / %d CPUs = %.2f per CPU",
                        task, load, cpus, load / cpus)
    except (AttributeError, OSError, NotImplementedError):
        pass  # Load reporting must never prevent pytest from running.


def log_pytest_elapsed(logger: logging.Logger, host: str, seconds: float, exit_code: int) -> None:
    """Record elapsed execution time for per-host round totals."""
    logger.info("pytest execution finished: host=%s seconds=%.3f exit=%d",
                host, seconds, exit_code)
