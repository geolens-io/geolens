# SPDX-License-Identifier: Apache-2.0
"""GeoLens CLI entrypoint — Typer app + global options + AppState.

Hand-maintained — NOT regenerated. Subcommands are progressively populated
by Plans 02 (auth), 03 (scan), 04 (publish), 05 (export stac). This file
holds the global @app.callback() that builds AppState and the stub bodies
that downstream plans replace.
"""

from __future__ import annotations

import getpass
import json
import math
from collections.abc import Mapping, Sequence
from contextlib import redirect_stderr
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Annotated, Any, NoReturn, Optional

import typer
from keyring.errors import KeyringError
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from . import admin_users as _admin_users
from . import analysis as _analysis
from . import arcgis_inventory as _arcgis_inventory
from . import arcgis_migrate as _arcgis_migrate
from . import arcgis_migrate_cutover as _arcgis_cutover
from . import arcgis_oauth as _arcgis_oauth
from . import arcgis_plan as _arcgis_plan
from . import arcgis_portal as _arcgis_portal
from . import auth as _auth
from . import config as _config
from . import export_stac as _export_stac
from . import manifest_apply as _manifest_apply
from . import manifest_upload as _manifest_upload
from . import output as _output
from . import publish as _publish
from . import refresh as _refresh
from . import replace as _replace
from . import scan as _scan
from . import workspace_export as _workspace_export
from ._sdk_helpers import (
    EXIT_AUTH,
    EXIT_BLOCKED,
    EXIT_GENERIC,
    EXIT_NETWORK,
    EXIT_SERVER,
    EXIT_USAGE,
    ClientConfigurationError,
    UnreadableReply,
    WorkOutcomeUnknown,
    call_sdk,
    call_sdk_with_reauth,
    connect_failed,
    long_request_timeout,
    make_client,
    network_error_text,
    request_was_sent,
    reset_error_output,
    set_error_output,
    submit_work,
    unwrap,
)

app = typer.Typer(no_args_is_help=True, rich_markup_mode="rich", help="GeoLens CLI")
export_app = typer.Typer(no_args_is_help=True, help="Export commands")
app.add_typer(export_app, name="export")
analysis_app = typer.Typer(no_args_is_help=True, help="Analysis commands")
app.add_typer(analysis_app, name="analysis")
arcgis_app = typer.Typer(
    no_args_is_help=True, help="ArcGIS Online and self-hosted ArcGIS portal commands"
)
app.add_typer(arcgis_app, name="arcgis")
admin_app = typer.Typer(no_args_is_help=True, help="Administration commands")
app.add_typer(admin_app, name="admin")
admin_users_app = typer.Typer(no_args_is_help=True, help="GeoLens user commands")
admin_app.add_typer(admin_users_app, name="users")
app.add_typer(_workspace_export.app, name="workspace")


@dataclass
class AppState:
    """Shared state attached to typer.Context.obj.

    Commands call AppState.sdk() for a GeolensClient built from the active
    credential, which ``auth.resolve_active_credential()`` selects.
    """

    output: _output.Formatter
    config: _config.AppConfig
    # Set when config.toml exists but cannot be parsed. The error is
    # deferred: commands that never need the stored default (offline
    # `schema`, `logout` with an instance override) still run, and the
    # diagnostic surfaces only where the default is needed or the file
    # would be overwritten (see active_instance() and login()).
    config_error: Optional[_config.ConfigFileCorrupt] = None
    instance_override: Optional[str] = None
    json_mode: bool = False
    verbose: bool = False
    quiet: bool = False

    def active_instance(self) -> Optional[str]:
        """Return the instance to use, honoring the credential precedence.

        The --instance override and GEOLENS_INSTANCE env value are
        canonicalized through the SAME normalizer login uses, so a
        trailing-slash or missing-/api variant resolves to the identical
        stored credential key. config.instance is already canonical (login
        normalized it before storing) so it is returned as-is.

        A URL with embedded credentials is refused rather than used: httpx
        would send its userinfo as Basic auth instead of the stored
        credential, and output would echo the password.
        """
        raw = self.instance_override or _config.get_instance_from_env()
        if raw:
            try:
                return _config.normalize_instance_url(raw)
            except (
                _config.InstanceUrlWithCredentials,
                _config.InvalidInstanceUrl,
            ) as exc:
                self.output.error(str(exc))
                raise typer.Exit(EXIT_USAGE) from exc
            except ValueError:
                # Malformed override (e.g. bad scheme): pass it through verbatim
                # so downstream login/sdk surface the original error instead of
                # this resolver swallowing it.
                return raw
        if self.config_error is not None:
            exc = self.config_error
            self.output.error(
                f"{exc.problem}. Fix or move the file, then try again."
            )
            raise typer.Exit(EXIT_GENERIC) from exc
        if self.config.instance is not None:
            try:
                _config.normalize_instance_url(self.config.instance)
            except (
                _config.InstanceUrlWithCredentials,
                _config.InvalidInstanceUrl,
            ) as exc:
                self.output.error(
                    f"{exc} Run `geolens logout` to remove the saved profile, "
                    "then `geolens login` with a clean URL."
                )
                raise typer.Exit(EXIT_USAGE) from exc
            except ValueError:
                # Other malformed stored values keep the old pass-through.
                pass
        return self.config.instance

    def logout_instance(self) -> tuple[Optional[str], bool]:
        """Return the instance to clear and whether its URL embeds credentials.

        active_instance() refuses embedded credentials because httpx would
        send them as Basic auth. Logout still has to clear such a saved
        profile locally, so it resolves the same credential key without that
        refusal and tells the caller to skip the server revoke.
        """
        raw = self.instance_override or _config.get_instance_from_env()
        if raw:
            embedded = _config.instance_url_has_credentials(raw)
            try:
                return (
                    _config.normalize_instance_url(raw, allow_credentials=embedded),
                    embedded,
                )
            except ValueError:
                return _config.legacy_logout_instance_url(raw), True
        if self.config_error is not None:
            exc = self.config_error
            self.output.error(
                f"{exc.problem}. Fix or move the file, then try again."
            )
            raise typer.Exit(EXIT_GENERIC) from exc
        stored = self.config.instance
        if not stored:
            return stored, False
        embedded = _config.instance_url_has_credentials(stored)
        try:
            _config.normalize_instance_url(stored, allow_credentials=True)
        except ValueError:
            return stored, True
        return stored, embedded

    def sdk(self):
        """Lazy-construct an authenticated SDK client for the active instance.

        Credential selection (GEOLENS_TOKEN, the active_kind marker, legacy
        bearer-first precedence) is delegated to
        ``auth.resolve_active_credential()``. This method turns its result, or
        one of its three typed failures, into a client or a reported CLI error,
        since ``auth.py`` has no access to ``self.output``.
        """
        instance = self.active_instance()
        if not instance:
            raise typer.BadParameter(
                "No instance configured. Run `geolens login <url>` first or pass --instance.",
            )
        # make_client() binds every request to DEFAULT_HTTP_TIMEOUT_SECONDS; the
        # SDK transport otherwise has no timeout, so every command would hang
        # against a black-holed host instead of exiting EXIT_NETWORK. Polling
        # commands bound each request further (see publish.resolve_dataset_id).
        try:
            resolved = _auth.resolve_active_credential(instance)
        except _auth.KeyringCredentialUnreadable as exc:
            # A corrupt/unreadable credentials.toml, a keyring read failure for the
            # marked kind, or an unrecognized marker value. None is treated as "no
            # marker", which would let a stale bearer resurface once the keyring
            # became readable while the file stayed corrupt. Mapped to EXIT_NETWORK like
            # every other "keyring/file unavailable" case.
            self.output.error(
                f"The active {exc.kind} could not be read ({exc.detail}). "
                "Run `geolens login` again, or fix the keyring/credentials file."
            )
            raise typer.Exit(EXIT_NETWORK) from exc
        except _auth.ActiveCredentialMissing as exc:
            self.output.error("Authentication required. Run `geolens login` first.")
            raise typer.Exit(EXIT_AUTH) from exc
        except _auth.CredentialAmbiguous as exc:
            # No marker and more than one credential kind exists: guessing
            # (bearer-first) could authenticate as the wrong principal. Nothing is
            # changed; the operator logs in again to record which one is current.
            self.output.error(
                "Multiple stored credentials were found with nothing "
                "recording which is active. Run `geolens login` again."
            )
            raise typer.Exit(EXIT_AUTH) from exc

        if resolved.value is not None:
            problem = _credential_format_problem(resolved.value)
            if problem is not None:
                self.output.error(_stored_credential_error(resolved, problem))
                raise typer.Exit(EXIT_USAGE) from None

        try:
            if resolved.kind == "bearer":
                return make_client(
                    instance,
                    bearer_token=resolved.value,
                    provenance=resolved.provenance,
                )
            if resolved.kind == "api_key":
                return make_client(
                    instance, api_key=resolved.value, provenance=resolved.provenance
                )
            return make_client(instance)
        except ClientConfigurationError as exc:
            self.output.error(str(exc))
            raise typer.Exit(EXIT_USAGE) from None


def _credential_format_problem(value: object) -> Optional[str]:
    """Return why a credential cannot be sent as an HTTP header, if it cannot."""
    # A hand-edited credentials.toml can hold a number or another TOML type.
    if not isinstance(value, str):
        return "non_string"
    if value != value.strip():
        return "whitespace"
    try:
        value.encode("ascii")
    except UnicodeEncodeError:
        return "non_ascii"
    return None


def _supplied_credential_error(option: str, problem: str) -> str:
    article, label = ("an", "API key") if option == "--api-key" else ("a", "token")
    if problem == "whitespace":
        return (
            f"{option} must not start or end with whitespace. "
            f"Pass the {label} without surrounding spaces."
        )
    return (
        f"{option} must use only ASCII characters. "
        f"Pass {article} {label} that can be sent in an HTTP header."
    )


def _stored_credential_error(resolved: _auth.ResolvedCredential, problem: str) -> str:
    if resolved.provenance == "env":
        if problem == "whitespace":
            return (
                "GEOLENS_TOKEN starts or ends with whitespace. Set GEOLENS_TOKEN "
                "to a value without surrounding whitespace or unset it to use the "
                "stored login."
            )
        return (
            "GEOLENS_TOKEN contains characters that cannot be sent in an HTTP "
            "header. Set GEOLENS_TOKEN to an ASCII value or unset it to use the "
            "stored login."
        )
    label = "API key" if resolved.kind == "api_key" else "bearer token"
    if problem == "non_string":
        return f"The stored {label} must be a string. Run `geolens login` again."
    if problem == "whitespace":
        return (
            f"The stored {label} starts or ends with whitespace. Run "
            "`geolens login` again with a value without surrounding spaces."
        )
    return (
        f"The stored {label} contains characters that cannot be sent in an HTTP "
        "header. Run `geolens login` again with a value that uses only ASCII "
        "characters."
    )


def _version_callback(value: bool) -> None:
    if value:
        from importlib.metadata import PackageNotFoundError, version

        try:
            # The CLI's own distribution is `geolens-cli`; `geolens` is the SDK
            # dependency, whose version may diverge.
            ver = version("geolens-cli")
        except PackageNotFoundError:
            ver = "0.0.0+dev"
        typer.echo(f"geolens {ver}")
        raise typer.Exit()


@app.callback()
def root(
    ctx: typer.Context,
    json_: Annotated[
        bool, typer.Option("--json", help="Machine-readable JSON output")
    ] = False,
    verbose: Annotated[
        bool, typer.Option("-v", "--verbose", help="Debug logging to stderr")
    ] = False,
    quiet: Annotated[
        bool, typer.Option("-q", "--quiet", help="Suppress non-error output")
    ] = False,
    instance: Annotated[
        Optional[str],
        typer.Option("--instance", help="Override active instance for this command"),
    ] = None,
    version: Annotated[
        Optional[bool],
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit",
        ),
    ] = None,
) -> None:
    """GeoLens CLI."""
    fmt = _output.Formatter(json_mode=json_, quiet=quiet, verbose=verbose)
    # SDK helpers report through this formatter (see _sdk_helpers), so
    # their errors get the same --json object and masking as every other
    # command error. Reset on close so a later invocation in the same
    # process never inherits this command's formatter.
    token = set_error_output(fmt)
    ctx.call_on_close(lambda: reset_error_output(token))
    # A malformed config.toml must not block commands that do not need
    # the stored default, so keep the parse error on the state instead
    # of failing here; active_instance() and login() surface it where
    # the default is needed or the file would be overwritten.
    config_error = None
    try:
        cfg = _config.load_config()
    except _config.ConfigFileCorrupt as exc:
        cfg = _config.AppConfig()
        config_error = exc
    ctx.obj = AppState(
        output=fmt,
        config=cfg,
        config_error=config_error,
        instance_override=instance,
        json_mode=json_,
        verbose=verbose,
        quiet=quiet,
    )


def _require_manifest_version(version: str) -> None:
    from .manifest.schema import SUPPORTED_VERSIONS

    if version not in SUPPORTED_VERSIONS:
        raise typer.BadParameter(
            f"--manifest-version must be one of {', '.join(SUPPORTED_VERSIONS)}, "
            f"got {version!r}."
        )


@app.command()
def init(
    ctx: typer.Context,
    path: Annotated[
        Path,
        typer.Argument(help="Manifest path to create"),
    ] = Path("geolens.yaml"),
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing manifest"),
    ] = False,
    manifest_version: Annotated[
        str,
        typer.Option(
            "--manifest-version",
            help='Manifest version to write: "1" (default) or "2" (preview)',
        ),
    ] = "1",
) -> None:
    """Create a starter geolens.yaml manifest."""
    from .manifest.template import write_minimal_manifest

    _require_manifest_version(manifest_version)
    state: AppState = ctx.obj
    try:
        created = write_minimal_manifest(
            path, force=force, manifest_version=manifest_version
        )
    except FileExistsError:
        state.output.error(
            f"Manifest already exists: {path}. Use --force to overwrite."
        )
        raise typer.Exit(EXIT_USAGE)
    except OSError as exc:
        state.output.error(f"Could not create manifest at {path}: {exc}")
        raise typer.Exit(EXIT_USAGE)

    state.output.success(f"Created manifest: {created}")


@app.command()
def validate(
    ctx: typer.Context,
    path: Annotated[
        Path,
        typer.Argument(help="Manifest path to validate"),
    ] = Path("geolens.yaml"),
) -> None:
    """Validate a geolens.yaml manifest without contacting an API."""
    from .manifest.reporting import (
        format_validation_error_lines,
        validation_report_payload,
    )
    from .manifest.schema import load_manifest, validate_manifest

    state: AppState = ctx.obj
    try:
        document = load_manifest(path)
    except ValueError as exc:
        if state.json_mode:
            state.output.json(
                {
                    "error": str(exc),
                    "ok": False,
                    "path": str(path),
                }
            )
        else:
            state.output.error(f"{path}: {exc}")
        raise typer.Exit(EXIT_USAGE)

    errors = validate_manifest(document)
    if not errors:
        if state.json_mode:
            state.output.json(validation_report_payload(path, errors))
        else:
            state.output.success(f"Manifest valid: {path}")
        return

    if state.json_mode:
        state.output.json(validation_report_payload(path, errors))
    else:
        for line in format_validation_error_lines(path, errors):
            state.output.error(line)
    raise typer.Exit(EXIT_USAGE)


