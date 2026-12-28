# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Command-line interface for Weblate."""

# pylint: disable=too-many-lines

from __future__ import annotations

import csv
import html
import json
import os
import secrets
import stat
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Iterable, Mapping
from contextlib import suppress
from io import TextIOWrapper
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Generic, Protocol, TypeAlias, TypeVar, cast

import argcomplete
from requests.exceptions import RequestException

from . import __version__
from .base import LazyObject
from .client import Weblate
from .config import NoOptionError, WeblateConfig, WLCConfigurationError
from .const import DEFAULT_TASK_TIMEOUT, DEVEL_URL, UPLOAD_RESULT_FIELDS, URL
from .exceptions import WeblateDeniedError, WeblateException
from .http_debug import (
    disable_debug_logging,
    enable_debug_logging,
    redact_sensitive_values,
)
from .models import Component, Project, Translation, Unit
from .output import (
    DateTimeEncoder,
    csv_starts_with_formula,
    format_for_stream,
    sorted_items,
    stream_isatty,
)
from .utils import sanitize_slug

if TYPE_CHECKING:
    import logging
    from argparse import _SubParsersAction
    from io import BufferedIOBase
    from typing import BinaryIO, TextIO

# Defer the union so Pylint does not infer UserDict.__or__ on model classes.
CommandObject: TypeAlias = "Project|Component|Translation|Unit"  # ruff: ignore[quoted-type-alias]
ObjectT = TypeVar("ObjectT", bound=CommandObject)
SettingsEntry: TypeAlias = tuple[str, str, str]
SettingsSource: TypeAlias = Iterable[SettingsEntry]


# pylint: disable-next=too-few-public-methods
class BufferedStream(Protocol):
    """Stream exposing a binary buffer for file transfers."""

    @property
    def buffer(self) -> BinaryIO | BufferedIOBase:
        """The underlying binary stream."""
        ...


class OutputStream(BufferedStream, Protocol):
    """Text output stream with a binary buffer."""

    def write(self, text: str, /) -> object:
        """Write text to the stream."""
        ...


RowT = TypeVar("RowT", bound=Mapping[str, object])
OutputValue: TypeAlias = Mapping[str, object] | Iterable[RowT]


COMMANDS: dict[str, type[Command]] = {}


def register_command(command: type[Command]) -> type[Command]:
    """Register command decorator in the command-line interface."""
    COMMANDS[command.name] = command
    return command


def get_parser() -> ArgumentParser:
    """Create argument parser."""
    parser = ArgumentParser(
        description=f"Weblate <{URL}> command-line utility.",
        epilog=f"This utility is developed at <{DEVEL_URL}>.",
    )
    parser.add_argument(
        "--format",
        "-f",
        default="text",
        choices=("text", "csv", "json", "html"),
        help="Output format to use",
    )
    parser.add_argument(
        "--version", "-v", action="version", version=f"wlc {__version__}"
    )
    parser.add_argument(
        "--debug", "-D", action="store_true", help="Print verbose HTTP communication"
    )
    config_group = parser.add_mutually_exclusive_group()
    config_group.add_argument("--config", "-c", help="Path to configuration file")
    config_group.add_argument(
        "--project-config", help="Load personal configuration and this project file"
    )
    config_group.add_argument(
        "--no-config", action="store_true", help="Do not load configuration files"
    )
    parser.add_argument(
        "--config-section", "-s", default="weblate", help="Configuration section to use"
    )
    parser.add_argument(
        "--task-timeout",
        metavar="SECONDS",
        help=f"Maximum task wait in seconds (default: {DEFAULT_TASK_TIMEOUT}, 0 for unlimited)",
    )
    parser.add_argument("--key", "-k", help="API key")
    parser.add_argument("--url", "-u", help="API URL")
    parser.add_argument(
        "--allow-insecure-http",
        action="store_true",
        help="Allow sending API keys over non-local HTTP URLs",
    )
    parser.add_argument(
        "--allow-insecure-ssl",
        action="store_true",
        help="Disable TLS certificate verification",
    )
    subparser = parser.add_subparsers(
        title="Command",
        description="""
Specifies what action to perform.
Invoke with --help to get more detailed help.
    """,
        dest="command",
    )
    subparser.required = True

    for command in COMMANDS.values():
        command.add_parser(subparser)

    argcomplete.autocomplete(parser)

    return parser


