import Ajv from "ajv/dist/2020.js"
import addFormats from "ajv-formats"
import bundle from "./schemas.generated.json" with { type: "json" }
import { SdkContractRunRequest } from "@epoch/stratifyx/serialization/types/SdkContractRunRequest.js"
import { ResearchResponseRecord } from "@epoch/stratifyx/serialization/types/ResearchResponseRecord.js"
import { SdkContractRunParameters } from "@epoch/stratifyx/serialization/types/SdkContractRunParameters.js"
import { compileJsonSchema } from "./json-schema.js"

export class EpochError extends Error {
  constructor(code, message, details = {}) {
    super(message)
    this.name = "EpochError"
    this.code = code
    this.details = details
  }
}

export function invariant(condition, message, code = "INVALID_STATE") {
  if (!condition) throw new EpochError(code, message)
}

const validator = () => {
  const ajv = new Ajv({ strict: false, strictNumbers: true, allErrors: true })
  addFormats(ajv)
  return ajv
}
const ajv = validator()
ajv.addSchema(bundle.request)
ajv.addSchema(bundle.response)
const requestValidator = ajv.compile({ $ref: `${bundle.request.$id}#/components/schemas/RunRequest` })
const parametersValidator = ajv.compile({ $ref: `${bundle.request.$id}#/components/schemas/RunParameters` })
const responseValidator = ajv.getSchema(bundle.response.$id)

function validate(check, value) {
  if (check(value)) return
  const issues = check.errors.map((error) => ({
    path: error.instancePath || "/",
    message: error.message || "Invalid value",
  }))
  throw new EpochError("VALIDATION_ERROR", issues.map(e => `${e.path}: ${e.message}`).join("; "), { issues })
}

function unwrap(result) {
  invariant(result.ok, result.errors?.map(e => `${e.path.join(".")}: ${e.message}`).join("; ") || "Invalid native value", "VALIDATION_ERROR")
  return result.value
}

export function canonical(value) {
  if (Array.isArray(value)) return JSON.stringify(value.map(item => JSON.parse(canonical(item))))
  if (value !== null && typeof value === "object") {
    return JSON.stringify(Object.fromEntries(Object.keys(value).sort().filter(key => value[key] !== undefined)
      .map(key => [key, JSON.parse(canonical(value[key]))])))
  }
  return JSON.stringify(value)
}

/** The returned column owns the effective nullability. A legacy result may have
 * materialized false when the caller omitted the field under the old default. */
function columnsMatch(expected, actual) {
  return expected.length === actual.length && expected.every((wanted, index) => {
    const returned = { ...actual[index], nullable: actual[index].nullable ?? true }
    return canonical({ ...wanted, nullable: wanted.nullable ?? returned.nullable }) === canonical(returned)
  })
}

export function declarationsMatch(expected, actual, outputs) {
  return expected.length === actual.length && expected.every((wanted, index) => {
    const returned = actual[index]
    if (wanted.type === "table" && returned.type === "table") {
      const { schema: wantedColumns, ...wantedMetadata } = wanted
      const { schema: returnedColumns, ...returnedMetadata } = returned
      const output = outputs.find(value => value.name === wanted.name)
      // An omitted saved declaration cannot erase an explicit caller constraint.
      return canonical(wantedMetadata) === canonical(returnedMetadata) &&
        columnsMatch(wantedColumns, returnedColumns) &&
        output?.type === "table" && columnsMatch(wantedColumns, output.schema)
    }
    const normalize = output => output.type === "text" ? { ...output, format: output.format ?? "plain" } : output
    return canonical(normalize(wanted)) === canonical(normalize(returned))
  })
}

export function validateRequest(request) {
  validate(requestValidator, request)
  if (request.parameters) parseParameters(request.parameters)
  invariant(!request.auto_ingest, "Automatic ingestion is outside the research workflow.", "VALIDATION_ERROR")
  invariant(request.study_id === undefined && request.source_execution_id === undefined,
    "Use execute() with a saved study reference for prepared work.", "VALIDATION_ERROR")
  invariant(new Set(request.outputs.map(o => o.name)).size === request.outputs.length,
    "Output names must be unique.", "VALIDATION_ERROR")
  for (const output of request.outputs) {
    if (output.type === "table") invariant(new Set(output.schema.map(c => c.name)).size === output.schema.length,
      `Table ${output.name}: column names must be unique.`, "VALIDATION_ERROR")
    if (output.type === "json") {
      try { compileJsonSchema(output.schema, validator()) }
      catch (error) { throw new EpochError("VALIDATION_ERROR", `JSON output ${output.name}: ${error.message}`) }
    }
  }
  return request
}