@app.command("schema")
def print_manifest_schema(
    output: Annotated[
        Path | None,
        typer.Option(
            "--output",
            "-o",
            help="Write the versioned manifest JSON Schema to a file",
        ),
    ] = None,
    manifest_version: Annotated[
        str,
        typer.Option(
            "--manifest-version",
            help='Manifest version to print: "1" (default) or "2" (preview)',
        ),
    ] = "1",
) -> None:
    """Print the packaged geolens.yaml JSON Schema without contacting an API."""
    from .manifest.schema import authoring_schema, manifest_schema

    _require_manifest_version(manifest_version)
    schema = (
        authoring_schema() if manifest_version == "2" else manifest_schema(manifest_version)
    )
    rendered = json.dumps(schema, indent=2, sort_keys=True) + "\n"
    if output is None:
        typer.echo(rendered, nl=False)
        return
    try:
        output.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        raise typer.BadParameter(f"Could not write schema to {output}: {exc}") from exc
    typer.echo(str(output))


def _require_wait_sdk(state: "AppState") -> None:
    """Refuse a --wait command before it submits anything an old SDK cannot follow."""
    try:
        _refresh.require_run_polling_sdk()
    except _refresh.RefreshRequestError as exc:
        state.output.error(exc.message)
        raise typer.Exit(exc.exit_code)


def _upload_manifest_sources(
    state: "AppState",
    sdk: Any,
    document: dict[str, Any],
    uploads: list[Any],
    created: list[Any],
    owners: dict[Any, str],
) -> dict[str, Any]:
    from rich.progress import Progress, SpinnerColumn, TextColumn

    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        disable=state.json_mode or not state.output.is_tty,
    )
    with progress:
        task = progress.add_task("Uploading...", total=None)

        def describe(number: int, total: int, file: Path) -> None:
            progress.update(
                task,
                description=escape(
                    _output.escape_controls(
                        f"Uploading {file.name} ({number}/{total})..."
                    )
                ),
            )

        try:
            return _manifest_upload.upload_local_sources(
                sdk.client, document, uploads, on_progress=describe, created=created, owners=owners
            )
        except (
            _manifest_upload.ManifestUploadError,
            typer.Exit,
            OSError,
            KeyboardInterrupt,
        ) as exc:
            # Nothing was submitted, so the uploads already made are spare.
            cancelled, failed = _cancel_manifest_uploads(
                state, sdk.client, list(created)
            )
            if isinstance(exc, KeyboardInterrupt):
                raise
            if isinstance(exc, typer.Exit):
                _fail_manifest_apply(
                    state,
                    f"An upload request failed (exit code {exc.exit_code}).",
                    exc.exit_code,
                    cancelled,
                    failed,
                    printed=True,
                )
            if isinstance(exc, OSError):
                _fail_manifest_apply(
                    state,
                    f"Could not read a source file: {exc}",
                    EXIT_USAGE,
                    cancelled,
                    failed,
                )
            _fail_manifest_apply(
                state,
                exc.message,
                exc.exit_code,
                cancelled,
                failed,
                printed=exc.printed,
            )


def _fail_manifest_apply(
    state: "AppState",
    message: str,
    exit_code: int,
    cancelled: list[Any],
    failed: list[Any],
    *,
    printed: bool = False,
    kept: Sequence[Any] = (),
    uncertain: bool = False,
) -> None:
    """Report a failure before any entry ran, as one JSON payload or an error line.

    ``printed`` means the message is already on stderr. ``kept`` lists uploads
    left in place because the server may be using them. ``uncertain`` means it may
    have applied entries.
    """
    if state.json_mode:
        payload = {
            "cancelled_uploads": [str(job_id) for job_id in cancelled],
            "error": message,
            "kept_uploads": [str(job_id) for job_id in kept],
            "ok": False,
            "uncancelled_uploads": [str(job_id) for job_id in failed],
        }
        if uncertain:
            payload["status"] = "unreadable"
        state.output.json(payload)
    else:
        _warn_kept_uploads(state, kept)
        if not printed:
            state.output.error(message)
    raise typer.Exit(exit_code)


def _warn_kept_uploads(state: "AppState", kept: Sequence[Any]) -> None:
    if kept and not state.json_mode:
        state.output.warn(
            "Kept upload(s) the server may still be using; check their "
            "jobs in the GeoLens web app before cancelling them: "
            + ", ".join(str(job_id) for job_id in kept)
        )


def _cancel_manifest_uploads(
    state: "AppState",
    client: Any,
    job_ids: list[Any],
    *,
    cancelled: list[Any] | None = None,
) -> tuple[list[Any], list[Any]]:
    """Record each confirmed cancellation, even if a later request is interrupted."""
    if cancelled is None:
        cancelled = []
    failed = []
    for job_id in job_ids:
        ok = _manifest_upload.cancel_upload(client=client, job_id=job_id)
        (cancelled if ok else failed).append(job_id)
    if failed and not state.json_mode:
        state.output.warn(
            "Could not cancel unused upload(s): "
            + ", ".join(str(job_id) for job_id in failed)
        )
    if cancelled and not state.json_mode:
        state.output.info(
            "Cancelled unused upload(s): "
            + ", ".join(str(job_id) for job_id in cancelled)
        )
    return cancelled, failed


@app.command("apply")
def apply_manifest_command(
    ctx: typer.Context,
    path: Annotated[
        Path,
        typer.Argument(help="Manifest path to apply"),
    ] = Path("geolens.yaml"),
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview backend apply outcomes without writes"),
    ] = False,
    timeout: Annotated[
        Optional[float],
        typer.Option(
            "--timeout",
            envvar="GEOLENS_MANIFEST_APPLY_TIMEOUT",
            help=(
                "Override the apply request's timeout, in seconds. Without "
                "this, the timeout is a HEURISTIC LOWER BOUND computed from "
                "the manifest's entry count and the API's per-request "
                "inactivity timeout for a source download -- not a "
                "guarantee a slow-but-active source finishes within it. "
                "0 removes the client-side timeout entirely and waits for "
                "the server. Can also be set via "
                "GEOLENS_MANIFEST_APPLY_TIMEOUT; this flag wins if both "
                "are given."
            ),
        ),
    ] = None,
    wait: Annotated[
        bool,
        typer.Option(
            "--wait/--no-wait",
            help=(
                "Follow each queued job to its end and report its outcome. "
                "Exits 1 if any entry failed, else 6 if any is blocked for review."
            ),
        ),
    ] = False,
) -> None:
    """Apply a geolens.yaml manifest through the configured GeoLens API.

    A version 1 manifest is only POSTed: apply does NOT upload local data
    files. Its sources must reference data the server can already reach
    (http(s)/s3 URIs, or files pre-staged server-side). To publish a LOCAL
    file, use `geolens publish <file>` instead. apply warns if any source URI
    is a local path.

    A version 2 manifest (preview) uploads the local files its sources name,
    paths relative to the manifest, and applies them as `upload:<job_id>`
    sources. A dry run uploads them too, since the server checks the uploaded
    file. If --wait fails after the server accepts the manifest, stdout still
    includes the job IDs and any new share links. Save those links now. The
    server cannot recover them. In JSON, failed_stage identifies where the
    command stopped and ok is false.

    Without --timeout, the request's timeout is a heuristic lower bound
    computed from the manifest's own entry count -- not a guarantee a
    slow-but-active source finishes within it. --timeout 0 waits for the
    server indefinitely instead of guessing.
    """
    # The default timeout is a heuristic lower bound, not a guarantee: the
    # backend's MANIFEST_SOURCE_DOWNLOAD_TIMEOUT_SECONDS (60s per entry) is a
    # per-chunk inactivity timeout, so a large source served slowly but steadily
    # can outlast the computed budget while the apply still succeeds.
    # --timeout (or GEOLENS_MANIFEST_APPLY_TIMEOUT) overrides it; --timeout 0
    # removes the client-side read timeout (the connect phase stays bounded). See
    # manifest_apply.py's compute_manifest_apply_timeout()/resolve_apply_timeout().
    from .manifest.reporting import (
        format_validation_error_lines,
        validation_report_payload,
    )
    from .manifest.schema import document_version, load_manifest, validate_manifest

    state: AppState = ctx.obj
    try:
        document = load_manifest(path)
    except ValueError as exc:
        if state.json_mode:
            state.output.json(
                {
                    "error": str(exc),
                    "ok": False,
                    "path": str(path),
                }
            )
        else:
            state.output.error(f"{path}: {exc}")
        raise typer.Exit(EXIT_USAGE)

    errors = validate_manifest(document)
    if errors:
        if state.json_mode:
            state.output.json(validation_report_payload(path, errors))
        else:
            for line in format_validation_error_lines(path, errors):
                state.output.error(line)
        raise typer.Exit(EXIT_USAGE)

    # `apply` POSTs the manifest JSON; the server resolves scheme-less source
    # URIs against its own upload-staging dir (an operator pre-populates it, or
    # `publish` does), a supported flow, so apply must not block on local
    # sources. It only warns (on stderr; --json stays silent so automation isn't
    # broken): if the staging can't see the file the source skips/404s
    # server-side, and `geolens publish <file>` pushes a CLI-local file.
    version_two = document_version(document) == "2"
    local_uris = [] if version_two else _manifest_apply.find_local_source_uris(document)
    if local_uris:
        sample = ", ".join(local_uris[:5])
        if len(local_uris) > 5:
            sample += f", … (+{len(local_uris) - 5} more)"
        state.output.warn(
            f"{len(local_uris)} manifest source(s) reference local files ({sample}). "
            "`apply` does not upload them — the server resolves scheme-less paths from "
            "its own staging dir. If it can't see them, run `geolens publish <file>` "
            "first or use a remote URL (http(s)/s3)."
        )

    # Resolved before the network call so an invalid
    # --timeout/GEOLENS_MANIFEST_APPLY_TIMEOUT (e.g. negative) is a usage error,
    # not something discovered mid-request.
    try:
        resolved_timeout = _manifest_apply.resolve_apply_timeout(timeout)
    except _manifest_apply.ManifestApplyTimeoutValueError as exc:
        state.output.error(str(exc))
        raise typer.Exit(EXIT_USAGE)

    uploads: list[_manifest_upload.LocalUpload] = []
    if version_two:
        try:
            uploads = _manifest_upload.plan_local_uploads(document, path.parent)
        except _manifest_upload.ManifestUploadError as exc:
            _fail_manifest_apply(state, exc.message, exc.exit_code, [], [])

    # A document that asks for a dry run keeps asking for one.
    dry_run = dry_run or document.get("dry_run") is True
    if wait and not dry_run:
        _require_wait_sdk(state)
    sdk = state.sdk()
    created_uploads: list[Any] = []
    upload_owners: dict[Any, str] = {}
    kept: list[Any] = []
    original_document = document
    if uploads:
        document = _upload_manifest_sources(
            state, sdk, document, uploads, created_uploads, upload_owners
        )
    payload = _manifest_apply.build_apply_payload(document, dry_run=dry_run)
    try:
        response = _manifest_apply.post_manifest_apply(
            sdk.client, payload, timeout=resolved_timeout
        )
    except _manifest_apply.ManifestApplyTimeout as exc:
        # A batch-aware POST timeout is not the failure shape
        # ManifestApplyRequestError is, because the server keeps applying. Both
        # branches do one dry-run follow-up, so --json emits one payload.
        if state.json_mode:
            status = _manifest_apply.attempt_apply_timeout_status_check(
                sdk.client, payload
            )
            state.output.json(
                {
                    **({} if dry_run else {"status": "unreadable"}),
                    "error": str(exc),
                    "guidance": _manifest_apply.build_apply_timeout_message(
                        exc, payload
                    ),
                    "kept_uploads": [str(job_id) for job_id in created_uploads],
                    "ok": False,
                    "path": str(path),
                    # The timeout in effect when this fired: the computed
                    # heuristic or the --timeout/GEOLENS_MANIFEST_APPLY_TIMEOUT
                    # override. None means --timeout 0.
                    "timeout_seconds": exc.budget,
                    "status_check": (
                        _manifest_apply.apply_report_payload(path, status)
                        if status is not None
                        else None
                    ),
                }
            )
        else:
            _warn_kept_uploads(state, created_uploads)
            status = _manifest_apply.report_apply_timeout(
                sdk.client, payload, exc, state.output
            )
            if status is not None:
                _manifest_apply.render_apply_summary(
                    state.output.console_stdout, path, status
                )
        raise typer.Exit(exc.exit_code)
    except _manifest_apply.ManifestApplyRequestError as exc:
        # A server error may still have used the uploads, so they are kept
        # and reported; any other refusal did not use them.
        cancelled, failed, kept_here = [], [], []
        if exc.undecodable and state.json_mode:
            state.output.error(exc.message)
        if exc.exit_code == EXIT_SERVER:
            kept_here = list(created_uploads)
        else:
            cancelled, failed = _cancel_manifest_uploads(
                state, sdk.client, list(created_uploads)
            )
        _fail_manifest_apply(
            state,
            exc.message,
            exc.exit_code,
            cancelled,
            failed,
            kept=kept_here,
            uncertain=exc.exit_code == EXIT_SERVER and not dry_run,
        )
    except typer.Exit as exc:
        if request_was_sent(exc) and (created_uploads or not dry_run):
            # The request may have reached the server. Its error is on stderr
            # already, but a JSON report needs it too.
            message = network_error_text(exc.__context__)
            if not dry_run:
                advice = _manifest_apply.MAY_HAVE_APPLIED
                message = f"{message}. {advice}" if state.json_mode else advice
            _fail_manifest_apply(
                state,
                message,
                exc.exit_code,
                [],
                [],
                printed=dry_run,
                kept=list(created_uploads),
                uncertain=not dry_run,
            )
        if created_uploads and connect_failed(exc):
            # The server never saw the request, so the uploads are spare. One
            # failed cancel ends the attempt: the host is likely still down.
            cancelled: list[Any] = []
            failed: list[Any] = []
            exit_code = exc.exit_code
            warning = "Could not cancel unused upload(s): "
            try:
                for index, job_id in enumerate(created_uploads):
                    if not _manifest_upload.cancel_upload(client=sdk.client, job_id=job_id):
                        failed = list(created_uploads[index:])
                        break
                    cancelled.append(job_id)
            except KeyboardInterrupt:
                failed = list(created_uploads[len(cancelled) :])
                exit_code = 130
                warning = "Unconfirmed upload cancellations: "
            if failed and not state.json_mode:
                state.output.warn(warning + ", ".join(str(job_id) for job_id in failed))
            _fail_manifest_apply(
                state,
                network_error_text(exc.__context__),
                exit_code,
                cancelled,
                failed,
                printed=True,
            )
        raise

    active_client = sdk.client
    followup_failure = 0
    stage = "wait"
    if wait and not dry_run and response.get("accepted", False):

        def use_client(replacement: Any) -> None:
            nonlocal active_client
            active_client = replacement

        # The SDK echoes server and transport errors to stderr. They may
        # contain a share link, which belongs only in the accepted report.
        try:
            with redirect_stderr(StringIO()):
                response = _manifest_apply.wait_for_apply_jobs(
                    sdk.client,
                    response,
                    instance=state.active_instance(),
                    credential_kind=sdk.credential_kind,
                    credential_provenance=sdk.credential_provenance,
                    on_client_replaced=use_client,
                )
                if _manifest_apply.deferred_map_keys(response):
                    stage = "deferred_maps"
                    response, followup_failure = _manifest_apply.retry_deferred_maps(
                        active_client,
                        original_document,
                        response,
                        timeout=resolved_timeout,
                    )
        except _manifest_apply.ApplyWaitFailed as exc:
            response, followup_failure = exc.response, exc.exit_code
        except typer.Exit as exc:
            followup_failure = int(exc.exit_code or EXIT_GENERIC)
        except Exception:  # broad: an SDK decode failure must not discard an accepted share link
            followup_failure = EXIT_SERVER
        except KeyboardInterrupt:
            followup_failure = 130

    cancelled: list[Any] = []
    uncancelled: list[Any] = []
    if created_uploads:
        unused, kept = _manifest_upload.sort_uploads(
            response, created_uploads, upload_owners, dry_run=dry_run
        )
        try:
            _, uncancelled = _cancel_manifest_uploads(
                state, active_client, unused, cancelled=cancelled
            )
        except KeyboardInterrupt:
            stage, followup_failure = "cleanup", 130
            uncancelled = [job_id for job_id in unused if job_id not in cancelled]
            if not state.json_mode:
                state.output.warn(
                    "Unconfirmed upload cancellations: "
                    + ", ".join(str(job_id) for job_id in uncancelled)
                )
        _warn_kept_uploads(state, kept)

    create_only = _manifest_apply.has_create_only_entries(payload)
    display_response = _manifest_apply.with_create_only_guidance(response, payload)
    report = _manifest_apply.apply_report_payload(path, display_response)
    if followup_failure:
        reason = {
            EXIT_AUTH: "Access denied",
            EXIT_NETWORK: "Network error",
            EXIT_SERVER: "Server error",
            130: "Interrupted",
        }.get(followup_failure, "Request failed")
        report.update(
            ok=False, failed_stage=stage, exit_code=followup_failure, error=reason
        )
        if followup_failure != 130:
            report["status"] = "unreadable"
        if not state.json_mode:
            step = {
                "wait": "job wait",
                "deferred_maps": "deferred map retry",
                "cleanup": "upload cleanup",
            }[stage]
            advice = (
                "Save the share links. Verify the job outcomes and published items "
                "before retrying."
                if create_only
                else "Save the share links and check these jobs before running apply again."
            )
            state.output.info(f"Manifest accepted. {reason} during {step}. {advice}")
            for result in report["results"]:
                if isinstance(result, dict) and result.get("job_id"):
                    state.output.info(
                        f"{result.get('dataset_key')}: {result['job_id']}"
                    )
    if created_uploads:
        report["cancelled_uploads"] = [str(job_id) for job_id in cancelled]
        report["kept_uploads"] = [str(job_id) for job_id in kept]
        report["uncancelled_uploads"] = [str(job_id) for job_id in uncancelled]
    if state.json_mode:
        state.output.json(report)
    else:
        _manifest_apply.render_apply_summary(
            state.output.console_stdout,
            path,
            display_response,
        )

    if not response.get("accepted", False):
        state.output.error("Manifest apply response had accepted=false.")
        raise typer.Exit(EXIT_GENERIC)
    for result in response.get("results", []):
        if (
            not state.json_mode
            and _manifest_apply.is_blocked(result)
            and result.get("run_id")
        ):
            state.output.error(
                f"{result.get('dataset_key')} is blocked for review; nothing was published."
            )
            for reason in result.get("review_reasons", []):
                state.output.info(_refresh.review_reason_sentence(reason))
            state.output.info(
                f"Accept with: geolens refresh {result.get('dataset_id')} "
                f"--accept-blocked-run {result.get('run_id')}"
            )
    if (
        not wait
        and not dry_run
        and not create_only
        and _manifest_apply.deferred_map_keys(response)
    ):
        state.output.info(
            "Maps answered A052 wait for datasets this request queued. "
            "Run `geolens apply` again once the jobs finish, or use --wait."
        )
    code = followup_failure or _manifest_apply.apply_exit_code(response)
    if code:
        raise typer.Exit(code)


