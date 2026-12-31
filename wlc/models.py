# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Weblate API models."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar, TextIO, cast
from urllib.parse import urlencode

from . import tasks
from .base import LazyObject, RepoMixin, RepoObjectMixin
from .const import UPLOAD_RESULT_FIELDS
from .exceptions import WeblateException

if TYPE_CHECKING:
    import builtins
    from collections.abc import Iterator

    from .client import JSONDict, QueryValue, RequestFiles, RequestParams, Weblate


# Match the maximum category nesting depth enforced by Weblate.
_MAX_CATEGORY_DEPTH = 3


class Language(LazyObject):
    """Language object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "url",
        "web_url",
        "code",
        "name",
        "direction",
        "plural",
        "aliases",
        "statistics_url",
        "id",
    )
    OPTIONALS: ClassVar[set[str]] = {"plural", "aliases", "statistics_url", "id"}
    ID: ClassVar[str] = "code"


class Statistics(LazyObject):
    """Statistics object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "total",
        "total_words",
        "total_chars",
        "last_change",
        "recent_changes",
        "translated",
        "code",
        "translated_words",
        "translated_percent",
        "translated_words_percent",
        "translated_chars",
        "translated_chars_percent",
        "fuzzy",
        "fuzzy_percent",
        "fuzzy_words",
        "fuzzy_words_percent",
        "fuzzy_chars",
        "fuzzy_chars_percent",
        "failing",
        "failing_percent",
        "approved",
        "approved_percent",
        "approved_words",
        "approved_words_percent",
        "approved_chars",
        "approved_chars_percent",
        "readonly",
        "readonly_percent",
        "readonly_words",
        "readonly_words_percent",
        "readonly_chars",
        "readonly_chars_percent",
        "suggestions",
        "comments",
        "name",
        "url",
        "translate_url",
        "url_translate",
    )
    OPTIONALS: ClassVar[set[str]] = set(PARAMS)

    def __init__(self, weblate: Weblate, url: str = "", **kwargs: object) -> None:
        """Construct statistics, preserving response URLs as data."""
        super().__init__(weblate, url="" if kwargs else url, **kwargs)
        if kwargs or not url:
            self.data.pop("url", None)
            if url:
                self._load_params(url=url)

    def refresh(self) -> None:
        """Refresh statistics when a backing API URL is available."""
        if not self._url:
            msg = "url"
            raise AttributeError(msg)
        super().refresh()

    # Preserve the dynamic field types exposed by LazyObject.
    def __getattr__(self, name: str) -> Any:  # ruff: ignore[any-type]
        """Return a statistics field, fetching it only when an API URL exists."""
        if name in self.PARAMS and not self._url and name not in self.data:
            raise AttributeError(name)
        return super().__getattr__(name)

    def keys(self) -> Iterator[str]:  # type: ignore[override]
        """Return present statistics fields without fetching URL-less objects."""
        if not self._url:
            for param in self.PARAMS:
                if param in self.data or param in self.NULLS:
                    yield param
            return
        yield from super().keys()


class LanguageStats(Statistics):
    """Language statistics object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        *Statistics.PARAMS,
        "language",
        "words_percent",
    )
    OPTIONALS: ClassVar[set[str]] = Statistics.OPTIONALS | {
        "language",
        "words_percent",
    }
    ID: ClassVar[str] = "code"


class ProjectRepository(RepoMixin, LazyObject):
    """Project repository status object."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "url",
        "needs_commit",
        "needs_merge",
        "needs_push",
    )

    def _get_repo_url(self) -> str:
        """Return repository url."""
        return self.data["url"]