class CommandError(Exception):
    """Generic error from command-line."""

    def __init__(self, message: str, *, detail: str | None = None) -> None:
        """Create CommandError exception."""
        if detail is not None:
            message = f"{message}\n{detail}"
        super().__init__(message)


def _is_link(file_stat: os.stat_result) -> bool:
    """Detect symbolic links and Windows reparse points."""
    file_attributes = getattr(file_stat, "st_file_attributes", 0)
    reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return stat.S_ISLNK(file_stat.st_mode) or bool(file_attributes & reparse_point)


def _download_destination_stat(path: Path) -> os.stat_result | None:
    """Stat a download destination without following it."""
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _open_download_temporary(path: Path, mode: int = 0o666) -> tuple[int, str]:
    """Create a short, exclusive temporary download file."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for _attempt in range(10):
        temporary_name = f".wlc-{secrets.token_hex(4)}"
        try:
            descriptor = os.open(path.parent / temporary_name, flags, mode)
        except FileExistsError:
            continue
        return descriptor, temporary_name
    msg = f"Could not create temporary download file for: {path}"
    raise CommandError(msg)


def _unlink_download_temporary(path: Path, temporary_name: str) -> None:
    """Remove a temporary download file if it still exists."""
    with suppress(FileNotFoundError):
        (path.parent / temporary_name).unlink()


def _replace_download_file(path: Path, temporary_name: str) -> None:
    """Atomically replace a download destination."""
    (path.parent / temporary_name).replace(path)


def _set_download_temporary_mode(descriptor: int, path: Path, mode: int) -> None:
    """Set a temporary file's mode using its open descriptor when possible."""
    if hasattr(os, "fchmod"):
        try:
            os.fchmod(descriptor, mode)
        except NotImplementedError:
            pass
        else:
            return
    Path(path).chmod(mode)


def _open_private_download_temporary(
    path: Path, destination_mode: int | None
) -> tuple[int, str, int]:
    """Open a private writable file, retaining the intended final mode."""
    descriptor, name = _open_download_temporary(
        path, 0o600 if destination_mode is not None else 0o666
    )
    if destination_mode is not None:
        return descriptor, name, destination_mode

    final_mode = stat.S_IMODE(os.fstat(descriptor).st_mode)
    try:
        # Capture the umask-derived mode, then make the empty temporary
        # private before any downloaded bytes are written.
        _set_download_temporary_mode(descriptor, path.parent / name, 0o600)
    except (OSError, NotImplementedError):
        # A filesystem without usable chmod can still receive new content
        # privately, although it cannot preserve the normal creation mode.
        os.close(descriptor)
        _unlink_download_temporary(path, name)
        descriptor, name = _open_download_temporary(path, 0o600)
        final_mode = stat.S_IMODE(os.fstat(descriptor).st_mode)
    return descriptor, name, final_mode


def _check_download_destination_unchanged(
    path: Path, destination_stat: os.stat_result
) -> None:
    """Reject a replacement of an existing destination before installing data."""
    current_stat = _download_destination_stat(path)
    if (
        current_stat is None
        or not stat.S_ISREG(current_stat.st_mode)
        or (current_stat.st_dev, current_stat.st_ino)
        != (destination_stat.st_dev, destination_stat.st_ino)
    ):
        msg = f"Refusing to write downloaded file after destination changed: {path}"
        raise CommandError(msg)


