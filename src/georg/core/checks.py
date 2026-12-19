# SPDX-License-Identifier: AGPL-3.0-only
"""Optional connection checks for configured modules, run from the admin settings page.

Not part of `georg.core.contracts`: a module opts in by having a `check()` method.
A check is non-destructive. It may use a tightly bounded temporary probe object when
that is the only way to verify write permission, must clean the probe up, and its
message never contains secrets.
"""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    message: str


@runtime_checkable
class ConnectionCheck(Protocol):
    def check(self) -> CheckResult: ...