class Repository(ProjectRepository):
    """Component or translation repository status object."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "url",
        "needs_commit",
        "needs_merge",
        "needs_push",
        "status",
        "merge_failure",
        "remote_commit",
    )


class Project(RepoObjectMixin, LazyObject):
    """Project object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "url",
        "web_url",
        "name",
        "slug",
        "web",
        "source_language",
        "id",
        "components_list_url",
        "repository_url",
        "statistics_url",
        "categories_url",
        "changes_list_url",
        "languages_url",
    )
    OPTIONALS: ClassVar[set[str]] = {
        "source_language",
        "id",
        "components_list_url",
        "repository_url",
        "statistics_url",
        "categories_url",
        "changes_list_url",
        "languages_url",
    }
    ID: ClassVar[str] = "slug"
    MAPPINGS: ClassVar[dict[str, type[LazyObject]]] = {"source_language": Language}
    REPOSITORY_CLASS = ProjectRepository

    def list(self) -> Iterator[Component]:
        """List components in the project."""
        return self.weblate.list_components(self._get_stored_url("components_list_url"))

    def statistics(self) -> Statistics:
        """Return statistics for the project."""
        data = cast(
            "JSONDict", self.weblate.get(self._get_stored_url("statistics_url"))
        )
        return Statistics(weblate=self.weblate, **data)

    def languages(self) -> builtins.list[LanguageStats]:
        """Return language statistics for the project."""
        return list(
            self.weblate.list_factory(
                self._get_stored_url("languages_url"), LanguageStats
            )
        )

    def changes(self) -> Iterator[Change]:
        """List changes in the project."""
        return self.weblate.list_changes(self._get_stored_url("changes_list_url"))

    def categories(self) -> Iterator[Category]:
        """List categories in the project."""
        return self.weblate.list_categories(self._get_stored_url("categories_url"))

    def delete(self) -> None:
        """Delete the project."""
        self.weblate.raw_request("delete", self._url)

    def create_component(
        self, *, params: RequestParams | None = None, **kwargs: object
    ) -> dict[str, Any]:
        """Create a new component in the project."""
        return self.weblate.create_component(self.slug, params=params, **kwargs)

    def full_slug(self) -> str:
        """Return the project slug."""
        return self.slug


def _category_depth_error() -> WeblateException:
    msg = f"Server returned category hierarchy deeper than {_MAX_CATEGORY_DEPTH} levels"
    return WeblateException(msg)