def _write_download_file(
    path: Path, content: bytes, *, create_directory: bool = False
) -> None:
    """Write a download without following the destination entry."""
    if create_directory:
        path.parent.mkdir(exist_ok=True, parents=True)

    destination_stat = _download_destination_stat(path)
    destination_mode: int | None = None
    if destination_stat is not None:
        if _is_link(destination_stat):
            msg = f"Refusing to write downloaded file through symlink: {path}"
            raise CommandError(msg)
        if not stat.S_ISREG(destination_stat.st_mode):
            msg = f"Refusing to write downloaded file to non-regular path: {path}"
            raise CommandError(msg)
        destination_mode = stat.S_IMODE(destination_stat.st_mode)

    descriptor, temporary_name, final_mode = _open_private_download_temporary(
        path, destination_mode
    )
    descriptor_open = True
    temporary_exists = True
    try:
        temporary_path = path.parent / temporary_name
        handle = os.fdopen(descriptor, "wb")
        descriptor_open = False
        with handle:
            handle.write(content)
            handle.flush()
            try:
                _set_download_temporary_mode(
                    handle.fileno(), temporary_path, final_mode
                )
            except (OSError, NotImplementedError):
                if destination_stat is not None:
                    raise
        if destination_stat is not None:
            _check_download_destination_unchanged(path, destination_stat)
        _replace_download_file(path, temporary_name)
        temporary_exists = False
    finally:
        try:
            if descriptor_open:
                os.close(descriptor)
        finally:
            if temporary_exists:
                _unlink_download_temporary(path, temporary_name)


def print_stderr(message: str) -> None:
    """Print a terminal-safe error message to stderr."""
    print(format_for_stream(message, sys.stderr), file=sys.stderr)  # ruff: ignore[print]


def _redact_cli_error(error: Exception, config: WeblateConfig) -> str:
    """Remove the configured authorization value from a CLI error."""
    _url, key = config.get_url_key()
    headers = {"Authorization": f"Token {key}"} if key else {}
    return redact_sensitive_values(str(error), headers)


def _row_value(item: Mapping[str, object], key: str) -> object:
    """Read a rendered row while preserving lazy model loading."""
    if isinstance(item, LazyObject):
        return getattr(item, key)
    return item.get(key, "")


