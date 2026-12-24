# src/rhosocial/github_actions_tracker/build.py
"""Which build is answering: the commit, the build number, the build time.

``__version__`` is a constant in the source tree, so every image ever published
answers the same thing for as long as the version is not bumped, and a
deployment cannot tell "am I running the commit I pushed ten minutes ago?" from
it. The image build stamps three facts into the environment instead (see
``Dockerfile`` and ``.github/workflows/images.yml``); :class:`BuildSettings`
reads them once, in ``config``, and this module only shapes that answer for the
probes and for ``ci_status``.

Nothing here is required. A checkout running under ``pytest``, or an image built
by hand without the build arguments, reports ``None`` for every field, and every
surface shows the null rather than inventing a value -- "not stamped" is an
answer, and a fabricated one is not.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import BuildSettings


@dataclass(frozen=True)
class BuildInfo:
    """What the build said about itself, when it said anything at all."""

    #: Full commit sha, e.g. ``e5815a5f5b31df495dc69638d11602df685a0e4b``.
    revision: str | None = None
    #: The publishing workflow's run number; monotonic per workflow.
    number: str | None = None
    #: Build timestamp, ISO 8601 with an explicit offset.
    built_at: str | None = None

    @classmethod
    def from_settings(cls, stamp: BuildSettings) -> BuildInfo:
        """Shape the stamp the deployment's settings read from the image."""
        return cls(
            revision=stamp.revision,
            number=stamp.number,
            built_at=stamp.built_at,
        )

    @property
    def short_revision(self) -> str | None:
        """The revision as it appears in ``git log --oneline``."""
        return self.revision[:7] if self.revision else None

    @property
    def label(self) -> str | None:
        """``<number>-<short sha>``, whichever halves exist, or ``None``."""
        parts = [part for part in (self.number, self.short_revision) if part]
        return "-".join(parts) or None

    @property
    def known(self) -> bool:
        """Whether the build said anything about itself."""
        return self.revision is not None or self.number is not None or self.built_at is not None

    def as_dict(self) -> dict[str, str | None]:
        """The wire form shared by the probes and ``ci_status``."""
        return {
            "revision": self.revision,
            "short_revision": self.short_revision,
            "number": self.number,
            "built_at": self.built_at,
        }


def build_info(stamp: BuildSettings) -> BuildInfo:
    """The running build, from the stamp the settings own.

    Read per call rather than kept as a module constant: the value belongs to
    the deployment's settings, and a second copy here would be a second answer.
    """
    return BuildInfo.from_settings(stamp)


__all__ = ["BuildInfo", "build_info"]