class Category(LazyObject):
    """Category object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "category",
        "name",
        "project",
        "slug",
        "url",
        "id",
        "statistics_url",
    )
    OPTIONALS: ClassVar[set[str]] = {"id", "statistics_url"}
    MAPPINGS: ClassVar[dict[str, type[LazyObject]]] = {"project": Project}

    def _load_params(self, **kwargs: object) -> None:
        # Check inline parents before LazyObject recursively constructs them.
        parent = kwargs.get("category")
        depth = 1
        while isinstance(parent, dict):
            if depth >= _MAX_CATEGORY_DEPTH:
                raise _category_depth_error()
            depth += 1
            parent = parent.get("category")
        super()._load_params(**kwargs)

    def full_slug(self) -> str:
        """Return the category slug including the project and parent categories."""
        current = self
        seen = {self.url}
        slugs = [self.project.slug, self.slug]
        while (parent := current.category) is not None:
            parent_url = parent.url
            if parent_url in seen:
                msg = "Server returned cyclic category hierarchy"
                raise WeblateException(msg)
            if len(seen) >= _MAX_CATEGORY_DEPTH:
                raise _category_depth_error()
            seen.add(parent_url)
            slugs.insert(1, parent.slug)
            current = parent
        return "/".join(slugs)


Category.MAPPINGS["category"] = Category


class Component(RepoObjectMixin, LazyObject):
    """Component object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "url",
        "web_url",
        "name",
        "slug",
        "project",
        "source_language",
        "vcs",
        "repo",
        "git_export",
        "branch",
        "filemask",
        "template",
        "new_base",
        "file_format",
        "license",
        "license_url",
        "agreement",
        "priority",
        "is_glossary",
        "category",
        "linked_component",
        "id",
        "repository_url",
        "translations_url",
        "statistics_url",
        "lock_url",
        "changes_list_url",
    )
    OPTIONALS: ClassVar[set[str]] = {
        "source_language",
        "is_glossary",
        "category",
        "linked_component",
        "id",
        "repository_url",
        "translations_url",
        "statistics_url",
        "lock_url",
        "changes_list_url",
    }
    NULLS: ClassVar[set[str]] = {"category"}
    ID: ClassVar[str] = "slug"
    MAPPINGS: ClassVar[dict[str, type[LazyObject]]] = {
        "category": Category,
        "project": Project,
        "source_language": Language,
    }
    REPOSITORY_CLASS = Repository

    def full_slug(self) -> str:
        """Return the component slug including project and category path."""
        if self.category:
            return f"{self.category.full_slug()}/{self.slug}"
        return f"{self.project.full_slug()}/{self.slug}"

    def list(self) -> Iterator[Translation]:
        """List translations in the component."""
        return self.weblate.list_translations(self._get_stored_url("translations_url"))

    def add_translation(self, language: str) -> dict[str, Any]:
        """Create a new translation in the component."""
        response = self.weblate.invoke_request(
            "post",
            self._get_stored_url("translations_url"),
            data={"language_code": language},
        )
        data = tasks.response_object(response)
        if response.status_code != HTTPStatus.ACCEPTED:
            return data
        result = tasks.task_result(self.weblate, data)
        url = result.get("url") if isinstance(result, dict) else None
        if not isinstance(url, str) or not url.strip():
            raise tasks.task_error(result)
        translation = self.weblate.get(url)
        if not isinstance(translation, dict):
            msg = "Invalid translation response."
            raise WeblateException(msg)
        return {"data": translation}

    def statistics(self) -> Iterator[TranslationStatistics]:
        """Return statistics for component."""
        return self.weblate.list_factory(
            self._get_stored_url("statistics_url"), TranslationStatistics
        )

    def _get_lock_url(self) -> str:
        return self._get_stored_url("lock_url")

    def lock(self) -> dict[str, Any]:
        """Lock component from translations."""
        return self.weblate.post(self._get_lock_url(), lock=True)

    def unlock(self) -> dict[str, Any]:
        """Unlock component from translations."""
        return self.weblate.post(self._get_lock_url(), lock=False)

    def lock_status(self) -> dict[str, Any]:
        """Return component lock status."""
        result = self.weblate.get(self._get_lock_url())
        if not isinstance(result, dict):
            msg = "Server returned an invalid lock status."
            raise WeblateException(msg)
        return result

    def changes(self) -> Iterator[Change]:
        """List changes in the component."""
        return self.weblate.list_changes(self._get_stored_url("changes_list_url"))

    def delete(self) -> None:
        """Delete the component."""
        tasks.delete_object(self.weblate, self._url)

    def add_source_string(
        self, *, msgid: str, msgstr: str | builtins.list[str]
    ) -> dict[str, Any]:
        """Add a source string to a monolingual base file."""
        return self.weblate.add_source_string(
            project=self.project.slug,
            component=self.slug,
            msgid=msgid,
            msgstr=msgstr,
            source_language=self.source_language["code"],
        )

    def download(self, *, convert: str | None = None) -> bytes:
        """Download translation file from server."""
        self.ensure_loaded("repository_url")
        # Rewrite only the trailing /repository/ endpoint segment. A global
        # substring replacement would also corrupt component slugs that
        # legitimately contain "repository" (e.g. docs_repository), fetching
        # an unrelated component's archive or a 404.
        url = self._get_repo_url().removesuffix("/repository/") + "/file/"
        if convert is not None:
            url = f"{url}?{urlencode({'format': convert})}"
        return self.weblate.raw_request("get", url)

    def patch(self, **kwargs: object) -> bytes:
        """Update component fields."""
        return self.weblate.raw_request("patch", self._url, data=kwargs)


