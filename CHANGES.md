# Changelog

## 3.5.0

* Released on 1st January 2027.
* Require Python 3.11 or newer.
* Use the Python standard library for XDG configuration discovery, removing
  the `pyxdg` dependency. Preserve Windows drive letters in `XDG_CONFIG_DIRS`.
* Avoid extra blank rows in CSV output on Windows.
* Report malformed API responses as client errors during model operations,
  including when nested objects are invalid or categories are too deeply
  nested.
* Reload missing required fields when iterating over model items.
* Updated development dependencies, CI actions, and the Docker base image.

## 3.4.1

* Released on 1st December 2026.
* Keep temporary download files private while writing and atomically replace
  existing files. Failed writes leave the previous download intact. Replacing
  an existing file requires a writable output directory and preserves permission
  bits where supported. Other file metadata may be lost.
* Constrain project configuration symlink targets to the directory tree rooted
  at the configuration file's directory when no repository marker is present.
  Report unreadable discovered project
  configuration and invalid configuration encoding as configuration errors.
* Report malformed API list, object, and operation responses as client errors
  and handle unexpected error response formats.
* Escape Unicode line and paragraph separators in interactive output and
  neutralize additional Unicode forms of CSV formula prefixes.
* Updated development dependencies, CI actions, and the Docker base image.

## 3.4.0

* Released on 23rd November 2026.
* Wait for queued Weblate operations to complete and report their outcome.
  Set the wait with `--task-timeout` or `task_timeout`. The default is 30
  minutes, and zero allows unlimited waiting. Python callers can also use
  `Weblate.wait_for_task()` directly.
* Reject empty explicit configuration paths and stop with an error when the
  selected user configuration cannot be read. Continue XDG discovery past
  directories when a later configuration file is available.
* Preserve API path case when matching URL-scoped API keys and reject duplicate
  origins in transport exception settings.
* Report malformed URLs and non-string URL values in API responses as client
  errors before sending a follow-up request.
* Validate HTTP retry and timeout settings before sending requests.
* Escape additional invisible Unicode characters and surrogate code points in
  interactive CLI output. Also escape terminal controls in interactive debug
  logs.
* Updated the CA certificate bundle, development dependencies, CI actions, and
  Docker base images.

## 3.3.0

* Released on 10th November 2026.
* Bound automatic project configuration discovery to the nearest repository
  root and, on POSIX systems, trusted ownership and permissions, including
  symlink targets.
* Added `--project-config` to explicitly select project configuration and
  `--no-config` to disable configuration-file loading.
* Prevented malformed configuration errors from exposing file contents,
  including API keys, in CLI diagnostics and Python exceptions.
* Reject API keys containing anything other than printable ASCII.
* Match URL-scoped API keys regardless of whether the default port is explicit,
  while preserving precedence for exact URL matches.
* Reject Unicode compatibility forms of traversal and URL syntax in object
  paths.
* Updated the threat model to clarify configuration and credential boundaries.
* Updated development dependencies, CI actions, and Docker base images.

## 3.2.0

* Released on 3rd November 2026.
* Added a typed Python activity API through `Weblate.get_activity()`, returning
  daily activity and statistics for recently active projects.
* Restrict API keys from discovered project configuration to the project's URL
  and ignore inherited defaults when resolving URL-scoped keys.
* Neutralize CSV formula prefixes hidden behind Unicode controls, whitespace,
  marks, and common invisible characters, including compatibility forms of
  formula signs.
* Escape additional Unicode format controls on interactive terminals.
* Validate component lock-status responses and fix text and HTML rendering of
  plain mapping rows.
* Updated the CA certificate bundle and clarified the threat model.
* Updated development dependencies, CI actions, and Docker base images.

## 3.1.0

* Released on 21st October 2026.
* Stream CLI listings in all output formats to reduce memory use for large
  listings. A later failure can leave partial output, including incomplete JSON
  or HTML; check the command's exit status before treating output as complete.
* Constrain client-constructed object paths to the selected API collection and
  reject traversal and URL syntax.
* Handle missing or empty pagination links and reject malformed link values.
* Mask configured API keys in handled CLI errors.
* Escape Unicode display controls on terminals and safely report malformed
  server timestamps and unsupported object paths.
* Neutralize CSV formula prefixes hidden behind leading vertical tabs or form
  feeds.
