/**
 * Closed-set verdicts for mass spectra over the System One protocol: hosted TypeSafe
 * (Jev) by default, or a self-hosted backend implementing the same contract.
 *
 * The plugin takes one spectrum and an **already existing** candidate set, has a System
 * One model judge each candidate against the spectrum, and writes an archive that makes
 * the judgement reproducible. It is the decision layer of the chain: reading a spectrum
 * or searching a library produces candidates, but neither step decides whether a hit
 * should be believed.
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
 * @module dsh-verdict
 */

import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { GateBridge, defaultPythonPath } from './bridge.js'
import { ENV_PREFIX, defaultEnvFile, envSetting, readEnvFile } from './env.js'
import { registerSkill } from './skill.js'
import { buildTools } from './tools.js'

export const name = 'dsh-verdict'
export const inject = ['tools', 'subprocess']

/** Default bound on one worker request. Generous: it wraps a whole judgement. */
const DEFAULT_REQUEST_TIMEOUT_MS = 60_000

/** Default grace period for terminating a worker's process tree. */
const DEFAULT_GRACE_MS = 5000

/** Default candidates packed into one backend request. Bounded by the request token budget,
 *  enforced in python/gate_core/shaping.py. */
const DEFAULT_MAX_CANDIDATES_PER_REQUEST = 10

/** Default ceiling on the candidate set. */
const DEFAULT_MAX_CANDIDATES_TOTAL = 40

/** Default peaks quoted in the state. */
const DEFAULT_MAX_PEAKS = 20

/** Default name of the environment variable holding the API key. */
const DEFAULT_API_KEY_ENV = `${ENV_PREFIX}API_KEY`

/** Default model alias. A versioned id is better once a threshold has been tuned. */
const DEFAULT_MODEL = 'jev-latest'

/**
 * A positive whole number from the `.env` file, or a refusal that names the variable.
 *
 * Refusing beats ignoring: a file saying `SYSTEMONE_MAX_PEAKS=lots` would otherwise leave the
 * compiled default in charge while the file appears to be in control, which is the quiet
 * substitution this plugin refuses everywhere else.
 *
 * @param {{name: string, value: string}} entry - what the file said.
 * @returns {number} the value.
 */
function positiveIntSetting(entry) {
  const value = Number(entry.value)
  if (!Number.isInteger(value) || value <= 0) {
    throw new Error(
      `dsh-verdict: ${entry.name} holds '${entry.value}', which is not a positive whole number.`,
    )
  }
  return value
}

/**
 * Refuse to compose when the deployment layout cannot work.
 *
 * Failing here rather than at the first call is deliberate: a wrong interpreter path
 * would otherwise surface as "the judgement did not run", which reads like an API problem
 * and sends the reader in the wrong direction.
 *
 * A missing API key is **not** an error. Only `verdict_judge` needs one; `verdict_doctor` exists
 * to report its absence and `verdict_preview` never uses it.
 *
 * **The `.env` file outranks this profile.** A setting the file names is deliberately *not*
 * forwarded to the worker: the worker resolves it from the same file, and a value sent as an
 * argument would outrank the file. So the profile keeps its role as the fallback for whatever
 * the file is silent about, and switching backend is a matter of editing one file.
 *
 * @param {object} config - the deployment configuration.
 * @returns {object} the normalized configuration.
 */
