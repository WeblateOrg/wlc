# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Malformed server and configuration input should produce handled errors."""
# pylint: disable=missing-function-docstring

from __future__ import annotations

from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import requests

from wlc.client import Weblate
from wlc.config import WeblateConfig, WLCConfigurationError
from wlc.exceptions import WeblateException
from wlc.main import CommandError, ObjectCommand
from wlc.models import Project, Translation

from .test_base import CLITestBase


class MalformedResponseTest(TestCase):
    """Reject unexpected API shapes at the parsing boundary."""

    def test_permission_error_ignores_malformed_details(self) -> None:
        for body in ([], {"errors": "bad"}, {"errors": [{"code": "bad"}]}):
            with self.subTest(body=body):
                response = Mock()
                response.json.return_value = body
                error = requests.HTTPError(response=response)
                self.assertIsNone(Weblate.permission_error_message(error))

    def test_list_rejects_malformed_envelope_and_item(self) -> None:
        client = Weblate()
        for body, message in (
            ({"count": 0}, "invalid list response"),
            ({"results": ["bad"]}, "invalid list item"),
            ({"results": [{}]}, "invalid list item"),
        ):
            with (
                self.subTest(body=body),
                patch.object(client, "get", return_value=body),
                self.assertRaisesRegex(WeblateException, message),
            ):
                list(client.list_factory("projects/", Project))

    def test_object_rejects_missing_url(self) -> None:
        client = Weblate()
        with (
            patch.object(client, "get", return_value={"name": "bad"}),
            self.assertRaisesRegex(WeblateException, "invalid object response"),
        ):
            client.get_project("bad")

    def test_object_rejects_malformed_nested_language(self) -> None:
        client = Weblate()
        data = {
            "url": "http://127.0.0.1:8000/api/projects/bad/",
            "source_language": {},
        }
        with (
            patch.object(client, "get", return_value=data),
            self.assertRaisesRegex(WeblateException, "invalid object response"),
        ):
            client.get_project("bad")

    def test_operation_rejects_missing_result(self) -> None:
        with self.assertRaisesRegex(CommandError, "invalid operation response"):
            ObjectCommand.check_result({"detail": "bad"}, "Failed")

    def test_config_rejects_decode_error(self) -> None:
        path = Path("invalid.ini")
        with (
            patch("wlc.config._ConfigParser.read", side_effect=UnicodeError("bad")),
            self.assertRaisesRegex(WLCConfigurationError, "UnicodeError"),
        ):
            WeblateConfig().load(path)


class ModelResponseTest(CLITestBase):
    """Malformed model responses should produce handled errors."""

    def test_invalid_model_data(self) -> None:
        client = Weblate()
        project = Project(
            client, "projects/p/", statistics_url="stats/", repository_url="repo/"
        )
        translation = Translation(
            client, "translations/p/c/en/", statistics_url="stats/"
        )
        for operation in (
            project.statistics,
            translation.statistics,
            project.repository,
            project.refresh,
        ):
            for body in ([], None, "bad", 5, {"weblate": "bad"}, {"url": 5}):
                with (
                    self.subTest(operation=operation.__name__, body=body),
                    patch.object(client, "get", return_value=body),
                    self.assertRaisesRegex(WeblateException, "invalid object response"),
                ):
                    operation()

    def test_incomplete_project(self) -> None:
        client = Weblate()
        project = Project(client, "projects/p/", slug="p")
        with (
            patch.object(client, "get", return_value={"url": project.url}) as get,
            self.assertRaisesRegex(WeblateException, "invalid object response"),
        ):
            list(project.items())
        get.assert_called_once()

    def test_complete_project_on_refresh(self) -> None:
        client = Weblate()
        project = Project(client, "projects/p/", slug="p")
        with patch.object(
            client, "get", return_value={"web": "", "web_url": "", "name": "P"}
        ):
            self.assertEqual(dict(project.items())["name"], "P")

    def test_invalid_cli_responses(self) -> None:
        project = {
            "url": "projects/p/",
            "slug": "p",
            "web_url": "",
            "name": "P",
            "statistics_url": "stats/",
            "repository_url": "repo/",
        }
        for command, body in (
            ("stats", []),
            ("repo", []),
            ("show", project),
            ("show", {"url": "projects/p/"}),
        ):
            for output_format in ("text", "csv", "html", "json"):
                with (
                    self.subTest(
                        command=command, output_format=output_format, body=body
                    ),
                    patch.object(
                        Weblate,
                        "get",
                        side_effect=[project if command != "show" else body, body],
                    ),
                ):
                    output = self.execute(
                        ["--format", output_format, command, "p"], expected=1
                    )
                    self.assertIn(
                        "Error: Server returned an invalid object response.", output
                    )
                    self.assertNotIn("Traceback", output)

    def test_invalid_nested_refresh(self) -> None:
        client = Weblate()
        project = Project(client, "projects/p/")
        with (
            patch.object(client, "get", return_value={"source_language": {}}),
            self.assertRaisesRegex(WeblateException, "invalid object response"),
        ):
            project.refresh()

    def test_repository_missing_url(self) -> None:
        client = Weblate()
        project = Project(client, "projects/p/", repository_url="repo/")
        with (
            patch.object(client, "get", return_value={"needs_commit": False}),
            self.assertRaisesRegex(WeblateException, "invalid object response"),
        ):
            project.repository()

    def test_nested_model_rejects_non_string_url(self) -> None:
        client = Weblate()
        data = {
            "url": "projects/p/",
            "source_language": {
                "url": 5,
                "web_url": "",
                "name": "English",
                "code": "en",
                "direction": "ltr",
            },
        }
        with (
            patch.object(client, "get", return_value=data),
            self.assertRaisesRegex(WeblateException, "invalid object response"),
        ):
            client.get_project("p")

    def test_reload_deleted_required_field(self) -> None:
        client = Weblate()
        project = Project(client, "projects/p/")
        data = {"slug": "p", "web": "", "web_url": "", "name": "P"}
        with patch.object(client, "get", return_value=data) as get:
            project.refresh()
            del project["name"]
            self.assertEqual(dict(project.items())["name"], "P")
            self.assertEqual(get.call_count, 2)
