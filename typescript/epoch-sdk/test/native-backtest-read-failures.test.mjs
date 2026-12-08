import assert from "node:assert/strict"
import test from "node:test"
import { pathToFileURL } from "node:url"

function nativeEntry() {
  if (process.env.EPOCH_NATIVE_TEST_ENTRY)
    return pathToFileURL(process.env.EPOCH_NATIVE_TEST_ENTRY).href
  try {
    return import.meta.resolve("@epoch/stratifyx")
  } catch (error) {
    if (error?.code !== "ERR_MODULE_NOT_FOUND") throw error
  }
}

const entry = nativeEntry()
const { StratifyXClient, StratifyXError } = entry ? await import(entry) : {}
const requireNative = { skip: entry ? false : "Set EPOCH_NATIVE_TEST_ENTRY to an installed Native SDK." }

const execution = "controlled-execution"
const token = "fixture-only"
const timestamp = "2026-12-08T00:00:00Z"
const conflict = { error: "BadRequest", message: "The accepted run generation changed", timestamp }
const outage = { error: "InternalServerError", message: "The accepted run chart metadata is invalid", timestamp }
const json = (status, body) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
})

function observe(calls, input, init) {
  const request = new Request(input, init)
  const url = new URL(request.url)
  calls.push({
    method: request.method, path: url.pathname, query: Object.fromEntries(url.searchParams),
    credential: request.headers.get("Authorization"),
  })
}

for (const resource of ["orders", "positions"]) {
  test(`Native ${resource} preserves 409 and an explicit fresh read replaces the old page`, requireNative, async (t) => {
    const client = new StratifyXClient({ baseUrl: "https://native.invalid", token })
    const calls = []
    let generation = "first"
    t.mock.method(globalThis, "fetch", async (input, init) => {
      observe(calls, input, init)
      if (generation === "conflict") return json(409, conflict)
      return json(200, {
        items: [{ index: 25, quantity: generation === "first" ? 2 : 12 }],
        page: 2,
        total_pages: 4,
      })
    })
    const query = { page: 2, sortKey: "quantity", sortDirection: "desc" }
    const read = (requestOptions) => (resource === "orders"
      ? client.studiesOrders.getOrdersTabularJson(execution, query, requestOptions)
      : client.studiesPositions.getPositionsTabularJson(execution, query, requestOptions))
    const first = await read()

    generation = "conflict"
    await assert.rejects(async () => await read(), error => {
      assert.ok(error instanceof StratifyXError)
      assert.equal(error.statusCode, 409)
      assert.deepEqual(error.body, conflict)
      return true
    })
    assert.equal(calls.length, 2)

    generation = "second"
    const fresh = await read({ maxRetries: 0 })
    assert.deepEqual(first, { items: [{ index: 25, quantity: 2 }], page: 2, totalPages: 4 })
    assert.deepEqual(fresh, { items: [{ index: 25, quantity: 12 }], page: 2, totalPages: 4 })
    const expected = {
      method: "GET",
      path: `/api/v1/studies/executions/${execution}/${resource}`,
      query: { page: "2", sort_key: "quantity", sort_direction: "desc" },
      credential: `Bearer ${token}`,
    }
    assert.deepEqual(calls, [expected, expected, expected])
  })
}

test("Native metadata preserves persistent 503 through bounded default retries", requireNative, async (t) => {
  const client = new StratifyXClient({ baseUrl: "https://native.invalid", token })
  const calls = []
  t.mock.method(globalThis, "fetch", async (input, init) => {
    observe(calls, input, init)
    return json(503, outage)
  })
  await assert.rejects(async () => await client.studiesAnalytics.getAnalyticsMetadata(execution), error => {
    assert.ok(error instanceof StratifyXError)
    assert.equal(error.statusCode, 503)
    assert.deepEqual(error.body, outage)
    return true
  })
  const expected = {
    method: "GET", path: `/api/v1/studies/executions/${execution}/analytics/metadata`, query: {},
    credential: `Bearer ${token}`,
  }
  assert.deepEqual(calls, [expected, expected, expected])
})
