# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Malformed server and configuration input should produce handled errors."""
# pylint: disable=missing-function-docstring

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import requests

from wlc.client import Weblate
from wlc.config import WeblateConfig, WLCConfigurationError
from wlc.exceptions import WeblateException
from wlc.main import CommandError, ObjectCommand
from wlc.models import Project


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

    def test_operation_rejects_missing_result(self) -> None:
        with self.assertRaisesRegex(CommandError, "invalid operation response"):
            ObjectCommand.check_result({"detail": "bad"}, "Failed")

    def test_config_rejects_invalid_utf8(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            path = Path(tmpdirname) / "weblate.ini"
            path.write_bytes(b"[weblate]\nurl = https://example.invalid/api/\n\xff")
            with self.assertRaisesRegex(WLCConfigurationError, "UnicodeError"):
                WeblateConfig().load(path)
