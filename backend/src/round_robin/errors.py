"""Expected application failures, separate from validation and programming errors."""


class RoundRobinError(Exception):
    """Base for named application failures with explicit recovery policies."""
