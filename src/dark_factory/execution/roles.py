"""Execution-role capabilities enforced consistently across runtimes."""


def is_write_role(role: str | None) -> bool:
    """Return whether an agent role may modify the candidate workspace."""
    return role in {"coder", "remediator"}