class Command:
    """Basic command object."""

    name: str = ""
    description: str = ""

    def __init__(
        self,
        args: Namespace,
        config: WeblateConfig,
        *,
        stdout: OutputStream | TextIO | None = None,
        stdin: BufferedStream | TextIO | None = None,
    ) -> None:
        """Construct Command object."""
        self.args = args
        self.config = config
        if stdout is None:
            self.stdout = sys.stdout
        else:
            self.stdout = stdout

        if stdin is None:
            self.stdin = sys.stdin
        else:
            self.stdin = stdin

        self.wlc = Weblate(config=config)

    @classmethod
    def add_parser(cls, subparser: _SubParsersAction[ArgumentParser]) -> ArgumentParser:
        """Create parser for command-line."""
        return subparser.add_parser(cls.name, description=cls.description)

    def println(self, line: object) -> None:
        """Print single line to output."""
        print(format_for_stream(line, self.stdout), file=self.stdout)

    def print_json(self, value: object) -> None:
        """JSON print."""
        json.dump(value, self.stdout, cls=DateTimeEncoder, indent=2)

    def print_json_rows(self, rows: Iterable[RowT]) -> None:
        """Print rows incrementally using the existing JSON array formatting."""
        separator = "[\n"
        for row in rows:
            encoded = json.dumps(row, cls=DateTimeEncoder, indent=2)
            self.stdout.write(separator)
            self.stdout.write("  " + encoded.replace("\n", "\n  "))
            separator = ",\n"
        self.stdout.write("\n]")

    @staticmethod
    def format_value(value: object) -> object:
        """Format value for rendering."""
        if isinstance(value, float):
            return f"{value:.1f}"
        if isinstance(value, int):
            return f"{value}"
        if value is None:
            return ""
        to_value = getattr(value, "to_value", None)
        if callable(to_value):
            return to_value()
        return value

    def format_csv_value(self, value: object) -> str:
        """Format value for CSV output and harden dangerous spreadsheet cells."""
        formatted = str(self.format_value(value))

        if csv_starts_with_formula(formatted):
            formatted = f"'{formatted}"

        return format_for_stream(formatted, self.stdout)

    def format_output_value(self, value: object) -> str:
        """Format a value for human-readable output."""
        return format_for_stream(str(self.format_value(value)), self.stdout)

    @classmethod
    def format_html_value(cls, value: object) -> str:
        """Format value for safe HTML rendering."""
        return html.escape(str(cls.format_value(value)), quote=True)

    def print_csv(self, value: OutputValue[RowT], header: list[str] | None) -> None:
        """CSV print."""
        writer = csv.writer(self.stdout)
        if header is not None:
            writer.writerow([self.format_csv_value(key) for key in header])
            for row in cast("Iterable[RowT]", value):
                formatted_row = {
                    key: self.format_csv_value(data) for key, data in row.items()
                }
                writer.writerow([formatted_row.get(key, "") for key in header])
        else:
            for key, data in sorted_items(cast("Mapping[str, object]", value)):
                writer.writerow(
                    (self.format_csv_value(key), self.format_csv_value(data))
                )

    def print_html(self, value: OutputValue[RowT], header: list[str] | None) -> None:
        """HTML print."""
        if header is not None:
            self.println("<table>")
            self.println("  <thead>")
            self.println("    <tr>")
            for key in header:
                self.println(f"      <th>{self.format_html_value(key)}</th>")
            self.println("    </tr>")
            self.println("  </thead>")
            self.println("  <tbody>")

            for item in cast("Iterable[RowT]", value):
                self.println("    <tr>")
                for key in header:
                    self.println(
                        f"      <td>{self.format_html_value(_row_value(item, key))}</td>"
                    )
                self.println("    </tr>")
            self.println("  </tbody>")
            self.println("</table>")
        else:
            self.println("<table>")
            for key, data in sorted_items(cast("Mapping[str, object]", value)):
                self.println("  <tr>")
                self.println(
                    "    "
                    f"<th>{self.format_html_value(key)}</th>"
                    f"<td>{self.format_html_value(data)}</td>"
                )
                self.println("  </tr>")
            self.println("</table>")

    def print_text(self, value: OutputValue[RowT], header: list[str] | None) -> None:
        """Text print."""
        if header is not None:
            for item in cast("Iterable[RowT]", value):
                for key in header:
                    self.println(
                        f"{self.format_output_value(key)}: "
                        f"{self.format_output_value(_row_value(item, key))}"
                    )
                self.println("")
        else:
            for key, data in sorted_items(cast("Mapping[str, object]", value)):
                self.println(
                    f"{self.format_output_value(key)}: {self.format_output_value(data)}"
                )

    def print(self, value: OutputValue[RowT]) -> None:
        """Print value."""
        header: list[str] | None = None
        if not isinstance(value, Mapping):
            rows = iter(value)
            try:
                first = next(rows)
            except StopIteration:
                return
            header = sorted(first.keys())
            value = chain((first,), rows)

        match self.args.format:
            case "json":
                if header is None:
                    self.print_json(value)
                else:
                    self.print_json_rows(cast("Iterable[RowT]", value))
            case "csv":
                self.print_csv(value, header)
            case "html":
                self.print_html(value, header)
            case _:
                self.print_text(value, header)

    def run(self) -> None:
        """Execute the command."""
        raise NotImplementedError


class ObjectCommand(Command, Generic[ObjectT]):
    """Command to require path to object."""

    object_type: type[CommandObject] | None = None
    object_error = "Not supported"

    @classmethod
    def add_parser(cls, subparser: _SubParsersAction[ArgumentParser]) -> ArgumentParser:
        """Create parser for command-line."""
        parser = super().add_parser(subparser)
        parser.add_argument(
            "object",
            nargs="*",
            help=(
                "Object on which we should operate (project, component or translation)"
            ),
        )
        return parser

    def get_object(self, *, blank: bool = False) -> ObjectT | None:
        """Return object."""
        if self.args.object:
            path = self.args.object[0]
        else:
            try:
                path = self.config.get(self.config.section, "translation")
            except NoOptionError:
                path = None

        if not path:
            if blank:
                return None
            msg = "No object passed on command-line!"
            raise CommandError(msg)

        obj = self.wlc.get_object(path)
        object_type = self.object_type
        if object_type is not None and not isinstance(  # pylint: disable=isinstance-second-argument-not-valid-type
            obj, object_type
        ):
            raise CommandError(self.object_error)
        return cast("ObjectT", obj)

    def require_object(self) -> ObjectT:
        """Return a required object after CLI validation."""
        obj = self.get_object()
        if obj is None:
            msg = "No object passed on command-line!"
            raise CommandError(msg)
        return obj

    def run(self) -> None:
        """Execute the command."""
        raise NotImplementedError

    @staticmethod
    def check_result(result: Mapping[str, object], message: str) -> None:
        """Check result json data."""
        if not isinstance(result, Mapping) or not isinstance(
            result.get("result"), bool
        ):
            msg = "Server returned an invalid operation response."
            raise CommandError(msg)
        if not result["result"]:
            detail = result.get("detail")
            completion = result.get("completion_message")
            if detail is None and isinstance(completion, dict):
                detail = completion.get("text")
            raise CommandError(message, detail=None if detail is None else str(detail))