def _read_secret_from_stdin() -> str:
    """Read a secret from stdin (strips trailing newline/whitespace).

    Supports piping: echo $TOKEN | geolens login <url> --token -
    """
    import sys

    return sys.stdin.readline().rstrip("\r\n")


def _verify_credential(
    output: _output.Formatter, instance: str, **credential: str
) -> None:
    """Exit non-zero unless ``/auth/me`` on ``instance`` accepts ``credential``.

    ``credential`` is one ``make_client()`` keyword (``bearer_token=`` or
    ``api_key=``). The check uses a client holding only that credential and
    plain ``call_sdk()``: a refresh-retry would spend the stored login's
    refresh token on a credential that may be about to be rejected.

    An instance URL (a mistyped IP address, say), proxy setting or CA bundle
    setting the HTTP client refuses is reported on ``output`` and exits
    ``EXIT_USAGE`` without a request.

    A reply GeoLens would not send (from a mistyped URL: an HTML page, JSON of
    another shape, or a redirect to a location httpx cannot parse) is reported
    on ``output`` and exits ``EXIT_NETWORK``, like any other undecodable reply.
    Any other answer but success names only the credential type and the status,
    never text from the reply, which can repeat the credential; it exits as
    ``unwrap()`` would: ``EXIT_AUTH`` for 401 or 403, ``EXIT_SERVER`` for 5xx,
    ``EXIT_GENERIC`` otherwise.
    """
    import httpx  # lazy — only for exception types
    from geolens.api.auth import me_auth_me_get

    fetch_me = me_auth_me_get.sync_detailed
    try:
        client = make_client(instance, **credential).client
    except ClientConfigurationError as exc:
        output.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    # A foreign body or redirect may not parse; Exception would catch typer.Exit too.
    try:
        resp = call_sdk(fetch_me, client=client, raise_unreadable=True)
    except (httpx.InvalidURL, UnreadableReply):
        # No URL in the message: its path or query can hold a credential.
        output.error(
            "Network error: the server did not answer the credential check like a "
            "GeoLens server. Check the instance URL."
        )
        raise typer.Exit(EXIT_NETWORK) from None
    status = int(resp.status_code)
    if status == 200:
        return
    # Not unwrap(): it prints the server's detail and tells the user to run login.
    kind = "bearer token" if "bearer_token" in credential else "API key"
    if status in (401, 403):
        output.error(f"The server rejected this {kind} ({status}).")
        raise typer.Exit(EXIT_AUTH)
    output.error(f"The server could not verify this {kind} ({status}).")
    raise typer.Exit(EXIT_SERVER if 500 <= status <= 599 else EXIT_GENERIC)


@app.command()
def login(
    ctx: typer.Context,
    instance_url: Annotated[
        str, typer.Argument(help="Instance URL, e.g. https://geolens.example.com")
    ],
    token: Annotated[
        Optional[str],
        typer.Option(
            "--token",
            help=(
                "Skip prompt; store this JWT directly. "
                "Pass '-' to read from stdin (e.g. echo $TOKEN | geolens login <url> --token -). "
                "Prefer the GEOLENS_TOKEN env var for non-interactive use."
            ),
        ),
    ] = None,
    api_key: Annotated[
        Optional[str],
        typer.Option(
            "--api-key",
            help=("Skip prompt; store as API key. Pass '-' to read from stdin."),
        ),
    ] = None,
    no_keyring: Annotated[
        bool,
        typer.Option("--no-keyring", help="Use credentials.toml instead of OS keyring"),
    ] = False,
    verify: Annotated[
        bool,
        typer.Option(
            "--verify",
            help=(
                "Check a --token or --api-key credential with the server's /auth/me "
                "before storing it. Without it the credential is stored without "
                "contacting the server. A dataset-scoped API key can't call "
                "/auth/me, so store it without --verify."
            ),
        ),
    ] = False,
) -> None:
    """Log in to a GeoLens instance and store credentials.

    Secrets can be passed on the command line (--token <value>) or read
    from stdin by passing the special value '-' (--token -). The preferred
    non-interactive approach is the GEOLENS_TOKEN environment variable,
    which avoids the secret appearing in argv or shell history.
    """
    state: AppState = ctx.obj

    # Login rewrites config.toml, so a malformed one stops it here,
    # before any credential is stored, instead of being overwritten
    # without naming the problem.
    if state.config_error is not None:
        exc = state.config_error
        state.output.error(
            f"{exc.problem}. Fix or move the file, then try again."
        )
        raise typer.Exit(EXIT_GENERIC) from exc

    try:
        instance = _config.normalize_instance_url(instance_url)
    except ValueError as exc:
        state.output.error(str(exc))
        raise typer.Exit(2)

    if token and api_key:
        state.output.error("--token and --api-key are mutually exclusive")
        raise typer.Exit(2)

    # '-' sentinel reads the secret from stdin so it does not appear
    # in argv or shell history.
    if token == "-":
        token = _read_secret_from_stdin()
    if api_key == "-":
        api_key = _read_secret_from_stdin()

    # An explicitly passed but empty secret (``echo -n | ... --token -``,
    # or ``--token ""``) must fail here: an empty string is falsy, so it
    # used to fall through to the interactive username/password prompt.
    if token is not None and not token.strip():
        state.output.error("--token must not be empty")
        raise typer.Exit(EXIT_USAGE)
    if api_key is not None and not api_key.strip():
        state.output.error("--api-key must not be empty")
        raise typer.Exit(EXIT_USAGE)
    if token is not None:
        problem = _credential_format_problem(token)
        if problem is not None:
            state.output.error(_supplied_credential_error("--token", problem))
            raise typer.Exit(EXIT_USAGE)
    if api_key is not None:
        problem = _credential_format_problem(api_key)
        if problem is not None:
            state.output.error(_supplied_credential_error("--api-key", problem))
            raise typer.Exit(EXIT_USAGE)

    if api_key:
        if verify:
            _verify_credential(state.output, instance, api_key=api_key)
        # A stale JWT from an earlier login must not outrank the API key this
        # call stores, so replace_credentials() marks the key as the active kind and
        # evicts the other stored credential types for this instance.
        # GEOLENS_TOKEN is an environment override login cannot evict: while it is
        # set, AppState.sdk() uses it ahead of the stored key.
        #
        # replace_credentials() stores the new credential before evicting the others
        # (see its docstring in auth.py). Never call delete_credentials() directly
        # from login (test_login_atomic_swap.py checks this file for it).
        try:
            backend = _auth.replace_credentials(
                instance, "api_key", api_key, no_keyring=no_keyring
            )
        except KeyringError as exc:
            # A keyring failure here (replace_credentials' pre-store abort or a
            # propagated cleanup/read failure) maps to EXIT_NETWORK, like every other
            # keyring-unavailable path: an external dependency, not a usage error.
            state.output.error(f"Could not store the API key: {exc}")
            raise typer.Exit(EXIT_NETWORK) from exc
        except _auth.CredentialsFileCorrupt as exc:
            # replace_credentials() refuses unconditionally on a corrupt file
            # before storing anything; report it as whoami/status/logout do, not
            # via the generic "Could not store..." wrapper below.
            state.output.error(
                f"{exc.path} is corrupt ({exc.detail}). Fix or move the "
                "file, then try again."
            )
            raise typer.Exit(EXIT_GENERIC) from exc
        except Exception as exc:
            state.output.error(f"Could not store the API key: {exc}")
            raise typer.Exit(EXIT_GENERIC) from exc
        _config.write_default_instance(instance, username=None)
        state.output.success(f"Stored API key for {instance} ({backend})")
        return

    if token:
        if verify:
            _verify_credential(state.output, instance, bearer_token=token)
        try:
            backend = _auth.replace_credentials(
                instance, "bearer", token, no_keyring=no_keyring
            )
        except KeyringError as exc:
            state.output.error(f"Could not store the bearer token: {exc}")
            raise typer.Exit(EXIT_NETWORK) from exc
        except _auth.CredentialsFileCorrupt as exc:
            # See the api-key branch above.
            state.output.error(
                f"{exc.path} is corrupt ({exc.detail}). Fix or move the "
                "file, then try again."
            )
            raise typer.Exit(EXIT_GENERIC) from exc
        except Exception as exc:
            state.output.error(f"Could not store the bearer token: {exc}")
            raise typer.Exit(EXIT_GENERIC) from exc
        _config.write_default_instance(instance, username=None)
        state.output.success(f"Stored bearer token for {instance} ({backend})")
        return

    # Interactive flow
    from geolens.api.auth import login_auth_login_post
    from geolens.models.body_login_auth_login_post import BodyLoginAuthLoginPost

    # Build the client before prompting so unusable proxy or CA settings fail
    # without consuming input, even when stdin is closed. make_client() bounds
    # the request timeout, so `geolens login` cannot hang on a host that
    # accepts a connection and then stalls.
    try:
        sdk = make_client(instance)
    except ClientConfigurationError as exc:
        state.output.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    username = typer.prompt("Username")
    password = getpass.getpass("Password: ")
    body = BodyLoginAuthLoginPost(username=username, password=password)
    resp = call_sdk(login_auth_login_post.sync_detailed, client=sdk.client, body=body)
    token_response = unwrap(resp, expected=200)
    access_token = token_response.access_token
    # The refresh token goes into replace_credentials()'s rollback-protected
    # transaction, not a separate call afterward, which on a storage failure would
    # leave a half-replaced session (see its docstring in auth.py).
    refresh_token = getattr(token_response, "refresh_token", None)
    try:
        backend = _auth.replace_credentials(
            instance,
            "bearer",
            access_token,
            no_keyring=no_keyring,
            refresh_token=refresh_token,
        )
    except KeyringError as exc:
        state.output.error(f"Could not store the bearer token: {exc}")
        raise typer.Exit(EXIT_NETWORK) from exc
    except _auth.CredentialsFileCorrupt as exc:
        # Same unconditional corrupt-file refusal as the --token/--api-key branches.
        state.output.error(
            f"{exc.path} is corrupt ({exc.detail}). Fix or move the "
            "file, then try again."
        )
        raise typer.Exit(EXIT_GENERIC) from exc
    except Exception as exc:
        state.output.error(f"Could not store the bearer token: {exc}")
        raise typer.Exit(EXIT_GENERIC) from exc
    _config.write_default_instance(instance, username=username)
    state.output.success(f"Logged in to {instance} as {username} ({backend})")