class Translation(RepoObjectMixin, LazyObject):
    """Translation object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "url",
        "web_url",
        "language",
        "component",
        "id",
        "translated",
        "fuzzy",
        "total",
        "translated_words",
        "fuzzy_words",
        "failing_checks_words",
        "total_words",
        "failing_checks",
        "have_suggestion",
        "have_comment",
        "language_code",
        "filename",
        "revision",
        "share_url",
        "translate_url",
        "is_template",
        "is_source",
        "translated_percent",
        "fuzzy_percent",
        "failing_checks_percent",
        "last_change",
        "last_author",
        "repository_url",
        "file_url",
        "statistics_url",
        "changes_list_url",
        "units_list_url",
        "announcements_url",
    )
    OPTIONALS: ClassVar[set[str]] = {
        "id",
        "is_source",
        "repository_url",
        "file_url",
        "statistics_url",
        "changes_list_url",
        "units_list_url",
        "announcements_url",
    }
    ID: ClassVar[str] = "language_code"
    MAPPINGS: ClassVar[dict[str, type[LazyObject]]] = {
        "language": Language,
        "component": Component,
    }
    REPOSITORY_CLASS = Repository

    def list(self) -> Translation:
        """Load and return this object for API compatibility."""
        self.ensure_loaded("last_author")
        return self

    def statistics(self) -> TranslationStatistics:
        """Return statistics for translation."""
        data = cast(
            "JSONDict", self.weblate.get(self._get_stored_url("statistics_url"))
        )
        return TranslationStatistics(weblate=self.weblate, **data)

    def changes(self) -> Iterator[Change]:
        """List changes in the translation."""
        return self.weblate.list_changes(self._get_stored_url("changes_list_url"))

    def download(self, *, convert: str | None = None) -> bytes:
        """Download translation file from server."""
        url = self._get_stored_url("file_url")
        if convert is not None:
            url = f"{url}?{urlencode({'format': convert})}"
        return self.weblate.raw_request("get", url)

    # pylint: disable-next=redefined-builtin
    def upload(
        self,
        file: bytes | str | BinaryIO | TextIO,
        *,
        overwrite: bool | None = None,
        # pylint: disable-next=redefined-builtin
        format: str | None = None,  # ruff: ignore[builtin-parameter-shadowing]
        **kwargs: object,
    ) -> dict[str, Any]:
        """Upload a translation file to server."""
        url = self._get_stored_url("file_url")
        files: RequestFiles = (
            {"file": (f"file.{format}", file)} if format else {"file": file}
        )
        if overwrite:
            kwargs["conflicts"] = "replace-translated"

        response = self.weblate.invoke_request("post", url, files=files, data=kwargs)
        data = tasks.response_object(response)
        if response.status_code != HTTPStatus.ACCEPTED:
            return data
        result = tasks.task_result(self.weblate, data)
        if not isinstance(result, dict) or not UPLOAD_RESULT_FIELDS.issubset(result):
            raise tasks.task_error(result)
        return result

    def delete(self) -> None:
        """Delete the translation."""
        tasks.delete_object(self.weblate, self._url)

    def units(self, **kwargs: QueryValue) -> Iterator[Unit]:
        """List units in the translation."""
        return self.weblate.list_units(
            self._get_stored_url("units_list_url"), params=kwargs
        )


class TranslationStatistics(Statistics):
    """Translation statistics object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (*Statistics.PARAMS, "last_author")
    OPTIONALS: ClassVar[set[str]] = Statistics.OPTIONALS | {"last_author"}


class Change(LazyObject):
    """Change object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "url",
        "unit",
        "translation",
        "component",
        "id",
        "user",
        "author",
        "timestamp",
        "action",
        "action_name",
        "target",
        "old",
        "details",
    )
    OPTIONALS: ClassVar[set[str]] = {"old", "details"}
    ID: ClassVar[str] = "id"
    MAPPINGS: ClassVar[dict[str, type[LazyObject]]] = {
        "translation": Translation,
        "component": Component,
    }


class Unit(LazyObject):
    """Translation unit object returned by the Weblate API."""

    PARAMS: ClassVar[tuple[str, ...]] = (
        "approved",
        "content_hash",
        "context",
        "explanation",
        "extra_flags",
        "flags",
        "fuzzy",
        "has_comment",
        "has_failing_check",
        "has_suggestion",
        "id",
        "id_hash",
        "labels",
        "language_code",
        "location",
        "note",
        "num_words",
        "pending",
        "position",
        "previous_source",
        "priority",
        "source",
        "source_unit",
        "state",
        "target",
        "timestamp",
        "translated",
        "translation",
        "url",
        "web_url",
        "last_updated",
        "automatically_translated",
    )
    OPTIONALS: ClassVar[set[str]] = {
        "labels",
        "language_code",
        "pending",
        "timestamp",
        "last_updated",
        "automatically_translated",
    }
    ID: ClassVar[str] = "id"
    MAPPINGS: ClassVar[dict[str, type[LazyObject]]] = {"translation": Translation}

    def list(self) -> Unit:
        """Load and return this object for API compatibility."""
        self.ensure_loaded("id")
        return self

    def patch(self, **kwargs: object) -> bytes:
        """Update unit fields using HTTP PATCH."""
        return self.weblate.raw_request("patch", self._url, data=kwargs)

    def put(self, **kwargs: object) -> bytes:
        """Update unit fields using HTTP PUT."""
        if "target" not in kwargs:
            target = self.target
            kwargs["target"] = (
                list(target) if isinstance(target, (list, tuple)) else target
            )
        if "labels" not in kwargs:
            with suppress(AttributeError):
                kwargs["labels"] = list(self.labels)
        return self.weblate.raw_request("put", self._url, data=kwargs)

    def delete(self) -> bytes:
        """Delete the unit."""
        return self.weblate.raw_request("delete", self._url)


@dataclass
class Activity:
    """Global daily activity and recently active project statistics."""

    daily_activity: list[int]
    projects: list[Statistics]
