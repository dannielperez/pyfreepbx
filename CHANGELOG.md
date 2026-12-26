# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- `AMIClient` refuses any action, header name or header value that contains CR,
  LF or NUL, before writing to the socket. Such a value could start a second AMI
  action with the session's PBX authority.

### Added
- `CdrDbReader.fetch_cdr(..., ended_after=...)` and
  `DiagnosticsService.cdr(..., ended_after=...)` keep only calls that ended at
  or after an instant (`calldate + duration`). Asterisk writes a CDR row at
  hangup with `calldate` set to the call start, so a long call lands below the
  newest page a consumer reads; this finds it inside a bounded `calldate`
  range, which stays the sargable index bound. The GraphQL path applies the
  filter to its fetched page.
- `AMIClient.device_state_list(technology="PJSIP")` lists per-endpoint device
  state through `DeviceStateList`, which needs only the `call`/`reporting`
  write class. `PJSIPShowEndpoints` needs `system`, which also authorizes
  Hangup, Reload, DBPut, MixMonitor and PJSIPNotify.
- `HealthService.endpoint_snapshot()` falls back to `DeviceStateList` when
  `PJSIPShowEndpoints` is denied, so a least-privilege reporting AMI user still
  gets a complete snapshot. `EndpointSnapshot.source` records which action was
  used. Device state cannot separate *unregistered* from *unreachable*: both
  read as `UNAVAILABLE`.
- `AMIClient.endpoint_channel(endpoint, linked_id)` returns the single live
  `<TECH>/<endpoint>-<hex>` channel of a SIP endpoint within one call, and
  `None` when it is absent or ambiguous (a spy target is never guessed).
- `AMIClient.stop_listen_only_spy(channel_id)` hangs up only the live channels
  of the monitor leg UniqueOS originated as `channel_id`, and never the call
  being spied on.
- `AMIClient.listen_only_spy_state(channel_id)` returns a typed
  `ListenOnlySpyState`:
  - `LISTENING` only when the monitor leg is up *and* running `ChanSpy`;
  - `RINGING` while it is ringing or answered but not yet attached;
  - `ENDED` when the leg is absent.
  It raises on transport failure and never reports that as `ENDED`.
- `ActiveChannel.application` exposes the running dialplan application from
  `CoreShowChannels`.
- `monitor_line_channel(tech, extension)` (also exposed as
  `FreePBX.monitor_line_channel`) builds a monitor line's dialable channel
  (`pjsip` + `1905` → `PJSIP/1905`). It refuses technologies that cannot
  receive a monitor leg.
- The `FreePBX` facade now delegates `endpoint_channel`,
  `start_listen_only_spy`, `stop_listen_only_spy` and `listen_only_spy_state`.
- `AMIClient.start_listen_only_spy()`: a typed, listen-only supervisor monitor.
  It originates `ChanSpy` toward a monitor line with the fixed options `uqbES`
  (exact target, no beep, bridged calls only, exit on hangup). It never uses
  `d`/`w`/`W`/`B`/`r`/`X`/`c`/`e`/`o`, so the monitor cannot whisper, barge,
  record or change target. Channel names, linked id, caller id, variables and
  the `ChannelId`/`Account` identity are validated before any I/O. The exact
  target must be the single live bridged channel in an immediate
  `CoreShowChannels` read, or nothing is sent. Success means only that AMI
  queued the request: `ChanSpyStart` is the proof that monitoring started.

### Changed
- Queue inventory description enrichment now calls FreePBX's collection route
  with its required trailing slash, avoiding a 404 fallback to numeric labels.
- AMI event actions now raise a typed permission error, and registration
  fallback reads all selected queues from one bounded QueueStatus snapshot.
  Transport/authentication failures remain terminal instead of triggering
  extra fallback traffic.
- Preserve the live Asterisk device state on queue members and allow bounded
  registration waits to use selected-queue evidence when endpoint AMI actions
  are unavailable.
