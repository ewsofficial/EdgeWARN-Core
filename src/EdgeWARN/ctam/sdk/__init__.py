"""Dependency-light public Python client for CTAM internal API v1."""

from .client import CTAMClient, CTAMAPIError
from .ui_description import ui_description_problems

__all__ = ["CTAMClient", "CTAMAPIError", "ui_description_problems"]
