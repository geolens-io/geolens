import pytest
from xdist import newhooks

from tests import fail_on_worker_loss


def test_worker_loss_interrupts_even_before_a_test_is_assigned():
    plugins = pytest.PytestPluginManager()
    plugins.add_hookspecs(newhooks)
    plugins.register(fail_on_worker_loss)
    node = object()
    plugins.hook.pytest_testnodedown(node=node, error=None)
    with pytest.raises(pytest.exit.Exception) as stopped:
        plugins.hook.pytest_testnodedown(node=node, error="Not properly terminated")
    assert stopped.value.returncode == pytest.ExitCode.INTERRUPTED
