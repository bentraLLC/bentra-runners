"""What can stop an infrastructure step. The message is shown on the run page: it never
holds a secret value, a token or engine output that was not already masked."""


class IacError(Exception):
    """The step fails with this message."""


class StepTimeout(IacError):
    """The step ran out of time; the engine was interrupted."""


class StepCancelled(IacError):
    """The run was cancelled in Bentra; the engine was interrupted or never started."""


class AttemptClosed(IacError):
    """Bentra refused a call because the attempt is over or was asked to stop."""
