import assert from "node:assert/strict"
import test from "node:test"
import { pathToFileURL } from "node:url"
import { readFile } from "node:fs/promises"
import { createRequire } from "node:module"

const entry = process.env.EPOCH_SDK_TEST_ENTRY ? pathToFileURL(process.env.EPOCH_SDK_TEST_ENTRY) : new URL("../index.js", import.meta.url)
const sdk = await import(entry.href)
const native = await import(process.env.EPOCH_NATIVE_TEST_ENTRY ? pathToFileURL(process.env.EPOCH_NATIVE_TEST_ENTRY).href : "@epoch/stratifyx")
const { researchThreadId } = await import(new URL("./research.js", entry).href)
// Platform's Files client (ENG-2819), generated from its contract.
const { EpochFilesClient } = (await import(new URL("./files-api/index.js", entry).href)).default
const { EpochClient, validateRequest, parseRequest, requestToWire, responseToWire, validateResponse } = sdk
const copy = value => JSON.parse(JSON.stringify(value))
const request = () => ({ task: "Explain a concept", context: ["Use supplied facts."], outputs: [
  { name: "answer", type: "text", format: "markdown", instructions: "Be concise." },
] })
const responseId = "rsp_" + "1".repeat(64)
const answer = (req, threadId) => ({ response_id: responseId, request_id: "req_11111111111111111111111111111111",
  thread_id: threadId, version: 1, published_at_ms: 0, sources: [],
  content: { declarations: copy(req.outputs), outputs: [{ name: "answer", type: "text", format: "markdown", value: "Example answer." }] } })
const question = () => ({ id: "interrupt_1", value: { type: "ask_user", tool_call_id: "tool_1", questions: [
  { question: "Which interval?", description: "Choose one.", multi_select: false,
    options: [{ label: "Daily", recommended: true }, { label: "Weekly", recommended: false }] },
] } })

function harness() {
  const calls = []
  const graphCalls = []
  const state = { record: null, response: null, runStatus: "running", interrupts: [], published: null, execution: null, job: null }
  const response = (body, args) => ({ ok: true, body: copy(body), rawResponse: new Response(JSON.stringify(body), { status: 200 }) })
  const fetcher = async args => {
    assert.equal(args.maxRetries, 0, "No implicit retries, including reads")
    const path = new URL(args.url).pathname
    const body = typeof args.body === "string" ? JSON.parse(args.body) : args.body
    calls.push({ path, method: args.method, body: body && copy(body), query: args.queryParameters })
    if (path.startsWith("/api/v1/files/preparations/")) {
      assert.ok(state.datasetBuild)
      if (args.method === "POST") {
        assert.equal(body.review_ref, state.datasetBuild.review.review_ref)
        assert.equal(body.schema_sha256, state.datasetBuild.review.schema_sha256)
        assert.equal(body.result_sha256, state.datasetBuild.result_sha256)
        state.datasetBuild.state = body.action === "discard" ? "discarded" : state.saveStatus ?? "saved"
        if (state.datasetBuild.state === "saved") state.datasetBuild.dataset = {
          dataset_ref: "dataset:" + "e".repeat(64), name: state.datasetBuild.request.name,
          descriptor: state.datasetBuild.review.draft.descriptor, saved_at: "2026-11-02T00:00:00Z", archived: false,
        }
        if (state.lostNativeAck) throw new Error("Lost response")
      }
      return response(state.datasetBuild, args)
    }
    if (path.endsWith("/preview")) return response(state.datasetPreview, args)
    if (path === "/api/v1/integration/requests" && args.method === "POST") {
      if (state.record) {
        if (JSON.stringify(state.record.request) !== JSON.stringify(body.request)) return { ok: false,
          error: { reason: "status-code", statusCode: 409, body: { message: "Changed inputs" } }, rawResponse: new Response(null, { status: 409 }) }
      } else state.record = { request_id: "req_11111111111111111111111111111111", version: 1,
        created_at_ms: 0, updated_at_ms: 0, phase: "accepted", interaction: "interactive", request: body.request,
        operation_id: body.operation_id, launch: body.launch }
      return response(state.record, args)
    }
    if (path.startsWith("/api/v1/integration/requests/")) {
      assert.ok(state.record)
      if (args.method === "PATCH") {
        assert.equal(body.expected_version, state.record.version)
        const { expected_version, failure_graph_run_id, ...patch } = body
        if (patch.error) assert.equal(failure_graph_run_id, state.record.graph_run_id)
        Object.assign(state.record, patch, { version: state.record.version + 1 })
      }
      return response(state.record, args)
    }
    if (path.startsWith("/api/v1/integration/answers/")) return response(state.response, args)
    if (path.startsWith("/api/v1/integration/execution-requests")) {
      assert.ok(state.execution)
      if (args.method === "POST") {
        assert.equal(body.operation_id, state.execution.request.operation_id)
        state.execution.request = copy(body)
      }
      return response(state.execution, args)
    }
    if (path.startsWith("/api/v1/studies/executions/")) return response(state.job, args)
    throw new Error(`Unexpected request ${args.method} ${path}`)
  }
  const backend = new native.StratifyXClient({ baseUrl: "https://backend.invalid", fetcher })
  const files = new EpochFilesClient({ baseUrl: "https://backend.invalid", token: "fixture", fetcher })
  const graph = {
    threads: {
      create: async payload => { graphCalls.push(["threads.create", payload]); return { thread_id: payload.threadId } },
      getState: async () => ({ values: {}, interrupts: [] }),
      getHistory: async (id, options) => {
        graphCalls.push(["history", id, options])
        return [{ values: { authority_turn_id: `user-turn:${state.record.request_id}`,
          ...(state.published ? { published_response: state.published } : {}),
          ...(state.publicationError ? { publication_error: state.publicationError } : {}),
          ...(state.usageLimit ? { usage_limit: state.usageLimit } : {}) }, interrupts: copy(state.interrupts) }]
      },
    },
    runs: {
      create: async (threadId, assistantId, payload) => {
        graphCalls.push(["runs.create", threadId, assistantId, payload])
        state.record.graph_run_id = `run_${graphCalls.filter(c => c[0] === "runs.create").length}`
        state.record.phase = "active"
        if (payload.command) { state.interrupts = []; state.runStatus = "running" }
        return { run_id: state.record.graph_run_id }
      },
      get: async (threadId, runId) => ({ thread_id: threadId, run_id: runId, status: state.runStatus,
        metadata: { epoch_sdk_request_id: state.wrongRequest ?? state.record.request_id } }),
    },
  }
  const researchOperations = new sdk.ResearchOperationsClient({ baseUrl: "https://platform.invalid", token: "fixture", fetcher })
  const client = new EpochClient({ backend, graph, files, researchOperations, pollIntervalMs: 250 })
  return { client, backend, graph, calls, graphCalls, state, finish() {
    state.response = answer(state.record.request, state.record.runtime.thread_id)
    state.record.response_id = state.response.response_id
    state.record.response_version = state.response.version
    state.record.phase = "outputs_recorded"
    state.runStatus = "success"
  } }
}

