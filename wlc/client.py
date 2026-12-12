# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Weblate HTTP client."""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Collection, Iterable, Iterator, Mapping
from http import HTTPStatus
from ipaddress import ip_address
from time import monotonic_ns, sleep
from typing import TYPE_CHECKING, Any, BinaryIO, TextIO, TypeAlias, TypeVar, cast
from urllib.parse import unquote, urljoin

import requests
import requests.auth
from requests import Response
from requests.adapters import HTTPAdapter
from urllib3.exceptions import LocationParseError
from urllib3.util import Url, parse_url
from urllib3.util.retry import Retry

from . import tasks
from .base import LazyObject
from .const import API_URL, DEFAULT_TASK_TIMEOUT, USER_AGENT
from .exceptions import (
    WeblateDeniedError,
    WeblateException,
    WeblatePermissionError,
    WeblateTaskTimeoutError,
    WeblateThrottlingError,
)
from .http_debug import log_failure_debug, log_request_debug, log_response_debug
from .models import (
    Activity,
    Category,
    Change,
    Component,
    Language,
    Project,
    Statistics,
    Translation,
    Unit,
)
from .request_options import validate_request_options, validate_task_timeout
from .utils import require_url_string

if TYPE_CHECKING:
    from .config import WeblateConfig

Origin: TypeAlias = tuple[str | None, str | None, int | None]
JSONValue: TypeAlias = (
    str | int | float | bool | list["JSONValue"] | dict[str, "JSONValue"] | None
)
JSONDict: TypeAlias = dict[str, Any]
RequestPayload: TypeAlias = Mapping[str, object]
QueryScalar: TypeAlias = str | bytes | int | float
QueryValue: TypeAlias = QueryScalar | Iterable[QueryScalar] | None
RequestParams: TypeAlias = Mapping[str, QueryValue]
FileContent: TypeAlias = str | bytes | BinaryIO | TextIO
FileSpec: TypeAlias = (
    FileContent
    | tuple[str | None, FileContent]
    | tuple[str | None, FileContent, str]
    | tuple[str | None, FileContent, str, Mapping[str, str]]
)
RequestFiles: TypeAlias = Mapping[str, FileSpec]
WeblateObject: TypeAlias = Project | Component | Translation | Unit
LazyObjectT = TypeVar("LazyObjectT", bound=LazyObject)

_NS_PER_SECOND = 1_000_000_000
_OBJECT_PATH_DECODE_LIMIT = 4


def _has_unsafe_object_path_syntax(candidate: str) -> bool:
    """Check a single decoded form of an object path for unsafe syntax."""
    return (
        not candidate
        or candidate.startswith("/")
        or candidate.endswith("/")
        or any(segment in {"", ".", ".."} for segment in candidate.split("/"))
        or any(character in candidate for character in "\\?#")
        or not candidate.isprintable()
    )


def _validate_object_path(path: str) -> None:
    """
    Reject object paths that can change the constructed API endpoint.

    Checks the raw, NFKD-normalized, and percent-decoded forms of the path.
    NFKD is deliberate: composing forms can merge the last digit of an escape with
    a following combining mark and hide the escape from decoding.
    """
    candidate = path
    for _decode_depth in range(_OBJECT_PATH_DECODE_LIMIT):
        normalized = unicodedata.normalize("NFKD", candidate)
        decoded = unquote(normalized)
        if (
            _has_unsafe_object_path_syntax(candidate)
            or _has_unsafe_object_path_syntax(normalized)
            or not candidate.count("/") == normalized.count("/") == decoded.count("/")
        ):
            msg = "Invalid object path."
            raise WeblateException(msg)

        if decoded == normalized:
            return
        candidate = decoded

    msg = "Invalid object path."
    raise WeblateException(msg)


# pylint: disable-next=too-few-public-methods
class _NoNetrcAuth(requests.auth.AuthBase):
    """Prevent automatic authentication from ambient credential sources."""

    def __call__(self, r: requests.PreparedRequest) -> requests.PreparedRequest:
        return r


