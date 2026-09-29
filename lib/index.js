/**
 * TypeSafe (Jev) closed-set judgement gate for mass spectra.
 *
 * The plugin takes one spectrum and an **already existing** candidate set, has a System
 * One model judge each candidate against the spectrum, and writes an archive that makes
 * the judgement reproducible. It is the layer the sibling plugins do not have: `dsh-ms`
 * reads the data and `dsh-nist` produces library hits, and neither of them decides
 * whether a hit should be believed.
 *
 * Three properties are structural, not stylistic, and each exists because the obvious
 * alternative is a silent failure:
 *
 * 1. **The candidate set is closed and reproducible.** Candidates come from a `hits.csv`
 *    or from elemental-composition enumeration by code. No language model produces one.
 * 2. **Every number is computed by this plugin.** Mass errors, RDBE and theoretical
 *    isotope intensities are facts in the state; the model is asked only whether a
 *    computed value is acceptable. A model asked to subtract two masses returns a fluent
 *    wrong number, and that number then supports a wrong verdict.
 * 3. **A judgement that did not happen is reported as `unjudged`.** No key, a timeout, a
 *    rate limit or an unusable response all produce that status. None of them produces a
 *    verdict, and none of them is replaced by a guess.
 *
 * Every deployment-varying value arrives through plugin config or the environment, so the
 * bundle patch stays portable and the repository contains no machine-specific path and no
 * API key.
 *
 * @module dsh-gate
 */

import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { GateBridge, defaultPythonPath } from './bridge.js'
import { buildTools } from './tools.js'

export const name = 'dsh-gate'
export const inject = ['tools', 'subprocess']

/** Default bound on one worker request. Generous: it wraps a whole judgement. */
const DEFAULT_REQUEST_TIMEOUT_MS = 60_000

/** Default grace period for terminating a worker's process tree. */
const DEFAULT_GRACE_MS = 5000

/** Default candidates packed into one API request. The arithmetic is in the dsh-gate
 *  design note, kept in the workspace's docs/dsh-gate/ — outside this repo. */
const DEFAULT_MAX_CANDIDATES_PER_REQUEST = 10

/** Default ceiling on the candidate set. */
const DEFAULT_MAX_CANDIDATES_TOTAL = 40

/** Default peaks quoted in the state. */
const DEFAULT_MAX_PEAKS = 20

/** Default name of the environment variable holding the API key. */
const DEFAULT_API_KEY_ENV = 'TYPESAFE_API_KEY'

/** Default model alias. A versioned id is better once a threshold has been tuned. */
const DEFAULT_MODEL = 'jev-latest'

/**
 * Refuse to compose when the deployment layout cannot work.
 *
 * Failing here rather than at the first call is deliberate, and follows the sibling
 * `dsh-nist` plugin: a wrong interpreter path would otherwise surface as "the judgement
 * did not run", which reads like an API problem and sends the reader in the wrong
 * direction.
 *
 * A missing API key is **not** an error. Only `gate_judge` needs one; `gate_check` exists
 * to report its absence and `gate_prepare` never uses it.
 *
 * @param {object} config - the deployment configuration.
 * @returns {object} the normalized configuration.
 */
