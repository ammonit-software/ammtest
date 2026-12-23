from _signals import brake_pressure, brake_request, brake_status

from ammtest import ammtest


@ammtest(
    description="Brake engages within 500 ms of a brake request, and builds and holds pressure",
    requirements={"REQ-1416": "A", "REQ-1418": "B"},
)
def test_brake_engages(sut):
    sut.require(brake_status == 0)
    sut.require(brake_pressure < 80, timeout=1.0)

    request = sut.write(brake_request, 1)
    sut.check_until(brake_status == 1, timeout=0.5, since=request)
    sut.check_until(brake_pressure >= 80, timeout=0.8, since=request)
    sut.check_stable(brake_pressure.between(80, 120), duration=1.0)
