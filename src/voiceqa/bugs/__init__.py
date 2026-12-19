"""Bug reports and the sinks they are filed to."""

from voiceqa.bugs.report import BugError, BugReport, read_title, to_markdown
from voiceqa.bugs.sinks import (
    SinkResult,
    command_argv,
    file_command,
    file_github,
    file_report,
    github_argv,
    write_markdown,
)

__all__ = [
    "BugError",
    "BugReport",
    "SinkResult",
    "command_argv",
    "file_command",
    "file_github",
    "file_report",
    "github_argv",
    "read_title",
    "to_markdown",
    "write_markdown",
]