test("validates the actual task/context/output contract and rejects invalid output definitions", () => {
  assert.deepEqual(requestToWire(parseRequest(request())), request())
  for (const bad of [ { ...request(), task: ["x"] }, { ...request(), context: "x" },
    { ...request(), context: [""] }, { ...request(), outputs: [] },
    { ...request(), outputs: [request().outputs[0], request().outputs[0]] },
    { ...request(), context: null }, { ...request(), auto_ingest: true },
    { ...request(), parameters: { period: { start: "2025-12-31", end: "2024-01-01" } } },
    { ...request(), source_execution_id: "old" },
    { ...request(), outputs: [{ name: "table", type: "table", schema: [{ name: "x", type: "string" }, { name: "x", type: "string" }] }] },
    { ...request(), outputs: [{ name: "data", type: "json", schema: { type: "unknown-type" } }] },
  ]) assert.throws(() => validateRequest(bad))
})

test("does not lose special JSON property keys during native serialization", () => {
  const schema = JSON.parse('{"type":"object","properties":{"__proto__":{"type":"string"},"constructor":{"type":"string"}},"required":["__proto__"],"additionalProperties":false}')
  const value = { ...request(), outputs: [{ name: "data", type: "json", schema }] }
  assert.deepEqual(requestToWire(parseRequest(value)), value)
  assert.equal({}.polluted, undefined)
})