def _revoke_server_session(instance: str) -> bool:
    """Revoke the stored login's session on the server; False if unconfirmed.

    Resolves the stored credential the way ``resolve_active_credential()``
    does, minus GEOLENS_TOKEN. An API-key profile has no session, so nothing is
    sent and the result is True. An ambiguous or unreadable identity, a
    refresh token with no bearer, a network error and any answer but 204 are
    all unconfirmed: a rejected credential does not prove the refresh family it
    belonged to is gone. A refresh token is used only when it is paired with the
    stored bearer; otherwise the bearer's own session is revoked.
    """
    from geolens.api.auth import logout_current_session_auth_logout_session_post as _logout
    from geolens.models.refresh_request import RefreshRequest

    from ._sdk_helpers import make_client

    try:
        marker = _auth._read_active_kind_marker(instance)
        if marker == "api_key":
            return True
        bearer = _auth._load_stored_bearer_value(instance)
        if marker is None and _auth.load_api_key_strict(instance):
            if bearer:
                return False
            return True
        try:
            refresh = _auth.load_refresh_token_strict(instance)
            fingerprint = _auth._load_refresh_fingerprint(instance)
        except _auth.KeyringCredentialUnreadable:
            if not bearer:
                return False
            # Without the pairing proof, fall back to the bearer's own session.
            refresh = fingerprint = None
        if not bearer:
            return not refresh
        if refresh and fingerprint == _auth._fingerprint_bearer(bearer):
            resp = _logout.sync_detailed(
                client=make_client(instance).client,
                body=RefreshRequest(refresh_token=refresh),
            )
        else:
            resp = _logout.sync_detailed(
                client=make_client(instance, bearer_token=bearer).client
            )
        return int(resp.status_code) == 204
    except Exception:  # broad: offline or unreadable storage must not block local logout
        return False


@app.command()
def logout(ctx: typer.Context) -> None:
    """Revoke the stored session on the server, then delete local credentials."""
    state: AppState = ctx.obj
    instance, embedded_credentials = state.logout_instance()
    if not instance:
        state.output.error("No active instance — nothing to log out from.")
        raise typer.Exit(2)
    label = (
        _config.without_instance_credentials(instance)
        if embedded_credentials
        else instance
    )
    # A URL with embedded credentials is never sent to the server: httpx
    # would turn its userinfo into Basic auth. Local logout still clears the
    # saved profile without any network request. API-key profiles have no
    # browser session to revoke, so clearing one still counts as revoked.
    if embedded_credentials:
        session_revoked = _auth.stored_api_key_profile(instance)
    else:
        session_revoked = _revoke_server_session(instance)
    try:
        _auth.delete_credentials(instance)
    except _auth.CredentialsFileCorrupt as exc:
        # delete_credentials() already cleared the keyring-side entries before
        # its file-section clear refused. Logout cannot safely finish the file
        # half without reading it, so this reports a real failure rather than
        # rewriting the file empty.
        state.output.error(
            f"{exc.path} is corrupt ({exc.detail}) — logout could not "
            "update it. Fix or move the file, then try again."
        )
        raise typer.Exit(EXIT_GENERIC) from exc
    except _auth.KeyringCredentialUndeletable as exc:
        state.output.error(
            f"Could not remove the stored credentials for {label} from the "
            "OS keyring, which may be locked or unavailable in this session, "
            "so they are still stored. Unlock the keyring, or run "
            "`geolens logout` where it is available, and try again."
        )
        raise typer.Exit(EXIT_GENERIC) from exc
    # Only clear config.toml when we are logging out of the DEFAULT
    # instance it stores. With a --instance / GEOLENS_INSTANCE override active,
    # the resolved instance may differ from config.instance — unlinking then
    # would wipe the unrelated default-instance configuration the user is
    # still logged into.
    if instance == state.config.instance:
        try:
            _config.config_path().unlink()
        except FileNotFoundError:
            pass
    if state.json_mode:
        state.output.json(
            {
                "message": f"Logged out of {label}",
                "ok": True,
                "session_revoked": session_revoked,
            }
        )
        return
    state.output.success(f"Logged out of {label}")
    if not session_revoked:
        state.output.warn(
            "The server did not confirm the session ended, so it may still be "
            "active there. Sign out from the web app to end it."
        )


@app.command()
def whoami(ctx: typer.Context) -> None:
    """Print the current user/instance (calls /auth/me; refresh-retries once on 401)."""
    state: AppState = ctx.obj
    instance = state.active_instance()
    if not instance:
        state.output.error("No active instance. Run `geolens login <url>` first.")
        raise typer.Exit(EXIT_AUTH)

    from geolens.api.auth import me_auth_me_get

    # Refresh-retries once on 401 via call_sdk_with_reauth, so every command
    # spends a stored refresh token instead of hard-failing.
    sdk = state.sdk()
    resp = call_sdk_with_reauth(
        me_auth_me_get.sync_detailed,
        instance=instance,
        credential_kind=sdk.credential_kind,
        credential_provenance=sdk.credential_provenance,
        client=sdk.client,
    )
    user = unwrap(resp, expected=200)
    email = (
        getattr(user, "email", None) or getattr(user, "username", None) or "<unknown>"
    )
    if state.json_mode:
        roles = list(getattr(user, "roles", None) or [])
        payload = {
            "instance": instance,
            "email": email,
            "id": getattr(user, "id", None),
            "roles": roles,
            "role": "admin" if "admin" in roles else (roles[0] if roles else None),
        }
        state.output.json(payload)
    else:
        state.output.success(f"{email} @ {instance}")


@app.command()
def status(
    ctx: typer.Context,
    dataset_id: Annotated[
        Optional[str],
        typer.Argument(help="Dataset UUID"),
    ] = None,
    job: Annotated[
        Optional[str],
        typer.Option(
            "--job",
            help="Show an import job instead, by the job id that a command printed. "
            "Exits 0 for a failed job too: read its status",
        ),
    ] = None,
) -> None:
    """Show a dataset's catalog and source status, or how far a job is."""
    from uuid import UUID

    state: AppState = ctx.obj
    if (dataset_id is None) == (job is None):
        raise typer.BadParameter("Pass a dataset id or --job, one of the two")
    try:
        dataset_uuid = UUID(job if dataset_id is None else dataset_id)
    except ValueError as exc:
        raise typer.BadParameter(
            f"{'Job' if dataset_id is None else 'Dataset'} id must be a UUID",
            param_hint="--job" if dataset_id is None else "dataset_id",
        ) from exc

    sdk = state.sdk()
    if job is not None:
        payload = _refresh.job_status_payload(
            _refresh.fetch_job_status(
                sdk.client,
                dataset_uuid,
                instance=state.active_instance(),
                credential_kind=sdk.credential_kind,
                credential_provenance=sdk.credential_provenance,
            ),
            web_origin=_publish._web_origin(state.active_instance()),
        )
        if state.json_mode:
            state.output.json(payload)
        elif not state.quiet:
            _refresh.render_job_status(state.output.console_stdout, payload)
        return
    # Refresh-retry once on 401 so a scripted `status` check does not hard-fail
    # on an access token that expired since login.
    dataset = _refresh.fetch_dataset_status(
        sdk.client,
        dataset_uuid,
        instance=state.active_instance(),
        credential_kind=sdk.credential_kind,
        credential_provenance=sdk.credential_provenance,
    )
    payload = _refresh.dataset_status_payload(dataset)
    if state.json_mode:
        state.output.json(payload)
    elif not state.quiet:
        _refresh.render_dataset_status(state.output.console_stdout, payload)



@app.command()
def scan(
    ctx: typer.Context,
    directory: Annotated[
        Path,
        typer.Argument(
            help="Directory to scan",
            exists=True,
            file_okay=False,
            dir_okay=True,
            readable=True,
        ),
    ],
    max_depth: Annotated[
        Optional[int],
        typer.Option("--max-depth", help="Cap recursion at N levels below root", min=0),
    ] = None,
    include_ext: Annotated[
        Optional[str],
        typer.Option(
            "--include-ext",
            help="Comma-separated extension allowlist, e.g. .gpkg,.tif",
        ),
    ] = None,
    json_local: Annotated[
        bool,
        typer.Option(
            "--json", help="Emit JSON array (overrides global --json setting)"
        ),
    ] = False,
) -> None:
    """Walk a directory and report what would be ingested (no upload)."""
    state: AppState = ctx.obj
    include_exts: Optional[set[str]] = None
    if include_ext:
        include_exts = {e.strip().lower() for e in include_ext.split(",") if e.strip()}
        # Add the leading dot if missing.
        include_exts = {e if e.startswith(".") else f".{e}" for e in include_exts}

    items = list(_scan.walk(directory, max_depth=max_depth, include_exts=include_exts))

    json_mode = state.json_mode or json_local
    if json_mode:
        payload = [item.to_dict() for item in items]
        state.output.json(payload)
        return

    table = Table(title=f"Scan: {escape(str(directory))}")
    table.add_column("PATH", overflow="fold")
    table.add_column("FORMAT")
    table.add_column("INGEST?")
    for item in items:
        ingest_marker = "yes" if item.ingest else "no"
        if not item.ingest and item.reason:
            ingest_marker = f"no ({item.reason})"
        try:
            rel = item.path.relative_to(directory)
        except ValueError:
            rel = item.path
        table.add_row(
            *(
                Text(_output.escape_controls(cell))
                for cell in (str(rel), item.format, ingest_marker)
            )
        )

    # Use the Formatter's public stdout console so NO_COLOR is honored;
    # Formatter.success is for messages, not tables.
    state.output.console_stdout.print(table)
    if not items:
        state.output.info("(no files found)")