# The public client exposes transport helpers and API resource operations.
# pylint: disable-next=too-many-instance-attributes,too-many-public-methods
class Weblate:  # ruff: ignore[too-many-public-methods]
    """
    Weblate API wrapper object.

    :param key: API key used for authenticated requests.
    :param url: API server URL. The URL should point to the Weblate API root.
    :param config: Configuration object. When supplied, it overrides the other
        connection and request options.
    :param retries: Total number of HTTP retries.
    :param status_forcelist: HTTP status codes that should trigger retries.
    :param allowed_methods: HTTP methods that may be retried.
    :param backoff_factor: Retry backoff factor passed to urllib3.
    :param timeout: HTTP request timeout in seconds.
    :param task_timeout: Task wait in seconds, overriding configuration.
        Zero allows unlimited waiting.
    :param allow_insecure_http: Allow API keys over non-local ``http://`` URLs.
    :param allow_insecure_ssl: Disable TLS certificate verification.

    When an API key is configured, non-local ``http://`` URLs are rejected by
    default. Use HTTPS, loopback HTTP for local development, or set
    ``allow_insecure_http`` only for legacy deployments where HTTPS is not
    available. Credentials embedded in API URLs are not supported; configure
    an API key instead.
    """

    # pylint: disable-next=too-many-arguments
    def __init__(
        self,
        *,
        key: str = "",
        url: str = API_URL,
        config: WeblateConfig | None = None,
        retries: int = 0,
        status_forcelist: Collection[int] | None = None,
        allowed_methods: Collection[str] | None = None,
        backoff_factor: float = 0,
        timeout: int = 300,
        task_timeout: int | None = None,
        allow_insecure_http: bool = False,
        allow_insecure_ssl: bool = False,
    ) -> None:
        """Create the object, storing key, API URL, and request options."""
        self.session = requests.Session()
        self.session.auth = _NoNetrcAuth()
        self.retry_total: int
        self.status_forcelist: Collection[int] | None
        self.allowed_methods: Collection[str]
        self.backoff_factor: float
        self.timeout: int
        self.allow_insecure_http: bool
        self.allow_insecure_ssl: bool
        if config is not None:
            self.url, self.key = config.get_url_key()
            if task_timeout is None:
                task_timeout = config.get_task_timeout()
            (
                self.retry_total,
                self.status_forcelist,
                self.allowed_methods,
                self.backoff_factor,
                self.timeout,
            ) = config.get_request_options()
            self.allow_insecure_http = config.get_allow_insecure_http()
            self.allow_insecure_ssl = config.get_allow_insecure_ssl()
        else:
            self.key = key
            self.url = url
            self.retry_total = retries
            self.status_forcelist = status_forcelist
            self.timeout = timeout
            self.allow_insecure_http = allow_insecure_http
            self.allow_insecure_ssl = allow_insecure_ssl
            self.allowed_methods = allowed_methods or [
                "HEAD",
                "GET",
                "PUT",
                "PATCH",
                "DELETE",
                "OPTIONS",
            ]
            self.backoff_factor = backoff_factor

        try:
            self.task_timeout = validate_task_timeout(
                DEFAULT_TASK_TIMEOUT if task_timeout is None else task_timeout
            )
            validate_request_options(
                self.retry_total,
                self.status_forcelist,
                self.backoff_factor,
                self.timeout,
            )
        except ValueError as error:
            raise WeblateException(str(error)) from None
        self._validate_api_key()

        retry_config = Retry(
            total=self.retry_total,
            backoff_factor=self.backoff_factor,
            status_forcelist=self.status_forcelist,
            allowed_methods=self.allowed_methods,
            raise_on_status=False,
        )
        self.adapter = HTTPAdapter(pool_connections=1, max_retries=retry_config)
        self.session.mount("http://", self.adapter)
        self.session.mount("https://", self.adapter)

        if not self.url.endswith("/"):
            self.url += "/"
        self.api_origin = self.get_origin(self.parse_request_url(self.url))
        self.validate_authenticated_transport()

    def _validate_api_key(self) -> None:
        """Reject API keys that can not be safely used in an HTTP header."""
        if not (self.key.isascii() and self.key.isprintable()):
            msg = "API key must contain only printable ASCII characters."
            raise WeblateException(msg)

    @staticmethod
    def is_loopback_host(hostname: str | None) -> bool:
        """Return whether a host resolves to a local loopback literal/name."""
        if hostname is None:
            return False
        normalized_hostname = hostname.strip("[]")
        if normalized_hostname.lower() == "localhost":
            return True
        try:
            return ip_address(normalized_hostname).is_loopback
        except ValueError:
            return False

    @staticmethod
    def parse_request_url(url: str) -> Url:
        """Parse and validate a URL using the HTTP transport's parser."""
        try:
            parsed_url = parse_url(url)
        except LocationParseError as error:
            msg = "Invalid URL."
            raise WeblateException(msg) from error
        if parsed_url.auth is not None:
            msg = (
                "Credentials embedded in URLs are not supported. "
                "Configure an API key instead."
            )
            raise WeblateException(msg)
        return parsed_url

    def validate_authenticated_transport(self) -> None:
        """Prevent sending API tokens over non-local cleartext HTTP."""
        parsed_url = self.parse_request_url(self.url)
        if (
            self.key
            and parsed_url.scheme == "http"
            and not self.is_loopback_host(parsed_url.host)
            and not self.allow_insecure_http
        ):
            msg = (
                "Refusing to use an API key over insecure HTTP. "
                "Use HTTPS or explicitly enable insecure HTTP."
            )
            raise WeblateException(msg)

    @staticmethod
    def get_effective_port(url: Url) -> int | None:
        """Return explicit port or the default for the URL scheme."""
        if url.port is not None:
            return url.port
        if url.scheme == "https":
            return 443
        if url.scheme == "http":
            return 80
        return None

    @classmethod
    def get_origin(cls, url: Url) -> Origin:
        """Return normalized origin tuple for a parsed URL."""
        return (url.scheme, url.host, cls.get_effective_port(url))

    def normalize_request_url(self, path: str) -> str:
        """Resolve a request path and reject cross-origin targets."""
        try:
            resolved_url = urljoin(self.url, require_url_string(path))
        except ValueError:
            msg = "Invalid URL."
            raise WeblateException(msg) from None
        url = self.parse_request_url(resolved_url)
        if self.get_origin(url) != self.api_origin:
            msg = "Server returned a URL outside the configured API origin."
            raise WeblateException(msg)
        return url.url

    @staticmethod
    def permission_error_message(error: requests.HTTPError) -> str | None:
        """Get detail from serialized DRF PermissionDenied exception."""
        if error.response is None:
            return None

        try:
            response_json = error.response.json()
        except json.JSONDecodeError:
            return None

        if not isinstance(response_json, dict):
            return None

        # Since Weblate 5.10
        errors = response_json.get("errors")
        if isinstance(errors, list):
            details = [
                item["detail"]
                for item in errors
                if isinstance(item, dict) and isinstance(item.get("detail"), str)
            ]
            if details:
                return ", ".join(details)

        # Weblate before 5.10
        detail = response_json.get("detail")
        if isinstance(detail, str):
            return detail

        return None

    def process_error(self, error: requests.RequestException) -> None:
        """Raise WeblateException for known HTTP errors."""
        if isinstance(error, requests.HTTPError):
            if error.response is None:
                msg = "Server returned an invalid response."
                raise WeblateException(msg) from error
            status_code = error.response.status_code

            match status_code:
                case _ if (
                    HTTPStatus.MULTIPLE_CHOICES <= status_code < HTTPStatus.BAD_REQUEST
                ):
                    msg = (
                        "Server responded with an unexpected HTTP redirect. "
                        "Please check your configuration."
                    )
                    raise WeblateException(msg) from error
                case 429:
                    headers = error.response.headers
                    raise WeblateThrottlingError(
                        limit=headers.get("X-RateLimit-Limit", "unknown"),
                        retry_after=headers.get("Retry-After", "unknown"),
                    ) from error
                case 404:
                    msg = (
                        "Object not found on the server "
                        "(maybe operation is not supported on the server)"
                    )
                    raise WeblateException(msg) from error
                case 403:
                    raise WeblatePermissionError(
                        self.permission_error_message(error)
                    ) from error
                case 401:
                    raise WeblateDeniedError from error
                case _:
                    reason = error.response.reason
                    try:
                        error_string = str(error.response.json())
                    # pylint: disable-next=broad-exception-caught
                    except Exception:  # ruff: ignore[catch-exception-or-base-exception]
                        error_string = ""
                    msg = f"HTTP error {status_code}: {reason} {error_string}"
                    raise WeblateException(msg) from error

    def raw_request(
        self,
        method: str,
        path: str,
        *,
        data: RequestPayload | None = None,
        files: RequestFiles | None = None,
        params: RequestParams | None = None,
    ) -> bytes:
        """Construct request object and returns raw content."""
        response = self.invoke_request(
            method, path, data=data, files=files, params=params
        )

        return response.content

    def request(
        self,
        method: str,
        path: str,
        *,
        data: RequestPayload | None = None,
        files: RequestFiles | None = None,
        params: RequestParams | None = None,
    ) -> JSONValue:
        """Construct request object and returns json response."""
        response = self.invoke_request(
            method, path, data=data, files=files, params=params
        )

        return tasks.response_json(response)

    def wait_for_task(self, task_url: str, *, timeout: int | None = None) -> JSONValue:
        """Poll a task until completion and return its operation-specific result."""
        try:
            seconds = validate_task_timeout(
                self.task_timeout if timeout is None else timeout
            )
        except ValueError as error:
            raise WeblateException(str(error)) from None
        deadline = monotonic_ns() + seconds * _NS_PER_SECOND if seconds else None
        while deadline is None or monotonic_ns() < deadline:
            status = self.get(task_url)
            if not isinstance(status, dict) or not isinstance(
                status.get("completed"), bool
            ):
                msg = "Invalid task status."
                raise WeblateException(msg)
            if status["completed"]:
                if "result" not in status:
                    msg = "Completed task has no result."
                    raise WeblateException(msg)
                return status["result"]
            if deadline is None:
                sleep(1)
            else:
                remaining = deadline - monotonic_ns()
                if remaining <= 0:
                    break
                sleep(min(remaining, _NS_PER_SECOND) / _NS_PER_SECOND)
        raise WeblateTaskTimeoutError(task_url)

    @staticmethod
    def check_response(response: Response) -> None:
        """Verify response code for a requests response."""
        response.raise_for_status()
        if HTTPStatus.MULTIPLE_CHOICES <= response.status_code < HTTPStatus.BAD_REQUEST:
            msg = "Server redirected"
            raise requests.HTTPError(msg, response=response)

    def invoke_request(
        self,
        method: str,
        path: str,
        *,
        data: RequestPayload | None = None,
        files: RequestFiles | None = None,
        params: RequestParams | None = None,
    ) -> Response:
        """Construct request object."""
        try:
            path = self.normalize_request_url(path)
        except WeblateException as error:
            log_failure_debug(method, "<rejected URL>", error)
            raise
        headers = {"user-agent": USER_AGENT, "Accept": "application/json"}
        if self.key:
            headers["Authorization"] = f"Token {self.key}"
        verify_ssl = not self.allow_insecure_ssl

        json_data: RequestPayload | None
        if files:
            # multipart/form upload
            json_data = None
        else:
            # JSON params to handle complex structures
            json_data = data
            data = None
        log_request_debug(
            method,
            path,
            headers,
            params=params,
            json_data=json_data,
            data=data,
            files=files,
        )
        try:
            response = self.session.request(
                method,
                path,
                headers=headers,
                params=params,
                json=json_data,
                data=data,
                verify=verify_ssl,
                files=files,
                allow_redirects=False,
                timeout=self.timeout,
            )
            log_response_debug(response)
            self.check_response(response)
        except requests.exceptions.RequestException as error:
            log_failure_debug(method, path, error, headers=headers)
            self.process_error(error)
            raise
        return response

    def post(
        self,
        path: str,
        *,
        files: RequestFiles | None = None,
        params: RequestParams | None = None,
        **kwargs: object,
    ) -> JSONDict:
        """Perform POST request on the API."""
        return cast(
            "JSONDict",
            self.request("post", path, data=kwargs, files=files, params=params),
        )

    def _post_factory(self, prefix: str, path: str, kwargs: RequestPayload) -> JSONDict:
        """Create an object at the given API path."""
        _validate_object_path(path)
        # Preserve post() overrides and its handling of reserved transport options.
        return self.post(f"{prefix}/{path}/", **cast("JSONDict", kwargs))

    def get(self, path: str, *, params: RequestParams | None = None) -> JSONValue:
        """Perform GET request on the API."""
        return self.request("get", path, params=params)

    def list_factory(  # ruff: ignore[complex-structure]
        self,
        path: str,
        parser: type[LazyObjectT],
        *,
        params: RequestParams | None = None,
    ) -> Iterator[LazyObjectT]:
        """Iterate over parsed objects across API result pages."""
        while path is not None:
            data = self.get(path, params=params)
            params = None
            if isinstance(data, list):
                results = data
            elif isinstance(data, dict) and isinstance(data.get("results"), list):
                results = cast("list[JSONValue]", data["results"])
            else:
                msg = "Server returned an invalid list response."
                raise WeblateException(msg)
            for item in results:
                if not isinstance(item, dict):
                    msg = "Server returned an invalid list item."
                    raise WeblateException(msg)
                try:
                    yield parser(weblate=self, **cast("JSONDict", item))
                except TypeError as error:
                    msg = "Server returned an invalid list item."
                    raise WeblateException(msg) from error
            if isinstance(data, list):
                break

            next_url = data.get("next")
            if next_url is None:
                break
            if not isinstance(next_url, str):
                msg = "Server returned an invalid pagination link."
                raise WeblateException(msg)
            if not next_url:
                break
            path = next_url

    def _get_factory(
        self, prefix: str, path: str, parser: type[LazyObjectT]
    ) -> LazyObjectT:
        """Fetch and parse an object at the given API path."""
        _validate_object_path(path)
        data = self.get(f"{prefix}/{path}/")
        if not isinstance(data, dict) or not isinstance(data.get("url"), str):
            msg = "Server returned an invalid object response."
            raise WeblateException(msg)
        try:
            return parser(weblate=self, **cast("JSONDict", data))
        except TypeError as error:
            msg = "Server returned an invalid object response."
            raise WeblateException(msg) from error

    def get_object(self, path: str) -> WeblateObject:
        """
        Return object based on path.

        Operates on (project, component or translation objects.
        """
        parts = path.strip("/").split("/")
        try:
            int(path)
            return self.get_unit(path)
        except ValueError:
            pass
        match len(parts):
            case 3:
                return self.get_translation(path)
            case 2:
                return self.get_component(path)
            case 1:
                return self.get_project(path)
        msg = "Invalid object path."
        raise WeblateException(msg)

    def get_project(self, path: str) -> Project:
        """Return project of given path."""
        return self._get_factory("projects", path, Project)

    def get_component(self, path: str) -> Component:
        """Return component of given path."""
        return self._get_factory("components", path, Component)

    def get_translation(self, path: str) -> Translation:
        """Return translation of given path."""
        return self._get_factory("translations", path, Translation)

    def get_unit(self, path: str) -> Unit:
        """Return unit of given path."""
        return self._get_factory("units", path, Unit)

    def get_activity(self) -> Activity:
        """Fetch daily activity and up to ten recently active projects."""
        data = self.get("activity/")
        message = "Invalid activity response."
        if not isinstance(data, dict):
            raise WeblateException(message)
        daily = data.get("daily_activity")
        projects = data.get("projects")
        if (
            not isinstance(daily, list)
            or not daily
            or any(
                not isinstance(value, int) or isinstance(value, bool) or value < 0
                for value in daily
            )
            or not isinstance(projects, list)
        ):
            raise WeblateException(message)
        parsed = []
        for project in projects:
            if not isinstance(project, dict):
                raise WeblateException(message)
            recent = project.get("recent_changes")
            if not isinstance(recent, int) or isinstance(recent, bool) or recent <= 0:
                raise WeblateException(message)
            if (
                not isinstance(project.get("name"), str)
                or not isinstance(project.get("url"), str)
                or not isinstance(project.get("last_change"), str)
            ):
                raise WeblateException(message)
            parsed.append(Statistics(self, **cast("JSONDict", project)))
        return Activity(daily_activity=cast("list[int]", daily), projects=parsed)

    def list_projects(self, path: str = "projects/") -> Iterator[Project]:
        """List projects in the instance."""
        return self.list_factory(path, Project)

    def list_components(self, path: str = "components/") -> Iterator[Component]:
        """List components in the instance."""
        return self.list_factory(path, Component)

    def list_changes(self, path: str = "changes/") -> Iterator[Change]:
        """List changes in the instance."""
        return self.list_factory(path, Change)

    def list_units(
        self, path: str, *, params: RequestParams | None = None
    ) -> Iterator[Unit]:
        """List units in the instance."""
        return self.list_factory(path, Unit, params=params)

    def list_translations(self, path: str = "translations/") -> Iterator[Translation]:
        """List translations in the instance."""
        return self.list_factory(path, Translation)

    def list_languages(self) -> Iterator[Language]:
        """List languages in the instance."""
        return self.list_factory("languages/", Language)

    def list_categories(self, path: str = "categories/") -> Iterator[Category]:
        """List categories in the instance."""
        return self.list_factory(path, Category)

    def add_source_string(
        self,
        *,
        project: str,
        component: str,
        msgid: str,
        msgstr: str | list[str],
        source_language: str | None = None,
    ) -> JSONDict:
        """Add a source string to a monolingual base file."""
        if not source_language:
            component_obj = self.get_component(f"{project}/{component}")
            source_language = component_obj["source_language"]["code"]
        if not isinstance(msgstr, list):
            msgstr = [msgstr]
        path = f"{project}/{component}/{source_language}/units"
        payload = {"key": msgid, "value": msgstr}
        return self._post_factory("translations", path, payload)

    def create_project(
        self,
        *,
        name: str,
        slug: str,
        website: str,
        source_language_name: str | None = None,
        source_language_code: str | None = None,
    ) -> JSONDict:
        """Create a new project in the instance."""
        data: JSONDict = {
            "name": name,
            "slug": slug,
            "web": website,
        }
        if source_language_name and source_language_code:
            data["source_language"] = {
                "name": source_language_name,
                "code": source_language_code,
            }

        return self.post("projects/", **data)

    def create_component(
        self, project: str, *, params: RequestParams | None = None, **kwargs: object
    ) -> JSONDict:
        """Create a new component for project in the instance."""
        _validate_object_path(project)
        files: dict[str, FileSpec] = {}
        for fileattr in ("docfile", "zipfile"):
            if fileattr in kwargs:
                files[fileattr] = cast("FileSpec", kwargs.pop(fileattr))

        required_keys = ["name", "slug", "file_format", "filemask", "repo"]
        for key in required_keys:
            if key not in kwargs:
                msg = f"{key} is required."
                raise WeblateException(msg)

        return self.post(
            f"projects/{project}/components/",
            files=files,
            params=params,
            **kwargs,
        )

    def create_language(
        self,
        *,
        code: str,
        name: str,
        direction: str = "ltr",
        plural: JSONDict | None = None,
    ) -> JSONDict:
        """Create a new language."""
        plural = plural or {"number": 2, "formula": "n != 1"}
        data: JSONDict = {
            "code": code,
            "name": name,
            "direction": direction,
            "plural": plural,
        }
        return self.post("languages/", **data)