test("JSON Schema validates unused local references and dialects while retaining annotation data", () => {
  const withSchema = schema => ({ ...request(), outputs: [{ name: "data", type: "json", schema }] })
  for (const schema of [
    { $defs: { unused: { $ref: "https://example.test/schema" } }, type: "object" },
    { $defs: { unused: { $ref: "#/$defs/missing" } }, type: "object" },
    { $defs: { unused: { $dynamicRef: "#missing" } }, type: "object" },
    { $defs: { unused: { $schema: "http://json-schema.org/draft-07/schema#" } }, type: "object" },
    { $defs: { unused: { $ref: "#/description" } }, description: "Not a schema" },
    { $defs: { unused: { $ref: "file:///private/schema.json" } } },
    { type: "object", examples: [Infinity] },
  ]) assert.throws(() => validateRequest(withSchema(schema)), e => e.code === "VALIDATION_ERROR")
  for (const schema of [
    false,
    { $schema: "https://json-schema.org/draft/2020-12/schema", type: "object", properties: { "$ref": { type: "string" } }, examples: [{ "$ref": "https://example.test/data" }] },
    { $defs: { node: { type: "object", properties: { child: { $ref: "#/$defs/node" } } } }, $ref: "#/$defs/node" },
    { $id: "https://example.test/root", $defs: { value: { $anchor: "value", type: "number" }, unused: { $ref: "#value" } } },
    { $id: "https://example.test/root", $defs: { child: { $id: "child", $defs: { value: { type: "number" } }, $ref: "#/$defs/value" } } },
    { $defs: { "escaped/~key": { type: "string" }, unused: { $ref: "#/$defs/escaped~1~0key" } } },
  ]) assert.deepEqual(validateRequest(withSchema(schema)), withSchema(schema))
})

test("validates saved output names, types, schemas, JSON values and response pins", async () => {
  const wire = JSON.parse(await readFile(new URL("../../../contracts/research-response.example.json", import.meta.url), "utf8"))
  const parsed = native.serialization.ResearchResponseRecord.parseOrThrow(wire)
  assert.deepEqual(responseToWire(validateResponse(parsed)), wire)
  const missing = copy(wire); missing.content.outputs.pop()
  assert.throws(() => validateResponse(native.serialization.ResearchResponseRecord.parseOrThrow(missing)))
  const wrongJson = copy(wire); wrongJson.content.outputs.find(x => x.type === "json").value.matches = "one"
  assert.throws(() => validateResponse(native.serialization.ResearchResponseRecord.parseOrThrow(wrongJson)))
  const wrongTable = copy(wire); wrongTable.content.outputs.find(x => x.type === "table").schema[0].name = "different"
  assert.throws(() => validateResponse(native.serialization.ResearchResponseRecord.parseOrThrow(wrongTable)))
})

test("research admission uses native models, durable run options, and one graph run on reattach", async () => {
  const h = harness()
  const first = await h.client.run(request(), { operationId: "run-example", wait: false })
  assert.equal(first.status, "in_progress")
  const created = h.calls.find(c => c.method === "POST").body
  assert.deepEqual(created.request, request())
  assert.equal(created.operation_id, "run-example")
  const run = h.graphCalls.find(c => c[0] === "runs.create")[3]
  assert.equal(run.durability, "sync")
  assert.equal(run.multitaskStrategy, "reject")
  assert.equal(run.onCompletion, "keep")
  assert.equal(run.input.sdk_request_id, h.state.record.request_id)
  await h.client.run(request(), { operationId: "run-example", wait: false })
  assert.equal(h.graphCalls.filter(c => c[0] === "runs.create").length, 1)
  await assert.rejects(h.client.run({ ...request(), task: "Changed" }, { operationId: "run-example", wait: false }), e => e.code === "IDEMPOTENCY_CONFLICT")
  assert.equal(h.graphCalls.filter(c => c[0] === "runs.create").length, 1)
})

test("historical saved answers remain readable without a reusable plan field", async () => {
  const wire = JSON.parse(await readFile(new URL("../../../contracts/research-response.example.json", import.meta.url), "utf8"))
  const parsed = native.serialization.ResearchResponseRecord.parseOrThrow(wire)
  parsed.responsePlan = { planId: "rpl_" + "a".repeat(64), version: 1 }
  assert.deepEqual(responseToWire(validateResponse(parsed)), { ...wire, reuse_limitation: "retired_response_plan" })
  assert.equal(Object.hasOwn(validateResponse(parsed), "responsePlan"), false)
  assert.ok(parsed.responsePlan, "reading must not mutate the original object")
})

test("retired plan references fail before starting new work", async () => {
  const h = harness()
  for (const key of ["responsePlan", "response_plan"]) {
    await assert.rejects(h.client.execute({ studyId: "study-1", sourceExecutionId: "source-1", [key]: null },
      { operationId: "retired", period: { start: "2025-01-01" }, wait: false }), /retired/)
  }
  assert.deepEqual(h.calls, [])
  assert.deepEqual(h.graphCalls, [])
})