* Updated the CA certificate bundle and clarified the threat model.
* Updated development dependencies, CI actions, and Docker base images.

## 3.0.0

* Released on 8th October 2026.

* Breaking Python API changes:

  * Require keyword arguments for client construction, request options,
    project and language creation, source string creation, upload and download
    options, throttling error construction, and CLI entry point options.
  * API model objects now inherit from `UserDict` and are no longer `dict`
    instances. Use `get_data()` or `dict(obj.items())` when a plain dictionary
    is required.
  * `WeblateConfig.find_config()` and `WeblateConfig.find_project_config()` now
    return `pathlib.Path` objects instead of strings when a file is found.

* Reject cyclic category hierarchies and category nesting deeper than three
  levels.

* Raised minimum dependency versions to exclude vulnerable releases.

* Added testing with Python 3.15 and improved type annotations.

* Updated development dependencies, CI actions, and Docker base images.

## 2.2.1

* Released on 24th September 2026.
* Prevented API keys from appearing in CLI request errors and rejected API keys
  containing line breaks.
* Fixed component downloads when a slug contains `repository` and avoided
  relisting an already resolved component.
* Reported local filesystem failures as CLI errors and validated component
  download output paths before fetching data.
* Updated development dependencies, CI actions, and Docker base images.

## 2.2.0

* Released on 1st September 2026.
* Hardened authentication by disabling automatic `netrc` credentials,
  rejecting credentials embedded in URLs, and redacting credentials from HTTP
  failure logs.
* Scoped insecure HTTP and TLS exceptions to explicitly trusted origins and
  prevented project configuration from enabling them.
* Hardened downloads against symbolic links, non-regular files, and
  destination replacement races.
* Escaped control characters in structured CSV fields and improved handling of
  non-text output values.
* Added a threat model and clarified configuration discovery and precedence.
* Updated development dependencies, CI actions, and Docker base images.

## 2.1.1

* Released on 25th July 2026.
* Prevented URL parser differential SSRF in server-provided URLs by validating
  request origins with the same parser used by the HTTP transport.
* Improved type annotations.
* Updated development dependencies, CI actions, and Docker base images.

## 2.1.0

* Released on 30th June 2026.
* Refuse sending API keys over non-local `http://` URLs by default, while
  keeping loopback HTTP supported for local development and adding explicit
  opt-in via `--allow-insecure-http`, `WLC_ALLOW_INSECURE_HTTP`, or trusted
  configuration.
* Fixed paginated listings with query parameters to avoid duplicating
  parameters from API-provided `next` URLs.
* Updated minimum supported `requests` and `urllib3` versions.
* Improved inline API documentation and output handling internals.
* Updated development dependencies, CI actions, and Docker base images.

## 2.0.1

* Released on 26th June 2026.
* Require explicit URL pinning for unscoped API keys when the API URL comes
  from automatically discovered project configuration: `WLC_KEY` requires
  `WLC_URL` and `--key` requires `--url`.
* Removed `TRACE` from the default retryable HTTP methods.
* Added package and container provenance attestations and SBOM publishing for
  release artifacts.
* Updated development dependencies, CI actions, and Docker base images.

## 2.0.0

* Released on 21st April 2026.

* Possibly breaking changes:

  * Renamed the retry configuration option from `method_whitelist` to `allowed_methods`.
  * Tightened configuration loading: explicit `--config` is authoritative, missing explicit config files fail, and project discovery uses the nearest config file.
  * Tightened URL, download, and output safety: invalid or cross-origin URLs are rejected, binary downloads to terminals are refused, and text, CSV, and HTML output is escaped.

* Added `WLC_URL` and `WLC_KEY` environment variable support.

* Added unit-level CLI commands.

* Updated models and statistics for the current Weblate API while preserving older statistics responses.

* Fixed retry configuration and request adapter wiring.

