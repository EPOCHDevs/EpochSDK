import { readFile, writeFile } from 'node:fs/promises'
import { compile } from 'json-schema-to-typescript'

const source = new URL('../../contracts/platform-monitoring.openapi.json', import.meta.url)
const bytes = await readFile(source, 'utf8')
const document = JSON.parse(bytes)
if (document['x-epoch-contract-owner'] !== 'EpochPlatform') throw new Error('Expected Platform monitoring contract')
const names = ['CreateForwardSession', 'ForwardSession', 'ForwardApproval']
const definitions = Object.fromEntries(names.map(name => [name, document.components.schemas[name]]))
const schema = { $schema: 'https://json-schema.org/draft/2020-12/schema', title: 'ForwardWire', type: 'object',
  properties: Object.fromEntries(names.map(name => [name, { $ref: `#/definitions/${name}` }])), definitions, additionalProperties: false }
const text = JSON.stringify(schema, null, 2) + '\n'
const output = await compile(schema, 'ForwardWire', { bannerComment: '/* Generated from the Platform monitoring OpenAPI. Do not edit. */', additionalProperties: false })
const artifacts = [[new URL('../../contracts/forward-wire.schema.json', import.meta.url), text],
  [new URL('./forward-wire.d.ts', import.meta.url), output], [new URL('./platform-monitoring.openapi.json', import.meta.url), bytes],
  [new URL('../../python/epoch-sdk/src/epoch_sdk/data/platform-monitoring.openapi.json', import.meta.url), bytes]]
for (const [target, serialized] of artifacts) {
  if (process.argv.includes('--check')) {
    if (await readFile(target, 'utf8') !== serialized) throw new Error(`Regenerate ${target.pathname}`)
  } else await writeFile(target, serialized)
}