test("an old server plan operation cannot become an ordinary reusable run", async () => {
  const h = harness()
  h.state.execution = { request_id: "execute-request", created_at_ms: 0, phase: "active", execution_id: "execution-1",
    request: { operation_id: "retired", study_id: "study-1", source_execution_id: "source-1", parameters: {},
      response_plan: { plan_id: "rpl_" + "a".repeat(64), version: 1 } } }
  await assert.rejects(h.client.status("retired", { kind: "execute" }), /retired/)
  await assert.rejects(h.client.readExecutionRequest("retired"), /retired/)
  for (const reportTemplate of [undefined, { requestId: "report-request" }]) {
    await assert.rejects(h.client.execute({ studyId: "study-1", sourceExecutionId: "source-1", reportTemplate },
      { operationId: "retired", period: { start: "2025-01-01" }, wait: false }), /retired/)
  }
  assert.ok(h.calls.every(c => c.method === "GET"))
  assert.deepEqual(h.graphCalls, [])
})

test("deterministic thread identities match Python UUIDv5", async () => {
  assert.equal(await researchThreadId("req_11111111111111111111111111111111"), 'e5007dd1-72eb-5070-b662-9a4f50e9d3ee')
})

test("the real LangGraph client sends the accepted launch contract and does not retry failed mutations", async () => {
  const { Client } = await import(pathToFileURL(createRequire(entry).resolve("@langchain/langgraph-sdk")).href)
  const h = harness()
  const sent = []
  let failLaunch = false
  const graph = new Client({ apiUrl: "https://graph.invalid", apiKey: null, callerOptions: { maxRetries: 0,
    fetch: async (input, init) => {
      const path = new URL(input).pathname
      const body = init?.body ? JSON.parse(init.body) : undefined
      sent.push({ path, method: init?.method ?? "GET", body })
      if (path === "/threads") return Response.json({ thread_id: body.thread_id })
      if (path.endsWith("/runs")) {
        if (failLaunch) return Response.json({ message: "Temporarily unavailable" }, { status: 503 })
        h.state.record.graph_run_id = "native-run"
        return Response.json({ run_id: "native-run", thread_id: h.state.record.runtime.thread_id, status: "running" })
      }
      if (path.endsWith("/runs/native-run")) return Response.json({ status: "interrupted", metadata: { epoch_sdk_request_id: h.state.record.request_id } })
      if (path.endsWith("/history")) return Response.json([{ values: { authority_turn_id: `user-turn:${h.state.record.request_id}` }, interrupts: [question()] }])
      throw new Error(`Unexpected graph path ${path}`)
    },
  } })
  h.client.graph = graph
  const waiting = await h.client.run(request(), { operationId: "run-example", wait: false })
  assert.equal(waiting.status, "needs_input")
  const body = sent.find(c => c.path.endsWith("/runs")).body
  assert.equal(body.assistant_id, "epoch-ai")
  assert.equal(body.multitask_strategy, "reject")
  assert.equal(body.on_completion, "keep")
  assert.equal(body.durability, "sync")
  assert.equal(body.stream_resumable, true)
  assert.deepEqual(sent.find(c => c.path.endsWith("/history")).body.metadata,
    { epoch_sdk_request_id: h.state.record.request_id, epoch_sdk_run_id: "native-run" })
  failLaunch = true
  const before = sent.filter(c => c.path.endsWith("/runs")).length
  await assert.rejects(h.client.resume(waiting, { interrupt_1: { answers: [{ question_index: 0, selected_indices: [0] }] } }, { wait: false }))
  assert.equal(sent.filter(c => c.path.endsWith("/runs")).length, before + 1)
})

test("status observes the exact operation checkpoint and rejects another run's metadata", async () => {
  const h = harness(); await h.client.run(request(), { operationId: "run-example", wait: false })
  h.state.runStatus = "interrupted"; h.state.interrupts = [question()]
  const result = await h.client.status("run-example")
  assert.equal(result.status, "needs_input")
  const history = h.graphCalls.find(c => c[0] === "history")
  assert.deepEqual(history[2].metadata, { epoch_sdk_request_id: h.state.record.request_id, epoch_sdk_run_id: "run_1" })
  assert.equal(h.graphCalls.filter(c => c[0] === "runs.create").length, 1)
  h.state.wrongRequest = "another"
  await assert.rejects(h.client.status("run-example"), /another request/)
})

