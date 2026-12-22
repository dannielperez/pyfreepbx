"""Diagnostics service for CDR, logs, and Asterisk runtime visibility."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from ipaddress import ip_address as parse_ip_address
from typing import TYPE_CHECKING, Any

from pyfreepbx.exceptions import AMIPermissionError
from pyfreepbx.logging import get_logger
from pyfreepbx.models.asterisk import AsteriskSummary
from pyfreepbx.models.cdr import CallDetailRecord, CDRListResult
from pyfreepbx.models.device import (
    DeviceState,
    EndpointRegistrationWaitResult,
    normalize_device_state,
)

log = get_logger("services.diagnostics")

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pyfreepbx.clients.ami import AMIClient
    from pyfreepbx.clients.cdr_db import CdrDbReader
    from pyfreepbx.clients.freepbx import FreePBXClient

# FreePBX 16+ exposes CDR through the api module's GraphQL schema; the REST
# /cdr resource this service originally targeted does not exist there (every
# call 404s — verified live against FreePBX 16 / api 16.0.18, 2026-07-12).
# Field set introspected from a live FreePBX 16 schema.
_CDR_GQL_QUERY = """
query FetchAllCdrs($first: Int, $after: Int, $startDate: String, $endDate: String) {
  fetchAllCdrs(first: $first, after: $after, startDate: $startDate, endDate: $endDate) {
    totalCount
    cdrs {
      uniqueid
      calldate
      timestamp
      clid
      src
      dst
      dcontext
      channel
      dstchannel
      lastapp
      duration
      billsec
      disposition
      accountcode
      did
      recordingfile
      cnum
      linkedid
      sequence
    }
  }
}
"""


class DiagnosticsService:
    """Read-path diagnostics API for CDR and Asterisk visibility.

    This service is intentionally bounded and normalization-focused:
    - all list methods enforce a hard max limit
    - responses are converted to typed models
    - missing backend capabilities degrade gracefully
    """

    # GraphQL is O(full-table) at scale, so its page is capped tight. The
    # direct-DB path is a sargable, indexed query (~ms), so it takes a much
    # larger page — otherwise an incremental CDR sync on a busy PBX never
    # catches up (it hits the cap every run and reports itself perpetually
    # ``partial``/backfill-incomplete).
    _HARD_LIMIT = 500
    _DB_HARD_LIMIT = 5000

    def __init__(
        self,
        ami: AMIClient | None = None,
        client: FreePBXClient | None = None,
        cdr_db: CdrDbReader | None = None,
    ) -> None:
        self._ami = ami
        self._client = client
        self._cdr_db = cdr_db

    def _ensure_ami_session(self) -> bool:
        """Connect + authenticate the AMI client on demand.

        Mirrors :meth:`HealthService._ensure_ami_session`: the facade hands
        this service a *configured but unconnected* :class:`AMIClient`, so
        every AMI-backed read funnels through here. Before this existed,
        ``endpoint_details``/``asterisk_summary`` called straight into the
        socket and every AMI-configured consumer raised
        ``AMIError("Not connected to AMI. Call connect() first.")`` — observed
        live 2026-08-18 as one traceback per extension in a 160-extension
        sweep until its soft time limit fired.

        Returns ``False`` when AMI is unconfigured. Raises the underlying
        ``AMIError``/``AMIAuthError``/``OSError`` when a configured session
        cannot be established — callers decide how to degrade.
        """
        if self._ami is None:
            return False
        if not self._ami.connected:
            self._ami.connect()
        if not self._ami.authenticated:
            self._ami.login(events=False)
        return True

    def cdr(
        self,
        *,
        extension: str = "",
        date_from: str = "",
        date_to: str = "",
        ended_after: str = "",
        limit: int = 100,
    ) -> CDRListResult:
        """Fetch and normalize CDR rows.

        ``ended_after`` keeps only calls that ended at or after that instant
        (see :meth:`CdrDbReader.fetch_cdr`). It is applied in SQL on the
        direct-DB path and to the fetched page on the GraphQL path.

        When a direct-DB reader is configured it is the primary path — a
        bounded, sargable query that avoids the FreePBX 16 ``fetchAllCdrs``
        full-scan/filesort at scale (see ``clients.cdr_db``). Otherwise CDR is
        read via the api module's GraphQL ``fetchAllCdrs``. The legacy REST
        ``/cdr`` resource does not exist on FreePBX 16 and is not retried.
        """
        if self._cdr_db is not None:
            return self._cdr_via_db(
                extension=extension,
                date_from=date_from,
                date_to=date_to,
                ended_after=ended_after,
                limit=max(1, min(limit, self._DB_HARD_LIMIT)),
            )

        if self._client is None:
            raise RuntimeError("A GraphQL client or DB reader is required for CDR queries")

        result = self._cdr_via_graphql(
            extension=extension,
            date_from=date_from,
            date_to=date_to,
            limit=max(1, min(limit, self._HARD_LIMIT)),
        )
        if not ended_after:
            return result
        ended = _parse_datetime(_to_cdr_gql_date(ended_after))
        if ended is None:
            return result
        items = [
            item
            for item in result.items
            if item.timestamp is not None
            and item.timestamp + timedelta(seconds=item.duration) >= ended
        ]
        return CDRListResult(items=items, total=len(items), truncated=result.truncated)

    def _cdr_via_db(
        self,
        *,
        extension: str,
        date_from: str,
        date_to: str,
        ended_after: str,
        limit: int,
    ) -> CDRListResult:
        """Fetch CDR rows via the read-only direct-DB reader (primary path)."""
        reader = self._cdr_db
        if reader is None:  # private-helper guard for static type safety
            raise RuntimeError("A DB reader is required for the direct-DB CDR path")
        rows = reader.fetch_cdr(
            date_from=date_from,
            date_to=date_to,
            extension=extension,
            ended_after=ended_after,
            limit=limit,
        )
        items = [_to_cdr_item(row) for row in rows]
        # A full page implies more rows exist beyond the window's newest slice;
        # exact totals are deliberately not computed (the COUNT(*) is what makes
        # the GraphQL path slow). The consumer upserts idempotently regardless.
        return CDRListResult(
            items=items,
            total=len(items),
            truncated=len(rows) >= limit,
        )

    def _cdr_via_graphql(
        self,
        *,
        extension: str,
        date_from: str,
        date_to: str,
        limit: int,
    ) -> CDRListResult:
        """Fetch CDR rows via the api module's ``fetchAllCdrs`` GraphQL query.

        ``fetchAllCdrs`` has no extension argument, so extension filtering is
        applied client-side against src/cnum/dst.
        """
        variables: dict[str, Any] = {"first": limit, "after": 0}
        start = _to_cdr_gql_date(date_from)
        end = _to_cdr_gql_date(date_to)
        if start:
            variables["startDate"] = start
        if end:
            variables["endDate"] = end

        client = self._client
        if client is None:  # private helper guard for static type safety
            raise RuntimeError("A GraphQL client is required for CDR queries")
        data = client.graphql.query(_CDR_GQL_QUERY, variables)
        connection = data.get("fetchAllCdrs") or {}
        rows = [row for row in (connection.get("cdrs") or []) if isinstance(row, dict)]

        if extension:
            rows = [
                row
                for row in rows
                if extension
                in (
                    str(row.get("src") or ""),
                    str(row.get("cnum") or ""),
                    str(row.get("dst") or ""),
                )
            ]

        total = connection.get("totalCount")
        if not isinstance(total, int):
            total = len(rows)
        items = [_to_cdr_item(row) for row in rows[:limit]]
        return CDRListResult(
            items=items,
            total=total,
            truncated=total > len(items),
        )

    def endpoint_details(self, extension: str) -> dict[str, Any]:
        """Fetch endpoint detail via AMI when available."""
        if self._ami is None or not self._ensure_ami_session():
            return {
                "extension": extension,
                "state": "unknown",
                "ip_address": "",
                "user_agent": "",
                "events": [],
            }

        try:
            events = self._ami.pjsip_endpoint(extension)
        except AMIPermissionError:
            # Detail access requires system privileges. Registration reporting
            # can use the existing call/reporting action without exposing auth
            # objects or granting control privileges.
            devices = self._ami.device_state_list()
            device = next((item for item in devices if item.extension == extension), None)
            return {
                "extension": extension,
                "state": device.state.value if device is not None else "unknown",
                "ip_address": "",
                "user_agent": "",
                "events": [],
                "source": "DeviceStateList",
                "detail_available": False,
            }
        state = "unknown"
        ip_address = ""
        user_agent = ""
        media = {}
        contact_ips = set()
        for event in events:
            if event.get("Event") == "EndpointDetail":
                device_state = event.get("DeviceState", "")
                state = _map_device_state(device_state)
                media = {
                    key: event[key]
                    for key in (
                        "Transport",
                        "MediaAddress",
                        "BindRtpToMediaAddress",
                        "DirectMedia",
                        "RtpSymmetric",
                        "RewriteContact",
                        "ForceRport",
                    )
                    if key in event
                }
                for key in (
                    "BindRtpToMediaAddress",
                    "DirectMedia",
                    "RtpSymmetric",
                    "RewriteContact",
                    "ForceRport",
                ):
                    if key in media:
                        value = media[key].strip().lower()
                        media[key] = {"true": "yes", "false": "no", "1": "yes", "0": "no"}.get(
                            value, value
                        )
            if event.get("Event") == "ContactStatusDetail":
                uri = event.get("URI", "")
                if uri.startswith("sip:"):
                    host = uri[4:].rsplit("@", 1)[-1].split(";", 1)[0]
                    host = (
                        host.split("]", 1)[0][1:] if host.startswith("[") else host.split(":", 1)[0]
                    )
                    try:
                        ip_address = str(parse_ip_address(host))
                        contact_ips.add(ip_address)
                    except ValueError:
                        ip_address = ""
                user_agent = event.get("UserAgent", "")

        return {
            "extension": extension,
            "state": state,
            "ip_address": ip_address,
            "user_agent": user_agent,
            "events": events,
            "media": media,
            "contact_ips": sorted(contact_ips),
        }

    def endpoint_has_active_calls(self, extension: str) -> bool:
        """Use a complete live channel snapshot, raising if unavailable."""
        if self._ami is None or not self._ensure_ami_session():
            raise RuntimeError("AMI channel snapshot unavailable")
        prefixes = (f"PJSIP/{extension}-", f"SIP/{extension}-", f"Local/{extension}@")
        return any(channel.channel.startswith(prefixes) for channel in self._ami.active_channels())

    def wait_for_registration(
        self,
        extension: str,
        *,
        timeout_seconds: float = 45.0,
        poll_seconds: float = 5.0,
        queue_numbers: Sequence[str] = (),
    ) -> EndpointRegistrationWaitResult:
        """Wait a bounded interval for an endpoint to become registered.

        The SDK owns the polling cadence and Asterisk state normalization so
        consumers do not depend on raw AMI payloads or vendor state strings.
        A zero timeout still performs one authoritative endpoint read.
        When endpoint actions are unavailable, selected queue numbers allow
        the same AMI device state to be read from permitted QueueStatus events.
        """
        started = time.monotonic()
        deadline = started + max(timeout_seconds, 0.0)
        attempts = 0
        state = DeviceState.UNKNOWN

        endpoint_read_available = True
        while True:
            attempts += 1
            if endpoint_read_available:
                try:
                    details = self.endpoint_details(extension)
                    state = normalize_device_state(str(details.get("state") or ""))
                    if (
                        state is DeviceState.UNKNOWN
                        and details.get("source") == "DeviceStateList"
                        and queue_numbers
                    ):
                        endpoint_read_available = False
                except AMIPermissionError:
                    if not queue_numbers:
                        raise
                    endpoint_read_available = False
            if not endpoint_read_available:
                state = self._queue_member_registration_state(extension, queue_numbers)
            if state is DeviceState.REGISTERED:
                return EndpointRegistrationWaitResult(
                    registered=True,
                    state=state,
                    attempts=attempts,
                    elapsed_seconds=time.monotonic() - started,
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(max(poll_seconds, 0.1), remaining))
            if time.monotonic() >= deadline:
                break

        return EndpointRegistrationWaitResult(
            registered=False,
            state=state,
            attempts=attempts,
            elapsed_seconds=time.monotonic() - started,
        )

    def _queue_member_registration_state(
        self,
        extension: str,
        queue_numbers: Sequence[str],
    ) -> DeviceState:
        """Use permitted QueueStatus evidence when endpoint actions are denied."""
        if self._ami is None or self._client is None:
            return DeviceState.UNKNOWN

        from pyfreepbx.services.queues import QueueService

        queue_service = QueueService(self._client, ami=self._ami)
        states = [
            member.state
            for member in queue_service.members_for_queues(queue_numbers)
            if member.extension == extension
        ]
        if DeviceState.REGISTERED in states:
            return DeviceState.REGISTERED
        if DeviceState.UNAVAILABLE in states:
            return DeviceState.UNAVAILABLE
        if DeviceState.UNREGISTERED in states:
            return DeviceState.UNREGISTERED
        return DeviceState.UNKNOWN

    def asterisk_summary(self) -> AsteriskSummary:
        """Build a compact Asterisk summary from AMI data when available."""
        if self._ami is None or not self._ensure_ami_session():
            return AsteriskSummary()

        core = self._ami.core_status()
        endpoints = self._ami.pjsip_endpoints()
        channels = self._ami.run_action_with_events("CoreShowChannels")

        active_channels = sum(1 for event in channels if event.get("Event") == "CoreShowChannel")
        registered = sum(1 for d in endpoints if d.state == DeviceState.REGISTERED)
        unregistered = sum(1 for d in endpoints if d.state == DeviceState.UNREGISTERED)
        unavailable = sum(1 for d in endpoints if d.state == DeviceState.UNAVAILABLE)
        unknown = sum(1 for d in endpoints if d.state == DeviceState.UNKNOWN)

        return AsteriskSummary(
            version=core.asterisk_version,
            active_calls=core.active_calls,
            active_channels=active_channels,
            endpoint_total=len(endpoints),
            endpoint_registered=registered,
            endpoint_unregistered=unregistered,
            endpoint_unavailable=unavailable,
            endpoint_unknown=unknown,
        )


def _to_cdr_item(row: Any) -> CallDetailRecord:
    if not isinstance(row, dict):
        row = {"raw": row}

    timestamp = _parse_datetime(
        row.get("calldate") or row.get("timestamp") or row.get("time") or row.get("start") or ""
    )

    return CallDetailRecord(
        timestamp=timestamp,
        source=str(row.get("src") or row.get("source") or row.get("from") or ""),
        destination=str(row.get("dst") or row.get("destination") or row.get("to") or ""),
        duration=_to_int(row.get("duration")),
        billsec=_to_int(row.get("billsec")),
        disposition=str(row.get("disposition") or ""),
        unique_id=str(row.get("uniqueid") or row.get("unique_id") or ""),
        linked_id=str(row.get("linkedid") or row.get("linked_id") or ""),
        queue=str(row.get("queue") or row.get("queue_name") or ""),
        recording_file=str(row.get("recordingfile") or row.get("recording_file") or ""),
        raw=row,
    )


def _to_cdr_gql_date(value: str) -> str:
    """Normalize a caller-supplied date string for ``fetchAllCdrs``.

    The cdr GraphQL provider compares against MySQL ``calldate`` strings, so
    ISO-8601 inputs (``2026-07-10T15:38:51+00:00``) must be reshaped to
    ``YYYY-MM-DD HH:MM:SS``. Unparseable inputs pass through unchanged.
    """
    text = (value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return text
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


def _parse_datetime(value: str) -> datetime | None:
    if not value:
        return None
    parsed: datetime | None = None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
    ):
        try:
            parsed = datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
            break
        except ValueError:
            continue
    if parsed is None:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    # Asterisk CDR's MySQL DATETIME has no zone metadata. The FreePBX CDR
    # contract is UTC, so expose a typed aware instant to every consumer.
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _map_device_state(value: str) -> str:
    # One vocabulary, shared with the AMI client: the enum values are already
    # the lowercase strings this helper's callers expect.
    return normalize_device_state(value).value