export const parseRequest = request => unwrap(SdkContractRunRequest.parse(validateRequest(request)))
export const requestToWire = request => unwrap(SdkContractRunRequest.json(request))
// Historical attribution is read-only metadata, never a reusable plan option.
const savedAnswer = response => {
  const saved = Object.fromEntries(Object.entries(response)
    .filter(([key]) => key !== "responsePlan" && key !== "response_plan"))
  if (Object.hasOwn(saved, "reuse_limitation")) {
    saved.reuseLimitation = saved.reuse_limitation
    delete saved.reuse_limitation
  }
  // New native clients retain this removed wire member as an unknown snake-case key.
  if (response.responsePlan != null || response.response_plan != null) saved.reuseLimitation = "retired_response_plan"
  return saved
}
export const responseToWire = response => {
  const saved = savedAnswer(response)
  const { reuseLimitation, researchRequestId, sources, ...native } = saved
  const wire = unwrap(ResearchResponseRecord.json(native))
  // Preserve the source-owned field across an older generated client too.
  if (reuseLimitation != null) wire.reuse_limitation = reuseLimitation
  if (researchRequestId !== undefined) wire.research_request_id = researchRequestId
  if (sources !== undefined) wire.sources = sources.map(source => ({
    execution_id: source.executionId, native_request_id: source.nativeRequestId,
    output_version: source.outputVersion, output_sha256: source.outputSha256,
  }))
  return wire
}
export const parametersToWire = parameters => unwrap(SdkContractRunParameters.json(parameters))
export function parseParameters(parameters) {
  validate(parametersValidator, parameters)
  const period = parameters.period
  invariant(!period?.start || !period.end || period.start <= period.end,
    "The start date must not follow the end date.", "VALIDATION_ERROR")
  return unwrap(SdkContractRunParameters.parse(parameters))
}

export function validateResponse(response) {
  const { sources, research_request_id: _researchRequestId, ...wire } = responseToWire(response)
  validate(responseValidator, wire)
  const { declarations, outputs } = wire.content
  invariant(new Set(declarations.map(o => o.name)).size === declarations.length &&
    new Set(outputs.map(o => o.name)).size === outputs.length && outputs.length === declarations.length,
  "Saved output names do not match the declarations.", "OUTPUT_VALIDATION_FAILED")
  for (const declaration of declarations) {
    const output = outputs.find(o => o.name === declaration.name)
    invariant(output?.type === declaration.type, `Missing or incompatible output: ${declaration.name}`, "OUTPUT_VALIDATION_FAILED")
    if (output.type === "text") invariant(output.format === (declaration.format ?? "plain"),
      `Text format changed for ${output.name}.`, "OUTPUT_VALIDATION_FAILED")
    if (output.type === "json") {
      const check = compileJsonSchema(declaration.schema, validator())
      invariant(check(output.value), `JSON output ${output.name} does not match its schema.`, "OUTPUT_VALIDATION_FAILED")
    }
    if (output.type === "table") {
      invariant(columnsMatch(declaration.schema, output.schema),
        `Table ${output.name} has a different column schema.`, "OUTPUT_VALIDATION_FAILED")
      if (output.source) invariant((sources ? sources.some(source => source.execution_id === output.source.execution_id) :
        (output.source.execution_id === wire.primary_execution_id && !!wire.study_id)) &&
        output.source.field_ids.length === output.schema.length &&
        new Set(output.source.field_ids).size === output.source.field_ids.length && output.source.field_ids.every(Boolean),
      `Table ${output.name} belongs to another execution or projection.`, "OUTPUT_VALIDATION_FAILED")
      for (const row of output.rows ?? []) {
        invariant(row.length === declaration.schema.length, `Table ${output.name} has an incomplete row.`, "OUTPUT_VALIDATION_FAILED")
        row.forEach((cell, index) => {
          const col = output.schema[index]
          let valid = cell === null ? col.nullable !== false : typeof cell === "string"
          if (cell !== null && col.type === "float64") valid = typeof cell === "number" && Number.isFinite(cell)
          if (cell !== null && col.type === "boolean") valid = typeof cell === "boolean"
          if (cell !== null && col.type === "int64") valid = typeof cell === "string" && /^-?(0|[1-9][0-9]*)$/.test(cell) &&
            BigInt(cell) >= -(2n ** 63n) && BigInt(cell) < 2n ** 63n
          if (cell !== null && ["date", "datetime"].includes(col.type)) {
            const dateCheck = validator().compile({ type: "string", format: col.type === "date" ? "date" : "date-time" })
            valid = dateCheck(cell)
          }
          invariant(valid, `Table ${output.name}: invalid value in ${col.name}.`, "OUTPUT_VALIDATION_FAILED")
        })
      }
    }
  }
  invariant((wire.primary_execution_id === undefined) === (wire.study_id === undefined),
    "The answer has incomplete execution identity.", "OUTPUT_VALIDATION_FAILED")
  if (wire.extension) invariant(wire.extension.execution_id === wire.primary_execution_id && wire.extension.study_id === wire.study_id,
    "The answer differs from its native output provenance.", "OUTPUT_VALIDATION_FAILED")
  return savedAnswer(response)
}

export function operationId(value) {
  invariant(typeof value === "string" && /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/.test(value),
    "Use an operation ID of 1–128 letters, numbers, hyphens or underscores, starting with a letter or number.", "VALIDATION_ERROR")
  return value
}

export function statusCode(error) { return error?.statusCode ?? error?.status ?? error?.response?.status }
export function throwNativeError(record) {
  if (record.error) throw new EpochError(record.error.error.code, record.error.error.message, { record })
}
