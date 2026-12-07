/**
 * The authoring contract the host's `defineTool` enforces, restated for tests.
 *
 * The host compiles `parameters` (a *property map*) into an object-rooted JSON
 * Schema and rejects anything outside its supported subset. That package only
 * resolves inside the running host, so a plain `node` run falls back to the
 * identity `defineTool` and the registry holds the raw spec instead of the
 * compiled one. Re-stating the rules here lets the test check exactly what the
 * host will receive, and `usingRealDefineTool()` lets it say out loud whether
 * the compiler itself ran.
 */

/** Node types the host's parameter compiler accepts. */
export const PARAM_TYPES = new Set(['string', 'number', 'integer', 'boolean', 'object', 'array', 'json'])

/** Root value-schema types the host accepts for `output.schema`. */
export const OUTPUT_TYPES = new Set(['json', 'object', 'array', 'string', 'number', 'integer', 'boolean'])

/**
 * Check one tool spec against the host's contract.
 *
 * @param {object} tool - The uncompiled definition (name, parameters, output, …).
 * @returns {string[]} Human-readable violations; empty means the host accepts it.
 */
export function checkToolSpec(tool) {
  const problems = []
  if (typeof tool?.name !== 'string' || tool.name === '') problems.push('name must be a non-empty string')
  if (typeof tool?.description !== 'string' || tool.description.length < 40) {
    problems.push('description must say what the tool is for (>= 40 chars)')
  }
  if (!Number.isFinite(tool?.timeoutMs) || tool.timeoutMs <= 0) {
    problems.push('timeoutMs must be a positive finite number')
  }
  if (typeof tool?.execute !== 'function') problems.push('execute must be a function')
  if (typeof tool?.output?.render !== 'function') problems.push('output.render must be a function')
  if (!OUTPUT_TYPES.has(tool?.output?.schema?.type)) {
    problems.push(`output.schema.type must be one of ${[...OUTPUT_TYPES].join('/')}`)
  }

  const parameters = tool?.parameters
  if (parameters === null || typeof parameters !== 'object' || Array.isArray(parameters)) {
    problems.push('parameters must be a property map (name -> node), not a JSON Schema document')
    return problems
  }
  for (const forbidden of ['type', 'properties', 'required']) {
    if (Object.hasOwn(parameters, forbidden)) {
      problems.push(`parameters must not carry the JSON Schema root key "${forbidden}" — it would be read as a parameter name`)
    }
  }
  for (const [name, node] of Object.entries(parameters)) {
    if (node === null || typeof node !== 'object') {
      problems.push(`${name}: parameter node must be an object`)
      continue
    }
    if (!PARAM_TYPES.has(node.type)) problems.push(`${name}: unsupported type ${JSON.stringify(node.type)}`)
    if (typeof node.description !== 'string' || node.description === '') {
      problems.push(`${name}: needs a description`)
    }
    if (node.required !== undefined && typeof node.required !== 'boolean') {
      problems.push(`${name}: required must be a boolean`)
    }
  }
  return problems
}

/**
 * Compile a property map the way the host does.
 *
 * Only the parts this plugin uses are modelled: one object root, scalar and
 * array leaves, `json` as an unconstrained value. That is enough to assert the
 * shape the host ends up with, without pretending to be the host's validator.
 *
 * @param {object} spec - The property map from a tool definition.
 * @returns {object} An object-rooted JSON Schema.
 */
export function compileParameters(spec) {
  const properties = {}
  const required = []
  for (const [name, node] of Object.entries(spec ?? {})) {
    const property = { description: node.description }
    if (node.type !== 'json') property.type = node.type
    properties[name] = property
    if (node.required === true) required.push(name)
  }
  return required.length === 0 ? { type: 'object', properties } : { type: 'object', properties, required }
}