class ProjectCommand(ObjectCommand[Project]):
    """Wrapper to allow only project objects."""

    object_type = Project
    object_error = "This command is supported only at project level"

    def run(self) -> None:
        """Execute the command."""
        raise NotImplementedError


class ComponentCommand(ObjectCommand[Component]):
    """Wrapper to allow only component objects."""

    object_type = Component
    object_error = "This command is supported only at component level"

    def run(self) -> None:
        """Execute the command."""
        raise NotImplementedError


class TranslationCommand(ObjectCommand[Translation]):
    """Wrapper to allow only translation objects."""

    object_type = Translation
    object_error = "This command is supported only at translation level"

    def run(self) -> None:
        """Execute the command."""
        raise NotImplementedError


class UnitCommand(ObjectCommand[Unit]):
    """Wrapper to allow only unit objects."""

    object_type = Unit
    object_error = "This command is supported only at unit level"

    def run(self) -> None:
        """Execute the command."""
        raise NotImplementedError


@register_command
class Version(Command):
    """Print version."""

    name = "version"
    description = "Prints program version"

    @classmethod
    def add_parser(cls, subparser: _SubParsersAction[ArgumentParser]) -> ArgumentParser:
        """Create parser for command-line."""
        parser = super().add_parser(subparser)
        parser.add_argument("--bare", action="store_true", help="Print only version")
        return parser

    def run(self) -> None:
        """Execute the command."""
        if self.args.bare:
            self.println(__version__)
        else:
            self.print({"version": __version__})


@register_command
class ListProjects(Command):
    """List projects."""

    name = "list-projects"
    description = "Lists all projects"

    def run(self) -> None:
        """Execute the command."""
        self.print(self.wlc.list_projects())


@register_command
class ListComponents(ProjectCommand):
    """List components."""

    name = "list-components"
    description = "Lists all components (optionally per project)"

    def run(self) -> None:
        """Execute the command."""
        if self.args.object:
            obj = self.require_object()

            def components() -> Iterable[Component]:
                for component in obj.list():
                    component.setattrvalue("project", obj)
                    yield component

            self.print(components())
        else:
            self.print(self.wlc.list_components())


@register_command
class ListLanguages(Command):
    """List languages."""

    name = "list-languages"
    description = "Lists all languages"

    def run(self) -> None:
        """Execute the command."""
        self.print(self.wlc.list_languages())


@register_command
class ListTranslations(ComponentCommand):
    """List translations."""

    name = "list-translations"
    description = "Lists all translations (optionally per component)"

    def run(self) -> None:
        """Execute the command."""
        if self.args.object:
            obj = self.require_object()

            def translations() -> Iterable[Translation]:
                for translation in obj.list():
                    translation.setattrvalue("component", obj)
                    yield translation

            self.print(translations())
        else:
            self.print(self.wlc.list_translations())


@register_command
class ListUnits(TranslationCommand):
    """List units."""

    name = "list-units"
    description = "Lists units for a translation"

    @classmethod
    def add_parser(cls, subparser: _SubParsersAction[ArgumentParser]) -> ArgumentParser:
        """Create parser for command-line."""
        parser = super().add_parser(subparser)
        parser.add_argument(
            "-q",
            "--query",
            default=None,
            help="Search query to filter units",
        )
        return parser

    def run(self) -> None:
        """Execute the command."""
        obj = self.require_object()
        kwargs = {}
        if self.args.query:
            kwargs["q"] = self.args.query
        self.print(obj.units(**kwargs))