- Persistent queue-member writes can now reconstruct FreePBX's complete ordered
  static-member inputs from a bounded, read-only `queues_details` query when
  generated AMI configuration is unavailable or empty. Existing channel types
  and penalties remain intact before the replace-all REST update.
- `ExtensionService.update_secret()` can now preserve FreePBX device-only
  extension semantics explicitly by sending User Manager, voicemail, and email
  inputs with the destructive `updateExtension` mutation. Existing callers keep
  the previous payload unless they opt in.
- Persistent queue-member writes now recover when FreePBX configuration is
  pending: apply the existing configuration once, wait for bounded
  convergence, then reread live static members before the replace-style
  update. Current configurations and ambiguous reload states still fail
  closed without issuing a reload. The non-replay-safe reload mutation uses a
  strict sub-budget so a timed-out acknowledgement always leaves time to poll
  the authoritative reload state within the caller's aggregate deadline.
- `ExtensionService.create_with_generated_secret()` now accepts a keyword-only
  `convergence_timeout` so callers can tune the shared post-create read deadline;
  the backward-compatible default remains 2.5 seconds.
- `DiagnosticsService.cdr()` — the direct-DB path now takes a much larger page cap (`_DB_HARD_LIMIT = 5000`) than the GraphQL path (`_HARD_LIMIT = 500`). The direct query is sargable/indexed (~ms), so the tight GraphQL cap was pointless there and starved incremental CDR sync — on a busy PBX it hit 500 every run and reported itself perpetually `partial`/backfill-incomplete. The GraphQL path is unchanged.

### Added
- `DiagnosticsService.wait_for_registration()` now owns bounded endpoint
  convergence polling and returns a typed result, keeping AMI state parsing and
  retry timing out of consumer applications.
- `QueueService.ensure_member_persistent()` and `ensure_members_persistent()`
  — idempotent static queue-member
  configuration through the official FreePBX 16/17 queues REST endpoint. The
  SDK reconciles the abbreviated REST response with authoritative AMI status
  so existing channel types and penalties round-trip exactly, leaves dynamic
  members untouched, requires a positive write acknowledgement, and verifies
  the complete submitted set by read-back. Multiple additions to one queue are
  written in payload order with their corresponding per-member penalties before
  callers apply configuration once through
  `SystemService.apply_config()`.
