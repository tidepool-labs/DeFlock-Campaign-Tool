"""Stage deadline shared by the CLI and the work it interrupts."""


class StageTimeout(Exception):
    """The stage ran out of time, not a document or validator failure."""