@register_command
class Show(ObjectCommand[CommandObject]):
    """Show object."""

    name = "show"
    description = "Shows translation, component, project or unit"

    def run(self) -> None:
        """Executor."""
        self.print(self.require_object())


@register_command
class Delete(ObjectCommand[CommandObject]):
    """Delete object."""

    name = "delete"
    description = "Delete translation, component, project or unit"

    def run(self) -> None:
        """Executor."""
        self.require_object().delete()


@register_command
class ListObjects(ObjectCommand[CommandObject]):
    """List object."""

    name = "ls"
    description = "List content of translation, component or project"

    def run(self) -> None:
        """Executor."""
        obj = self.get_object(blank=True)
        if obj:
            # The legacy list() API also returns self for leaf resources.
            content = obj.list()
            if isinstance(content, (Translation, Unit)):
                self.print(cast("list[Mapping[str, object]]", list(content)))
            else:
                self.print(content)
        else:
            # Called without params
            lsproj = ListProjects(self.args, self.config, stdout=self.stdout)
            lsproj.run()


@register_command
class Commit(ObjectCommand[CommandObject]):
    """Commit object."""

    name = "commit"
    description = "Commits changes in translation, component or project"

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        result = obj.commit()
        self.check_result(result, "Failed to commit changes!")


@register_command
class Push(ObjectCommand[CommandObject]):
    """Push object."""

    name = "push"
    description = (
        "Pushes changes from Weblate to repository "
        "in translation, component or project from Weblate"
    )

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        result = obj.push()
        self.check_result(result, "Failed to push changes!")


@register_command
class Pull(ObjectCommand[CommandObject]):
    """Pull object."""

    name = "pull"
    description = (
        "Pulls changes to Weblate from repository in translation, component or project"
    )

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        result = obj.pull()
        self.check_result(result, "Failed to pull changes!")


@register_command
class Reset(ObjectCommand[CommandObject]):
    """Reset object."""

    name = "reset"
    description = (
        "Resets all changes in Weblate repository to upstream "
        "in translation, component or project"
    )

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        result = obj.reset()
        self.check_result(result, "Failed to reset changes!")


@register_command
class Cleanup(ObjectCommand[CommandObject]):
    """Cleanup object."""

    name = "cleanup"
    description = (
        "Cleans up all untracked changes in Weblate repository "
        "in translation, component or project"
    )

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        result = obj.cleanup()
        self.check_result(result, "Failed to cleanup changes!")


@register_command
class Repo(ObjectCommand[CommandObject]):
    """Display repository status for object."""

    name = "repo"
    description = (
        "Displays status of Weblate repository for translation, component or project"
    )

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        self.print(obj.repository())


@register_command
class Changes(ObjectCommand[CommandObject]):
    """Display repository status for object."""

    name = "changes"
    description = "Displays list of changes for translation, component or project"

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        self.print(obj.changes())


@register_command
class Stats(ObjectCommand[CommandObject]):
    """Display repository statistics for object."""

    name = "stats"
    description = "Displays statistics for translation, component or project"

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        self.print(obj.statistics())


@register_command
class LockStatus(ComponentCommand):
    """Show lock status."""

    name = "lock-status"
    description = "Shows component lock status"

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        self.print(obj.lock_status())


@register_command
class Lock(ComponentCommand):
    """Lock component for translation."""

    name = "lock"
    description = "Locks component to prevent translation"

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        obj.lock()


@register_command
class Unlock(ComponentCommand):
    """Unlock component for translation."""

    name = "unlock"
    description = "Unlocks component for translation"

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        obj.unlock()