test("resume validates every current question and sends only the native reply command", async () => {
  const h = harness(); await h.client.run(request(), { operationId: "run-example", wait: false })
  h.state.runStatus = "interrupted"; h.state.interrupts = [question()]
  const waiting = await h.client.status("run-example")
  await assert.rejects(h.client.resume(waiting, {}, { wait: false }), /current interrupt/)
  await assert.rejects(h.client.resume(waiting, { interrupt_1: { answers: [{ question_index: 0, selected_indices: [9] }] } }, { wait: false }), /invalid option/)
  const responses = { interrupt_1: { answers: [{ question_index: 0, selected_indices: [0] }] } }
  await h.client.resume(waiting, responses, { wait: false })
  const run = h.graphCalls.filter(c => c[0] === "runs.create").at(-1)[3]
  assert.equal(run.input, undefined)
  assert.deepEqual(run.command, { resume: responses })
  assert.equal(run.metadata.epoch_sdk_request_id, h.state.record.request_id)
})

test("stale replies cannot resume a different question and completed work cannot be resumed twice", async () => {
  const h = harness(); await h.client.run(request(), { operationId: "run-example", wait: false })
  h.state.runStatus = "interrupted"; h.state.interrupts = [question()]
  const waiting = await h.client.status("run-example")
  h.state.interrupts[0].value.questions[0].question = "A changed question"
  await assert.rejects(h.client.resume(waiting, {}, { wait: false }), e => e.code === "STALE_QUESTION")
  h.finish()
  const result = await h.client.resume(waiting, {}, { wait: false })
  assert.equal(result.status, "succeeded")
  assert.equal(h.graphCalls.filter(c => c[0] === "runs.create").length, 1)
})

test("completion reads the pinned response and rejects mismatched output declarations", async () => {
  const h = harness(); await h.client.run(request(), { operationId: "run-example", wait: false }); h.finish()
  const result = await h.client.status("run-example")
  assert.equal(result.response.version, 1)
  assert.equal(h.calls.at(-1).path, "/api/v1/integration/answers/" + responseId + "/versions/1")
  h.state.response.content.declarations[0].instructions = "Different instructions"
  await assert.rejects(h.client.status("run-example"), /declarations differ/)
})

test("normalized retired answers remain readable but never supply ordinary replay", async () => {
  for (const legacy of ["normalized", "current"]) {
    const h = harness()
    await h.client.run(request(), { operationId: "old-research", wait: false })
    h.finish()
    h.state.response.primary_execution_id = "old-execution"
    h.state.response.study_id = "old-study"
    h.state.record.current_execution_id = "old-execution"
    if (legacy === "normalized") h.state.response.reuse_limitation = "retired_response_plan"
    else {
      h.state.response.sources = [{ execution_id: "old-execution", native_request_id: "req_" + "a".repeat(32),
        output_version: 1, output_sha256: "b".repeat(64) }]
      h.state.job = { id: "old-execution", definition_id: "old-study", created_at: 0, status: "completed",
        execution_type: "research", visibility: "primary" }
    }
    const result = await h.client.status("old-research")
    assert.equal(result.status, "succeeded")
    if (legacy === "current") assert.ok(result.reusableStudy)
    else {
      assert.equal(result.reusableStudy, undefined)
      assert.equal(responseToWire(result.response).reuse_limitation, "retired_response_plan")
      const before = h.calls.filter(c => c.method === "POST").length
      await assert.rejects(h.client.execute("old-research", { operationId: "no-replay", period: { start: "2025-01-01" } }), /no reusable saved study/)
      assert.equal(h.calls.filter(c => c.method === "POST").length, before)
    }
  }
})

test("an uncommitted checkpoint cannot publish or launch another graph run", async () => {
  const h = harness(); await h.client.run(request(), { operationId: "run-example", wait: false })
  h.state.response = answer(h.state.record.request, h.state.record.runtime.thread_id)
  h.state.published = { response_id: h.state.response.response_id, request_id: h.state.response.request_id,
    thread_id: h.state.response.thread_id, version: 1 }
  h.state.runStatus = "success"
  await assert.rejects(h.client.status("run-example"), error => error.code === "OUTPUT_VALIDATION_FAILED")
  assert.equal(h.state.record.response_version, undefined)
  assert.equal(h.calls.at(-1).body.failure_graph_run_id, "run_1")
  assert.equal(h.graphCalls.filter(c => c[0] === "runs.create").length, 1)
})

test("read rejects a different response identity or revision without mutation", async () => {
  const h = harness(); h.state.response = answer(request(), "thread")
  await assert.rejects(h.client.read("rsp_" + "2".repeat(64), { version: 1 }), /different answer revision/)
  await assert.rejects(h.client.read(responseId, { version: 2 }), /different answer revision/)
  assert.ok(h.calls.every(c => c.method === "GET"))
})