@app.command()
def publish(
    ctx: typer.Context,
    file: Annotated[
        Path,
        typer.Argument(
            help="Spatial file to publish",
            exists=True,
            dir_okay=False,
            readable=True,
        ),
    ],
    name: Annotated[
        Optional[str],
        typer.Option("--name", help="Dataset name (default: filename stem)"),
    ] = None,
    description: Annotated[
        Optional[str],
        typer.Option("--description", help="Dataset description"),
    ] = None,
    tags: Annotated[
        Optional[str],
        typer.Option(
            "--tags",
            help="Comma-separated keywords added to the dataset after commit (requires --wait)",
        ),
    ] = None,
    collection: Annotated[
        Optional[str],
        typer.Option(
            "--collection",
            help="Collection id or exact name to add the dataset to after commit (requires --wait)",
        ),
    ] = None,
    layer: Annotated[
        Optional[str],
        typer.Option(
            "--layer",
            help="Layer to publish. Required when more than one layer has features.",
        ),
    ] = None,
    wait: Annotated[
        bool,
        typer.Option(
            "--wait/--no-wait", help="Wait for ingestion to resolve the dataset id"
        ),
    ] = True,
) -> None:
    """Upload a vector or raster file and publish it as a dataset.

    Runs the 3-step ingest flow (upload → preview → commit) via the SDK.
    By default the command waits for the import, then prints the dataset's
    address and who can see it. With --no-wait it returns once the import is
    queued and prints the geolens status command that follows it.

    A file with features in more than one layer needs --layer: without it
    nothing is published and the command lists the layers and exits 2.

    An import that fails, is cancelled or doesn't finish in time exits non-zero
    and prints why instead of "Published:". --json carries the job's status. An
    import split into one job per layer exits 0 with the status "fanned_out" and
    no dataset id.

    A CSV with coordinate columns, or WKT in a column not called wkt, becomes a
    table without geometry. The command warns about it, in --json as "warnings".

    An upload can be committed once. A second commit prints "already committed"
    and exits 1.
    """
    from rich.progress import Progress, SpinnerColumn, TextColumn

    state: AppState = ctx.obj
    instance = state.active_instance()
    if not instance:
        state.output.error("No instance configured. Run `geolens login <url>` first.")
        raise typer.Exit(EXIT_AUTH)

    # --tags / --collection are wired post-commit, which needs the
    # resolved dataset id — fail fast instead of silently dropping them.
    if (tags or collection) and not wait:
        state.output.error(
            "--tags/--collection require --wait (the dataset id is resolved by waiting)"
        )
        raise typer.Exit(EXIT_USAGE)

    sdk = state.sdk()
    title = name or file.stem

    # Lazy SDK imports — keeps `geolens --help` snappy.
    from geolens.api.datasets import (
        commit_import_ingest_commit_job_id_post as _commit,
        preview_file_ingest_preview_job_id_post as _preview,
    )

    progress_disabled = state.json_mode or not state.output.is_tty
    progress = Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        disable=progress_disabled,
    )

    with progress:
        # Stage 1: upload. call_sdk maps a network failure during the upload (the
        # longest, most failure-prone stage) to EXIT_NETWORK (4) instead of a raw
        # httpx traceback.
        t1 = progress.add_task("Uploading...", total=None)
        upload_resp = call_sdk(_publish.upload_file, client=sdk.client, path=file)
        upload = unwrap(upload_resp, expected=_publish.UPLOAD_OK_STATUS)
        job_id = getattr(upload, "job_id", None)
        if job_id is None:
            state.output.error("Upload did not return a job_id; cannot proceed.")
            raise typer.Exit(EXIT_GENERIC)
        progress.update(
            t1,
            description=escape(_output.escape_controls(f"Uploaded (job_id={job_id})")),
        )

        # Stage 2: preview. The backend runs run_ogrinfo_preview() here, bounded by
        # OGRINFO_TIMEOUT_SECONDS = 300s, which can outlast the plain 30s bound even
        # though this request carries no file body.
        progress.add_task("Previewing...", total=None)
        with long_request_timeout(sdk.client):
            preview_resp = call_sdk(
                _preview.sync_detailed, job_id=job_id, client=sdk.client
            )
        preview = unwrap(preview_resp, expected=_publish.PREVIEW_OK_STATUS)
        refusal = _publish.layer_refusal_message(preview, layer)
        if refusal is not None:
            state.output.error(refusal)
            raise typer.Exit(EXIT_USAGE)
        # Named here too, since a server before 1.38 loads the last layer.
        layer = layer or _publish.only_layer_with_features(
            _publish.previewed_layers(preview)
        )

        # Stage 3: commit (not idempotent).
        progress.add_task("Committing...", total=None)
        commit_body = _publish.build_commit_request(
            title=title, description=description, layer_name=layer
        )
        commit = None
        commit_unknown: Optional[WorkOutcomeUnknown] = None
        try:
            commit_resp = submit_work(
                _commit.sync_detailed,
                accepted_status=_publish.COMMIT_OK_STATUS,
                job_id=job_id,
                client=sdk.client,
                body=commit_body,
            )
        except WorkOutcomeUnknown as exc:
            commit_unknown = exc
        else:
            if _publish.is_duplicate_commit_response(commit_resp):
                _publish.handle_commit_already_processed(str(job_id), state.output)
            commit = unwrap(commit_resp, expected=_publish.COMMIT_OK_STATUS)

        # Stage 4: resolve the dataset URL.
        progress.add_task("Resolving dataset...", total=None)
        dataset_id: Optional[str] = None
        publish_status: Optional[str] = None
        publish_stopped_because: Optional[str] = None
        publish_failure: Optional[str] = None
        publish_message: Optional[str] = None
        publish_exit_code = EXIT_GENERIC
        publish_extras_skipped: list[str] = []
        wait_outcome_known = False
        publish_undecodable = False
        if commit_unknown is not None:
            publish_status = "unreadable"
            publish_stopped_because = commit_unknown.stopped_because
            verb = "was" if commit_unknown.accepted else "may have been"
            publish_failure = (
                f"{commit_unknown.describe('The commit reply')} Job {job_id} {verb} "
                "accepted; check its status before retrying."
            )
            publish_exit_code = commit_unknown.exit_code
            wait_outcome_known = True
        elif wait:
            outcome = _publish.follow_accepted_job(sdk.client, job_id)
            dataset_id = outcome.dataset_id
            late_status: Optional[str] = None
            snapshot_token_expired = False
            if dataset_id is None and outcome.stopped_because in (
                "timeout",
                "poll_failed",
            ):
                # resolve_dataset_id reports why it stopped
                # (outcome.stopped_because), so the wording below is not guessed
                # from a second read that could contradict it (a transient poll
                # failure followed by a lucky pending re-read would otherwise
                # report a false "still running after 120s"). This extra read is
                # skipped for "terminal" (a terminal status cannot gain a
                # dataset_id) and "token_expired" (retrying a dead token is
                # pointless).
                #
                # sdk.client's transport has no timeout, so a stalled connection on this
                # read would hang the command instead of reporting the outcome already
                # reached. Bind it to a short named bound; if that also times out, treat
                # this one-shot diagnostic read as unreadable and keep the original
                # outcome.
                #
                # Bind sdk.client's transport directly via get_httpx_client()
                # (the SDK's public escape hatch, as upload_file() does) rather
                # than client.with_timeout(): that mutates the shared transport
                # in place and returns a wrapper, so the bound would outlive
                # this read and cap the tags/collection requests in Stage 5 too.
                # Save the timeout, bound it for this read, and restore it
                # unconditionally.
                snapshot_transport = sdk.client.get_httpx_client()
                original_timeout = snapshot_transport.timeout
                snapshot_transport.timeout = (
                    _publish._SNAPSHOT_REQUEST_TIMEOUT_SECONDS
                )
                try:
                    late_status, late_dataset_id = _analysis.job_snapshot(
                        sdk.client, job_id
                    )
                except typer.Exit as exc:
                    if exc.exit_code == EXIT_AUTH:
                        snapshot_token_expired = True
                        late_status, late_dataset_id = None, None
                    elif exc.exit_code == EXIT_NETWORK:
                        late_status, late_dataset_id = None, None
                    else:
                        raise
                finally:
                    snapshot_transport.timeout = original_timeout
                if late_dataset_id:
                    dataset_id = late_dataset_id
            if dataset_id is None:
                wait_outcome_known = True
                # By now the job may have reached a definitive terminal status
                # (failed, cancelled, fanned out). That is real information the
                # original poll lacked and wins over the stale
                # timeout/poll_failed wording; only a pending/running or
                # unreadable snapshot keeps the original wording.
                if late_status in _publish._TERMINAL_NO_DATASET_STATUSES:
                    effective_status = late_status
                    reason = "terminal"
                elif snapshot_token_expired:
                    effective_status = outcome.status
                    reason = "token_expired"
                else:
                    effective_status = outcome.status
                    reason = outcome.stopped_because
                publish_status = _publish.reported_status(effective_status, reason)
                publish_stopped_because = reason
                if reason == "terminal" and effective_status == "failed":
                    publish_failure = _publish.job_failed_text(
                        "Publish", job_id, outcome.error_message
                    )
                elif reason == "terminal" and effective_status == "cancelled":
                    publish_failure = (
                        f"Publish job {job_id} was cancelled. "
                        f"Check it with: geolens status --job {job_id}"
                    )
                elif reason == "terminal" and effective_status == "fanned_out":
                    # fanned_out is terminal and a success, not a timeout: the
                    # parent job of a multi-layer commit lands here once each
                    # layer's import is queued (commit_fan_out,
                    # backend/app/processing/ingest/router.py) and never gets a
                    # dataset_id of its own.
                    publish_message = (
                        f"Publish job {job_id} fanned out into one import "
                        f"per layer; each layer is importing as its own "
                        f"dataset. Check the datasets list for "
                        f"progress."
                    )
                    # A note appended only to publish_message would be cosmetic:
                    # with extras_failures empty, Stage 5 would never run and
                    # the command would exit 0 though --tags/--collection were
                    # never applied. Recording the omission as an extras failure
                    # gives a non-zero exit and a --json entry.
                    if tags:
                        publish_extras_skipped.append(
                            "tags not applied: job fanned out into "
                            "per-layer datasets"
                        )
                    if collection:
                        publish_extras_skipped.append(
                            "collection not applied: job fanned out into "
                            "per-layer datasets"
                        )
                elif reason == "terminal":
                    # A terminal status this CLI has no specific wording for.
                    publish_failure = (
                        f"Publish job {job_id} reached status "
                        f"{effective_status!r}, which will not produce a "
                        f"dataset. Check it with: geolens status --job {job_id}"
                    )
                elif reason == "token_expired":
                    publish_exit_code = EXIT_AUTH
                    publish_failure = (
                        f"Authentication failed while reading job {job_id}'s "
                        f"status. Run `geolens login` first."
                    )
                elif reason == "poll_failed":
                    # Don't collapse every non-200 into the generic exit code,
                    # which would hide a 5xx outage from scripts; use the status
                    # matrix unwrap() uses.
                    publish_exit_code = outcome.poll_failed_exit_code
                    publish_undecodable = (
                        outcome.unreadable and outcome.http_status is None
                    )
                    publish_failure = (
                        f"Publish job {job_id} was accepted, but its status "
                        f"could not be read ({outcome.detail}). Check it before "
                        f"retrying: geolens status --job {job_id}"
                    )
                elif reason == "network_error":
                    publish_exit_code = EXIT_NETWORK
                    publish_failure = (
                        f"Publish job {job_id} was accepted, but its status "
                        "could not be read. Check it before retrying: "
                        f"geolens status --job {job_id}"
                    )
                else:  # "timeout"
                    publish_failure = (
                        f"Publish job {job_id} was still {effective_status} "
                        f"after {int(_publish._DEFAULT_POLL_TIMEOUT_SECONDS)}s "
                        f"and has not finished. Check it with: geolens status --job {job_id}"
                    )
            else:
                wait_outcome_known = True
                publish_status = late_status or outcome.status

        # Stage 5: apply --tags / --collection now that the dataset id exists.
        # Failures are partial (the dataset was created), so report honestly and
        # exit non-zero below.
        #
        # If dataset_id is still None, wait was True (--no-wait with
        # tags/collection exits EXIT_USAGE above) and publish_failure or
        # publish_message already explains why. The API call is skipped, but
        # publish_extras_skipped still records one entry per requested extra when
        # fanned_out is the reason, so the omission counts as an extras failure
        # instead of exiting 0.
        extras_failures: list[str] = []
        if (tags or collection) and dataset_id is not None:
            progress.add_task("Applying tags/collection...", total=None)
            extras_failures = _publish.apply_publish_extras(
                sdk.client, dataset_id, tags, collection
            )
        elif publish_extras_skipped:
            extras_failures = publish_extras_skipped

    dataset_url = _publish.construct_dataset_url(
        instance,
        dataset_id=dataset_id,
    )

    visibility = (
        _publish.dataset_visibility(sdk.client, dataset_id) if dataset_id else None
    )

    commit_status = getattr(commit, "status", None)
    payload = {
        "dataset_url": dataset_url,
        "job_id": str(job_id),
        "dataset_id": str(dataset_id) if dataset_id else None,
        "visibility": visibility,
        "status": publish_status if wait_outcome_known else commit_status,
        "stopped_because": publish_stopped_because,
    }
    if publish_failure:
        payload["error_message"] = publish_failure
    if tags or collection:
        payload["extras_failures"] = extras_failures
    table_warning = _publish.plain_table_warning(file, preview)
    if table_warning and publish_stopped_because != "terminal":
        payload["warnings"] = [table_warning]
        state.output.warn(table_warning)

    if state.json_mode:
        state.output.json(payload)
        if publish_failure and (
            commit_unknown.exit_code != EXIT_NETWORK
            if commit_unknown is not None
            else publish_undecodable
        ):
            state.output.error(publish_failure)
    else:
        if publish_failure:
            state.output.error(publish_failure)
        elif publish_message:
            state.output.success(publish_message)
        elif dataset_url is None:
            state.output.success(_publish.queued_text("Import", job_id))
        else:
            state.output.success(f"Published: {dataset_url}")
            if visibility:
                state.output.info(_publish.visibility_text(visibility))
        for failure in extras_failures:
            state.output.warn(f"Dataset created, but: {failure}")
    if publish_failure or extras_failures:
        raise typer.Exit(publish_exit_code if publish_failure else EXIT_GENERIC)


_PROMPT_FOR_TOKEN = "\0prompt"


class _BareTokenCommand(typer.core.TyperCommand):
    """Turn a bare ``--token`` into a request for the hidden prompt.

    typer 0.29 dropped click's optional option values, so a bare ``--token``
    would otherwise take the next argument as its value or fail for lack of
    one. Bare follows click's rule: last on the line, or followed by another
    option. Another option's value and anything after ``--`` are left alone.
    """

    def parse_args(self, ctx, args):  # type: ignore[no-untyped-def]
        takes_value = {
            name
            for param in self.params
            if param.param_type_name == "option"
            and not param.is_flag
            and not getattr(param, "count", False)
            for name in param.opts
        }
        rewritten: list[str] = []
        i = 0
        while i < len(args):
            arg = args[i]
            follower = args[i + 1] if i + 1 < len(args) else None
            if arg == "--":
                rewritten.extend(args[i:])
                break
            if arg == "--token" and (
                follower is None or (follower.startswith("-") and len(follower) > 1)
            ):
                rewritten.append(f"--token={_PROMPT_FOR_TOKEN}")
            elif arg in takes_value and follower is not None:
                rewritten += [arg, follower]
                i += 1
            else:
                rewritten.append(arg)
            i += 1
        return super().parse_args(ctx, rewritten)


@app.command(cls=_BareTokenCommand)
def refresh(
    ctx: typer.Context,
    dataset_id: Annotated[str, typer.Argument(help="Dataset UUID")],
    token: Annotated[
        Optional[str],
        typer.Option(
            "--token",
            hide_input=True,
            help=(
                "Transient protected-service token. Pass --token with no value "
                "for a hidden prompt; an explicit value may be visible in shell history."
            ),
        ),
    ] = None,
    auth_file: Annotated[
        Optional[Path],
        typer.Option(
            "--auth-file",
            help=(
                "JSON file containing a bearer, basic, or named-header "
                "service credential. Mutually exclusive with --token."
            ),
        ),
    ] = None,
    accept_blocked_run: Annotated[
        Optional[str],
        typer.Option(
            "--accept-blocked-run",
            help="UUID of a blocked run to approve its matching source and changes for this refresh.",
        ),
    ] = None,
    wait: Annotated[
        bool,
        typer.Option("--wait/--no-wait", help="Wait for the refresh run to finish"),
    ] = False,
    timeout: Annotated[
        Optional[float],
        typer.Option(
            "--timeout",
            help=(
                "Seconds to wait before giving up (only with --wait; default: "
                "until the job finishes)"
            ),
        ),
    ] = None,
) -> None:
    """Re-pull a dataset from its server-stored source binding.

    Queue time has no upper bound, so ``--wait`` follows the run to a terminal
    state by default. Pass ``--timeout`` when automation needs a finite bound.
    """
    state: AppState = ctx.obj
    if token == _PROMPT_FOR_TOKEN:
        token = typer.prompt("Service token", hide_input=True)
    try:
        from uuid import UUID

        dataset_uuid = UUID(dataset_id)
    except ValueError as exc:
        raise typer.BadParameter(
            "Dataset id must be a UUID", param_hint="dataset_id"
        ) from exc
    if timeout is not None and (timeout <= 0 or not math.isfinite(timeout)):
        state.output.error("--timeout must be a finite number greater than 0")
        raise typer.Exit(EXIT_USAGE)
    if not wait and timeout is not None:
        state.output.error("--timeout requires --wait")
        raise typer.Exit(EXIT_USAGE)
    if token == "":
        state.output.error("Service token must not be empty")
        raise typer.Exit(EXIT_USAGE)
    if token is not None and auth_file is not None:
        state.output.error("--token and --auth-file cannot be used together")
        raise typer.Exit(EXIT_USAGE)

    try:
        auth = _refresh.load_refresh_auth(auth_file) if auth_file is not None else None
        accepted_run_uuid = UUID(accept_blocked_run) if accept_blocked_run else None
    except ValueError as exc:
        state.output.error(str(exc))
        raise typer.Exit(EXIT_USAGE)

    if wait:
        _require_wait_sdk(state)
    sdk = state.sdk()
    active_client = sdk.client

    def replace_client(replacement):
        nonlocal active_client
        active_client = replacement

    try:
        accepted = _refresh.start_refresh(
            active_client,
            dataset_uuid,
            token,
            auth=auth,
            accept_blocked_run_id=accepted_run_uuid,
            instance=state.active_instance(),
            credential_kind=sdk.credential_kind,
            credential_provenance=sdk.credential_provenance,
            on_reauthenticated=replace_client,
        )
    except _refresh.RefreshRequestError as exc:
        state.output.error(exc.message)
        raise typer.Exit(exc.exit_code)
    except WorkOutcomeUnknown as exc:
        message = (
            f"{exc.describe('The refresh reply')} Check whether the refresh of "
            f"dataset {dataset_uuid} started before retrying."
        )
        payload = {
            "run_id": None,
            "job_id": None,
            "dataset_id": str(dataset_uuid),
            "origin_kind": None,
            "trigger": None,
            "status": "unreadable",
            "error_message": message,
            "stopped_because": exc.stopped_because,
        }
        _fail_unknown_start(state, payload, exc)

    poll = None
    if wait:
        try:
            poll = _refresh.wait_for_refresh_run(
                active_client,
                dataset_uuid,
                accepted.run_id,
                instance=state.active_instance(),
                credential_kind=sdk.credential_kind,
                credential_provenance=sdk.credential_provenance,
                token=token,
                timeout=timeout,
                on_reauthenticated=replace_client,
            )
        except _refresh.RefreshRequestError as exc:
            state.output.error(exc.message)
            raise typer.Exit(exc.exit_code)

    payload = _refresh.refresh_payload(accepted, poll)
    if poll is not None and poll.succeeded:
        _add_retention_paused(active_client, payload)
    if poll is not None and poll.status == "unreadable":
        payload["error_message"] = (
            f"Refresh history could not be read for dataset {payload['dataset_id']} "
            f"(job {payload['job_id']}, run {payload['run_id']}). "
            f"{_check_accepted_work(poll)}"
        )
    if state.json_mode:
        state.output.json(payload)
        if poll is not None and poll.status == "unreadable" and not poll.error_printed:
            state.output.error(payload["error_message"])
    elif poll is None:
        state.output.success(
            f"Refresh queued for dataset {payload['dataset_id']} "
            f"(job {payload['job_id']}, run {payload['run_id']}; "
            f"origin={payload['origin_kind']}, trigger={payload['trigger']}, "
            f"status={payload['status']})"
        )
        state.output.info(str(payload["message"]))
    elif poll.succeeded:
        state.output.success(
            f"Refresh complete for dataset {payload['dataset_id']} "
            f"(job {payload['job_id']}, run {payload['run_id']})"
        )
        _warn_retention_paused(state, payload)
    elif poll.status == "unreadable":
        state.output.error(payload["error_message"])
    elif poll.status == "blocked":
        state.output.error("Refresh is blocked for review; nothing was published.")
        for line in _refresh.blocked_guidance(dataset_uuid, poll):
            state.output.info(line)
    else:
        message = poll.error_message or f"Refresh job ended with status {poll.status}."
        state.output.error(message)

    if poll is not None and not poll.succeeded:
        if poll.status == "blocked":
            raise typer.Exit(EXIT_BLOCKED)
        raise typer.Exit(poll.exit_code or EXIT_GENERIC)


