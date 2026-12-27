# Epoch workflow client for TypeScript

This preview package supports the API Playground's three workflows: research,
prepared study execution, and saved response reads. It wraps the current generated
StratifyX client and LangGraph SDK; it does not add service endpoints or duplicate
Backend persistence. It is not a full port of the Python data/MCP interfaces.

## The v1 API: one URL and an API key

`@epochdevs/epoch-sdk/api` calls Epoch's public v1 API with only `fetch`: no
StratifyX or LangGraph client. It reads `EPOCH_API_KEY` (and `EPOCH_API_URL`).
Install it from npm:

```sh
npm install @epochdevs/epoch-sdk
```

The workflow entry (`@epochdevs/epoch-sdk`) also needs StratifyX, under its
`@epoch/stratifyx` alias, and the LangGraph SDK. StratifyX is on GitHub Packages
for now (`@epochdevs:registry=https://npm.pkg.github.com`, with a token that has
`read:packages`), so add it there alongside this package:

```sh
npm install @epoch/stratifyx@npm:@epochdevs/stratifyx@^3.3.0-rc.159 @langchain/langgraph-sdk@^1.12.1
```

They aren't declared as peers, because npm would then try to install the alias
from a registry that doesn't serve it. The v1 client above needs neither.

```ts
import { Epoch } from "@epochdevs/epoch-sdk/api"

const epoch = new Epoch()
let research = await epoch.research.create({
  task: "Compare MSFT and SPY volatility in 2025.",
  outputs: [{ name: "summary", type: "text", instructions: "Explain it briefly." }],
})
research = await epoch.research.wait(research.id)
```

Methods mirror the Python client: `research` (create, get, answer, wait,
events), `executions` (create, get, wait), `responses` (get, table, rows),
`files.upload` and `datasets` (prepare, save). Failures throw `EpochApiError`.

## Use

Supply authenticated native clients. The application remains responsible for
fresh identity tokens, service URLs, and clearing account-scoped state.
Configure the graph client's `callerOptions.maxRetries` as `0`, so a transport
failure cannot implicitly resubmit a launch or clarification command. The
wrapper disables native Backend retries per request; it cannot change an
already constructed graph client's retry configuration.

`files` is Platform's Files and Space client, generated from Platform's contract
(`EpochFilesClient` from `@epochdevs/epoch-sdk/files-api`). Dataset reviews read
and decide through it; without it, a run that pauses on a dataset review fails.

```ts
import { EpochClient, type RunRequest } from "@epochdevs/epoch-sdk"
import { EpochFilesClient } from "@epochdevs/epoch-sdk/files-api"

const files = new EpochFilesClient({ baseUrl: apiUrl, token })
const epoch = new EpochClient({ backend, graph, files })
const request: RunRequest = {
  task: "Explain the supplied evidence",
  context: ["Use only the facts provided in this request."],
  outputs: [{ name: "summary", type: "text", instructions: "Be concise." }],
}
const result = await epoch.run(request, { operationId: "research-example" })
```

`task` is a string, `context` a list of strings, and `outputs` a nonempty list
of uniquely named text, JSON, or table definitions. Wire request keys use the
shared contract's snake_case. Returned native models retain the generated
client's camelCase; `responseToWire` exposes the saved response's wire JSON.

The main methods are:

- `run(request, { operationId })`: create or attach to accepted research, then
  observe it until a saved answer or explicit clarification is available.
- `resume(waiting, answers)`: validate and submit the current interrupt replies.
  Questions identify the interrupt, question index and option indices. Dataset
  decisions use the source-owned `DatasetReviewResponse` with exact native
  review/schema/result identity; native Save/decline is confirmed before graph
  delivery. See [shared dataset review](../../docs/dataset-review.md).
- `execute(savedStudy, { operationId, period })`: run a retained study reference
  or a completed research operation's reference. Source settings and native
  report templates retain their semantics. Response-plan options and replay
  are retired (ENG-3105).
- `status(operationId, { kind })`: read research or execution state. A published
  graph checkpoint may be attached to the same accepted request receipt; this
  never starts, resumes or reruns graph/engine work.
- `read(responseId, { version })`: validate one saved answer revision. Omit the
  version for the first read, then retain its returned ID/version.
- `readRequest` / `readExecutionRequest`: read accepted inputs to restore a
  playground session without launching work.

`wait: false` returns after admission/observation. `onStatus` reports progress.
An `AbortSignal` stops local observation; it does not cancel server work. Keep
the same operation ID when reconnecting; changed inputs require a new ID.
Mutation calls are not automatically retried. Starting or resuming work always
requires an explicit call. An `accepted` state without a graph run requires an
explicit `run` with the original inputs to continue an interrupted launch.

Saved table sources are references, not complete row arrays. This preview reads
and validates the response envelope and inline values. Consumers must use native
response-table pagination for source-backed rows; the Portal reuses its existing
validated `ResponseTableServices` and `SavedAnswer` renderer. No synthetic values
are substituted for missing or invalid outputs.

## Development

Node.js 24+, the versioned native StratifyX client (3.3.0-rc.159 or later), and
LangGraph SDK 1.12.1+ are required. Install native packages through the Backend's
normal package workflow; do not regenerate or edit them in this repository.

```sh
python tools/sync_typescript_workflow_schemas.py --check
pnpm --dir typescript/epoch-sdk test
pnpm --dir typescript/epoch-sdk pack --pack-destination /path/to/artifacts
```