export function resolveConfig(config) {
  const envFile = typeof config.envFile === 'string' && config.envFile.trim() !== ''
    ? config.envFile.trim()
    : defaultEnvFile()
  const envValues = readEnvFile(envFile)

  const apiKeyEnv = typeof config.apiKeyEnv === 'string' && config.apiKeyEnv.trim() !== ''
    ? config.apiKeyEnv.trim()
    : DEFAULT_API_KEY_ENV

  const fileModel = envSetting(envValues, 'model')
  const filePeaks = envSetting(envValues, 'max_peaks')
  const fileTotal = envSetting(envValues, 'max_candidates_total')
  const filePerRequest = envSetting(envValues, 'max_candidates_per_request')
  const fileHttpTimeout = envSetting(envValues, 'timeout_ms')
  const fileRunTimeout = envSetting(envValues, 'run_timeout_ms')

  const configuredModel = typeof config.model === 'string' && config.model.trim() !== ''
    ? config.model.trim()
    : undefined
  const model = fileModel ? undefined : (configuredModel ?? DEFAULT_MODEL)

  const maxCandidatesPerRequest = filePerRequest
    ? undefined
    : (Number.isInteger(config.maxCandidatesPerRequest) && config.maxCandidatesPerRequest > 0
      ? config.maxCandidatesPerRequest
      : DEFAULT_MAX_CANDIDATES_PER_REQUEST)
  const maxCandidatesTotal = fileTotal
    ? undefined
    : (Number.isInteger(config.maxCandidatesTotal) && config.maxCandidatesTotal > 0
      ? config.maxCandidatesTotal
      : DEFAULT_MAX_CANDIDATES_TOTAL)
  const maxPeaks = filePeaks
    ? undefined
    : (Number.isInteger(config.maxPeaks) && config.maxPeaks > 0
      ? config.maxPeaks
      : DEFAULT_MAX_PEAKS)

  const configuredTimeout = Number.isFinite(config.requestTimeoutMs) && config.requestTimeoutMs > 0
    ? config.requestTimeoutMs
    : undefined
  const httpTimeoutMs = fileHttpTimeout ? positiveIntSetting(fileHttpTimeout) : undefined
  const declaredRunTimeoutMs = fileRunTimeout ? positiveIntSetting(fileRunTimeout) : undefined
  // The worker deadline must cover the per-call deadline, or the bridge would kill a worker that
  // is still legitimately waiting on the service. When the file names only the per-call one, the
  // run deadline is raised to it — with a note, because a multi-slice run needs more than that.
  const runTimeoutMs = declaredRunTimeoutMs
    ?? Math.max(configuredTimeout ?? DEFAULT_REQUEST_TIMEOUT_MS, httpTimeoutMs ?? 0)

  let precisionPpm
  if (config.precisionPpm !== undefined && config.precisionPpm !== null) {
    const value = Number(config.precisionPpm)
    if (!Number.isFinite(value) || value <= 0) {
      throw new Error(
        `dsh-verdict: precisionPpm must be a positive number, got ${String(config.precisionPpm)}. `
        + "It is the acquisition's mass accuracy in ppm, used to enumerate elemental "
        + 'compositions; a unit-resolution acquisition has none.',
      )
    }
    precisionPpm = value
  }

  /** Where each decision came from, for the composition log. Never a value that may be a key. */
  const sources = {
    api_key: `environment variable ${apiKeyEnv}, then ${envFile}`,
    model: fileModel
      ? `${envFile} (${fileModel.name})`
      : (configuredModel ? 'the deployment profile' : 'the compiled default'),
    max_peaks: filePeaks
      ? `${envFile} (${filePeaks.name})`
      : (maxPeaks === undefined ? 'the worker' : `${String(maxPeaks)} (the deployment profile)`),
    max_candidates_total: fileTotal
      ? `${envFile} (${fileTotal.name})`
      : (maxCandidatesTotal === undefined ? 'the worker' : `${String(maxCandidatesTotal)} (the deployment profile)`),
    max_candidates_per_request: filePerRequest
      ? `${envFile} (${filePerRequest.name})`
      : (maxCandidatesPerRequest === undefined ? 'the worker' : `${String(maxCandidatesPerRequest)} (the deployment profile)`),
    http_timeout_ms: fileHttpTimeout
      ? `${envFile} (${fileHttpTimeout.name})`
      : `${String(configuredTimeout ?? DEFAULT_REQUEST_TIMEOUT_MS)} (the deployment profile)`,
    run_timeout_ms: declaredRunTimeoutMs !== undefined
      ? `${envFile} (${fileRunTimeout.name})`
      : (configuredTimeout !== undefined && runTimeoutMs === configuredTimeout
        ? `${String(runTimeoutMs)} (the deployment profile)`
        : `${String(runTimeoutMs)} (raised to cover the per-call deadline)`),
  }

  return {
    apiKeyEnv,
    envFile,
    model,
    sources,
    precisionPpm,
    maxCandidatesPerRequest,
    maxCandidatesTotal,
    maxPeaks,
    requestTimeoutMs: runTimeoutMs,
    pythonTimeoutMs: fileHttpTimeout ? undefined : (configuredTimeout ?? DEFAULT_REQUEST_TIMEOUT_MS),
    graceMs: Number.isFinite(config.graceMs) ? config.graceMs : DEFAULT_GRACE_MS,
    outputDir: typeof config.outputDir === 'string' && config.outputDir.trim() !== ''
      ? config.outputDir.trim()
      : undefined,
    autoTuneEnv: config.autoTuneEnv === true,
  }
}