def _fail_unknown_start(
    state: AppState, payload: Mapping[str, Any], exc: WorkOutcomeUnknown
) -> NoReturn:
    """Report a start whose outcome is unknown, and exit.

    With ``--json`` the error goes to stderr as well as the report to stdout.
    ``call_sdk`` has already printed one there when no reply arrived.
    """
    if state.json_mode:
        state.output.json(payload)
    if not state.json_mode or exc.exit_code != EXIT_NETWORK:
        state.output.error(payload["error_message"])
    raise typer.Exit(exc.exit_code)


def _add_retention_paused(client: Any, payload: dict[str, Any]) -> None:
    """Report the row retention rule a finished replacement paused, if any."""
    paused = _refresh.read_retention_paused(client, payload["job_id"])
    if paused is not None:
        payload["retention_paused"] = paused


def _warn_retention_paused(state: AppState, payload: Mapping[str, Any]) -> None:
    if "retention_paused" in payload:
        state.output.warn(_refresh.retention_paused_text(payload["retention_paused"]))


def _check_accepted_work(poll: _refresh.RefreshPollResult) -> str:
    """What to do about accepted work whose outcome a wait could not read."""
    if poll.exit_code == EXIT_AUTH:
        return "Run `geolens login`, then check its status before retrying."
    return "Check its status before retrying."


@app.command()
def replace(
    ctx: typer.Context,
    dataset_id: Annotated[str, typer.Argument(help="Dataset UUID")],
    file: Annotated[
        Path,
        typer.Argument(
            help="Replacement spatial file",
            exists=True,
            dir_okay=False,
            readable=True,
        ),
    ],
    layer: Annotated[
        Optional[str],
        typer.Option(
            "--layer",
            help=(
                "Layer to commit. Required for a file with several layers, "
                "unless it has the layer that the dataset's data came from."
            ),
        ),
    ] = None,
    srid: Annotated[
        Optional[int],
        typer.Option("--srid", help="Override the detected SRID"),
    ] = None,
    wait: Annotated[
        bool,
        typer.Option("--wait/--no-wait", help="Wait for the replace job to finish"),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes", "-y", help="Skip the confirmation prompt (required with --json)"
        ),
    ] = False,
) -> None:
    """Replace this dataset's data from a file.

    Runs the same upload, preview, commit flow ``publish`` uses, pointed at
    the dataset's reupload endpoints instead of the ingest ones. Prints the
    preview (layer, feature count, detected SRID) before committing and
    prompts for confirmation unless ``--yes`` is passed. ``--json`` is a
    scripting mode and never prompts, so it requires ``--yes``.

    A dataset whose data comes from a server-stored source binding rather
    than a file cannot be replaced this way; use ``geolens refresh``
    instead. A file with several layers replaces the data from the layer it came
    from; without that layer, or with none recorded, it requires ``--layer``.
    """
    from uuid import UUID

    state: AppState = ctx.obj
    try:
        dataset_uuid = UUID(dataset_id)
    except ValueError as exc:
        raise typer.BadParameter(
            "Dataset id must be a UUID", param_hint="dataset_id"
        ) from exc

    # --json is a non-interactive mode, and Click's confirm() writes part of the
    # exchange to stdout regardless of err=True, corrupting the JSON payload.
    # Refuse before any network call rather than prompt.
    if state.json_mode and not yes:
        state.output.error("--json requires --yes to confirm a replace.")
        raise typer.Exit(EXIT_USAGE)

    if wait:
        _require_wait_sdk(state)
    sdk = state.sdk()

    from geolens.api.datasets_reupload import (
        reupload_commit_datasets_dataset_id_reupload_job_id_commit_post as _rcommit,
        reupload_preview_datasets_dataset_id_reupload_job_id_preview_post as _rpreview,
    )

    commit = None
    commit_unknown: Optional[WorkOutcomeUnknown] = None
    try:
        # Stage 0: fetch the dataset so origin and record_type gate the flow before
        # any upload request reaches the server.
        dataset_resp = _replace.fetch_dataset(sdk.client, dataset_uuid)
        dataset = _replace.unwrap_or_raise(
            dataset_resp, expected=_replace.GET_DATASET_OK_STATUS
        )

        # Captured at the same read the refusal below is decided from, and sent
        # with the commit. The gate is a client-side precheck; everything after it
        # (upload, preview, confirm) is a window the server has to referee.
        expected_origin_kind = _replace.captured_origin_kind(dataset)

        refusal = _replace.origin_refusal_message(getattr(dataset, "origin", None))
        if refusal is not None:
            state.output.error(refusal)
            raise typer.Exit(EXIT_GENERIC)

        is_raster = _replace.is_raster_dataset(dataset)
        if is_raster and layer is not None:
            state.output.error("--layer does not apply to raster datasets.")
            raise typer.Exit(EXIT_USAGE)

        # Built before the upload so an SDK too old for --srid refuses early.
        preview_body = None if is_raster else _replace.build_preview_request(layer, srid)

        # Stage 1: upload. call_sdk maps a network failure to EXIT_NETWORK instead of
        # a raw traceback.
        upload_resp = call_sdk(
            _replace.upload_file, client=sdk.client, dataset_id=dataset_uuid, path=file
        )
        upload = _replace.unwrap_or_raise(upload_resp, expected=_replace.UPLOAD_OK_STATUS)
        job_id = upload.job_id

        if is_raster:
            # Raster datasets have no schema to preview (router_reupload.py);
            # the supported flow is upload then commit with nothing between.
            state.output.info("Raster dataset: committing without preview.")
            summary: dict[str, Any] = {
                "layer_name": None,
                "feature_count": None,
                "srid": None,
                "geometry_type": None,
            }
        else:
            # Stage 2: preview. Same OGRINFO_TIMEOUT_SECONDS = 300s story as publish's
            # preview; this request carries no file body either.
            with long_request_timeout(sdk.client):
                preview_resp = call_sdk(
                    _rpreview.sync_detailed,
                    dataset_id=dataset_uuid,
                    job_id=job_id,
                    client=sdk.client,
                    body=preview_body,
                )
            preview = _replace.unwrap_or_raise(
                preview_resp, expected=_replace.PREVIEW_OK_STATUS
            )

            layers = _replace.layer_summaries(preview)
            if layers and layer is None:
                layer = _replace.replacement_layer(preview, layers)
                if layer is None:
                    state.output.error(_replace.layer_refusal(preview, layers))
                    raise typer.Exit(EXIT_USAGE)

            summary = _replace.preview_summary(preview)
            state.output.info(
                f"Layer '{summary['layer_name']}': {summary['feature_count']} "
                f"features, SRID {summary['srid'] if summary['srid'] is not None else 'unknown'}"
            )
            # The prompt can acknowledge these reasons, so --quiet must not hide them.
            if not state.json_mode and (summary["review_reasons"] or not state.quiet):
                for line in _replace.review_lines(summary):
                    state.output.console_stdout.print(line, soft_wrap=True, markup=False)

        # --yes only skips the prompt. The fingerprint acknowledges the
        # preview's review reasons, so only a person reading them sends it.
        review_fingerprint = None
        if not yes:
            if not typer.confirm(
                _output.escape_controls(
                    f"Replace dataset {dataset_uuid}'s data with {file}?"
                ),
                err=True,
            ):
                state.output.error("Replace cancelled; no changes were made.")
                raise typer.Exit(EXIT_GENERIC)
            if not is_raster:
                review_fingerprint = _replace.preview_review_fingerprint(preview)

        # Stage 3: Commit.
        commit_resp = submit_work(
            _rcommit.sync_detailed,
            accepted_status=_replace.COMMIT_OK_STATUS,
            dataset_id=dataset_uuid,
            job_id=job_id,
            client=sdk.client,
            body=_replace.build_commit_request(
                layer_name=layer,
                srid_override=srid,
                expected_origin_kind=expected_origin_kind,
                review_fingerprint=review_fingerprint,
            ),
        )
        commit = _replace.unwrap_or_raise(
            commit_resp, expected=_replace.COMMIT_OK_STATUS
        )
    except WorkOutcomeUnknown as exc:
        commit_unknown = exc
    except _replace.ReplaceRequestError as exc:
        state.output.error(exc.message)
        raise typer.Exit(exc.exit_code)

    payload: dict[str, Any] = {
        "job_id": str(job_id),
        "dataset_id": str(dataset_uuid),
        "preview": summary,
        "status": getattr(commit, "status", None),
    }

    if commit_unknown is not None:
        verb = "was" if commit_unknown.accepted else "may have been"
        message = (
            f"{commit_unknown.describe('The replace reply')} Job {job_id} for "
            f"dataset {dataset_uuid} {verb} accepted; check its status before "
            "retrying."
        )
        payload["status"] = "unreadable"
        payload["stopped_because"] = commit_unknown.stopped_because
        payload["error_message"] = message
        _fail_unknown_start(state, payload, commit_unknown)

    if not wait:
        if state.json_mode:
            state.output.json(payload)
        else:
            state.output.success(f"Replace queued for dataset {dataset_uuid} (job {job_id})")
        return

    active_client = sdk.client

    def use_client(replacement: Any) -> None:
        nonlocal active_client
        active_client = replacement

    try:
        poll = _refresh.wait_for_refresh_run(
            sdk.client,
            dataset_uuid,
            None,
            ingest_job_id=job_id,
            instance=state.active_instance(),
            credential_kind=sdk.credential_kind,
            credential_provenance=sdk.credential_provenance,
            on_reauthenticated=use_client,
        )
    except _refresh.RefreshRequestError as exc:
        state.output.error(exc.message)
        raise typer.Exit(exc.exit_code)
    payload["status"] = poll.status
    if poll.run_id is not None:
        payload["run_id"] = poll.run_id
    if poll.error_message:
        payload["error_message"] = poll.error_message
    if poll.status == "unreadable":
        run = f", run {poll.run_id}" if poll.run_id is not None else ""
        payload["stopped_because"] = poll.stopped_because
        payload["error_message"] = (
            f"Replace run history could not be read for dataset {dataset_uuid} "
            f"(job {job_id}{run}). {_check_accepted_work(poll)}"
        )
    blocked = poll.status == "blocked"
    if blocked:
        payload["review_reasons"] = _refresh.blocked_review_reasons(poll)

    if poll.succeeded:
        _add_retention_paused(active_client, payload)
    if state.json_mode:
        state.output.json(payload)
        if poll.status == "unreadable" and not poll.error_printed:
            state.output.error(payload["error_message"])
    elif poll.succeeded:
        state.output.success(
            f"Replace complete for dataset {dataset_uuid} (job {job_id})"
        )
        _warn_retention_paused(state, payload)
    elif poll.status == "unreadable":
        state.output.error(payload["error_message"])
    elif blocked:
        state.output.error("Replace is blocked for review; nothing was published.")
        for line in _refresh.blocked_guidance(dataset_uuid, poll):
            state.output.info(line)
    else:
        state.output.error(
            poll.error_message or f"Replace job ended with status {poll.status}."
        )

    if not poll.succeeded:
        if blocked:
            raise typer.Exit(EXIT_BLOCKED)
        raise typer.Exit(poll.exit_code or EXIT_GENERIC)


@export_app.command("stac")
def export_stac(
    ctx: typer.Context,
    dataset_id: Annotated[str, typer.Argument(help="Dataset id")],
    output: Annotated[
        Optional[Path],
        typer.Option(
            "-o",
            "--output",
            help="Write STAC JSON to FILE (default: stdout)",
        ),
    ] = None,
    compact: Annotated[
        bool,
        typer.Option(
            "--compact", help="Single-line JSON for piping to jq / curl --data"
        ),
    ] = False,
) -> None:
    """Export STAC API 1.0 metadata for a raster dataset.

    Pre-flight: GET /datasets/{id} — non-raster record_types are
    rejected with EXIT_USAGE (2) and a clear message before we ever touch
    /stac/items/{id}, so users see "STAC export is supported for raster
    datasets only" instead of a confusing 404 / 422.

    Output:
      * Default — pretty-printed JSON (indent=2, sorted keys, trailing
        newline) emitted to stdout.
      * ``-o FILE`` — atomic write (tempfile + os.replace) with the mode the
        umask gives a new file, never looser than a file it replaces.
      * ``--compact`` — single-line JSON suitable for piping into ``jq``
        or ``curl --data @-``.

    No client-side STAC validation — the backend already produces
    conformant STAC API 1.0.
    """
    state: AppState = ctx.obj
    sdk = state.sdk()

    # Pre-flight: verify the dataset is a raster.
    record_type = _export_stac.fetch_record_type(sdk.client, dataset_id)
    if record_type == "not_found":
        state.output.error(f"Dataset not found: {dataset_id}")
        raise typer.Exit(EXIT_GENERIC)
    if not _export_stac.is_raster(record_type):
        state.output.error(_export_stac.vector_rejection_message(record_type))
        raise typer.Exit(EXIT_USAGE)

    # Fetch the STAC item (caller pre-checked record_type).
    stac_item = _export_stac.fetch_stac_item(sdk.client, dataset_id)

    # Render & emit.
    if output is not None:
        _export_stac.write_stac_to_file(stac_item, output, compact=compact)
        state.output.success(f"Wrote STAC item to {output}")
    else:
        # Direct stdout — use typer.echo to bypass rich's line-wrapping on
        # long lines and to honor --compact's "no trailing newline" contract.
        typer.echo(
            _export_stac.render_stac_json(stac_item, compact=compact),
            nl=False,
        )


