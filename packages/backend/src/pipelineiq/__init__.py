"""PipelineIQ backend package."""

import logging
import os

import structlog

_LOG_LEVEL = logging.getLevelNamesMapping().get(
    os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO
)

structlog.configure(
    processors=[
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(_LOG_LEVEL),
    context_class=dict,
    logger_factory=structlog.PrintLoggerFactory(),
    cache_logger_on_first_use=True,
)

__version__ = "0.1.0"
