"""ammtest: minimal, traceable system-test framework for critical software."""

__version__ = "0.3.0"

from .client import AmmioClient, AmmioConnectionError, AmmioError, StaleValueError  # noqa: E402
from .decorator import ammtest  # noqa: E402
from .signals import Condition, Input, Output, Signal  # noqa: E402
from .sut import Moment, Sut  # noqa: E402

__all__ = [
    "__version__",
    "ammtest",
    "Sut",
    "Input",
    "Output",
    "Signal",
    "Condition",
    "Moment",
    "AmmioClient",
    "AmmioError",
    "AmmioConnectionError",
    "StaleValueError",
]