* Escaped generated HTML output ([GHSA-gx2m-mcc2-r4p3](https://github.com/WeblateOrg/wlc/security/advisories/GHSA-gx2m-mcc2-r4p3)), hardened CSV and terminal output, and redacted authorization headers from debug logs.

* Improved nested category handling, unit editing, help texts, and error messages.

* Split implementation modules, moved tests out of the installed package, and updated packaging, dependencies, Docker images, and CI.

## 1.17.2

* Released on 16th January 2026.
* Fixes path traversal: Unsanitized API slugs in download command (CVE-2026-23535).

## 1.17.1

* Released on 13th January 2026.
* Unscoped `key` in configuration triggers error.

## 1.17.0

* Released on 12th January 2026.
* Configuration change might be needed to move API keys to a new location, see <https://docs.weblate.org/en/latest/wlc.html#legacy-configuration>.
* Dropped support for unscoped `key` in configuration (CVE-2026-22251).
* Tightened hostname-based SSL verification skip (CVE-2026-22250).
* Modernized packaging.
* Improved type annotations.

## 1.16.1

* Released on 10th October 2025.
* Fixed packages publishing.

## 1.16

* Released on 10th October 2025.
* Fixed downloading components based on configuration.
* Improved error reporting with Weblate 5.10 and newer.
* Improved handling of categorized components.
* Dropped support for Python 3.8 and 3.9.
* Added support for Python 3.13 and 3.14.

## 1.15

* Released on 3rd September 2024.
* Fixed installation on certain filesystems.

## 1.14

* Released on 23rd February 2024.
* Dropped support for Python 3.6 and 3.7.
* Tested against Python 3.11 and 3.12.
* Added support for categories.
* Added support for the linked_component field.

## 1.13

* Released on 24th March 2022.
* Support all wlc upload methods.
* Tested against Python 3.10.
* Allow uploading files when creating a component.
* Allow downloading at component, project, and site level.

## 1.12

* Released on 19th May 2021.
* Improved error messages when permission was denied.
* Added type hints to the codebase.

## 1.11

* Released on 17th March 2021.
* Fixed long filenames in test fixtures.
* Updated base docker image.
* Add support for specifying format when uploading files.

## 1.10

* Released on 11th February 2021.
* Added ability to create new projects, components, and translations
* Added ability to add new source strings to a component
* Added Retry mechanism to handle failed requests
* Added ability to create a new language
* Added the source_lang attribute to Components
* Added Unit class which provides access to the units api endpoints.
* Added the PATCH HTTP method to the white list in order to enable access to new api endpoints.
* Using requests.session to keep a single http request open instead of reinitializing them.
* Added timeout config variable

## 1.9

* Released on 21st December 2020.
* Added Docker image published as weblate/wlc on Docker Hub.

## 1.8

* Released on 11th September 2020.
* Compatibility with Weblate 4.3 which moves source language from component to a project.

## 1.7

* Released on 3rd September 2020.
* Fixed installation of wlc command-line.

## 1.6

* Released on 1st September 2020.
* Post payload as JSON to allow handling complex data structures.
* Added support for finding configuration file on Windows in AppData dir.
* Improved error reporting.

## 1.5

* Released on 19th June 2020.
* Fixed compatibility of some API calls with Weblate 4.1.

## 1.4

* Released on 3rd June 2020.
* Fixed compatibility of some API calls with Weblate 4.1.

## 1.3

* Released on 6th May 2020.
* Mark Python 3.8 as supported, dropped support for Python 3.5.
* Added support for shell completion.
* Improved error messages to give better understanding of actual problem.
* Fixed repr() and str() behavior on returned objects.
* Added support for filtering components and translations.
* Better report errors when accessing API.

## 1.2

* Released on 15th October 2019.
* Fix stats invocation.
* Improved timestamps handling.
* Added support for replace upload.
* Added support for project, component and translation removal.

## 1.1

* Released on 1st February, 2019.
* Fixed listing of language objects.

## 1.0

* Released on 31st January, 2019.
* Added support for more parameters on file upload.

## 0.10

* Released on 21th October, 2018.
* Fixed POST operations in the API.
* Added --debug parameter to diagnose HTTP problems.

## 0.9

* Released on 17th October, 2018.
* Switched to requests
* Added support for cleanup command.
* Added support for upload command.

## 0.8

* Released on 3rd March, 2017.
* Various code cleanups.
* Tested with Python 3.6.

## 0.7

* Released on 16th December, 2016.
* Added reset operation.
* Added statistics for project.
* Added changes listing.
* Added file downloads.

## 0.6

* Released on 20th September, 2016.
* Fixed error when invoked without command.
* Tested on Windows and OS X (in addition to Linux).

## 0.5

* Released on 11th July, 2016.
* Added locking commands.

## 0.4

* Released on 8th July, 2016.
* Moved Git repository.

## 0.3

* Released on 19th May, 2016.
* First version for general usage.
