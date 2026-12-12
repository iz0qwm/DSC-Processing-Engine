"""Local DSC processing jobs."""

VERSION = "0.5.1"


class Cancelled(Exception):
    pass


def check_cancel(stop):
    if stop.is_set():
        raise Cancelled
