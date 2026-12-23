"""Safe state: applied before every test and at the end of the run (also after Ctrl+C)."""

from _signals import brake_request, brake_status


def safe_state(sut):
    sut.write(brake_request, 0)
    sut.require(brake_status == 0, timeout=1.0)
