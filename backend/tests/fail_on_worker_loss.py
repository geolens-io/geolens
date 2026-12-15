import pytest


@pytest.hookimpl(trylast=True)
def pytest_testnodedown(error: object | None) -> None:
    """Interrupt on worker loss even during collection, when no test can fail."""
    if error is not None:
        pytest.exit("Lost an xdist worker", returncode=pytest.ExitCode.INTERRUPTED)
