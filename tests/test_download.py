# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Download command security tests."""
# pylint: disable=missing-function-docstring

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import responses

from wlc import WeblateException
from wlc.main import _open_download_temporary  # ruff: ignore[import-private-name]

from .test_base import CLITestBase


class TestDownloadSecurity(CLITestBase):
    """Download destination security tests."""

    def create_symlink(
        self, target: str | Path, link: Path, *, target_is_directory: bool = False
    ) -> None:
        """Create a symlink or skip on Windows without symlink privileges."""
        try:
            link.symlink_to(target, target_is_directory=target_is_directory)
        except OSError:
            if os.name == "nt":
                self.skipTest("Symlink creation is not permitted")
            raise

    def test_component_rejects_symlink(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            output_directory = root / "repository"
            output_directory.mkdir()
            victim = root / "victim"
            victim.write_bytes(b"original")
            destination = output_directory / "hello-weblate.zip"
            self.create_symlink("../victim", destination)

            output = self.execute(
                ["download", "hello/weblate", "--output", str(output_directory)],
                expected=1,
            )

            self.assertIn("Refusing to write downloaded file through symlink", output)
            self.assertTrue(destination.is_symlink())
            self.assertEqual(victim.read_bytes(), b"original")

    def test_translation_rejects_symlink(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            victim = root / "victim"
            victim.write_bytes(b"original")
            destination = root / "translation.po"
            self.create_symlink("victim", destination)

            output = self.execute(
                ["download", "hello/weblate/cs", "--output", str(destination)],
                expected=1,
            )

            self.assertIn("Refusing to write downloaded file through symlink", output)
            self.assertTrue(destination.is_symlink())
            self.assertEqual(victim.read_bytes(), b"original")

    def test_rejects_non_regular_destination(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            output_directory = Path(tmpdirname)
            destination = output_directory / "hello-weblate.zip"
            destination.mkdir()

            output = self.execute(
                ["download", "hello/weblate", "--output", str(output_directory)],
                expected=1,
            )

            self.assertIn(
                "Refusing to write downloaded file to non-regular path", output
            )
            self.assertTrue(destination.is_dir())

    def test_rejects_component_output_file_before_download(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            output = Path(tmpdirname) / "out.zip"
            output.touch()

            with patch("wlc.models.Component.download") as download:
                error = self.execute(
                    ["download", "hello/weblate", "--output", str(output)],
                    expected=1,
                )

            self.assertEqual(
                f"Error: Output path is not a directory: {output}\n", error
            )
            download.assert_not_called()

    def test_rejects_dangling_component_output_symlink_before_download(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            output = Path(tmpdirname) / "output"
            self.create_symlink("missing", output)

            with patch("wlc.models.Component.download") as download:
                error = self.execute(
                    ["download", "hello/weblate", "--output", str(output)],
                    expected=1,
                )

            self.assertEqual(
                f"Error: Output path is not a directory: {output}\n", error
            )
            download.assert_not_called()

    def test_accepts_component_output_directory_symlink(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            output_directory = root / "output"
            output_directory.mkdir()
            output = root / "output-link"
            self.create_symlink("output", output, target_is_directory=True)

            self.execute(["download", "hello/weblate", "--output", str(output)])

            self.assertTrue((output_directory / "hello-weblate.zip").is_file())

    def test_reports_component_output_permission_error(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            output_directory = Path(tmpdirname) / "protected"
            permission_error = PermissionError(
                errno.EACCES, "Permission denied", str(output_directory)
            )

            with patch.object(Path, "mkdir", side_effect=permission_error):
                output = self.execute(
                    [
                        "download",
                        "hello/weblate",
                        "--output",
                        str(output_directory),
                    ],
                    expected=1,
                )

            self.assertEqual(f"Error: {permission_error}\n", output)

    def test_partial_project_download_reports_completed_component(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            output_directory = Path(tmpdirname)
            with patch(
                "wlc.models.Component.download",
                side_effect=(b"archive", WeblateException("download failed")),
            ):
                output = self.execute(
                    ["download", "hello", "--output", str(output_directory)],
                    expected=1,
                )

            self.assertIn(
                "downloaded translations for component: hello/hi/android", output
            )
            self.assertIn("Error: download failed", output)
            self.assertNotIn("downloaded translations for project", output)
            self.assertEqual(
                [path.name for path in output_directory.iterdir()],
                ["hello-android.zip"],
            )

    def test_rejects_cyclic_component_category_before_download(self) -> None:
        category_url = "http://127.0.0.1:8000/api/categories/1/"
        responses.replace(
            responses.GET,
            category_url,
            json={
                "category": category_url,
                "name": "Cycle",
                "project": {
                    "url": "http://127.0.0.1:8000/api/projects/hello/",
                    "slug": "hello",
                },
                "slug": "cycle",
                "url": category_url,
            },
        )

        with TemporaryDirectory() as tmpdirname:
            output_directory = Path(tmpdirname)
            with patch("wlc.models.Component.download") as download:
                output = self.execute(
                    [
                        "download",
                        "hello/android",
                        "--output",
                        str(output_directory),
                    ],
                    expected=1,
                )

            self.assertEqual(
                "Error: Server returned cyclic category hierarchy\n", output
            )
            download.assert_not_called()
            self.assertEqual(list(output_directory.iterdir()), [])

        category_requests = [
            call for call in responses.calls if call.request.url == category_url
        ]
        self.assertEqual(len(category_requests), 1)

    def test_does_not_follow_racing_symlink(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            output_directory = root / "repository"
            output_directory.mkdir()
            victim = root / "victim"
            victim.write_bytes(b"original")
            destination = output_directory / "hello-weblate.zip"
            self.create_symlink("../victim", destination)

            with patch("wlc.main._download_destination_stat", return_value=None):
                self.execute(
                    [
                        "download",
                        "hello/weblate",
                        "--output",
                        str(output_directory),
                    ]
                )

            self.assertFalse(destination.is_symlink())
            self.assertNotEqual(destination.read_bytes(), b"original")
            self.assertEqual(victim.read_bytes(), b"original")

    def test_supports_long_destination_basename(self) -> None:
        if os.name == "nt":
            self.skipTest("Test basenames can exceed the legacy Windows path limit")

        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            for basename in ("a" * 250, "é" * 120):
                with self.subTest(basename=basename[:10]):
                    destination = root / basename
                    self.execute(
                        [
                            "download",
                            "hello/weblate/cs",
                            "--output",
                            str(destination),
                        ]
                    )
                    self.assertTrue(destination.is_file())

    def test_replaces_regular_file(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            output_directory = Path(tmpdirname)
            destination = output_directory / "hello-weblate.zip"
            destination.write_bytes(b"old content")
            destination.chmod(0o640)
            original_stat = destination.stat()

            self.execute(
                ["download", "hello/weblate", "--output", str(output_directory)]
            )

            self.assertNotEqual(destination.read_bytes(), b"old content")
            if os.name != "nt":
                self.assertNotEqual(destination.stat().st_ino, original_stat.st_ino)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o640)

    def test_existing_file_survives_temporary_creation_failure(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            destination = Path(tmpdirname) / "translation.po"
            destination.write_bytes(b"old content")

            with patch(
                "wlc.main._open_download_temporary",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ) as open_temporary:
                output = self.execute(
                    [
                        "download",
                        "hello/weblate/cs",
                        "--output",
                        str(destination),
                    ],
                    expected=1,
                )

            open_temporary.assert_called_once()
            self.assertIn("No space left on device", output)
            self.assertEqual(destination.read_bytes(), b"old content")

    def test_existing_file_survives_partial_temporary_write(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            destination = root / "translation.po"
            destination.write_bytes(b"old content")
            original_fdopen = os.fdopen

            class FailingWriter:
                """Simulate a partial write to a temporary file."""

                def __init__(self, descriptor: int) -> None:
                    self.handle = original_fdopen(descriptor, "wb")

                def __enter__(self) -> object:
                    return self

                def __exit__(
                    self, exc_type: object, exc_value: object, traceback: object
                ) -> None:
                    self.handle.close()

                def write(self, data: bytes) -> None:
                    self.handle.write(data[:4])
                    raise OSError(errno.ENOSPC, "No space left on device")

            with patch(
                "wlc.main.os.fdopen", side_effect=lambda fd, _mode: FailingWriter(fd)
            ):
                output = self.execute(
                    ["download", "hello/weblate/cs", "--output", str(destination)],
                    expected=1,
                )

            self.assertIn("No space left on device", output)
            self.assertEqual(destination.read_bytes(), b"old content")
            self.assertEqual(list(root.iterdir()), [destination])

    def test_replaces_hard_link_without_modifying_target(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            output_directory = root / "repository"
            output_directory.mkdir()
            victim = root / "victim"
            victim.write_bytes(b"original")
            destination = output_directory / "hello-weblate.zip"
            destination.hardlink_to(victim)

            self.execute(
                ["download", "hello/weblate", "--output", str(output_directory)]
            )

            self.assertNotEqual(destination.read_bytes(), b"original")
            self.assertEqual(victim.read_bytes(), b"original")
            self.assertFalse(destination.samefile(victim))

    def test_protected_directory_preserves_existing_file(self) -> None:
        if os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0:
            self.skipTest("POSIX permissions require an unprivileged user")

        with TemporaryDirectory() as tmpdirname:
            output_directory = Path(tmpdirname) / "protected"
            output_directory.mkdir()
            destination = output_directory / "translation.po"
            destination.write_bytes(b"old content")
            destination.chmod(0o600)
            output_directory.chmod(0o500)
            try:
                output = self.execute(
                    [
                        "download",
                        "hello/weblate/cs",
                        "--output",
                        str(destination),
                    ],
                    expected=1,
                )
            finally:
                output_directory.chmod(0o700)

            self.assertIn("Permission denied", output)
            self.assertEqual(destination.read_bytes(), b"old content")

    def test_rejects_replaced_destination(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            destination = root / "translation.po"
            destination.write_bytes(b"original")
            replacement = root / "replacement"
            replacement.write_bytes(b"replacement")
            original_destination = root / "original-destination"
            swapped = False

            def replace_before_open(path: Path, mode: int) -> tuple[int, str]:
                nonlocal swapped
                if path == destination and not swapped:
                    swapped = True
                    destination.rename(original_destination)
                    replacement.rename(destination)
                return _open_download_temporary(path, mode)

            with patch(
                "wlc.main._open_download_temporary", side_effect=replace_before_open
            ):
                output = self.execute(
                    [
                        "download",
                        "hello/weblate/cs",
                        "--output",
                        str(destination),
                    ],
                    expected=1,
                )

            self.assertIn("destination changed", output)
            self.assertEqual(destination.read_bytes(), b"replacement")
            self.assertEqual(original_destination.read_bytes(), b"original")

    def test_failure_cleans_temporary_file(self) -> None:
        with TemporaryDirectory() as tmpdirname:
            output_directory = Path(tmpdirname)
            with patch(
                "wlc.main._replace_download_file",
                side_effect=OSError("replace failed"),
            ):
                output = self.execute(
                    [
                        "download",
                        "hello/weblate",
                        "--output",
                        str(output_directory),
                    ],
                    expected=1,
                )

            self.assertEqual("Error: replace failed\n", output)
            self.assertEqual(list(output_directory.iterdir()), [])

    def test_replacement_temporary_starts_private(self) -> None:
        """Temporary download content must not start with wider permissions."""
        if os.name == "nt":
            self.skipTest("POSIX file modes required")
        with TemporaryDirectory() as tmpdirname:
            root = Path(tmpdirname)
            destination = root / "translation.po"
            destination.write_bytes(b"old content")
            destination.chmod(0o600)
            (root / "other-link").hardlink_to(destination)
            original_open = os.open
            temporary_modes: list[int] = []

            def record_open(
                path: str | Path,
                flags: int,
                mode: int = 0o777,
                *,
                dir_fd: int | None = None,
            ) -> int:
                if Path(path).name.startswith(".wlc-"):
                    temporary_modes.append(mode)
                return original_open(path, flags, mode, dir_fd=dir_fd)

            with patch("wlc.main.os.open", side_effect=record_open):
                self.execute(
                    ["download", "hello/weblate/cs", "--output", str(destination)]
                )

            self.assertEqual(temporary_modes, [0o600])
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)


class TestDownloadCreationModes(CLITestBase):
    """Creation mode behavior for new download paths."""

    def test_public_destination_stays_private_until_write_finishes(self) -> None:
        """A replacement takes public permissions only after content is written."""
        if os.name == "nt":
            self.skipTest("POSIX file modes required")
        with TemporaryDirectory() as tmpdirname:
            destination = Path(tmpdirname) / "translation.po"
            destination.write_bytes(b"old content")
            destination.chmod(0o644)
            original_fdopen = os.fdopen
            modes_during_flush: list[int] = []

            class ModeCheckingWriter:
                """Observe permissions when buffered content reaches the file."""

                def __init__(self, descriptor: int) -> None:
                    self.handle = original_fdopen(descriptor, "wb")
                    self.pending = bytearray()

                def __enter__(self) -> object:
                    return self

                def __exit__(
                    self, exc_type: object, exc_value: object, traceback: object
                ) -> None:
                    if self.pending:
                        self.flush()
                    self.handle.close()

                def fileno(self) -> int:
                    return self.handle.fileno()

                def write(self, data: bytes) -> int:
                    self.pending.extend(data)
                    return len(data)

                def flush(self) -> None:
                    modes_during_flush.append(
                        stat.S_IMODE(os.fstat(self.handle.fileno()).st_mode)
                    )
                    self.handle.write(self.pending)
                    self.handle.flush()
                    self.pending.clear()

            with patch(
                "wlc.main.os.fdopen",
                side_effect=lambda descriptor, _mode: ModeCheckingWriter(descriptor),
            ):
                self.execute(
                    ["download", "hello/weblate/cs", "--output", str(destination)]
                )

            self.assertEqual(modes_during_flush, [0o600])
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o644)

    def test_new_download_uses_normal_creation_mode(self) -> None:
        """A new output file should retain umask-based permissions."""
        with TemporaryDirectory() as tmpdirname:
            destination = Path(tmpdirname) / "translation.po"
            original_open = os.open
            temporary_modes: list[int] = []

            def record_open(
                path: str | Path,
                flags: int,
                mode: int = 0o777,
                *,
                dir_fd: int | None = None,
            ) -> int:
                if Path(path).name.startswith(".wlc-"):
                    temporary_modes.append(mode)
                return original_open(path, flags, mode, dir_fd=dir_fd)

            with patch("wlc.main.os.open", side_effect=record_open):
                self.execute(
                    ["download", "hello/weblate/cs", "--output", str(destination)]
                )

            self.assertEqual(temporary_modes, [0o666])

    def test_new_download_survives_unsupported_chmod(self) -> None:
        """A new download can use a private fallback when chmod is denied."""
        if not hasattr(os, "fchmod"):
            self.skipTest("Requires fchmod")
        with TemporaryDirectory() as tmpdirname:
            directory = Path(tmpdirname)
            destination = directory / "translation.po"
            with patch("wlc.main.os.fchmod", side_effect=OSError(errno.EPERM, "chmod")):
                self.execute(
                    ["download", "hello/weblate/cs", "--output", str(destination)]
                )

            self.assertTrue(destination.read_bytes())
            self.assertEqual(list(directory.iterdir()), [destination])
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)

    def test_new_download_survives_unimplemented_chmod(self) -> None:
        """The private fallback remains usable when mode restoration is absent."""
        with TemporaryDirectory() as tmpdirname:
            directory = Path(tmpdirname)
            destination = directory / "translation.po"
            with patch(
                "wlc.main._set_download_temporary_mode",
                side_effect=NotImplementedError,
            ):
                self.execute(
                    ["download", "hello/weblate/cs", "--output", str(destination)]
                )

            self.assertTrue(destination.read_bytes())
            self.assertEqual(list(directory.iterdir()), [destination])