test("aborting observation never cancels or resubmits admitted work", async () => {
  const h = harness(); const controller = new AbortController()
  await assert.rejects(h.client.run(request(), { operationId: "run-example", signal: controller.signal,
    onStatus: () => controller.abort() }), e => e.name === "AbortError")
  assert.equal(h.graphCalls.filter(c => c[0] === "runs.create").length, 1)
  assert.equal(h.state.runStatus, "running")
})

test("prepared execution keeps captured options and waits for required output publication", async () => {
  const h = harness()
  h.state.execution = { request_id: "execute-request", created_at_ms: 0, phase: "accepted", execution_id: "execution-1",
    request: { operation_id: "execute-example", study_id: "study-1", source_execution_id: "source-1",
      parameters: { period: { start: "2025-01-01", end: "2025-12-31" }, execution: { cash: 50000, currency: "USD" } } } }
  h.state.job = { id: "execution-1", definition_id: "study-1", created_at: 0, execution_type: "research", status: "running" }
  await h.client.execute({ studyId: "study-1", sourceExecutionId: "source-1" }, { operationId: "execute-example", period: { start: "2025-01-01", end: "2025-12-31" }, wait: false })
  const created = h.calls.find(c => c.path === "/api/v1/integration/execution-requests" && c.method === "POST")
  assert.equal(created.body.parameters.execution.cash, 50000)
  const beforeRead = h.calls.length
  const accepted = await h.client.readExecutionRequest("execute-example")
  assert.equal(accepted.reference.sourceExecutionId, "source-1")
  assert.equal(accepted.parameters.execution.cash, 50000)
  assert.ok(h.calls.slice(beforeRead).every(c => c.method === "GET"))
  h.state.job.status = "completed"; h.state.execution.execution_status = "Completed"; h.state.execution.response_phase = "active"
  assert.equal((await h.client.status("execute-example", { kind: "execute" })).status, "in_progress")
  h.state.execution.response_phase = "failed"
  await assert.rejects(h.client.status("execute-example", { kind: "execute" }), e => e.code === "OUTPUT_VALIDATION_FAILED")
})


const reviewFixture = JSON.parse(await readFile(new URL("../../../python/epoch-sdk/tests/fixtures/document-review/build-review.json", import.meta.url), "utf8"))
const previewFixture = JSON.parse(await readFile(new URL("../../../python/epoch-sdk/tests/fixtures/document-review/preview.json", import.meta.url), "utf8"))
const resultDecision = (operation, action) => ({ type: "dataset_review", stage: "review", action,
  preparation_ref: operation.preparation_ref, attempt: operation.attempt, review_ref: operation.review.review_ref,
  result_sha256: operation.result_sha256, schema_sha256: operation.review.schema_sha256 })
async function reviewHarness() {
  const h = harness()
  await h.client.run(request(), { operationId: "dataset-review", wait: false })
  h.state.datasetBuild = copy(reviewFixture); h.state.datasetPreview = copy(previewFixture)
  h.state.interrupts = [{ id: "dataset-one", value: { type: "dataset_review", stage: "review",
    tool_call_id: "prepare-one", operation: copy(reviewFixture), can_edit: true } }]
  h.state.runStatus = "interrupted"
  return { ...h, waiting: await h.client.status("dataset-review") }
}

for (const action of ["save", "decline"]) test(`dataset ${action} confirms the native outcome before the same agent resumes`, async () => {
  const h = await reviewHarness()
  assert.equal(h.waiting.status, "needs_input")
  assert.equal(h.state.datasetBuild.dataset, undefined)
  const before = h.graphCalls.filter(c => c[0] === "runs.create").length
  await h.client.resume(h.waiting, { "dataset-one": resultDecision(reviewFixture, action) }, { wait: false })
  assert.equal(h.state.datasetBuild.state, action === "save" ? "saved" : "discarded")
  assert.equal(h.calls.filter(c => c.path.endsWith("/actions")).length, 1)
  assert.equal(h.graphCalls.filter(c => c[0] === "runs.create").length, before + 1)
})

test("unknown dataset Save blocks competing decisions and never repeats extraction", async () => {
  const h = await reviewHarness(); h.state.saveStatus = "saving"
  const before = h.graphCalls.filter(c => c[0] === "runs.create").length
  await assert.rejects(h.client.resume(h.waiting, { "dataset-one": resultDecision(reviewFixture, "save") }, { wait: false }), /not confirmed/)
  await assert.rejects(h.client.resume(h.waiting, { "dataset-one": resultDecision(reviewFixture, "decline") }, { wait: false }), /unavailable|not confirmed/)
  assert.equal(h.calls.filter(c => c.path.endsWith("/actions")).length, 1)
  assert.equal(h.graphCalls.filter(c => c[0] === "runs.create").length, before)
})