The schema projection is generated only from the shared `contracts/` sources;
its source hashes are checked in CI. Tests exercise real generated StratifyX
serialization against an in-memory transport, with simulated graph lifecycle
states. For a packed package installed in a consumer, set `EPOCH_SDK_TEST_ENTRY`
and `EPOCH_NATIVE_TEST_ENTRY` to that consumer's installed entry points before
running `node --test typescript/epoch-sdk/test/workflow.test.mjs`.

For the Native backtest error contract, run the focused test with the installed
generated package. Without an installed Native package the focused test reports
skips. An explicit entry path that cannot load fails the test.

```sh
EPOCH_NATIVE_TEST_ENTRY=/path/to/installed/stratifyx/index.js \
  node --test typescript/epoch-sdk/test/native-backtest-read-failures.test.mjs
```

These tests do not establish live authentication, graph deployment, engine job,
or publication compatibility. Those require service acceptance against the
target environment before release.

## File previews and edits

`@epochdevs/epoch-sdk/files` connects to the Platform routes at the normal API
origin. It uses fetch and the packaged Platform-owned contract; native Backend
models remain owned by StratifyX.

```ts
import { PlatformFilesClient } from '@epochdevs/epoch-sdk/files'
const files = new PlatformFilesClient({ apiUrl, token: async () => currentToken() })
const options = await files.editOptions(originalRef)
const latest = options.latest
const saved = await files.save(originalRef, {
  schema_version: 1, request_id: crypto.randomUUID(),
  base_version: latest.version,
  base_content_sha256: latest.file.content_sha256!,
  edit: { kind: 'text', content: '# Updated notes\n' },
})
```

Inspect `options.kind` before choosing an editor. Cell saves support CSV, TSV,
JSONL, Parquet and XLSX with tagged string/number/boolean/null values; numbers
are exact lexical strings. Row indexes are zero based and exclude the header.
Each change may name its worksheet. Use `grid` for bounded typed pages; formulas
are read-only and their cached results are not recalculated.

The Space placement keeps its original reference. `latest` resolves a saved
version; `history` pages newest first (including Original, version 0). Retain
`saved.file.file_ref` to pin downloads, study inputs or citations. Reads of an
original reference continue to return the upload's bytes. `preview` returns the
conversion state; `content(ref, {preview:true, byteRange:'bytes=0-65535'})` returns
a streamed Response, including status and range/ETag headers.

Saves are never automatically retried. Keep the exact request/body and ID after
an uncertain result and retry explicitly. A stale base or reused request ID is
a `PlatformFileError` with its server code. Keep the draft until resolved; do not
silently create a new ID or merge another writer's changes. No operation starts
AI or writes back to a connected provider. The application owns token renewal
and clearing drafts/cache when the signed-in account changes.

`imagePreview(ref)` opts into separately paged PNG previews for HEIC/HEIF and
TIFF. A ready manifest lists each page's number, dimensions, byte size and SHA-256.
`content(ref, {imagePage: 2})` streams one page. The ordinary PDF `preview` method
retains its existing response contract. No conversion is requested at upload.

Native source reads are available on `PlatformFilesClient` from `@epochdevs/epoch-sdk/files`: call `beginDocumentRead(fileRef)` only for an explicit read request, then `documentRead(readRef)`, `documentContent(documentVersionRef)` or `documentPassage(documentVersionRef, blockRef)`. The response types preserve optional exact original-byte positions and heading/attachment metadata. Decoded HTML and email blocks may omit byte positions; their block citations still resolve. These methods validate response identities and positions and do not retry requests automatically.

Weekly allowance refusals use HTTP 403, code `USAGE_LIMIT_REACHED`, and are never
retried. Catch `UsageLimitReached` from `@epochdevs/epoch-sdk/api` to read `meter`
and `resetsAt`. Wait loops and event streams stop on that exception.

Completed studies may have empty text with optional `ai_text` metadata:
`{ status: "skipped", reason: "usage_limit", resets_at: "..." }`. Their computed
results remain available. New v1 readers declare `Epoch-Features:
ai-text-skipped-v1`; older clients receive empty text without the new members.

## Platform sharing controls

The generated sharing client is available as a separate import. It uses Platform's
source-owned contract and the same operation names as the native sharing client.
These examples use a signed-in owner's token; the existing Terminal public viewer
continues to use its existing resolver.

```js
import { EpochSharesClient } from '@epochdevs/epoch-sdk/shares-api'
const platform = new EpochSharesClient({ environment: 'https://api.dev.epoch.trade', token })
const shares = platform.studiesShares
const history = await shares.listPublishedShareVersions(shareId)
await shares.changeWhoCanOpenAShareLink(shareId, {
  expectedAccessVersion: lastRead.accessVersion,
  audience: 'named_subjects', subjects: ['reader@example.com'],
}, { maxRetries: 0 })
await shares.selectPublishedShareVersion(shareId, {
  snapshotVersion: selectedVersion, expectedCurrentVersion: currentVersion,
}, { maxRetries: 0 })
const received = await shares.listReceivedThreadShares()
```

On 409, refetch before asking the owner to apply the change again. Do not retry with
an updated version automatically. An unavailable history entry carries `reason`
instead of counts; only an entry with `available: true` can be selected. The
client does not publish updates automatically or send invitation emails.

Import `@epochdevs/epoch-sdk/shares-api/core/fetcher` to wrap the generated fetcher
with an application's existing authentication handling, as for the Files client.