- `clients.cdr_db.CdrDbReader` — optional read-only direct-DB CDR reader. When DB credentials are supplied to `FreePBX(...)` / `FreePBX.from_url(...)` (`db_host`/`db_user`/`db_password`, plus optional `db_port`/`db_name`/`db_timeout`), `DiagnosticsService.cdr()` reads CDR through a bounded, **sargable** query (`calldate >= %s AND calldate < %s ORDER BY calldate DESC LIMIT %s` — never wrapping `calldate` in a function) that uses the `cdr` table's `calldate` index. This bypasses FreePBX 16's `fetchAllCdrs` GraphQL resolver, which is non-sargable (`WHERE DATE(calldate) …` + `ORDER BY` a computed alias) and full-scans + filesorts on large `cdr` tables — verified to time out on a 6.3M-row table (2026-07-13). The GraphQL path remains the default when no DB credentials are given. Driver (`pymysql`) is imported lazily and lives behind the `cdr-db` optional extra, so the base install stays driver-free.
- `SystemService.config_reload_status()` and `apply_config()` — typed GraphQL support for FreePBX `fetchNeedReload` and asynchronous `doreload` configuration apply.
- `docs/FIELD_LEARNINGS.md` — field notes for the SDK (auth precedence, the provisional-GraphQL don't-sweep-on-empty guard, the AMI `AMI_IDLE` idle sentinel, the `originate` 30 s default that consumers pin shorter, `linkedid` call correlation, URL parsing). Each note tagged `[CONTRACT]`/`[PROVISIONAL]`/`[CONSUMER]` by validation status.
- `tests/test_integration_patterns.py` — a 42-test regression net over the public surface a consumer depends on (exports, exception hierarchy, facade construction + URL parsing, config contract, consumed service-method presence across extensions/queues/firewall/health/diagnostics, the AMI event-parsing contract, and `StatusResult` shape). No live FreePBX/socket required.
- `AMIEventListener` — synchronous AMI event listener (connect/login, reconnect/backoff, optional noise filter) yielding typed events; reuses the `AMIClient` socket transport. Stateless: no call-session state or ActionID->Uniqueid map (consumer-owned).
- `pyfreepbx.models.events` — typed AMI event DTOs (Newchannel/Newstate/DialBegin/DialEnd/BridgeEnter/Hangup, Queue* and Agent* queue events, OriginateResponse, Blind/AttendedTransfer, UnknownEvent). `linkedid`-first; never fabricated (e.g. `OriginateResponse` carries no Linkedid).
- `parse_event()` in `pyfreepbx.clients.ami_parser` — pure AMI frame -> typed DTO parser.
- `AMIClient.read_event()` — public event-frame read used by the listener.
- AMI fixture corpus under `tests/fixtures/ami/` (captured + sanitized; blind/attended transfer fixtures are synthetic/spec-derived).
- `FreePBX` facade with `from_env()` and explicit configuration.
- `FreePBX.from_url(url, **kwargs)` — construct from a full URL; auto-extracts host, port, api_base_path.
- `FreePBX.from_dict(config)` — construct from a configuration dictionary; accepts `url` or `host` key.
- `FreePBX.status() → StatusResult` — combined query returning health, extensions, queues, and endpoint summary in one call with graceful per-sub-query degradation.
- `StatusResult` model — Pydantic model bundling ok, error, health, extensions, queues, endpoints.
- `ExtensionService` — list and get extensions via GraphQL.
- `QueueService` — list, get, stats, members, add/remove members.
- `HealthService` — summary, PBX info, endpoint registration, queue overview.
- `SystemService` — core status via AMI.
- `AMIClient` — typed socket client with connection lifecycle, safe action gateway.
- `GraphQLClient` / `FreePBXClient` — httpx-based GraphQL transport.
- `RestClient` — GET/POST/PUT/DELETE escape hatch for `/rest` endpoints.
- `OAuth2Client` — client_credentials token management with auto-refresh.
- Pydantic models for extensions, queues, devices, health checks, system info.
- Input schemas for queue member operations.
- Structured logging under `pyfreepbx.*` namespace.
- `py.typed` marker for PEP 561.
- Exported `StatusResult` and `EndpointSummary` from top-level package.
- CI workflow for Python 3.10–3.13.
- Publish workflow with trusted publishing (TestPyPI → PyPI).
- Examples: list_extensions, queue_stats, queue_health, health_check.

### Fixed
- `SystemService.apply_config_and_wait()` now treats a timed-out `doreload`
  acknowledgement as an ambiguous accepted mutation and reconciles
  `fetchNeedReload` to convergence within the original caller deadline without
  replaying the non-idempotent mutation.
- Queue-member status now derives the extension from the member `Interface` or
  `Name` before its `StateInterface`. FreePBX may report the latter as
  `hint:<extension>@ext-local`; that hint is normalized instead of leaking into
  consumer-side membership verification.
- Persistent queue-member writes now preserve existing channel types and
  penalties from FreePBX's generated queue configuration when `QueueStatus`
  omits configured static members. The fallback is a narrowly scoped,
  read-only AMI `GetConfig` query and still fails closed when neither source
  can reconstruct the complete replace-style payload.
- Queue reads and persistent queue-member updates now tolerate FreePBX builds
  that reject the optional AMI `QueueStatus` queue filter with the bare
  `QueueStatus failed` response. The SDK retries that exact compatibility
  failure once with the bounded all-queue action and filters locally; other
  AMI errors remain terminal.
- `SystemService.apply_config_and_wait()` now issues `doreload` exactly once and
  reconciles FreePBX 16's false acknowledgement through a caller-bounded
  `fetchNeedReload` poll. The SDK normalizes the version-specific response into
  a typed convergence result, and GraphQL mutations now accept a per-call
  timeout.
- Single-extension reads now select `extensionId` on the outer FreePBX
  `extension` object and `extension` on its nested `coreuser`. FreePBX 16/17
  exposes different identifier field names on those two GraphQL types; using
  `extensionId` for both made post-create secret reads fail schema validation
  after the extension had already been created.
- `ExtensionService.update_secret()` now reconciles ambiguous GraphQL mutation
  outcomes against FreePBX's eventually consistent secret read model. It retries
  only `fetchExtension` reads within one caller-configurable 2.5-second deadline,
  never replays the secret mutation, and stops immediately on transport failure.
- `ExtensionService.create_with_generated_secret()` now tolerates FreePBX's
  post-create read-model lag without replaying `addExtension`. It accepts an
  exact name/number match from a complete bulk inventory and retries only
  GraphQL/not-found reads within one 2.5-second end-to-end deadline. Each read
  receives only the remaining deadline budget, and transport timeouts fail
  immediately so PBX slowness cannot multiply across retries.
- Single-extension and generated-secret reads normalize the outer
  `extension.extensionId` while retaining `user.extension` on the nested
  `coreuser` object.
- `fetchExtension` and generated-secret reads now select `extensionId` and
  `user` directly from the FreePBX extension object. FreePBX 16 rejects the
  previous nonexistent nested `extension { ... }` selection with HTTP 400,
  after the create mutation has already succeeded.
- `fetchExtension` and generated-secret reads now declare the extension
  variable as GraphQL `ID!`, matching the FreePBX 16/17 `extensionId: ID`
  argument instead of failing request validation with `String!`.
- `ExtensionService.create()` now sends the complete device-only Quick Create
  identity used by FreePBX Core 15-17: an explicit `channelName` for SIP/PJSIP
  endpoints and an optional `user_management_enabled` input mapped to
  `umEnable`. Existing callers preserve the server default when they omit it;
  device-only consumers can explicitly disable the User Management path.
- REST timeouts now surface as `FreePBXTimeoutError`, allowing mutation
  consumers to reconcile indeterminate writes without replaying them.
- `ExtensionService.create()` and `update_secret()` now reconcile an indeterminate
  GraphQL read timeout through read-back instead of replaying the write. Creation
  only continues when the requested extension number and name match, secret
  updates use constant-time comparison, and confirmed creates retry only their
  final read-only fetch once. This behavior is transport-level and remains
  compatible across supported FreePBX schema versions.
- GraphQL timeouts and other network failures now surface as SDK-owned
  `FreePBXTimeoutError` / `FreePBXTransportError` exceptions instead of leaking
  `httpx` transport types to consumers.
- Removed the nonexistent `/rest/cdr` fallback and `/rest/asterisk/logs` diagnostics path; CDR now uses the verified `fetchAllCdrs` GraphQL operation exclusively and propagates failures.
- Added `hatch-vcs` `fallback-version = "0.0.0"` for Docker builds without VCS metadata.
- Removed hardcoded example host from `.env.example`.

### Changed
- **Extension write operations** — `create()`, `update()`, `update_secret()` now implemented via REST API (previously raised `NotSupportedError`)
  - `ExtensionService` accepts optional `RestClient` for write operations
  - `ExtensionCreate` schema extended with `secret` and `email` fields
  - `ExtensionUpdate` schema extended with `secret` and `email` fields
  - Facade wires `RestClient` into `ExtensionService` automatically
- **REST client error hierarchy** — HTTP 409 → `FreePBXConflictError`, 422 → `FreePBXValidationError`, transport errors → `FreePBXTransportError`
- **New exceptions** — `FreePBXValidationError`, `FreePBXConflictError`, `FreePBXTransportError` exported from top-level package

### Added
- **Firewall service** — read-only access to FreePBX Firewall module network definitions
  - `FirewallNetwork` Pydantic model (`name`, `network`, `zone`, `enabled`)
  - `FirewallService.list_networks()` — fetches trusted/blocked network entries via `/rest/firewall/getnetworks`