test("lost native Save acknowledgement reconciles retained bytes and sends no second Save", async () => {
  const h = await reviewHarness(); h.state.lostNativeAck = true
  await h.client.resume(h.waiting, { "dataset-one": resultDecision(reviewFixture, "save") }, { wait: false })
  assert.equal(h.state.datasetBuild.state, "saved")
  assert.equal(h.calls.filter(c => c.path.endsWith("/actions")).length, 1)
})

test("stale schema decisions fail before native or graph mutation", async () => {
  const h = await reviewHarness(); const before = h.calls.length
  const answer = resultDecision(reviewFixture, "save"); answer.schema_sha256 = "f".repeat(64)
  await assert.rejects(h.client.resume(h.waiting, { "dataset-one": answer }, { wait: false }), /changed/)
  assert.ok(h.calls.slice(before).every(c => c.method === "GET"))
})

test("expired dataset reviews remain observable and continue without another native decision", async () => {
  const h = await reviewHarness()
  h.state.datasetBuild.state = "expired"; h.state.datasetBuild.review.allowed_actions = []
  const current = await h.client.status("dataset-review")
  assert.equal(current.interrupts[0].value.operation.state, "expired")
  await h.client.resume(current, { "dataset-one": resultDecision(h.state.datasetBuild, "continue") }, { wait: false })
  assert.equal(h.calls.filter(c => c.path.endsWith("/actions")).length, 0)
})


test("a normally ended quota turn raises guidance without a native failure write", async () => {
  const { UsageLimitReached } = await import(new URL("./api.js", entry).href)
  const h = harness()
  await h.client.run(request(), { operationId: "quota", wait: false })
  h.state.runStatus = "success"
  h.state.usageLimit = { meter: "assistant", state: "reached", resets_at: "2099-11-23T00:00:00Z", question_message_id: h.state.record.request_id }
  const before = h.calls.length
  await assert.rejects(h.client.status("quota"), error => error instanceof UsageLimitReached && !error.retryable && error.meter === "assistant")
  assert.ok(h.calls.slice(before).every(call => call.method === "GET"))
  assert.equal(h.graphCalls.filter(call => call[0] === "runs.create").length, 1)
})

test('an unexpected one-shot pause persists a terminal Platform failure', async () => {
  const h = harness()
  await h.client.run(request(), { operationId: 'no-ask', wait: false })
  h.state.record.interaction = 'one_shot'
  h.state.runStatus = 'interrupted'; h.state.interrupts = [question()]
  await assert.rejects(h.client.status('no-ask'), error => error.code === 'EXECUTION_FAILED')
  assert.equal(h.state.record.error.error.code, 'EXECUTION_FAILED')
  const writes = h.calls.filter(call => call.method === 'PATCH' && call.body?.error).length
  await assert.rejects(h.client.status('no-ask'), error => error.code === 'EXECUTION_FAILED')
  assert.equal(h.calls.filter(call => call.method === 'PATCH' && call.body?.error).length, writes)
})

test('checkpoint clarification default nulls become omission-only terminal guidance', async () => {
  const h = harness()
  await h.client.run(request(), { operationId: 'missing-options', wait: false })
  h.state.record.interaction = 'one_shot'; h.state.runStatus = 'success'
  h.state.publicationError = { code: 'CLARIFICATION_REQUIRED', message: 'Neither option was supplied.', retryable: false,
    gaps: [{ description: 'The options are missing.', field: null }],
    questions: [{ question: 'Which options?', options: null, recommended_option: null }],
    recommended_task: 'Provide both options.', data_requirements: null, access_requirements: null, meter: null, resets_at: null }
  const before = copy(h.state.publicationError)
  await assert.rejects(h.client.status('missing-options'), error => error.code === 'CLARIFICATION_REQUIRED')
  assert.deepEqual(h.state.record.error.error.questions, [{ question: 'Which options?' }])
  assert.deepEqual(h.state.record.error.error.gaps, [{ description: 'The options are missing.' }])
  assert.deepEqual(h.state.publicationError, before)
})

function nullableResponse(req, threadId, returned, row) {
  const wire = answer(req, threadId)
  wire.content.outputs = [{
    type: "table", name: "measurements",
    schema: [{ name: "value", type: "float64", ...(returned === undefined ? {} : { nullable: returned }) }],
    rows: [[row]],
  }]
  return wire
}

