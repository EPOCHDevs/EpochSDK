import Ajv from 'ajv/dist/2020.js'
import addFormats from 'ajv-formats'
import contract from './platform-monitoring.openapi.json' with { type: 'json' }

const ajv = new Ajv({ strict: true })
addFormats(ajv)
ajv.addVocabulary(['components', 'discriminator'])
ajv.addSchema({ $id: 'platform-monitoring', components: contract.components })
const validators = new Map(['CreateForwardSession', 'ForwardApproval', 'ForwardSession'].map(name =>
  [name, ajv.compile({ $ref: `platform-monitoring#/components/schemas/${name}` })]))
function verify(name, value) {
  if (!validators.get(name)(value)) throw new TypeError(`Invalid Platform ${name}`)
  return value
}
export class ForwardSessionHTTPError extends Error {
  constructor(status, message) { super(message); this.name = 'ForwardSessionHTTPError'; this.status = status }
}
export class ForwardSessionClient {
  #base
  #token
  #fetch
  constructor({ baseUrl, token, fetch: transport = globalThis.fetch }) {
    const origin = new URL(baseUrl)
    if (origin.protocol !== 'https:' && !(origin.protocol === 'http:' && ['localhost','127.0.0.1','[::1]'].includes(origin.hostname))) throw new TypeError('Invalid Platform origin')
    if (origin.pathname !== '/' || origin.search || origin.hash || origin.username || origin.password) throw new TypeError('Invalid Platform origin')
    if (typeof token !== 'string' && typeof token !== 'function') throw new TypeError('A bearer token provider is required')
    this.#base = origin; this.#token = token; this.#fetch = transport === globalThis.fetch ? transport.bind(globalThis) : transport
  }
  async #request(monitor, method, suffix, body, signal) {
    if (typeof monitor !== 'string' || !/^[a-f0-9]{32}$/.test(monitor)) throw new TypeError('Invalid monitor ID')
    signal?.throwIfAborted()
    const token = typeof this.#token === 'function' ? await this.#token() : this.#token
    if (typeof token !== 'string' || !token || /\s/.test(token)) throw new TypeError('Invalid bearer token')
    signal?.throwIfAborted()
    const response = await this.#fetch(new URL(`/api/v1/monitoring/monitors/${monitor}/forward-session${suffix}`, this.#base), {
      method, redirect: 'error', headers: { Authorization: `Bearer ${token}`, ...(body === undefined ? {} : { 'Content-Type': 'application/json' }) },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }), ...(signal ? { signal } : {}),
    })
    if (!response.ok) throw new ForwardSessionHTTPError(response.status, `Forward session request failed (${response.status})`)
    const value = verify('ForwardSession', await response.json())
    if (value.monitor_id !== monitor) throw new TypeError('Forward session belongs to another monitor')
    return value
  }
  create(monitor, request, { signal } = {}) { return this.#request(monitor,'POST','',verify('CreateForwardSession',request),signal) }
  read(monitor, { signal } = {}) { return this.#request(monitor,'GET','',undefined,signal) }
  changeApproval(monitor, approval, { signal } = {}) { return this.#request(monitor,'PATCH','',verify('ForwardApproval',approval),signal) }
  pause(monitor, { signal } = {}) { return this.#request(monitor,'POST','/pause',undefined,signal) }
  resume(monitor, { signal } = {}) { return this.#request(monitor,'POST','/resume',undefined,signal) }
  stop(monitor, { signal } = {}) { return this.#request(monitor,'POST','/stop',undefined,signal) }
}
