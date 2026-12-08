# Shared contract

Document resource paths mirror the existing EpochBackend and EpochAI OpenAPI
through `tools/sync_document_contract.py`; their source hashes and path/schema
inventory are recorded in `x-epoch-document-operations`. Regenerate with both
canonical exports and use `--check` to verify the mirror. These paths preserve
the service schemas without inventing inline examples. `test_documents.py`
checks captured SDK/MCP document fixtures against the projection; live drivers
under `tests/live` provide separate opt-in service/AWS evidence. SDK-owned paths
retain complete inline wire-example coverage in `test_contracts.py`.

`public-v1.openapi.json` is the draft public v1 API: research, saved-study execution, answers,
files, datasets, Space and webhooks. EpochAI generates it from its v1 routes and models
(`tools/export_public_api.py`); copy it with `tools/sync_public_contract.py` and never edit it here.
`tools/validate_public_contract.py` checks the copy. It replaces the illustrative `/v1` paths in
`openapi.json` once approved; see [the review doc](../docs/public-api-v1.md).

`openapi.json` is the language-neutral API contract for Epoch SDK clients and MCP.
It defines the eight logical operations, requests, named outputs, acceptance and
domain errors. Its REST paths are illustrative bindings, not another deployed
gateway. It is the earlier v0.9 draft: its separate-attempt and terminal-only
clarification bindings need reconciliation with the current stateful supervisor
direction before they can define the full analysis adapter.

`supervisor-native.schema.json` snapshots the current supervisor's owned
interrupt/answer wire without importing or running its application. It is an
interoperability input for language wrappers, not a second agent protocol.
Regenerate/check it with `tools/snapshot_supervisor_wire.py --epoch-ai PATH
[--check]` against a reviewed EpochAI checkout. The source commit and each file's hash
are recorded; ordinary component tests require only the checked-in snapshot.

`native-parameters.json` is the projection of the native Backend parameter
schemas used by the integration contract. Native API schema generation remains
owned by EpochBackend. The Python package carries a generated copy so installed
clients do not need a Backend checkout.

## Native completed-backtest reads

The Platform-backed Native-compatible routes use the prefix
`/api/v1/studies/executions/{executionId}`. `GET /analytics/metadata` under that
prefix returns HTTP 503 for a corrupt accepted manifest or chart metadata. A known
terminal run without a published artifact prefix has a valid empty HTTP 200
result. `GET /orders` returns HTTP 409 if its accepted generation changes during
the read. The generated clients surface the error status and response body.

If a new current-generation view is acceptable, discard the conflicted response
and explicitly read again with the same execution, page, sort and authentication.
The fresh response may come from a newer generation. Discard pages from the
pre-conflict view before restarting a multi-page read. Saved response-table
pagination uses an explicit answer version and follows its own
[versioned read contract](../docs/response-tables.md).

The tested Native Python SDK (rc143) retries 409 and 503 twice by default. Use the
per-request `request_options={"max_retries": 0}` when the caller needs to see the
conflict before deciding whether to read the current generation. The tested
Native TypeScript SDK (rc.121) leaves 409 to the caller and retries 503 twice by
default. Its per-request opt-out is `{ maxRetries: 0 }`. An exhausted 503 remains
an error.

The owning Platform decision is [ENG-3377](https://linear.app/epoch-inc/issue/ENG-3377).
The [SDK conformance checks](https://linear.app/epoch-inc/issue/ENG-3446) use the installed
Native clients with offline transports. EpochBackend owns Native OpenAPI declarations
and Native binding generation.

`validation-cases.json` is reusable by every language client. `schema_valid`
records what standard JSON Schema can establish; `valid` also includes semantic
rules such as unique output/column names, permitted schema references and option
membership. Language runtimes must enforce both parts.

Change the shared contract deliberately, update each affected binding, and run
the conformance checks. One language's implementation does not define the API for
the others.

`saved-output-manifest.schema.json` is the explicit per-execution read receipt
for named values, reusing declarations from `openapi.json`. It identifies exact
native artifact/field bindings; its example uses placeholders. Publishing the
receipt from the accepted workflow remains separate Backend/tool work. Check it
with `tools/validate_saved_output_contract.py`; all references resolve to local,
checked-in resources.

`research-session.schema.json` defines the six client session event variants
used by Python renderers and structured MCP progress. It references the existing
workflow/response schemas instead of copying native result or parameter models.
`tools/validate_session_contract.py` checks reusable fixtures without private
client dependencies; `tools/sync_session_contract.py --check` verifies the Python
binding deliberately. Service-defined UI component names/properties stay open
extension points inside a closed source UI envelope. This adds no REST server.

ENG-3105 removes the response-plan schemas, API lifecycle, execution options and
replay. Saved answers remain readable without executing a plan. Native
`report_template` replay is independent and remains supported. See the
[retired plan record](../docs/response-plans.md) for historical evidence.

The native operation projection also includes saved-execution extension input
catalogue/definition admission, output records, exact presentation reads and
saved-answer/table reads. Regenerate it with `tools/sync_operation_contract.py
--backend-openapi PATH`; native models and discriminator targets retain their
`Native_` namespace. It is a projection of existing Backend endpoints, not a new
gateway. `execution-extension.examples.json` holds documented transport examples:
saved output examples come from native C++ captures, while the catalogue and
definition-save request are explicit synthetic schema/authoring examples. None
establishes a live HTTP, model, notebook or Portal acceptance result.

The saved-answer schema references the projected native
`ExecutionExtensionProvenance` directly. Keep that attribution when reading or
pinning answers. The source execution, derived output execution, publication,
catalogue revision and presentation edit version are distinct identities.
Presentation edit zero is valid. Existing answers without extension attribution
retain their legacy read contract.
# Source connections

source-connections.openapi.json is the generated contract from Backend's
services/source-connections/openapi.json. Backend owns the typed
epoch-source-connections package and its FastAPI service. The Python SDK and MCP
consume those closed request/response models instead of mirroring provider
configuration or native dataset types. Regenerate the contract at its Backend
owner, then copy its exact output here.

These endpoints are served by the Python gateway at /api/v1/sources. Native
Files, dataset review, immutable data and study execution keep their existing
Backend ownership and authentication.

## Platform conversation sharing

`platform-shares.openapi.json` is copied byte-for-byte from EpochPlatform's
`contracts/shares.openapi.json`, with its reviewed source commit and hash in
`platform-shares.source.json`. Regenerate the mirror with
`tools/sync_platform_shares_contract.py --platform-openapi PATH --source-revision SHA`.
Its `--check` validates the installed contract copies and synthetic fixtures.

`tools/generate_shares_api.py` generates the Python `epoch_sdk.shares_api` and
TypeScript `@epochdevs/epoch-sdk/shares-api` clients with the same pinned Fern
versions and source-owned closure/compatibility fixes as the Files client. Do not
edit their generated output. The additional normalizer derives request roots and
boolean version-availability tags from the canonical schema. It preserves the
available/unavailable union, including missing or ambiguous legacy versions.

The clients expose Platform's existing StudiesShares method names, plus access
updates, published-version history/selection and verified-recipient discovery.
Creation and Publish update in the Terminal still go through EpochAI so it can
capture and redact the conversation. These SDK additions do not change that flow.
