"""Errors that are safe to display in a workflow."""


class ReviewError(Exception):
    """A failure with a message safe to include in the workflow and report."""