@register_command
class Download(ObjectCommand[CommandObject]):
    """Downloads translation file."""

    name = "download"
    description = """
    Downloads translation file for a project, a component or a file
    For a project or a component we will download a zip to --output
    """

    @classmethod
    def add_parser(cls, subparser: _SubParsersAction[ArgumentParser]) -> ArgumentParser:
        """Create parser for command-line."""
        parser = super().add_parser(subparser)
        parser.add_argument(
            "-c", "--convert", help="Convert file format on server (defaults to none)"
        )
        parser.add_argument(
            "-o",
            "--output",
            help="File|Directory where to store output (defaults to stdout)",
        )
        parser.add_argument(
            "-g",
            "--no-glossary",
            action="store_true",
            default=False,
            help="Disable download glossary (defaults to False)",
        )
        return parser

    def download_component(self, component: Component) -> None:
        """Download a single component as file (if not a translation)."""
        if self.args.output is None:
            msg = "Output is needed for download!"
            raise CommandError(msg)

        directory = Path(self.args.output)
        if _download_destination_stat(directory) is not None and not directory.is_dir():
            msg = f"Output path is not a directory: {directory}"
            raise CommandError(msg)

        content = component.download(convert=self.args.convert)
        file_path = directory / (
            f"{sanitize_slug(component.project.slug)}-{sanitize_slug(component.slug)}.zip"
        )
        _write_download_file(file_path, content, create_directory=True)

    def download_components(self, iterable: Iterable[Component]) -> None:
        """Download components and report each completed archive."""
        for component in iterable:
            # Ignore glossary via --no-glossary
            if getattr(component, "is_glossary", False) and self.args.no_glossary:
                continue
            # Resolve lazy category data before writing so failure leaves no archive.
            component_slug = component.full_slug()
            self.download_component(component)
            self.println(f"downloaded translations for component: {component_slug}")

    def run(self) -> None:
        """Executor."""
        obj = self.get_object(blank=True)

        # Translation locale for a component
        if isinstance(obj, Translation):
            content = obj.download(convert=self.args.convert)
            if self.args.output and self.args.output != "-":
                _write_download_file(Path(self.args.output), content)
            else:
                if stream_isatty(self.stdout):
                    msg = (
                        "Refusing to write downloaded file to terminal. "
                        "Use --output or redirect stdout."
                    )
                    raise CommandError(msg)
                cast("BufferedStream", self.stdout).buffer.write(content)
            return

        # All translations for a component
        if isinstance(obj, Component):
            self.download_components([obj])
            return

        # All translations for a project
        if isinstance(obj, Project):
            self.download_components(obj.list())
            self.println(f"downloaded translations for project: {obj.full_slug()}")
            return

        self.download_components(self.wlc.list_components())


@register_command
class Upload(TranslationCommand):
    """Uploads translation file."""

    name = "upload"
    description = "Uploads translation file"

    @classmethod
    def add_parser(cls, subparser: _SubParsersAction[ArgumentParser]) -> ArgumentParser:
        """Create parser for command-line."""
        parser = super().add_parser(subparser)
        parser.add_argument("-i", "--input", help="File to upload (defaults to stdin)")
        parser.add_argument(
            "--overwrite",
            action="store_true",
            help="Overwrite existing translations",
        )
        parser.add_argument(
            "--conflicts",
            choices=("ignore", "replace-translated", "replace-approved"),
        )
        parser.add_argument(
            "--author-name",
            help="Author name, to override currently authenticated user",
        )
        parser.add_argument(
            "--author-email",
            help="Author e-mail, to override currently authenticated user",
        )
        parser.add_argument(
            "--method",
            choices=(
                "translate",
                "approve",
                "suggest",
                "fuzzy",
                "replace",
                "source",
                "add",
            ),
            default="translate",
        )
        parser.add_argument("--fuzzy", choices=("", "process", "approve"), default="")
        return parser

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()

        kwargs = {"overwrite": self.args.overwrite}
        for arg in ("author_name", "author_email", "method", "fuzzy", "conflicts"):
            value = getattr(self.args, arg, None)
            if value:
                kwargs[arg] = value

        if self.args.input and self.args.input != "-":
            with Path(self.args.input).open("rb") as handle:
                result = obj.upload(handle, **kwargs)
        else:
            result = obj.upload(
                cast("BufferedStream", self.stdin).buffer.read(), **kwargs
            )

        if not UPLOAD_RESULT_FIELDS.issubset(result):
            msg = "Failed to upload translations!"
            raise CommandError(
                msg,
                detail=result.get("detail", ""),
            )