function nullableRequest(nullable) {
  return { ...request(), outputs: [{
    name: "measurements", type: "table",
    schema: [{ name: "value", type: "float64", ...(nullable === undefined ? {} : { nullable }) }],
  }] }
}

test("validates the returned table's nullability with the RC149 default and historical materialization", () => {
  for (const [requested, returned, row, accepted] of [
    [undefined, undefined, null, true],
    [undefined, true, null, true],
    [undefined, false, 3, true],
    [undefined, false, null, false],
    [false, false, 3, true],
    [false, false, null, false],
    [false, undefined, 3, false],
    [false, true, 3, false],
    [true, false, 3, false],
    [true, undefined, null, true],
  ]) {
    const wire = nullableResponse(nullableRequest(requested), "thread", returned, row)
    const { sources, ...body } = wire
    const parsed = { ...native.serialization.ResearchResponseRecord.parseOrThrow(body), sources }
    if (accepted) {
      assert.deepEqual(responseToWire(validateResponse(parsed)), wire)
    } else {
      assert.throws(() => validateResponse(parsed), e => e.code === "OUTPUT_VALIDATION_FAILED")
    }
  }
})

test("completed research with omitted nullability accepts the exact saved historical or new declaration", async () => {
  for (const [asked, accepted, valid] of [[undefined, false, true], [undefined, true, true], [false, true, false], [true, false, false]]) {
    const h = harness()
    await h.client.run(nullableRequest(asked), { operationId: "nullable-research", wait: false })
    h.finish()
    h.state.response = nullableResponse(nullableRequest(accepted), h.state.record.runtime.thread_id, accepted, accepted ? null : 5)
    if (valid) assert.equal((await h.client.status("nullable-research")).status, "succeeded")
    else await assert.rejects(h.client.status("nullable-research"), /declarations differ/)
  }
})

test("an omitted saved declaration cannot relax the original explicit nullable column", async () => {
  for (const [asked, saved, returned, valid] of [
    [true, undefined, false, false],
    [false, undefined, true, false],
    [undefined, undefined, false, true],
    [true, undefined, true, true],
  ]) {
    const h = harness()
    await h.client.run(nullableRequest(asked), { operationId: "nullable-reconnect", wait: false })
    h.finish()
    h.state.response = nullableResponse(nullableRequest(saved), h.state.record.runtime.thread_id, returned, 5)
    if (valid) assert.equal((await h.client.status("nullable-reconnect")).status, "succeeded")
    else await assert.rejects(h.client.status("nullable-reconnect"), e => e.code === "OUTPUT_VALIDATION_FAILED")
  }
})

test("source-backed mixed-nullability tables preserve annotations, field order and source identity", () => {
  const req = { ...request(), outputs: [{
    name: "measurements", type: "table",
    schema: [
      { name: "first", type: "float64", nullable: true, unit: "USD", description: "First value" },
      { name: "second", type: "int64", nullable: false },
      { name: "third", type: "string" },
    ],
  }] }
  const wire = answer(req, "thread")
  wire.primary_execution_id = "execution"
  wire.study_id = "study"
  wire.sources = [{ execution_id: "execution", native_request_id: "req_" + "a".repeat(32),
    output_version: 1, output_sha256: "b".repeat(64) }]
  const output = { name: "measurements", type: "table", schema: copy(req.outputs[0].schema),
    source: { execution_id: "execution", table: "accepted", field_ids: ["f", "s", "t"], row_count: 3 } }
  output.schema[2].nullable = false
  wire.content.outputs = [output]
  const parse = value => {
    const { sources, ...nativeBody } = value
    const parsed = native.serialization.ResearchResponseRecord.parseOrThrow(nativeBody)
    return { ...parsed, sources: sources.map(source => ({ executionId: source.execution_id,
      nativeRequestId: source.native_request_id, outputVersion: source.output_version, outputSha256: source.output_sha256 })) }
  }
  assert.deepEqual(responseToWire(validateResponse(parse(wire))), wire)
  for (const alter of [
    value => { value.schema[0].nullable = false },
    value => { value.schema[0].unit = "EUR" },
    value => { value.schema[0].description = "Changed" },
    value => { value.schema.reverse() },
    value => { value.source.execution_id = "foreign" },
    value => { value.source.field_ids = ["f", "f", "t"] },
  ]) {
    const changed = copy(wire)
    alter(changed.content.outputs[0])
    assert.throws(() => validateResponse(parse(changed)), e => e.code === "OUTPUT_VALIDATION_FAILED")
  }
})
