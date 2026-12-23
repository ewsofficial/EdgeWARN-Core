"""Dependency-light public Python client for CTAM internal API v1."""

from .client import CTAMClient, CTAMAPIError
from .grid import GridError, encode_grid
from .ui_description import ui_description_problems

__all__ = [
    "CTAMClient",
    "CTAMAPIError",
    "GridError",
    "encode_grid",
    "ui_description_problems",
]