@register_command
class EditUnit(UnitCommand):
    """Edit a unit."""

    name = "edit-unit"
    description = "Edits a unit"

    @classmethod
    def add_parser(cls, subparser: _SubParsersAction[ArgumentParser]) -> ArgumentParser:
        """Create parser for command-line."""
        parser = super().add_parser(subparser)
        parser.add_argument(
            "--target",
            nargs="+",
            help="Target (translated) string(s)",
        )
        parser.add_argument(
            "--state",
            type=int,
            help="Unit state (0: empty, 10: fuzzy, 20: translated, 30: approved)",
        )
        parser.add_argument(
            "--explanation",
            help="String explanation",
        )
        parser.add_argument(
            "--extra-flags",
            help="Additional string flags",
        )
        return parser

    def run(self) -> None:
        """Executor."""
        obj = self.require_object()
        kwargs = {}
        if self.args.target is not None:
            kwargs["target"] = self.args.target
        if self.args.state is not None:
            kwargs["state"] = self.args.state
        if self.args.explanation is not None:
            kwargs["explanation"] = self.args.explanation
        if self.args.extra_flags is not None:
            kwargs["extra_flags"] = self.args.extra_flags
        if not kwargs:
            msg = "No changes specified!"
            raise CommandError(msg)
        obj.patch(**kwargs)


def parse_settings(args: Namespace, settings: SettingsSource | None) -> WeblateConfig:
    """Read settings based on command-line params."""
    config = WeblateConfig(args.config_section)
    if settings is None:
        if not args.no_config:
            config.load(args.config, project_path=args.project_config)
    else:
        for section, key, value in settings:
            config.set(section, key, value)

    if args.task_timeout is not None:
        config.set(config.section, "task_timeout", args.task_timeout)
    if args.key:
        config.cli_key = args.key
    if args.url:
        config.cli_url = args.url
    if args.allow_insecure_http:
        config.cli_allow_insecure_http = True
    if args.allow_insecure_ssl:
        config.cli_allow_insecure_ssl = True

    config.validate_url_key()

    return config


def main(
    *,
    settings: SettingsSource | None = None,
    stdout: OutputStream | TextIO | None = None,
    stdin: BufferedStream | TextIO | None = None,
    args: list[str] | None = None,
) -> int:
    """Parse arguments and execute the selected command."""
    parser = get_parser()
    argv = sys.argv[1:] if args is None else args
    parsed_args = parser.parse_args(argv)

    # Let csv.writer supply CRLF without a second newline translation on Windows.
    if (
        args is None
        and stdout is None
        and parsed_args.format == "csv"
        and isinstance(sys.stdout, TextIOWrapper)
    ):
        sys.stdout.reconfigure(newline="")

    debug_handler: logging.Handler | None = None
    previous_wlc_level: int | None = None
    previous_wlc_propagate: bool | None = None
    if parsed_args.debug:
        debug_handler, previous_wlc_level, previous_wlc_propagate = (
            enable_debug_logging()
        )

    try:
        config = parse_settings(parsed_args, settings)
    except WLCConfigurationError as error:
        print_stderr(f"Error: {error}")
        return 1

    try:
        command = COMMANDS[parsed_args.command](
            parsed_args, config, stdout=stdout, stdin=stdin
        )
        command.run()
    except WeblateDeniedError:
        url, key = config.get_url_key()
        if key:
            print_stderr(f"API key configured for {url} was rejected by server.")
        else:
            print_stderr(f"Missing API key for {url}.")
            print_stderr(
                "The API key can be specified by --key or in the configuration file."
            )
        return 1
    except RequestException as error:
        print_stderr(f"Request failed: {_redact_cli_error(error, config)}")
        return 10
    except (CommandError, WeblateException, WLCConfigurationError, OSError) as error:
        print_stderr(f"Error: {_redact_cli_error(error, config)}")
        return 1
    else:
        return 0
    finally:
        if (
            debug_handler is not None
            and previous_wlc_level is not None
            and previous_wlc_propagate is not None
        ):
            disable_debug_logging(
                debug_handler,
                previous_level=previous_wlc_level,
                previous_propagate=previous_wlc_propagate,
            )
