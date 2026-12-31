# Ported from app/ at 7d1cb94. No V1 storage or schedulers.
from .source_registry import SITES, Registry

BUILTIN = tuple(SITES)
DEFAULT = Registry()