function resolveConfig(config) {
  const apiKeyEnv = typeof config.apiKeyEnv === 'string' && config.apiKeyEnv.trim() !== ''
    ? config.apiKeyEnv.trim()
    : DEFAULT_API_KEY_ENV
  const model = typeof config.model === 'string' && config.model.trim() !== ''
    ? config.model.trim()
    : DEFAULT_MODEL

  const maxCandidatesPerRequest = Number.isInteger(config.maxCandidatesPerRequest)
    && config.maxCandidatesPerRequest > 0
    ? config.maxCandidatesPerRequest
    : DEFAULT_MAX_CANDIDATES_PER_REQUEST
  const maxCandidatesTotal = Number.isInteger(config.maxCandidatesTotal)
    && config.maxCandidatesTotal > 0
    ? config.maxCandidatesTotal
    : DEFAULT_MAX_CANDIDATES_TOTAL
  const maxPeaks = Number.isInteger(config.maxPeaks) && config.maxPeaks > 0
    ? config.maxPeaks
    : DEFAULT_MAX_PEAKS

  let precisionPpm
  if (config.precisionPpm !== undefined && config.precisionPpm !== null) {
    const value = Number(config.precisionPpm)
    if (!Number.isFinite(value) || value <= 0) {
      throw new Error(
        `dsh-gate: precisionPpm must be a positive number, got ${String(config.precisionPpm)}. `
        + "It is the acquisition's mass accuracy in ppm, used to enumerate elemental "
        + 'compositions; a unit-resolution acquisition has none.',
      )
    }
    precisionPpm = value
  }

  return {
    apiKeyEnv,
    model,
    precisionPpm,
    maxCandidatesPerRequest,
    maxCandidatesTotal,
    maxPeaks,
    requestTimeoutMs: Number.isFinite(config.requestTimeoutMs) && config.requestTimeoutMs > 0
      ? config.requestTimeoutMs
      : DEFAULT_REQUEST_TIMEOUT_MS,
    graceMs: Number.isFinite(config.graceMs) ? config.graceMs : DEFAULT_GRACE_MS,
    outputDir: typeof config.outputDir === 'string' && config.outputDir.trim() !== ''
      ? config.outputDir.trim()
      : undefined,
    autoTuneEnv: config.autoTuneEnv === true,
  }
}

/**
 * Build the worker handle and register the gate tools.
 * @param {object} ctx - registrant context carrying the tool registry and the process seam.
 * @param {object} [config] - this deployment's model, budgets and paths.
 */
export function apply(ctx, config = {}) {
  const logger = typeof ctx.logger === 'function' ? ctx.logger('dsh-gate') : undefined
  const onDiagnostic = (message) => { logger?.info(message) }

  const resolved = resolveConfig(config)

  const configuredPath = typeof config.pythonPath === 'string' && config.pythonPath.trim() !== ''
    ? config.pythonPath
    : undefined
  if (configuredPath !== undefined && !existsSync(configuredPath)) {
    // Fail at composition rather than at the first call: a wrong interpreter path would
    // otherwise look like "the gate worker failed to start".
    throw new Error(
      `dsh-gate: pythonPath '${configuredPath}' does not exist. Point it at the interpreter `
      + 'that has the TypeSafe SDK installed, which is normally <plugin>/.venv/Scripts/python.exe.',
    )
  }
  const pythonPath = configuredPath ?? defaultPythonPath()
  if (configuredPath === undefined && !existsSync(pythonPath)) {
    onDiagnostic(
      `dsh-gate: no dedicated venv found, so '${pythonPath}' from PATH will be used; it must have `
      + 'the TypeSafe SDK installed to use the SDK transport (the HTTP API needs only the '
      + 'standard library).',
    )
  }

  const spawn = (spec) => ctx.subprocess.spawn({
    argv: spec.argv,
    cwd: spec.cwd,
    graceMs: spec.graceMs,
    stdio: { stdin: 'pipe', stdout: 'pipe', stderr: 'pipe' },
  })

  const bridge = new GateBridge({
    pythonDir: join(dirname(fileURLToPath(import.meta.url)), '..', 'python'),
    graceMs: resolved.graceMs,
    requestTimeoutMs: resolved.requestTimeoutMs,
    pythonPath,
    spawn,
    onDiagnostic,
  })

  const tools = buildTools(bridge, resolved, resolved.outputDir)
  for (const tool of tools) {
    ctx.tools.register(tool)
  }
  onDiagnostic(
    `dsh-gate: registered ${tools.length} tools using interpreter '${pythonPath}', `
    + `model '${resolved.model}', `
    + `precisionPpm ${resolved.precisionPpm === undefined ? 'UNSET (enumeration disabled)' : resolved.precisionPpm}`,
  )
  if (resolved.precisionPpm === undefined) {
    onDiagnostic(
      'dsh-gate: no precisionPpm is configured, so candidate source B (enumeration from a '
      + 'precursor m/z) is disabled and only a NIST hit table can supply candidates. Set it in '
      + 'the consuming profile for accurate-mass data.',
    )
  }
  if (resolved.autoTuneEnv) {
    onDiagnostic(
      'dsh-gate: autoTuneEnv is declared but not implemented in this version; the plugin never '
      + 'reads or writes the API key beyond the configured environment variable. The setting is ignored.',
    )
  }
  ctx.effect(() => () => bridge.dispose())
}
