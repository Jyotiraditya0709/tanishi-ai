"""What voice mode needs that a plain install does not have, and the error that says how to get it.

Voice mode is optional (requirements-voice.txt), so importing a voice module without its packages must not crash
whatever imported it with a bare "No module named 'numpy'". It raises `VoiceDependencyError`, an ImportError
whose message names the package and gives the pip command that installs it.
"""

from __future__ import annotations

VOICE_REQUIREMENTS = "requirements-voice.txt"


class VoiceDependencyError(ImportError):
    """A package voice mode needs is not installed. The message says which, and how to install it."""


def install_hint(package: str) -> str:
    return (f"Install it with: pip install {package} "
            f"(or everything voice mode needs, from the repo root: pip install -r {VOICE_REQUIREMENTS})")


def require_numpy(feature: str):
    """Import numpy for `feature`, or raise VoiceDependencyError saying how to install it."""
    try:
        import numpy
    except ImportError as e:
        raise VoiceDependencyError(
            f"{feature} needs numpy, which is not installed. {install_hint('numpy')}",
            name="numpy",
        ) from e
    return numpy