/**
 * Build the worker handle and register the verdict tools.
 * @param {object} ctx - registrant context carrying the tool registry and the process seam.
 * @param {object} [config] - this deployment's model, budgets and paths.
 */
export function apply(ctx, config = {}) {
  const logger = typeof ctx.logger === 'function' ? ctx.logger('dsh-verdict') : undefined
  const onDiagnostic = (message) => { logger?.info(message) }

  const resolved = resolveConfig(config)

  const configuredPath = typeof config.pythonPath === 'string' && config.pythonPath.trim() !== ''
    ? config.pythonPath
    : undefined
  if (configuredPath !== undefined && !existsSync(configuredPath)) {
    // Fail at composition rather than at the first call: a wrong interpreter path would
    // otherwise look like "the verdict worker failed to start".
    throw new Error(
      `dsh-verdict: pythonPath '${configuredPath}' does not exist. Point it at the interpreter `
      + 'that has RDKit (and optionally the TypeSafe SDK) installed, which is normally '
      + '<plugin>/.venv/Scripts/python.exe.',
    )
  }
  const pythonPath = configuredPath ?? defaultPythonPath()
  if (configuredPath === undefined && !existsSync(pythonPath)) {
    onDiagnostic(
      `dsh-verdict: no dedicated venv found, so '${pythonPath}' from PATH will be used; it must have `
      + 'RDKit installed. The TypeSafe SDK is optional and only changes the transport (the HTTP '
      + 'path needs only the standard library).',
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
  const settings = Object.entries(resolved.sources)
    .map(([name, source]) => `${name}=${source}`)
    .join(', ')
  onDiagnostic(
    `dsh-verdict: registered ${tools.length} tools using interpreter '${pythonPath}'; `
    + `settings file '${resolved.envFile}'; ${settings}; `
    + `precisionPpm ${resolved.precisionPpm === undefined ? 'UNSET (enumeration disabled)' : resolved.precisionPpm}`,
  )
  if (resolved.model === undefined) {
    onDiagnostic(
      `dsh-verdict: the settings file names the model, so none is forwarded and the worker resolves `
      + `it from that file. A profile 'model' would be overridden — that is the intended `
      + `precedence, and the reason one file can switch the backend.`,
    )
  }
  if (resolved.precisionPpm === undefined) {
    onDiagnostic(
      'dsh-verdict: no precisionPpm is configured, so candidate source B (enumeration from a '
      + 'precursor m/z) is disabled and only a candidate table can supply candidates. Set it in '
      + 'the consuming profile for accurate-mass data.',
    )
  }
  if (resolved.autoTuneEnv) {
    onDiagnostic(
      'dsh-verdict: autoTuneEnv is declared but not implemented in this version; the plugin never '
      + 'reads or writes the API key beyond the configured environment variable. The setting is ignored.',
    )
  }
  registerSkill(ctx)
  ctx.effect(() => () => bridge.dispose())
}