@analysis_app.command("preview")
def analysis_preview(
    ctx: typer.Context,
    dataset_id: Annotated[str, typer.Argument(help="Source dataset id")],
    operation: Annotated[
        str,
        typer.Option(
            "--operation",
            help=(
                "buffer, centroid, clip, spatial_join, measure, "
                "select_by_location or intersect (the server rejects anything "
                "else; dissolve is materialize-only)"
            ),
        ),
    ],
    distance: Annotated[
        Optional[float],
        typer.Option("--distance", help="Buffer distance in METRES (buffer only)"),
    ] = None,
    mask_dataset: Annotated[
        Optional[str],
        typer.Option(
            "--mask-dataset",
            help=(
                "Polygon dataset id supplying the second layer (clip and "
                "select_by_location; required for intersect)"
            ),
        ),
    ] = None,
    join_dataset_id: Annotated[
        Optional[str],
        typer.Option(
            "--join-dataset-id",
            help="Dataset id to join against (spatial_join only; required for it)",
        ),
    ] = None,
    join_fields: Annotated[
        Optional[str],
        typer.Option(
            "--join-fields",
            help=(
                "Comma-separated columns to copy from the matched join "
                "feature, prefixed 'join_' in the output (spatial_join only)"
            ),
        ),
    ] = None,
    compact: Annotated[
        bool,
        typer.Option("--compact", help="Single-line JSON for piping to jq"),
    ] = False,
) -> None:
    """Run an analysis operation and print the resulting GeoJSON.

    Nothing is created: the preview is computed and returned, capped at the
    server's preview limit. The cap is announced on stderr so stdout stays a
    valid GeoJSON document you can redirect straight into a file.
    """
    state: AppState = ctx.obj
    # Without this, state.sdk() raises BadParameter and the
    # missing instance exits 2 (usage) while the sibling materialize command
    # exits 3 (auth) for the identical condition.
    if not state.active_instance():
        state.output.error("No instance configured. Run `geolens login <url>` first.")
        raise typer.Exit(EXIT_AUTH)
    sdk = state.sdk()

    try:
        request = _analysis.build_preview_request(
            operation,
            distance_meters=distance,
            mask_dataset_id=mask_dataset,
            join_dataset_id=join_dataset_id,
            join_fields=join_fields,
        )
    except ValueError as exc:
        state.output.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from exc

    response = _analysis.run_preview(sdk.client, dataset_id, request)

    warning = _analysis.truncation_warning(response)
    if warning:
        state.output.warn(warning)

    typer.echo(
        _analysis.render_geojson(_analysis.preview_geojson(response), compact=compact),
        nl=False,
    )


@analysis_app.command("materialize")
def analysis_materialize(
    ctx: typer.Context,
    dataset_id: Annotated[str, typer.Argument(help="Source dataset id")],
    operation: Annotated[
        str,
        typer.Option(
            "--operation",
            help=(
                "buffer, centroid, clip, dissolve, spatial_join, measure, "
                "select_by_location or intersect (the server rejects anything "
                "else)"
            ),
        ),
    ],
    title: Annotated[
        str, typer.Option("--title", help="Title for the dataset that will be created")
    ],
    distance: Annotated[
        Optional[float],
        typer.Option("--distance", help="Buffer distance in METRES (buffer only)"),
    ] = None,
    mask_dataset: Annotated[
        Optional[str],
        typer.Option(
            "--mask-dataset",
            help=(
                "Polygon dataset id supplying the second layer (clip and "
                "select_by_location; required for intersect)"
            ),
        ),
    ] = None,
    by_field: Annotated[
        Optional[str],
        typer.Option("--by-field", help="Group-by column (dissolve only)"),
    ] = None,
    join_dataset_id: Annotated[
        Optional[str],
        typer.Option(
            "--join-dataset-id",
            help="Dataset id to join against (spatial_join only; required for it)",
        ),
    ] = None,
    join_fields: Annotated[
        Optional[str],
        typer.Option(
            "--join-fields",
            help=(
                "Comma-separated columns to copy from the matched join "
                "feature, prefixed 'join_' in the output (spatial_join only)"
            ),
        ),
    ] = None,
    wait: Annotated[
        bool,
        typer.Option("--wait/--no-wait", help="Poll the job until the dataset exists"),
    ] = True,
    timeout: Annotated[
        Optional[float],
        typer.Option(
            "--timeout",
            help=(
                "Seconds to wait before giving up (default: until the job "
                "finishes, however long it queues)"
            ),
        ),
    ] = None,
) -> None:
    """Run an analysis operation over the whole dataset and save the result.

    The work is queued, and analysis is queued BELOW uploads on purpose, so a
    healthy job can wait behind a busy instance's backlog with no upper bound.
    ``--wait`` (the default) therefore waits for the job to finish rather than
    for a fixed number of seconds; pass ``--timeout`` to bound it, or Ctrl+C.
    """
    state: AppState = ctx.obj
    instance = state.active_instance()
    if not instance:
        state.output.error("No instance configured. Run `geolens login <url>` first.")
        raise typer.Exit(EXIT_AUTH)
    # `timeout or POLL_FOREVER` would read an explicit 0 as "no bound", the
    # opposite of what it asks for, so a zero or negative wait is a usage error
    # (--no-wait is the way to not wait). `inf` and overflowing literals like
    # 1e309 parse as a real float, so a requested bound would silently become
    # none.
    if timeout is not None and (timeout <= 0 or not math.isfinite(timeout)):
        state.output.error(
            "--timeout must be a finite number greater than 0; "
            "use --no-wait to skip waiting."
        )
        raise typer.Exit(EXIT_USAGE)
    sdk = state.sdk()

    try:
        request = _analysis.build_materialize_request(
            operation,
            title,
            distance_meters=distance,
            mask_dataset_id=mask_dataset,
            by_field=by_field,
            join_dataset_id=join_dataset_id,
            join_fields=join_fields,
        )
    except ValueError as exc:
        state.output.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from exc

    try:
        response = _analysis.run_materialize(sdk.client, dataset_id, request)
    except WorkOutcomeUnknown as exc:
        message = (
            f"{exc.describe('The analysis materialize reply')} Check whether the "
            f"job for dataset {dataset_id} started before retrying."
        )
        payload = {
            "job_id": None,
            "dataset_id": None,
            "url": None,
            "status": "unreadable",
            "stopped_because": exc.stopped_because,
            "source_dataset_id": dataset_id,
            "error_message": message,
        }
        _fail_unknown_start(state, payload, exc)
    job_id = str(getattr(response, "job_id", "") or "")

    if not wait:
        # Nothing was polled, so there is no dataset to name yet — report the
        # job id rather than a URL for a dataset that may not exist.
        if state.output.json_mode:
            state.output.json({"job_id": job_id, "dataset_id": None, "url": None})
        else:
            state.output.success(f"Analysis job queued: {job_id}")
        return

    # The deadline below is only checked between polls, so a request that stalls
    # after connecting would outlive the caller's bound. The SDK builds its httpx
    # client with no timeout, so give the polling client the same bound. A float
    # rather than an httpx.Timeout keeps httpx imports in _sdk_helpers.py; httpx
    # accepts either.
    poll_client = sdk.client if timeout is None else sdk.client.with_timeout(timeout)
    outcome = _publish.follow_accepted_job(
        poll_client,
        job_id,
        timeout=_analysis.POLL_FOREVER if timeout is None else timeout,
    )
    resolved = outcome.dataset_id
    materialize_status: Optional[str] = None
    materialize_stopped_because: Optional[str] = None
    materialize_failure: Optional[str] = None
    materialize_message: Optional[str] = None
    materialize_exit_code = EXIT_GENERIC
    materialize_undecodable = False
    late_status: Optional[str] = None
    snapshot_token_expired = False
    if resolved is None:
        if outcome.stopped_because in ("timeout", "poll_failed"):
            # resolve_dataset_id reports why it stopped; see publish()'s equivalent
            # comment. The extra read is skipped for "terminal" and "token_expired".
            #
            # Bind a short timeout for this one-shot read rather than reusing
            # poll_client, which may be unbounded (default --wait) or bound to a long
            # --timeout. If it also times out, treat the read as unreadable.
            #
            # As in publish(), bind sdk.client's transport directly via
            # get_httpx_client() and restore it, not client.with_timeout(), which
            # mutates the transport in place. sdk.client, not poll_client, so this
            # cannot alias a transport the explicit-timeout path already built.
            snapshot_transport = sdk.client.get_httpx_client()
            original_timeout = snapshot_transport.timeout
            snapshot_transport.timeout = _publish._SNAPSHOT_REQUEST_TIMEOUT_SECONDS
            try:
                late_status, late_dataset_id = _analysis.job_snapshot(
                    sdk.client, job_id
                )
            except typer.Exit as exc:
                if exc.exit_code == EXIT_AUTH:
                    snapshot_token_expired = True
                    late_status, late_dataset_id = None, None
                elif exc.exit_code == EXIT_NETWORK:
                    late_status, late_dataset_id = None, None
                else:
                    raise
            finally:
                snapshot_transport.timeout = original_timeout
            if late_dataset_id:
                # The job finished between the poll's last look and this one;
                # reporting a completed job as unfinished would be the worst
                # answer.
                resolved = late_dataset_id
        if resolved is None:
            # By the follow-up read the job may have reached a definitive terminal
            # status (failed, cancelled, fanned out), which wins over the stale
            # timeout/poll_failed wording; only a pending/running or unreadable
            # snapshot keeps the original wording.
            if late_status in _publish._TERMINAL_NO_DATASET_STATUSES:
                effective_status = late_status
                reason = "terminal"
            elif snapshot_token_expired:
                effective_status = outcome.status
                reason = "token_expired"
            else:
                effective_status = outcome.status
                reason = outcome.stopped_because
            materialize_status = _publish.reported_status(effective_status, reason)
            materialize_stopped_because = reason
            if reason == "terminal" and effective_status == "failed":
                materialize_failure = _publish.job_failed_text(
                    "Analysis", job_id, outcome.error_message
                )
            elif reason == "terminal" and effective_status == "cancelled":
                # Reachable because resolve_dataset_id treats cancelled as
                # terminal; say so instead of the "still {status}" wording,
                # which implies it might finish.
                materialize_failure = (
                    f"Analysis job {job_id} was cancelled. "
                    f"Check it with: geolens status --job {job_id}"
                )
            elif reason == "terminal" and effective_status == "fanned_out":
                # A fanned-out job is a success whose children each carry their
                # own dataset (see publish()). materialize jobs are never fanned
                # out today, so this is defensive.
                materialize_message = (
                    f"Analysis job {job_id} fanned out into one import per "
                    f"layer; check `geolens status --job {job_id}` or the datasets list "
                    f"for the resulting datasets."
                )
            elif reason == "terminal":
                materialize_failure = (
                    f"Analysis job {job_id} reached status "
                    f"{effective_status!r}, which will not produce a "
                    f"dataset. Check it with: geolens status --job {job_id}"
                )
            elif reason == "token_expired":
                materialize_exit_code = EXIT_AUTH
                materialize_failure = (
                    f"Authentication failed while reading job {job_id}'s "
                    f"status. Run `geolens login` first."
                )
            elif reason == "poll_failed":
                # Don't collapse every non-200 into the generic exit code, which would
                # hide a 5xx outage from scripts; use the status matrix unwrap() uses.
                materialize_exit_code = outcome.poll_failed_exit_code
                materialize_undecodable = (
                    outcome.unreadable and outcome.http_status is None
                )
                materialize_failure = (
                    f"Analysis job {job_id} was accepted, but its status could "
                    f"not be read ({outcome.detail}). Check it before retrying: "
                    f"geolens status --job {job_id}"
                )
            elif reason == "network_error":
                materialize_exit_code = EXIT_NETWORK
                materialize_failure = (
                    f"Analysis job {job_id} was accepted, but its status could "
                    f"not be read. Check it before retrying: geolens status --job {job_id}"
                )
            else:
                # Only reachable with an explicit --timeout: the default
                # waits for a terminal state. Unfinished is not failed, and
                # the wording says so.
                materialize_failure = (
                    f"Analysis job {job_id} was still {effective_status} "
                    f"after {int(timeout or 0)}s and has not finished. "
                    f"Check it with: geolens status --job {job_id}"
                )

    if resolved is not None:
        materialize_status = late_status or outcome.status
    url = _publish.construct_dataset_url(instance, dataset_id=resolved)
    payload = {
        "job_id": job_id,
        "dataset_id": resolved,
        "url": url,
        "status": materialize_status,
        "stopped_because": materialize_stopped_because,
        "error_message": materialize_failure,
    }
    if state.output.json_mode:
        state.output.json(payload)
        if materialize_failure and materialize_undecodable:
            state.output.error(materialize_failure)
    else:
        if materialize_failure:
            state.output.error(materialize_failure)
        elif materialize_message:
            state.output.success(materialize_message)
        elif url is None:
            state.output.success(_publish.queued_text("Analysis", job_id))
        else:
            state.output.success(url)
    if materialize_failure:
        raise typer.Exit(materialize_exit_code)


ClientIdOpt = Annotated[
    Optional[str],
    typer.Option(
        "--client-id",
        envvar="GEOLENS_ARCGIS_CLIENT_ID",
        show_envvar=True,
        help="Sign in through the browser with OAuth, which also works for "
        "accounts that use SAML or OpenID Connect. The client ID of an OAuth 2.0 "
        "credentials item registered in your organization. Register "
        "http://127.0.0.1 (not localhost) as a redirect URL, which matches "
        "any port, or the exact http://127.0.0.1:<port>/callback with "
        "--redirect-port. The sign-in is saved in the OS keyring for the "
        "next run",
    ),
]
RedirectPortOpt = Annotated[
    Optional[int],
    typer.Option(
        "--redirect-port",
        min=1,
        max=65535,
        help="With --client-id, receive the browser sign-in on this port "
        "of 127.0.0.1 instead of a free one",
    ),
]


