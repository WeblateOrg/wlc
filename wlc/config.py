# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Weblate API library, configuration."""

from __future__ import annotations

import os
import stat
from configparser import Error as ConfigParserError
from configparser import NoOptionError, ParsingError, RawConfigParser
from errno import ELOOP
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NoReturn, TypeAlias, cast

from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

from .const import API_URL, DEFAULT_TASK_TIMEOUT
from .request_options import (
    REQUEST_OPTION_ERRORS,
    validate_request_options,
    validate_task_timeout,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["NoOptionError", "WLCConfigurationError", "WeblateConfig"]

RequestOptions: TypeAlias = tuple[int, list[int] | None, list[str], float, int]
URLSource: TypeAlias = Literal["default", "cli", "env", "explicit", "user", "project"]
KeySource: TypeAlias = Literal["none", "cli", "env", "keys"]
Origin: TypeAlias = tuple[str, str, int]

INSECURE_HTTP_SECTION = "insecure_http"
INSECURE_SSL_SECTION = "insecure_ssl"
INSECURE_ENV_VALUES = {"1", "true", "yes", "on"}
DEFAULT_SCHEME_PORTS = {("http", 80), ("https", 443)}
PROJECT_CONFIG_NAMES = (".weblate", ".weblate.ini", "weblate.ini")
CHECK_PROJECT_PERMISSIONS = os.name == "posix" and hasattr(os, "geteuid")


def _load_config_paths(filename: str) -> Iterator[Path]:
    """Yield existing XDG configuration paths in preference order."""
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if not config_home:
        # Path.expanduser raises when the home directory cannot be resolved.
        config_home = os.path.expanduser("~/.config")  # ruff: ignore[os-path-expanduser]
    config_dirs = os.environ.get("XDG_CONFIG_DIRS") or "/etc/xdg"
    for directory in (config_home, *config_dirs.split(os.pathsep)):
        if directory:
            path = Path(directory) / filename
            if os.path.exists(path):  # ruff: ignore[os-path-exists]
                yield path


class WLCConfigurationError(Exception):
    """Configuration could not be loaded or combines unsafe option sources."""


class _ConfigParser(RawConfigParser):
    """Parse case-insensitive setting names and case-sensitive URL options."""

    def optionxform(self, optionstr: str) -> str:
        """Preserve URL spelling while folding ordinary option names."""
        if "://" in optionstr:
            return optionstr
        return super().optionxform(optionstr)


class WeblateConfig(_ConfigParser):
    """
    Configuration parser wrapper with defaults.

    :param section: Configuration section to use.

    The parser loads user configuration, optional project configuration, and
    command-line or environment overrides. API keys in project configuration are
    constrained so unscoped secrets can not be paired with a project-provided
    API URL.
    """

    def __init__(self, section: str = "weblate") -> None:
        """Construct WeblateConfig object."""
        super().__init__(delimiters=("=",))
        self.section: str = section
        self.cli_key: str | None = None
        self.cli_url: str | None = None
        self.cli_allow_insecure_http = False
        self.cli_allow_insecure_ssl = False
        self._config_url_source: URLSource = "default"
        self.set_defaults()

    def set_defaults(self) -> None:
        """Set default values."""
        self.add_section("keys")
        self.add_section(INSECURE_HTTP_SECTION)
        self.add_section(INSECURE_SSL_SECTION)
        self.add_section(self.section)
        self.set(self.section, "url", API_URL)
        self.set(self.section, "retries", "0")
        self.set(self.section, "timeout", "300")
        self.set(self.section, "task_timeout", str(DEFAULT_TASK_TIMEOUT))
        self.set(self.section, "status_forcelist", None)
        self.set(self.section, "allowed_methods", "HEAD\nDELETE\nOPTIONS\nPUT\nGET")
        self.set(self.section, "backoff_factor", "0")

    @staticmethod
    def find_config() -> Path | None:
        """Return the first user configuration file as a Path, or None."""
        # Handle Windows specifically
        for envname in ("APPDATA", "LOCALAPPDATA"):
            if path := os.environ.get(envname):
                win_path = Path(path) / "weblate.ini"
                if win_path.exists():
                    return win_path

        # Generic XDG paths
        skipped_directory = None
        for filename in ("weblate", "weblate.ini"):
            for candidate in _load_config_paths(filename):
                if filename == "weblate" and candidate.is_dir():
                    alternate = candidate.with_name("weblate.ini")
                    if alternate.is_file():
                        return alternate
                    if skipped_directory is None:
                        skipped_directory = candidate
                    continue
                return candidate

        return skipped_directory

    @staticmethod
    def _project_stat(path: Path) -> os.stat_result | None:
        """Inspect an optional discovery entry without hiding access failures."""
        try:
            return path.stat()
        except FileNotFoundError:
            return None

    @staticmethod
    def _safe_project_permissions(info: os.stat_result) -> bool:
        """Apply POSIX permission checks only where the platform supports them."""
        return not CHECK_PROJECT_PERMISSIONS or (
            info.st_uid in {0, os.geteuid()} and not info.st_mode & stat.S_IWOTH
        )

    @classmethod
    def _is_repository_root(cls, directory: Path) -> bool:
        """Recognize repository and worktree markers without running VCS tools."""
        for name in (".git", ".hg", ".svn"):
            info = cls._project_stat(directory / name)
            if info is not None and (
                stat.S_ISDIR(info.st_mode)
                or (name == ".git" and stat.S_ISREG(info.st_mode))
            ):
                return True
        return False

    @staticmethod
    def _unsafe_project_config(path: Path) -> NoReturn:
        """Reject an automatically selected file without changing endpoints."""
        msg = (
            f"Unsafe project configuration: {path}. "
            "Use --project-config PATH to select it explicitly."
        )
        raise WLCConfigurationError(msg)

    @classmethod
    def find_project_config(cls) -> Path | None:
        """Find the nearest configuration within repository and trust boundaries."""
        try:
            return cls._discover_project_config()
        except (OSError, RuntimeError) as error:
            msg = f"Could not inspect project configuration: {error}"
            raise WLCConfigurationError(msg) from None

    @classmethod
    def _project_file_in(cls, directory: Path, *, safe_directory: bool) -> Path | None:
        """Select the first regular configuration file, rejecting unsafe inputs."""
        for name in PROJECT_CONFIG_NAMES:
            path = directory / name
            info = cls._project_stat(path)
            if info is not None and stat.S_ISREG(info.st_mode):
                if not safe_directory or not cls._safe_project_permissions(info):
                    cls._unsafe_project_config(path)
                return path
        return None

    @staticmethod
    def _project_link_target(path: Path) -> Path:
        """Read a link, normalizing Windows' extended drive and UNC prefixes."""
        target = path.readlink()
        if target.drive.startswith("\\\\?\\"):
            value = str(target)[4:]
            if value[:4].upper() == "UNC\\":
                value = "\\\\" + value[4:]
            return Path(value)
        return target

    @classmethod
    def _resolve_project_path(
        cls, path: Path, boundary: Path, active: frozenset[Path]
    ) -> Path:
        """Validate each component before following another link or parent."""
        if not path.is_relative_to(boundary):
            cls._unsafe_project_config(path)
        current = boundary
        for part in path.relative_to(boundary).parts:
            if part == "..":
                if current == boundary:
                    cls._unsafe_project_config(path)
                current = current.parent
                continue
            current /= part
            info = current.lstat()
            # Junctions are directory reparse points rather than POSIX symlinks.
            junction = getattr(info, "st_reparse_tag", 0) == getattr(
                stat, "IO_REPARSE_TAG_MOUNT_POINT", -1
            )
            if stat.S_ISLNK(info.st_mode) or junction:
                if current in active:
                    raise OSError(ELOOP, "Symbolic link loop", str(current))
                target = cls._project_link_target(current)
                if not target.is_absolute():
                    target = current.parent / target
                current = cls._resolve_project_path(
                    target, boundary, active | {current}
                )
            elif not cls._safe_project_permissions(info):
                cls._unsafe_project_config(current)
        return current

    @classmethod
    def _discover_project_config(cls) -> Path | None:
        """Walk trusted directories and validate the selected file's target."""
        directory = Path.cwd()
        directories = []
        candidate = None
        while True:
            safe = cls._safe_project_permissions(directory.stat())
            if candidate is None:
                candidate = cls._project_file_in(directory, safe_directory=safe)
            if not safe:
                break
            directories.append(directory)
            if cls._is_repository_root(directory) or directory == directory.parent:
                break
            directory = directory.parent

        if candidate is None:
            return None

        boundary = directories[-1]
        if not cls._is_repository_root(boundary):
            boundary = candidate.parent
        cls._resolve_project_path(candidate, boundary, frozenset())
        return candidate

    def _restrict_project_config(self, parser: RawConfigParser) -> None:
        """Drop settings that discovered project configuration can not supply."""
        parser.remove_section(INSECURE_HTTP_SECTION)
        parser.remove_section(INSECURE_SSL_SECTION)
        for option in ("allow_insecure_http", "allow_insecure_ssl"):
            parser.remove_option(parser.default_section, option)
        if parser.has_section(self.section):
            for option in ("allow_insecure_http", "allow_insecure_ssl"):
                parser.remove_option(self.section, option)
        project_url = parser.get(self.section, "url", fallback=None)
        if parser.has_section("keys"):
            project_key_url = self._normalize_key_url(project_url or "")
            for key_url in parser.options("keys"):
                if self._normalize_key_url(key_url) != project_key_url:
                    parser.remove_option("keys", key_url)

    def _read_config(self, path: Path | str, url_source: URLSource) -> list[str]:
        """Read configuration and remember whether it supplied the API URL."""
        parser = _ConfigParser(delimiters=("=",))
        try:
            loaded = parser.read(path)
        except UnicodeError:
            msg = f"Invalid configuration file: {path} (UnicodeError)"
            raise WLCConfigurationError(msg) from None
        except ConfigParserError as error:
            # Parser diagnostics can include credentials from the input file.
            detail = type(error).__name__
            line = getattr(error, "lineno", None)
            if line is None and isinstance(error, ParsingError):
                # Pylint misses the exception type narrowing here.
                line = error.errors[0][0]  # pylint: disable=no-member
            if line is not None:
                detail += f" at line {line}"
            msg = f"Invalid configuration file: {path} ({detail})"
            raise WLCConfigurationError(msg) from None
        if not loaded:
            return loaded

        if url_source == "project":
            self._restrict_project_config(parser)
        # Updating an option keeps its position, so drop the entries this file
        # sets to keep [keys] ordered by the file that last set each of them.
        for key_url in self._local_section_items(parser, "keys"):
            self.remove_option("keys", key_url)
        config_data = StringIO()
        parser.write(config_data)
        config_data.seek(0)
        self.read_file(config_data)
        if parser.has_option(self.section, "url"):
            self._config_url_source = url_source

        return loaded

    def load(
        self,
        path: Path | str | None = None,
        *,
        project_path: Path | str | None = None,
    ) -> None:
        """
        Load configuration from an explicit path or discovered locations.

        When ``path`` is specified, only that file is loaded. Otherwise the user
        configuration is loaded first, followed by the nearest project
        configuration file within discovery boundaries. ``project_path`` selects
        a project file explicitly while retaining user configuration and project
        restrictions. It cannot be combined with ``path``.
        """
        if path is not None and project_path is not None:
            msg = "Cannot combine explicit configuration and project configuration."
            raise WLCConfigurationError(msg)
        if path is not None:
            loaded = self._read_config(path, "explicit")
            if not loaded:
                msg = f"Could not read configuration file: {Path(path).absolute()}"
                raise WLCConfigurationError(msg)
        else:
            config = self.find_config()
            if config is not None and (
                not config.is_file() or not self._read_config(config, "user")
            ):
                msg = f"Could not read configuration file: {config.absolute()}"
                raise WLCConfigurationError(msg)
            config = (
                Path(project_path)
                if project_path is not None
                else self.find_project_config()
            )
            if config is not None and not self._read_config(config, "project"):
                msg = f"Could not read configuration file: {config.absolute()}"
                raise WLCConfigurationError(msg)

        if self.has_option(self.section, "key"):
            msg = "Using 'key' in settings is insecure, use [keys] section instead."
            raise WLCConfigurationError(msg)
        self._validate_insecure_configuration()

    @staticmethod
    def _environment_enabled(name: str) -> bool:
        """Return whether an enable-only environment option is set."""
        return os.environ.get(name, "").lower() in INSECURE_ENV_VALUES

    @staticmethod
    def _normalize_origin(
        value: str, expected_scheme: str, *, allow_auth: bool = False
    ) -> Origin:
        """Normalize a configured URL to scheme, host, and effective port."""
        section = (
            INSECURE_SSL_SECTION
            if expected_scheme == "https"
            else INSECURE_HTTP_SECTION
        )
        try:
            url = parse_url(value)
            explicit_port = url.port
        except (LocationParseError, ValueError) as error:
            msg = f"Invalid origin in [{section}]: {value}"
            raise WLCConfigurationError(msg) from error
        if (
            url.scheme != expected_scheme
            or url.host is None
            or (url.auth is not None and not allow_auth)
        ):
            msg = f"Invalid origin in [{section}]: {value}"
            raise WLCConfigurationError(msg)
        port = (
            explicit_port
            if explicit_port is not None
            else (443 if expected_scheme == "https" else 80)
        )
        return expected_scheme, url.host.strip("[]").lower(), port

    @staticmethod
    def _normalize_key_url(value: str) -> str:
        """
        Return the form of a URL used to match it against [keys] entries.

        This uses the HTTP transport's URL parser and removes the default port
        of the scheme. Values it can not parse are only matched literally.
        """
        try:
            url = parse_url(value)
        except LocationParseError:
            return value
        if (url.scheme, url.port) in DEFAULT_SCHEME_PORTS:
            url = url._replace(port=None)
        return url.url

    def _get_scoped_key(self, url: str) -> str:
        """
        Return the [keys] entry for a URL, or an empty string.

        An entry spelled like the URL takes precedence. Otherwise the equivalent
        entry loaded last is used, so that later configuration files win as they
        do for identically spelled entries.
        """
        keys = self._direct_section_items("keys")
        equivalent = {self._normalize_key_url(k): v for k, v in keys.items()}
        fallback = equivalent.get(self._normalize_key_url(url))
        return keys.get(url, fallback) or ""

    @classmethod
    def _parse_boolean(cls, section: str, option: str, value: str | None) -> bool:
        """Parse a boolean security setting and fail closed on invalid values."""
        normalized = "" if value is None else value.lower()
        if normalized not in cls.BOOLEAN_STATES:
            msg = f"Invalid boolean value for [{section}] {option}: {value}"
            raise WLCConfigurationError(msg)
        return cls.BOOLEAN_STATES[normalized]

    def _validate_legacy_insecure_option(self, option: str, section: str) -> None:
        """Reject enabled global insecure settings in trusted configuration."""
        if not self.has_option(self.section, option):
            return
        value = self.get(self.section, option, raw=True)
        if self._parse_boolean(self.section, option, value):
            msg = (
                f"Global '{option}' is not supported; configure the trusted origin "
                f"in [{section}] instead."
            )
            raise WLCConfigurationError(msg)

    @staticmethod
    def _local_section_items(
        parser: RawConfigParser, section: str
    ) -> dict[str, str | None]:
        """Return a parser's entries without ConfigParser DEFAULT inheritance."""
        sections = cast("dict[str, dict[str, str | None]]", vars(parser)["_sections"])
        return sections.get(section, {})

    def _direct_section_items(self, section: str) -> dict[str, str | None]:
        """Return section-local entries without ConfigParser DEFAULT inheritance."""
        return self._local_section_items(self, section)

    def _validate_insecure_section(self, section: str, scheme: str) -> None:
        """Validate all entries in an origin-scoped insecure section."""
        origins: set[Origin] = set()
        for option, value in self._direct_section_items(section).items():
            origin = self._normalize_origin(option, scheme)
            if origin in origins:
                msg = f"Duplicate origin in [{section}]."
                raise WLCConfigurationError(msg)
            origins.add(origin)
            self._parse_boolean(section, option, value)

    def _validate_insecure_configuration(self) -> None:
        """Validate trusted origin-scoped transport exceptions."""
        self._validate_legacy_insecure_option(
            "allow_insecure_http", INSECURE_HTTP_SECTION
        )
        self._validate_legacy_insecure_option(
            "allow_insecure_ssl", INSECURE_SSL_SECTION
        )
        self._validate_insecure_section(INSECURE_HTTP_SECTION, "http")
        self._validate_insecure_section(INSECURE_SSL_SECTION, "https")

    def _get_url_key_sources(self) -> tuple[str, URLSource, str, KeySource]:
        """Get API URL, key, and their sources."""
        if self.cli_url:
            url = self.cli_url
            url_source: URLSource = "cli"
        elif env_url := os.environ.get("WLC_URL", ""):
            url = env_url
            url_source = "env"
        else:
            url = cast("str", self.get(self.section, "url"))
            url_source = self._config_url_source

        if self.cli_key:
            key = self.cli_key
            key_source: KeySource = "cli"
        elif env_key := os.environ.get("WLC_KEY", ""):
            key = env_key
            key_source = "env"
        else:
            key = self._get_scoped_key(url)
            key_source = "keys" if key else "none"

        if url_source == "project":
            self._validate_project_overrides(key_source)

        return url, url_source, key, key_source

    def _validate_project_overrides(self, key_source: KeySource) -> None:
        """Require unscoped secrets and security flags to pin project URLs."""
        if key_source == "cli":
            msg = "Using --key with project configuration requires --url."
            raise WLCConfigurationError(msg)
        if key_source == "env":
            msg = "Using WLC_KEY with project configuration requires WLC_URL."
            raise WLCConfigurationError(msg)
        for cli_enabled, option in (
            (self.cli_allow_insecure_http, "--allow-insecure-http"),
            (self.cli_allow_insecure_ssl, "--allow-insecure-ssl"),
        ):
            if cli_enabled:
                msg = f"Using {option} with project configuration requires --url."
                raise WLCConfigurationError(msg)
        for env_enabled, option in (
            (
                self._environment_enabled("WLC_ALLOW_INSECURE_HTTP"),
                "WLC_ALLOW_INSECURE_HTTP",
            ),
            (
                self._environment_enabled("WLC_ALLOW_INSECURE_SSL"),
                "WLC_ALLOW_INSECURE_SSL",
            ),
        ):
            if env_enabled:
                msg = f"Using {option} with project configuration requires WLC_URL."
                raise WLCConfigurationError(msg)

    def validate_url_key(self) -> None:
        """
        Validate URL and key source combination.

        When the API URL comes from project configuration, unscoped keys must
        pin the destination explicitly:
        ``WLC_KEY`` requires ``WLC_URL``, and a command-line key requires a
        command-line URL.
        """
        self._validate_insecure_configuration()
        self._get_url_key_sources()

    def get_url_key(self) -> tuple[str, str]:
        """Get the resolved API URL and API key."""
        url, _url_source, key, _key_source = self._get_url_key_sources()
        return url, key

    def _get_request_int(self, option: str) -> int:
        """Parse a request option without including its value in diagnostics."""
        try:
            return int(self.get(self.section, option))
        except (TypeError, ValueError):
            msg = f"{option} must be an integer."
            raise WLCConfigurationError(msg) from None

    def get_task_timeout(self) -> int:
        """Return the configured task wait in seconds."""
        try:
            return validate_task_timeout(self._get_request_int("task_timeout"))
        except ValueError as error:
            raise WLCConfigurationError(str(error)) from None

    def get_request_options(self) -> RequestOptions:
        """Get validated request retry and timeout options."""
        retries = self._get_request_int("retries")
        timeout = self._get_request_int("timeout")
        status_forcelist = self.get(self.section, "status_forcelist")
        if status_forcelist is not None:
            try:
                status_forcelist = (
                    [int(code) for code in status_forcelist.split(",")]
                    if status_forcelist.strip()
                    else []
                )
            except ValueError:
                raise WLCConfigurationError(
                    REQUEST_OPTION_ERRORS["status_forcelist"]
                ) from None
        try:
            backoff_factor = float(self.get(self.section, "backoff_factor"))
        except (TypeError, ValueError):
            raise WLCConfigurationError(
                REQUEST_OPTION_ERRORS["backoff_factor"]
            ) from None
        try:
            validate_request_options(retries, status_forcelist, backoff_factor, timeout)
        except ValueError as error:
            raise WLCConfigurationError(str(error)) from None
        allowed_methods = [
            method
            for chunk in self.get(self.section, "allowed_methods").split(",")
            for method in chunk.split()
        ]
        return retries, status_forcelist, allowed_methods, backoff_factor, timeout

    def get_allow_insecure_http(self) -> bool:
        """
        Return whether authenticated non-local HTTP URLs are allowed.

        The insecure HTTP opt-in is enable-only. Persistent configuration is
        scoped to the selected network origin.
        """
        return self._get_allow_insecure(
            INSECURE_HTTP_SECTION,
            "http",
            cli_enabled=self.cli_allow_insecure_http,
            env_name="WLC_ALLOW_INSECURE_HTTP",
        )

    def get_allow_insecure_ssl(self) -> bool:
        """Return whether TLS verification is disabled for the selected origin."""
        return self._get_allow_insecure(
            INSECURE_SSL_SECTION,
            "https",
            cli_enabled=self.cli_allow_insecure_ssl,
            env_name="WLC_ALLOW_INSECURE_SSL",
        )

    def _get_allow_insecure(
        self,
        section: str,
        scheme: str,
        *,
        cli_enabled: bool,
        env_name: str,
    ) -> bool:
        """Resolve an enable-only insecure transport option."""
        self._validate_insecure_configuration()
        url, _url_source, _key, _key_source = self._get_url_key_sources()
        if cli_enabled or self._environment_enabled(env_name):
            return True

        try:
            selected_origin = self._normalize_origin(url, scheme, allow_auth=True)
        except WLCConfigurationError:
            return False

        for option, value in self._direct_section_items(section).items():
            if self._normalize_origin(
                option, scheme
            ) == selected_origin and self._parse_boolean(section, option, value):
                return True
        return False
