"""The action gate: whether the driver may act on a target, by its name and the dialog it is in.

Names decide, not guesses: a target whose name, or the text of the dialog around it, reads as
delete, remove, send, pay, purchase, transfer or a credentials change is destructive. The
environment's `writes` and `confirm` say what happens to it; a tool call can only narrow them.
"""

import re
from dataclasses import dataclass, replace
from typing import Literal
from urllib.parse import urlsplit

from voiceqa.profile import Environment

Writes = Literal["allow", "test-accounts", "observe"]
Decision = Literal["allow", "needs_confirmation", "deny"]

WRITES: tuple[Writes, ...] = ("allow", "test-accounts", "observe")  # loosest to strictest
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
NO_COMPANION = "needs your confirmation, and the companion that asks you is not on this page"

# Adapted from Freefall (MIT), src/freefall/decide/local.py: RISKY and BACKS_OUT.
# Word forms are spelled out so "postcard", "payload" or "Deleted items" never match, and
# ordinary submits (save, submit, sign in) are left out: on `writes = "allow"` they go through.
# "Payment" alone is a noun ("Payment Demo Clinic", a Payments tab); it is risky after a verb.
RISKY = re.compile(
    r"\b(?:delet(?:e|es|ing|ions?)|remov(?:e|es|ing|al)|eras(?:e|es|ing|ure)|"
    r"(?:re)?send(?:s|ing)?|pay(?:s|ing)?|"
    r"(?:make|submit|confirm|complete|process|authori[sz]e|approve)\s+"
    r"(?:(?:a|the|this|your|my)\s+)?payments?|"
    r"purchas(?:e|es|ing)|buy(?:s|ing)?|checkout|"
    r"plac(?:e|es|ing)\s+(?:an?\s+|the\s+|your\s+)?orders?|order\s+now|transfer(?:s|ring)?|"
    r"(?:chang(?:e|es|ing)|reset(?:s|ting)?|updat(?:e|es|ing)|set(?:s|ting)?|rotat(?:e|es|ing)|"
    r"revok(?:e|es|ing))\s+(?:(?:my|your|the)\s+)?(?:password|passcode|passphrase|credential|"
    r"(?:api|secret|private)\s+key)s?|"
    r"(?:passwords?|credentials?)\s+(?:change|reset|update)s?)\b",
    re.I,
)
BACKS_OUT = re.compile(
    r"(?:cancel|no|not now|don['\u2019]?t\b.*|keep\b.*|close|back|go back|dismiss|never mind)", re.I
)


class GateError(ValueError):
    pass


def origin(url: str) -> str:
    """`scheme://host:port` with the default port filled in; "" for a URL without a host."""
    parts = urlsplit(url)
    try:
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme.lower())
    except ValueError:
        return ""
    return f"{parts.scheme.lower()}://{parts.hostname}:{port}" if parts.hostname else ""


@dataclass(frozen=True)
class Policy:
    """What the driver may do: from the environment in the profile, narrowed per call."""

    writes: Writes = "allow"
    confirm: bool = True
    # Origins whose non-safe requests `observe` blocks; empty blocks them for every origin.
    origins: frozenset[str] = frozenset()
    dry_run: bool = False

    @classmethod
    def for_environment(cls, env: Environment) -> "Policy":
        return cls(env.writes, env.confirm, frozenset({origin(env.url)}))

    def narrow(self, *, writes: str | None = None, dry_run: bool = False) -> "Policy":
        """A policy as strict or stricter; asking for a looser one is an error, never a swap."""
        dry_run = self.dry_run or dry_run
        if writes is None or writes == self.writes:
            return replace(self, dry_run=dry_run)
        if writes not in WRITES:
            raise GateError(f"writes must be one of {', '.join(WRITES)}, not {writes!r}")
        if WRITES.index(writes) < WRITES.index(self.writes):
            raise GateError(
                f'writes = "{writes}" is looser than this environment\'s "{self.writes}": '
                "a call can only make it stricter"
            )
        return replace(self, writes=writes, dry_run=dry_run)

    def blocks(self, method: str, url: str) -> bool:
        """True for a request `observe` must stop before it reaches the app."""
        # Every host, not only the app's: a production page can save through another domain's API.
        return self.writes == "observe" and method.upper() not in SAFE_METHODS


@dataclass(frozen=True)
class Target:
    """What an action would act on. `label` names it in reasons, e.g. 'button "Delete"'."""

    label: str
    name: str = ""
    dialog: str | None = None


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    reason: str


def risky_word(target: Target) -> str | None:
    """The destructive word the target's name or its dialog's text reads as, if any."""
    name = target.name.strip()
    if BACKS_OUT.fullmatch(name):
        return None
    found = RISKY.search(name)
    if found is None and target.dialog:
        found = RISKY.search(target.dialog)
    return found.group(0) if found else None


def check(policy: Policy, target: Target) -> Verdict:
    """The gate's verdict; `needs_confirmation` means the user, never the agent, must answer."""
    word = risky_word(target)
    if word is None:
        return Verdict("allow", f"{target.label} is not a destructive control")
    in_dialog = not RISKY.search(target.name)
    why = f'{target.label} reads as "{word}"' + (" (the dialog it is in)" if in_dialog else "")
    if policy.writes == "observe":
        return Verdict("deny", f'{why}; writes = "observe" refuses it')
    # "test-accounts" acts like "allow" until test accounts exist.
    if not policy.confirm:
        return Verdict("allow", f"{why}; confirm = false lets it through")
    return Verdict("needs_confirmation", why)


def decide(policy: Policy, target: Target) -> Verdict:
    """The verdict when no companion can ask the user: a confirmation is a no."""
    verdict = check(policy, target)
    if verdict.decision != "needs_confirmation":
        return verdict
    return Verdict("deny", f"{verdict.reason}: {NO_COMPANION}")