@arcgis_app.command("inventory")
def arcgis_inventory(
    ctx: typer.Context,
    portal_url: Annotated[
        str,
        typer.Option(
            "--portal-url",
            help="ArcGIS Online organization URL, or https://<host>/portal for a self-hosted portal. "
            "Members with a SAML or OpenID Connect login pass their organization's URL.",
        ),
    ] = _arcgis_inventory.DEFAULT_PORTAL_URL,
    token: Annotated[
        Optional[str],
        typer.Option(
            "--token",
            envvar="ARCGIS_TOKEN",
            show_envvar=True,
            help="Existing ArcGIS token (prefer ARCGIS_TOKEN or --token-stdin)",
        ),
    ] = None,
    token_stdin: Annotated[
        bool, typer.Option("--token-stdin", help="Read the ArcGIS token from stdin")
    ] = False,
    username: Annotated[
        Optional[str],
        typer.Option(
            "--username",
            help="Built-in ArcGIS account; the password comes from ARCGIS_PASSWORD, "
            "--password-stdin or a prompt",
        ),
    ] = None,
    password_stdin: Annotated[
        bool,
        typer.Option("--password-stdin", help="Read the ArcGIS password from stdin"),
    ] = False,
    client_id: ClientIdOpt = None,
    redirect_port: RedirectPortOpt = None,
    scope: Annotated[
        _arcgis_inventory.InventoryScope,
        typer.Option(
            "--scope",
            help="user: the signed-in user's items; org: every item the user can see",
        ),
    ] = _arcgis_inventory.InventoryScope.user,
    max_items: Annotated[
        int, typer.Option("--max-items", help="Stop listing after this many items")
    ] = _arcgis_inventory.DEFAULT_MAX_ITEMS,
    concurrency: Annotated[
        int,
        typer.Option(
            "--concurrency", help="Parallel item reads (1-4)"
        ),
    ] = 1,
    output_dir: Annotated[
        Optional[Path],
        typer.Option(
            "-o",
            "--output-dir",
            help="Write arcgis-inventory.json and arcgis-inventory.md here (mode 0600)",
        ),
    ] = None,
    strict: Annotated[
        bool, typer.Option("--strict", help="Exit 1 when any item could not be read")
    ] = False,
    allow_insecure_http: Annotated[
        bool,
        typer.Option(
            "--allow-insecure-http", help="Allow an http:// portal URL (test portals)"
        ),
    ] = False,
    read_all_item_data: Annotated[
        bool,
        typer.Option(
            "--read-all-item-data",
            help="Read the data of every other item too, and record the item ids "
            "a JSON document names (one request per item)",
        ),
    ] = False,
    groups: Annotated[
        bool,
        typer.Option(
            "--groups/--no-groups",
            help="Read each item's group sharing (one request per item)",
        ),
    ] = True,
) -> None:
    """Read-only inventory of an ArcGIS organization's content.

    Lists items, classifies what GeoLens can import, flags item types Esri is
    retiring, records item metadata, folders, owners and group sharing, and
    records web map and app dependencies. Prints Markdown, or
    JSON with --json. Nothing on the portal or in GeoLens is changed, and no
    GeoLens sign-in is needed.
    """
    state: AppState = ctx.obj
    options = _arcgis_inventory.InventoryOptions(
        portal_url=portal_url,
        token=token,
        token_stdin=token_stdin,
        username=username,
        password_stdin=password_stdin,
        client_id=client_id,
        redirect_port=redirect_port,
        scope=scope.value,
        max_items=max_items,
        concurrency=concurrency,
        output_dir=output_dir,
        strict=strict,
        allow_insecure_http=allow_insecure_http,
        json_mode=state.json_mode,
        read_groups=groups,
        read_all_item_data=read_all_item_data,
    )
    code = _arcgis_inventory.run_cli(state.output, options)
    if code:
        raise typer.Exit(code)


@arcgis_app.command("plan")
def arcgis_plan(
    ctx: typer.Context,
    inventory: Annotated[
        Path,
        typer.Argument(help="arcgis-inventory.json written by `geolens arcgis inventory`"),
    ],
    output_dir: Annotated[
        Optional[Path],
        typer.Option(
            "-o",
            "--output-dir",
            help="Where to write arcgis-migration-plan.json (default: next to the inventory)",
        ),
    ] = None,
    owner_map: Annotated[
        Optional[Path],
        typer.Option(
            "--owner-map",
            help="JSON object of ArcGIS usernames to GeoLens usernames or emails",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Replace an existing plan file instead of merging into it",
        ),
    ] = False,
) -> None:
    """Turn an inventory into an editable migration plan.

    Writes arcgis-migration-plan.json (mode 0600) with a default action for
    every item, the owners, groups and basemaps to map, and the order items
    depend on. Edit the file, then migrate from it. Run it again on a newer
    inventory to merge that inventory into the plan: your edits stay, new
    items get defaults, and items gone from the portal are marked removed.
    Nothing on the portal or in GeoLens is read or changed.
    """
    state: AppState = ctx.obj
    code = _arcgis_plan.run_cli(
        state.output,
        inventory_path=inventory,
        output_dir=output_dir,
        owner_map_path=owner_map,
        force=force,
    )
    if code:
        raise typer.Exit(code)


@arcgis_app.command("migrate")
def arcgis_migrate(
    ctx: typer.Context,
    plan: Annotated[
        Path,
        typer.Argument(help="arcgis-migration-plan.json written by `geolens arcgis plan`"),
    ],
    state_file: Annotated[
        Optional[Path],
        typer.Option(
            "--state",
            help="Progress file to resume from (default: arcgis-migration-state.json next to the plan)",
        ),
    ] = None,
    only: Annotated[
        Optional[list[str]],
        typer.Option(
            "--only",
            help="Migrate only this item id, plus the unfinished items it depends on. Repeatable.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Check the plan and owners and list what would run"),
    ] = False,
    no_retry: Annotated[
        bool, typer.Option("--no-retry", help="Leave items that failed before alone")
    ] = False,
    start_fresh: Annotated[
        bool,
        typer.Option(
            "--start-fresh",
            help="Run without a state file even though GeoLens already holds "
            "datasets migrated from the plan's items: service layers you already "
            "hold are reused, and data files and web maps are imported again",
        ),
    ] = False,
    unmapped_owner: Annotated[
        Optional[str],
        typer.Option(
            "--unmapped-owner",
            help="GeoLens username or email that owns items whose mapped owner is empty or can't own them",
        ),
    ] = None,
    token: Annotated[
        Optional[str],
        typer.Option(
            "--token",
            envvar="ARCGIS_TOKEN",
            show_envvar=True,
            help="ArcGIS token for items that aren't public (prefer ARCGIS_TOKEN or --token-stdin)",
        ),
    ] = None,
    token_stdin: Annotated[
        bool, typer.Option("--token-stdin", help="Read the ArcGIS token from stdin")
    ] = False,
    username: Annotated[
        Optional[str],
        typer.Option(
            "--username",
            help="Built-in ArcGIS account; the password comes from ARCGIS_PASSWORD, "
            "--password-stdin or a prompt, and its token is renewed as it expires",
        ),
    ] = None,
    password_stdin: Annotated[
        bool,
        typer.Option("--password-stdin", help="Read the ArcGIS password from stdin"),
    ] = False,
    client_id: ClientIdOpt = None,
    redirect_port: RedirectPortOpt = None,
    allow_insecure_http: Annotated[
        bool,
        typer.Option(
            "--allow-insecure-http", help="Allow an http:// portal URL (test portals)"
        ),
    ] = False,
    trust_service_host: Annotated[
        Optional[list[str]],
        typer.Option(
            "--trust-service-host",
            help="Host of a federated ArcGIS Server that may receive the ArcGIS token "
            "(the portal's host and its ArcGIS Online hosted services always may). Repeatable.",
        ),
    ] = None,
    export_cap_mb: Annotated[
        int,
        typer.Option(
            "--export-cap-mb",
            min=1,
            help="Most megabytes saved per item in the export folder for items GeoLens can't host",
        ),
    ] = _arcgis_migrate.DEFAULT_CAP_MB,
    cutover: Annotated[
        bool,
        typer.Option(
            "--cutover",
            help="Mark this run as the migration's final one; refuses while anything "
            "the plan covers wouldn't carry over, unless that loss is accepted",
        ),
    ] = False,
    accept_unfinished_items: Annotated[
        bool,
        typer.Option(
            "--accept-unfinished-items",
            help="With --cutover, accept items that aren't done or not up to date",
        ),
    ] = False,
    accept_incomplete_inventory: Annotated[
        bool,
        typer.Option(
            "--accept-incomplete-inventory",
            help="With --cutover, accept a plan not last merged from a complete "
            "--scope org inventory read by an organization administrator",
        ),
    ] = False,
    accept_attachment_loss: Annotated[
        bool,
        typer.Option(
            "--accept-attachment-loss",
            help="With --cutover, accept that attachments of migrated layers and "
            "geodatabases stay behind",
        ),
    ] = False,
    accept_layer_property_loss: Annotated[
        bool,
        typer.Option(
            "--accept-layer-property-loss",
            help="With --cutover, accept that migrated layers' time settings, "
            "subtype names, M values, time-only types and timestamp offsets "
            "stay behind",
        ),
    ] = False,
    accept_unresolved_users: Annotated[
        bool,
        typer.Option(
            "--accept-unresolved-users",
            help="With --cutover, accept items whose plan owner isn't a GeoLens user "
            "who can take them, and ArcGIS group members who aren't GeoLens users yet",
        ),
    ] = False,
    accept_under_sharing: Annotated[
        bool,
        typer.Option(
            "--accept-under-sharing",
            help="With --cutover, accept items shared only with ArcGIS groups that "
            "may reach fewer people in GeoLens",
        ),
    ] = False,
) -> None:
    """Migrate the items of a plan into GeoLens, resuming from the state file.

    Needs a GeoLens admin session, except when the plan maps every item to
    you: an editor then migrates their own content, with nothing transferred.
    Items are imported as you, in depends_on order, then transferred to the
    owner the plan maps them to. A rerun also brings the items migrated before
    up to date. Items that aren't public need an ArcGIS token, a built-in
    account or a browser sign-in with --client-id.

    As an editor, a public item under restrict_public_visibility becomes
    internal, collections are skipped without manage_collections, and an item
    shared only with ArcGIS groups goes to the matching GeoLens groups you
    belong to, or becomes private. The report lists each.
    """
    state: AppState = ctx.obj
    accepted = {
        _arcgis_cutover.UNFINISHED: accept_unfinished_items,
        _arcgis_cutover.INVENTORY: accept_incomplete_inventory,
        _arcgis_cutover.ATTACHMENTS: accept_attachment_loss,
        _arcgis_cutover.LAYER_PROPERTIES: accept_layer_property_loss,
        _arcgis_cutover.USERS: accept_unresolved_users,
        _arcgis_cutover.SHARING: accept_under_sharing,
    }
    options = _arcgis_migrate.MigrateOptions(
        plan_path=plan,
        state_path=state_file,
        only=only or [],
        dry_run=dry_run,
        no_retry=no_retry,
        start_fresh=start_fresh,
        unmapped_owner=unmapped_owner,
        token=token,
        token_stdin=token_stdin,
        username=username,
        password_stdin=password_stdin,
        client_id=client_id,
        redirect_port=redirect_port,
        quiet=state.quiet,
        allow_insecure_http=allow_insecure_http,
        trusted_hosts=trust_service_host or [],
        export_cap_mb=export_cap_mb,
        cutover=cutover,
        accept=frozenset(name for name, given in accepted.items() if given),
    )
    code = _arcgis_migrate.run_cli(
        state.output,
        options,
        sdk_factory=state.sdk,
        instance=state.active_instance() or "",
    )
    if code:
        raise typer.Exit(code)


@arcgis_app.command("logout")
def arcgis_logout(
    ctx: typer.Context,
    portal_url: Annotated[
        str,
        typer.Option(
            "--portal-url",
            help="The portal the sign-in was saved for, as passed to inventory "
            "or in the plan's portal.url",
        ),
    ] = _arcgis_inventory.DEFAULT_PORTAL_URL,
    client_id: ClientIdOpt = None,
) -> None:
    """Forget the ArcGIS browser sign-in saved for a portal and client ID.

    Deletes the refresh token from the OS keyring and credentials.toml, so the
    next --client-id run signs in through the browser. Nothing is sent to the
    portal.
    """
    state: AppState = ctx.obj
    if not client_id:
        state.output.error("pass --client-id or set GEOLENS_ARCGIS_CLIENT_ID")
        raise typer.Exit(EXIT_USAGE)
    try:
        root = _arcgis_portal.portal_root(portal_url, True)
    except ValueError as exc:
        state.output.error(str(exc))
        raise typer.Exit(EXIT_USAGE) from None
    removed, left, unreadable = _arcgis_oauth.forget(root, client_id)
    places = {"keyring": "the OS keyring", "file": "credentials.toml"}
    if left or unreadable:
        problems = []
        if left:
            problems.append(f"still saved in {', '.join(places[b] for b in left)}")
        if unreadable:
            problems.append(
                f"{', '.join(places[b] for b in unreadable)} could not be read, "
                "so removal is not confirmed"
            )
        state.output.error(
            f"the ArcGIS sign-in for {client_id} at {root}: {'; '.join(problems)}"
        )
        raise typer.Exit(EXIT_GENERIC)
    if removed:
        where = " and ".join(places[b] for b in removed)
        state.output.success(
            f"Removed the saved ArcGIS sign-in for {client_id} at {root} from {where}"
        )
    else:
        state.output.success(f"No ArcGIS sign-in was saved for {client_id} at {root}")


@admin_users_app.command("import")
def admin_users_import(
    ctx: typer.Context,
    csv_file: Annotated[
        Optional[Path],
        typer.Argument(
            help="CSV with a header row naming username, email and role; "
            "leave it out when using --from-inventory",
            exists=True,
            dir_okay=False,
        ),
    ] = None,
    from_inventory: Annotated[
        Optional[Path],
        typer.Option(
            "--from-inventory",
            help="Take the users from an ArcGIS inventory: item owners as editors, "
            "members of groups items are shared with as viewers",
            exists=True,
            dir_okay=False,
        ),
    ] = None,
    seed_csv: Annotated[
        Optional[Path],
        typer.Option(
            "--seed-csv",
            help="With --from-inventory, write the users to this CSV to review "
            "and create nothing",
            dir_okay=False,
        ),
    ] = None,
    print_passwords: Annotated[
        bool,
        typer.Option(
            "--print-passwords",
            help="Show each new user's generated password, once, on standard output",
        ),
    ] = False,
    link_by_email: Annotated[
        bool,
        typer.Option(
            "--link-by-email",
            help="On an instance that signs in through an identity provider, create "
            "the users for their first sign-in to link to by email; needs the "
            "provider to send email_verified, and the emails reviewed, since one "
            "an admin enters counts as verified",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Say what would be created; create nothing"),
    ] = False,
) -> None:
    """Create GeoLens users in bulk, skipping the ones that already exist.

    Needs a GeoLens admin session. Generated passwords are never written
    anywhere; without --print-passwords nobody knows them, so set one for each
    user through the admin password reset. An instance that signs in through
    an identity provider creates its users at first sign-in, so nothing is
    created there unless you pass --link-by-email.
    """
    state: AppState = ctx.obj
    code = _admin_users.run_cli(
        state.output,
        _admin_users.ImportOptions(
            csv_path=csv_file,
            inventory_path=from_inventory,
            seed_path=seed_csv,
            print_passwords=print_passwords,
            link_by_email=link_by_email,
            dry_run=dry_run,
        ),
        sdk_factory=state.sdk,
        instance=state.active_instance() or "",
    )
    if code:
        raise typer.Exit(code)
