/**
 * The model-facing tools this plugin contributes.
 *
 * Four tools, all following one convention: the complete material goes to disk and only a
 * bounded summary is rendered into the conversation, so a run with forty candidates does
 * not flood the context.
 *
 * `gate_prepare` is the one worth explaining. It builds the exact request body that
 * `gate_judge` would send — the state, the questions, the token budget — and sends
 * nothing. That makes the most error-prone part of the pipeline (the shaping) reviewable
 * for free, with no key and no network, which is also why it is the place a first-time
 * user should start.
 *
 * @module dsh-gate/tools
 */

import { isAbsolute, join, resolve } from 'node:path'

import { defineTool } from '@deepseek-ai/dsh-tools'

/** Registered name of the environment check tool. */
export const CHECK_TOOL_NAME = 'gate_check'

/** Registered name of the shaping preview tool. */
export const PREPARE_TOOL_NAME = 'gate_prepare'

/** Registered name of the judgement tool. */
export const JUDGE_TOOL_NAME = 'gate_judge'

/** Registered name of the re-render tool. */
export const READ_TOOL_NAME = 'gate_read'

/** Registered name of the formula arithmetic tool. */
export const FORMULA_TOOL_NAME = 'gate_formula'

/** Registered name of the composition enumeration tool. */
export const ENUMERATE_TOOL_NAME = 'gate_enumerate'

/** Cap on the rendered JSON so one call cannot flood the model's context. */
const MAX_RENDER_CHARS = 7000

/**
 * Where this plugin's artifacts go by default inside one session workspace.
 *
 * The value the caller passes as `outputDir` IS this plugin's artifact root: nothing is
 * added below it, so pinning it at `<somewhere>/output/dsh-gate` keeps these files in
 * their own directory rather than dropping them into a shared `output/` root.
 */
const OUTPUT_ROOT_NAME = 'output'
const OUTPUT_SUBDIR = 'dsh-gate'

/**
 * This plugin's default output directory inside one session workspace.
 * @param {string} workspace - the session workspace.
 * @returns {string} an absolute directory (not guaranteed to exist).
 */
function pluginOutputDir(workspace) {
  return join(workspace, OUTPUT_ROOT_NAME, OUTPUT_SUBDIR)
}

/**
 * Candidates listed in full in a `gate_judge` tool result.
 *
 * The archive is the complete record; this is the summary that goes into the conversation. Ten is
 * enough to see what the run decided and small enough that the rendering stays a whole JSON
 * document rather than a truncated one.
 */
const MAX_RENDERED_VERDICTS = 10

/**
 * The bounded projection of a run that a `gate_judge` call returns to the model.
 *
 * Rendering the whole payload through the character cap produced JSON cut off mid-document, and
 * the fields a reader acts on — the archive paths, the summary, the verdicts — are exactly the
 * ones that fell off the end. So the shape is chosen here instead: every field is either one the
 * reader contract requires verbatim (`verdict`, `confidence`, `reject_reason`), a number the
 * plugin computed, a safety flag, or a pointer to the archive that holds all of it.
 * `probabilities` and the per-candidate `notes` are in `result.json` and the report, which is what
 * `paths` is for.
 *
 * @param {object} value - the worker's `runGate` value.
 * @returns {object} a JSON-serialisable projection.
 */
function judgePreview(value) {
  const result = value.result ?? {}
  const verdicts = Array.isArray(result.verdicts) ? result.verdicts : []
  const shown = verdicts.slice(0, MAX_RENDERED_VERDICTS).map((verdict) => ({
    candidate_id: verdict.candidate_id,
    source: verdict.source,
    label: verdict.label,
    formula: verdict.formula ?? null,
    mass_error_ppm: verdict.mass_error_ppm ?? null,
    rdbe: verdict.rdbe ?? null,
    status: verdict.status,
    verdict: verdict.verdict ?? null,
    confidence: verdict.confidence ?? null,
    reject_reason: verdict.reject_reason ?? null,
    mass_error_acceptable: verdict.mass_error_acceptable ?? null,
    isotope_consistent: verdict.isotope_consistent ?? null,
    // A verdict derived from a flat distribution is not a determined outcome, and the flag is the
    // only thing that says so. Dropping it here would hand the model an argmax presented as a
    // finding, so it survives the projection — compactly, without the long explanatory note.
    ...verdict.undetermined_verdict ? { undetermined: true } : {},
    ...verdict.error?.code ? { error_code: verdict.error.code } : {},
  }))

  const preview = {
    ok: value.ok,
    runId: value.runId,
    summary: value.summary,
    paths: value.paths,
    warnings: value.warnings,
    data_quality: result.data_quality ?? null,
    candidate_set_covers: result.candidate_set_covers ?? null,
    verdicts: shown,
    readerContract: value.readerContract,
  }
  const omitted = verdicts.length - shown.length
  if (omitted > 0) {
    preview.verdicts_omitted = omitted
    preview.note = `${omitted} further candidate(s) are not listed here; the complete table is in `
      + 'the report and the result file named by `paths`. This is a bounded summary of an '
      + 'archived run, not the archive.'
  }
  return preview
}

/**
 * Reject the empty and whitespace-only paths the parameter schema cannot express.
 * @param {string} value - the candidate path.
 * @param {string} tool - the tool name, for the message.
 * @returns {string} the trimmed path.
 */
function requirePath(value, tool) {
  const trimmed = String(value ?? '').trim()
  if (trimmed.length === 0) {
    throw new Error(`${tool} needs a non-empty path.`)
  }
  return trimmed
}

/**
 * The calling session's workspace directory, when the call has one.
 * @param {object} exec - the tool execution identity.
 * @returns {string|undefined} the session workspace, or undefined outside a session.
 */
function sessionWorkspace(exec) {
  const cwd = exec?.agent?.session?.header?.cwd
  return typeof cwd === 'string' && cwd.length > 0 ? cwd : undefined
}

/**
 * Resolve where one call should write.
 *
 * Precedence: an explicit argument, then a directory pinned in plugin config, then
 * `<session workspace>/output/dsh-gate`.
 *
 * @param {Record<string, unknown>} args - validated tool arguments.
 * @param {object} exec - the tool execution identity.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned directory.
 * @returns {string|undefined} an absolute directory, or undefined outside a session.
 */
function outputDirArg(args, exec, configuredOutputDir) {
  if (typeof args.outputDir === 'string' && args.outputDir.trim() !== '') {
    const value = args.outputDir.trim()
    const workspace = sessionWorkspace(exec)
    if (workspace !== undefined && !isAbsolute(value)) return resolve(workspace, value)
    return value
  }
  if (configuredOutputDir !== undefined) return configuredOutputDir
  const workspace = sessionWorkspace(exec)
  return workspace === undefined ? undefined : pluginOutputDir(workspace)
}

/** What to say when the render was cut, for a tool whose full material is on disk. */
function archivedPointerNote(totalChars) {
  return `... truncated (${totalChars} chars total); the complete data is in the files named by `
    + 'the paths in this payload.'
}

/**
 * Render one worker value as a headline plus bounded JSON.
 * @param {string} headline - one line summarizing the result.
 * @param {unknown} value - the canonical value.
 * @param {(totalChars: number) => string} [whenTruncated] - what to say instead of the default
 *   file pointer, for a tool that wrote nothing to point at.
 * @returns {Array<{type: 'text', text: string}>} one text content block.
 */
function renderValue(headline, value, whenTruncated) {
  const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
  const body = text.length > MAX_RENDER_CHARS
    ? `${text.slice(0, MAX_RENDER_CHARS)}\n${(whenTruncated ?? archivedPointerNote)(text.length)}`
    : text
  return [{ type: 'text', text: `${headline}\n${body}` }]
}

/**
 * The parameter schema shared by `gate_prepare` and `gate_judge`.
 *
 * Written out once so the two tools cannot drift: the preview is only trustworthy if it
 * accepts exactly what the judge accepts.
 */
const INPUT_PARAMETERS = {
  source: {
    type: 'string',
    required: true,
    description:
      'Absolute path to an mzML file or to a peak CSV with "mz,intensity" columns. The '
      + 'format is detected from the file content, not the extension. Vendor raw data, '
      + 'images, PDFs and text are refused with a message naming what the file appears to be.',
  },
  hitTable: {
    type: 'string',
    description:
      'Path to a candidate table (`hits.csv`): one row per library hit, written by whatever '
      + 'search produced it. This is candidate source A: the candidates are library hits, so '
      + 'they are reproducible from the search result file they came from. Omit it to let '
      + 'candidate source B (enumeration from the precursor m/z) run instead.',
  },
  precisionPpm: {
    type: 'number',
    description:
      "The acquisition's mass accuracy in ppm. Required for the enumeration source, because "
      + 'a unit-resolution mass cannot constrain an elemental composition and the plugin '
      + 'refuses to enumerate rather than offer a meaningless candidate set. Optional for a '
      + 'hit table: without it no mass error is computed and no mass question is asked.',
  },
  precursorMz: {
    type: 'number',
    description:
      'Precursor m/z, for computing a mass error against each candidate. Read from the mzML '
      + 'precursor list when the file records one. Never inferred from the peak list: the '
      + 'molecular ion cannot be identified reliably from peaks alone, and a wrong reference '
      + 'mass would drive a rejection on evidence that was never measured.',
  },
  adduct: {
    type: 'string',
    description:
      'Which ion the precursor m/z refers to. Defaults to \'[M+H]+\'. It applies to both '
      + 'candidate sources: a hit table gets its mass error computed against this one adduct, and '
      + 'the enumeration converts the precursor m/z into a neutral mass with it, so changing the '
      + 'adduct changes the whole enumerated candidate set. Choose by ionisation: \'[M]+\' for an '
      + 'EI radical cation, \'[M+H]+\' / \'[M+Na]+\' / \'[M+NH4]+\' / \'[M+K]+\' for the '
      + 'corresponding ESI ions, \'[M-H]-\' for negative mode. The error is computed against this '
      + 'one adduct rather than taken as the best fit across several: a smallest-error-of-five '
      + 'would let a candidate through on whichever hypothesis flattered it.',
  },
  enumerateCandidates: {
    type: 'boolean',
    description:
      'Force (true) or suppress (false) the enumeration source. By default it runs only when '
      + 'no hitTable was given.',
  },
  requireIntegerRdbe: {
    type: 'boolean',
    description:
      'Keep only enumerated compositions whose ring-and-double-bond equivalent is a whole '
      + 'number. Useful for closed-shell neutrals; leave off for radical ions.',
  },
  bounds: {
    type: 'object',
    additionalProperties: true,
    description:
      'Per-element (min, max) atom counts for the enumeration source, e.g. '
      + '{"C": [1, 40], "H": [0, 80], "N": [0, 8], "O": [0, 12]}. Each value is a two-integer '
      + 'array. Overlaid on the built-in ranges: an element you leave out keeps its default, and '
      + '[0, 0] excludes it — so the element set shrinks only where you say so. The enumeration '
      + 'stops at a visit budget unless the element space is narrow enough, and the cost is '
      + 'driven by the ranges and the number of elements, not by the tolerance; the refusal says '
      + 'so and names this parameter. This is a statement about what the sample can contain, not '
      + 'a tuning knob: a range that excludes the true composition removes it silently, and no '
      + 'later step can detect that. Defaults to the built-in permissive table, and the ranges '
      + 'actually used are recorded in the state and the snapshot.',
  },
  retentionTimeMin: {
    type: 'number',
    description: 'Retention time in minutes. Required for mzML input, ignored for a peak CSV.',
  },
  msLevel: {
    type: 'integer',
    description: 'Restrict to this MS level (1 for MS1/EI, 2 for MS2 product-ion scans).',
  },
  mode: {
    type: 'string',
    enum: ['nearest', 'apex', 'window'],
    description:
      "'nearest' (default) takes the closest scan, 'apex' the most intense scan within "
      + "windowMin, 'window' merges every scan in the window. A peak CSV only supports 'nearest'.",
  },
  windowMin: {
    type: 'number',
    description: 'Half-width of the apex search or merge window in minutes. Default 0.05.',
  },
  mergeTolerance: {
    type: 'number',
    description: "m/z span treated as one peak in 'window' mode, in Da. Default 0.01.",
  },
  maxPeaks: {
    type: 'integer',
    description:
      'How many of the strongest peaks go into the state, normalised to the base peak. '
      + 'Defaults to the deployment setting (20). The full peak list is never sent: a '
      + 'thousands-of-peaks spectrum is far past the request budget. What the reduction leaves '
      + 'out is declared beside it: for every reading the state cites, it names the raw item '
      + 'that reading rests on and whether that item is among the peaks shown, so a cited '
      + 'number whose anchor was dropped says so instead of looking unsupported.',
  },
  maxCandidatesTotal: {
    type: 'integer',
    description:
      'Ceiling on the candidate set. Beyond it the set is truncated to the closest mass '
      + 'errors and the number dropped is written into the snapshot and the report.',
  },
  model: {
    type: 'string',
    description:
      "TypeSafe model to use, overriding the deployment's setting. Pin a versioned id "
      + '(e.g. jev-1.13.0) once a confidence threshold has been tuned against it; the '
      + 'response reports the version that actually answered, and it is recorded.',
  },
  outputDir: {
    type: 'string',
    description:
      "Directory for the archive. Defaults to the calling session's workspace, under "
      + 'output/dsh-gate; a relative path resolves against that workspace. Pass an absolute '
      + 'path to put it somewhere else. gate_prepare accepts this parameter — the two tools '
      + 'share one schema — but ignores it, because the preview writes no files at all. A call '
      + 'that belongs to no session at all has no workspace to default to, and then no '
      + 'outputDir is sent: that only happens when the tool is driven outside a session.',
  },
}

/**
 * Build the argument object the worker expects from validated tool arguments.
 * @param {Record<string, unknown>} args - tool arguments.
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} outputDir - the resolved output directory, when there is one.
 * @returns {Record<string, unknown>} the worker arguments.
 */
function workerArgs(args, config, outputDir) {
  const payload = {
    source: requirePath(args.source, 'dsh-gate'),
    apiKeyEnv: config.apiKeyEnv,
  }
  if (config.envFile !== undefined) payload.envFile = config.envFile
  if (outputDir !== undefined) payload.outputDir = outputDir
  for (const key of [
    'hitTable', 'precisionPpm', 'precursorMz', 'adduct', 'enumerateCandidates', 'requireIntegerRdbe',
    'bounds', 'retentionTimeMin', 'msLevel', 'mode', 'windowMin', 'mergeTolerance',
  ]) {
    if (args[key] !== undefined) payload[key] = args[key]
  }
  // A value that is `undefined` here is one the settings file names: it is deliberately not
  // forwarded, because an argument would outrank the file. See `resolveConfig` in index.js.
  const maxPeaks = args.maxPeaks ?? config.maxPeaks
  if (maxPeaks !== undefined) payload.maxPeaks = maxPeaks
  const maxCandidatesTotal = args.maxCandidatesTotal ?? config.maxCandidatesTotal
  if (maxCandidatesTotal !== undefined) payload.maxCandidatesTotal = maxCandidatesTotal
  if (config.maxCandidatesPerRequest !== undefined) {
    payload.maxCandidatesPerRequest = config.maxCandidatesPerRequest
  }
  if (args.model !== undefined) payload.model = args.model
  else if (config.model !== undefined) payload.model = config.model
  if (config.pythonTimeoutMs !== undefined) payload.requestTimeoutMs = config.pythonTimeoutMs
  if (config.precisionPpm !== undefined && payload.precisionPpm === undefined) {
    payload.precisionPpm = config.precisionPpm
  }
  return payload
}

/**
 * Build the environment check tool.
 * @param {import('./bridge.js').GateBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @returns {object} a registry-ready tool definition.
 */
export function checkTool(bridge, config) {
  return defineTool({
    name: CHECK_TOOL_NAME,
    description:
      'Report whether this machine can run a candidate judgement, without judging anything. '
      + 'Checks the TypeSafe API key, whether the client SDK is importable, whether the output '
      + 'directory is writable, and whether a mass accuracy is configured. It also probes the '
      + 'API host with one unauthenticated request (no credentials are sent); pass '
      + 'probeEndpoint=false for a check that touches no network at all. '
      + 'The probe rebuilds its HTTP opener on every call, so a proxy configured since the last '
      + 'call is seen, and it reports the status it got: a region or policy block is reported as '
      + 'a block rather than as a credential question. It always uses the standard library, so a '
      + 'deployment that sends through the client SDK is probing a different transport than a '
      + 'judgement uses, and the check says so. '
      + 'It never changes any setting: a missing key is reported, not fixed, and everything '
      + 'except gate_judge still works without one. Run this first.',
    parameters: {
      precisionPpm: {
        type: 'number',
        description: 'Mass accuracy to verify, in ppm. Overrides the deployment setting.',
      },
      outputDir: {
        type: 'string',
        description: 'Directory to probe for writability.',
      },
      probeEndpoint: {
        type: 'boolean',
        description:
          'Set false to skip the unauthenticated reachability probe, for a machine with no '
          + 'outbound access. The probe sends no credentials and changes nothing; it rebuilds '
          + 'its HTTP opener per call, so proxy settings changed since the last call are picked '
          + 'up instead of being frozen at the worker\'s first request.',
      },
      model: {
        type: 'string',
        description: 'Model id this check reports, overriding the deployment setting.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const failed = value.checks.filter((check) => check.status === 'fail')
        const warned = value.checks.filter((check) => check.status === 'warn')
        const headline = value.ok
          ? `gate environment ready (${value.checks.length} checks, ${warned.length} warning(s))`
          : `gate environment NOT ready: ${failed.length} check(s) failed`
        return renderValue(headline, value)
      },
    },
    execute: async (args, exec) => {
      const outputDir = outputDirArg(args, exec, config.outputDir)
      return bridge.check({
        apiKeyEnv: config.apiKeyEnv,
        ...config.envFile === undefined ? {} : { envFile: config.envFile },
        ...args.model === undefined && config.model === undefined
          ? {}
          : { model: args.model ?? config.model },
        ...config.pythonTimeoutMs === undefined ? {} : { requestTimeoutMs: config.pythonTimeoutMs },
        ...args.precisionPpm === undefined && config.precisionPpm === undefined
          ? {}
          : { precisionPpm: args.precisionPpm ?? config.precisionPpm },
        ...outputDir === undefined ? {} : { outputDir },
        ...args.probeEndpoint === undefined ? {} : { probeEndpoint: args.probeEndpoint },
      }, exec.signal)
    },
  })
}

/**
 * Build the shaping preview tool: the request body, built and never sent.
 * @param {import('./bridge.js').GateBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @returns {object} a registry-ready tool definition.
 */
export function prepareTool(bridge, config, configuredOutputDir) {
  return defineTool({
    name: PREPARE_TOOL_NAME,
    description:
      'Build the exact request that gate_judge would send — the state, the questions, the '
      + 'token budget — and send nothing. This is the cheapest way to check that a spectrum '
      + 'and a candidate set shape correctly: it needs no API key, touches no network, and '
      + 'costs nothing. Use it to see which numbers were computed, which questions were '
      + 'generated, and how much of the request budget was used. '
      + 'It also writes nothing: `outputDir` is accepted — the preview and the judge share one '
      + 'schema — but it is ignored, and only gate_judge archives a run. What the preview shows '
      + 'is therefore all there is — run gate_judge when the request needs to be kept.',
    parameters: INPUT_PARAMETERS,
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const budget = value.budget ?? {}
        const headline = `gate_prepare: ${value.candidateCount} candidate(s), `
          + `${Object.keys(value.questions).length} question(s), `
          + `~${budget.state_plus_longest_question ?? '?'} of ${budget.budget_tokens ?? '?'} tokens `
          + '(nothing sent)'
        return renderValue(headline, value, (totalChars) =>
          `... truncated (${totalChars} chars total). This preview writes no files: nothing was `
          + 'sent and nothing was archived, so there is no path to follow. Lower `maxPeaks` to '
          + 'shrink the state, or run `gate_judge`, which archives the whole request and can be '
          + 're-read with `gate_read`.')
      },
    },
    execute: async (args, exec) => {
      // `outputDir` is resolved and then deliberately dropped: this tool writes nothing, and it
      // keeps `outputDir` in the shared schema only so the preview accepts exactly what the judge
      // accepts. Passing it is therefore a no-op rather than an error, which the tool description
      // states outright — a parameter that is silently ignored is a hidden behaviour.
      void outputDirArg(args, exec, configuredOutputDir)
      return bridge.shape(workerArgs(args, config, undefined), exec.signal)
    },
  })
}

/**
 * Build the judgement tool: the whole pipeline.
 * @param {import('./bridge.js').GateBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @returns {object} a registry-ready tool definition.
 */
export function judgeTool(bridge, config, configuredOutputDir) {
  return defineTool({
    name: JUDGE_TOOL_NAME,
    description:
      'Judge a closed candidate set against one spectrum with the TypeSafe (Jev) model, and '
      + 'write a reproducible archive: the state that was sent, the questions, the full '
      + 'response with the model version, the verdict table and a report. '
      + 'Candidates come only from a candidate table (`hits.csv`) or from elemental '
      + 'compositions enumerated by this plugin — never from a language model, because a '
      + 'candidate invented by one model and confirmed by another is wrong at every stage '
      + 'while looking right at each one. '
      + 'Every mass error, RDBE and theoretical isotope intensity is computed by this plugin '
      + 'before the model sees anything; the model is asked only whether a computed value is '
      + 'acceptable in context. '
      + 'The verdict order is by computed mass error, not by confidence. '
      + 'If the API is unavailable, no key is set, or the response does not fit the questions, '
      + 'the result is `unjudged` for every candidate: the tool reports that it ran and there '
      + 'is no verdict, and never substitutes a guess.',
    parameters: {
      ...INPUT_PARAMETERS,
      maxCandidatesPerRequest: {
        type: 'integer',
        description:
          'Candidates packed into one API request. Each candidate becomes one question and '
          + 'every question sees the same state, so candidates beyond this are sent in further '
          + 'requests. Defaults to the deployment setting (10).',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const result = value.result ?? {}
        const verdicts = result.verdicts ?? []
        const carried = verdicts.filter(
          (verdict) => verdict.verdict === 'carry_forward' || verdict.verdict === 'carry_with_flag',
        )
        const unjudged = verdicts.filter((verdict) => verdict.status === 'unjudged')
        const headline = unjudged.length === verdicts.length && verdicts.length > 0
          ? `gate: NOT JUDGED (${unjudged.length} candidate(s)) — see unjudged in the payload`
          : `gate: ${carried.length} of ${verdicts.length} candidate(s) carried forward`
            + (result.data_quality ? `, data quality ${result.data_quality}` : '')
        return renderValue(headline, judgePreview(value))
      },
    },
    execute: async (args, exec) => {
      const outputDir = outputDirArg(args, exec, configuredOutputDir)
      const payload = workerArgs(args, config, outputDir)
      if (args.maxCandidatesPerRequest !== undefined) {
        payload.maxCandidatesPerRequest = args.maxCandidatesPerRequest
      }
      return bridge.runGate(payload, exec.signal)
    },
  })
}

/**
 * Build the re-render tool: read an archive, write its report again.
 * @param {import('./bridge.js').GateBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @returns {object} a registry-ready tool definition.
 */
export function readTool(bridge, config, configuredOutputDir) {
  return defineTool({
    name: READ_TOOL_NAME,
    description:
      'Re-render the report for a judgement that already ran, from its archived result file. '
      + 'Contacts no API and re-decides nothing: use it to read a past result again, or to '
      + 'produce the report for an archive whose report was lost. Every result file it can '
      + 'read was written by gate_judge and carries the state, the response and the model '
      + 'version it came from.',
    parameters: {
      resultPath: {
        type: 'string',
        required: true,
        description: 'Path to a `<run>.result.json` written by gate_judge.',
      },
      runId: {
        type: 'string',
        description: 'Label for the rendered report. Defaults to the file name.',
      },
      outputDir: {
        type: 'string',
        description:
          "Directory for the re-rendered report. Defaults to the calling session's workspace, "
          + 'under output/dsh-gate; a relative path resolves against that workspace. A call that '
          + 'belongs to no session writes no report file — the markdown still comes back in the '
          + 'result.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => renderValue(
        `gate_read: report for '${value.runId}' re-rendered from the archive`,
        // The report is the answer; the rest of the payload (`paths`, `note`) is a JSON
        // envelope around it. Rendering the whole value would bury the markdown in
        // escaped JSON. `?? value` keeps the envelope if a worker ever omits the field.
        value.report ?? value,
      ),
    },
    execute: async (args, exec) => {
      const outputDir = outputDirArg(args, exec, configuredOutputDir)
      return bridge.readArchive({
        resultPath: requirePath(args.resultPath, READ_TOOL_NAME),
        apiKeyEnv: config.apiKeyEnv,
        ...args.runId === undefined ? {} : { runId: args.runId },
        ...outputDir === undefined ? {} : { outputDir },
      }, exec.signal)
    },
  })
}

/**
 * One formula result as a line a reader can scan.
 * @param {object} result - one entry of `gate_formula`'s `results`.
 * @returns {string} the line.
 */
function formulaLine(result) {
  if (result.status === 'error') {
    const finding = Array.isArray(result.findings) ? result.findings[0] : undefined
    return `${result.input} — ERROR${finding === undefined ? '' : ` ${finding.code}`}: `
      + `${finding === undefined ? 'refused' : finding.message}`
  }
  const parts = [result.hillFormula]
  if (result.componentCount > 1 && Array.isArray(result.components)) {
    parts.push(`${result.componentCount} components: ${result.components.map((part) => part.formula).join(' + ')}`)
  }
  if (result.charge) parts.push(`charge ${result.charge > 0 ? '+' : ''}${result.charge}`)
  parts.push(`neutral ${result.neutralMass}`)
  if (result.ionMass !== undefined) parts.push(`ion ${result.ionMass} (${result.ion})`)
  parts.push(`avg ${result.averageMass}`)
  parts.push(result.rdbe === undefined ? 'RDBE withheld' : `RDBE ${result.rdbe}`)
  const ratios = result.isotopeRatios ?? {}
  if (ratios.m_plus_1 !== undefined) {
    parts.push(`M+1/M ${ratios.m_plus_1}`, `M+2/M ${ratios.m_plus_2}`)
  }
  const envelope = Array.isArray(result.isotopeEnvelope) ? result.isotopeEnvelope : []
  for (const peak of envelope) {
    if (peak.shift < 0 && peak.relativeToM0 >= 0.0001) {
      parts.push(`M${peak.shift}/M ${peak.relativeToM0}`)
    }
  }
  return `${result.input} → ${parts.join(' · ')}`
}

/**
 * The findings a reader of one formula needs, as indented lines.
 *
 * Warnings and errors are always shown: the render is what the model sees, so a warning
 * counted in the headline but absent from the body is a warning the model cannot act on.
 * Info findings are compact enough to skip (the components are already on the line) except
 * the RDBE convention, which changes what the number means.
 *
 * @param {object} result - one entry of `gate_formula`'s `results`.
 * @returns {string[]} zero or more lines.
 */
function formulaFindingLines(result) {
  if (result.status === 'error') return []
  const findings = Array.isArray(result.findings) ? result.findings : []
  return findings
    .filter((finding) => finding.severity !== 'info' || finding.code === 'RDBE_CONVENTION')
    .map((finding) => {
      const mark = finding.severity === 'error' ? '✖' : finding.severity === 'warning' ? '!' : 'i'
      return `  ${mark} ${finding.code}: ${finding.message}`
    })
}

/**
 * Build the formula arithmetic tool.
 *
 * It is pure arithmetic on the plugin's own constants: no key, no network, no archive. The
 * numbers are the same ones the judgement path computes, from the same functions — which is
 * the point of putting it here rather than in a second plugin.
 *
 * @param {import('./bridge.js').GateBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @returns {object} a registry-ready tool definition.
 */
export function formulaTool(bridge, config, configuredOutputDir) {
  return defineTool({
    name: FORMULA_TOOL_NAME,
    description:
      'Parse one or more elemental formulas and report what they are made of: Hill formula, '
      + 'per-component composition, net charge, neutral and ion monoisotopic mass (IUPAC: the '
      + 'most abundant isotope of each element, not the lightest), conventional average mass, '
      + 'ring-and-double-bond equivalent, and the theoretical M+1/M+2 isotope pattern. It is '
      + 'pure arithmetic on this plugin\'s own constants — no API key, no network, no model — '
      + 'and it uses the same functions the judgement path uses, so a mass quoted here is the '
      + 'mass a candidate is judged on. '
      + 'The grammar accepts nested groups ((C2H5)2O), dot-separated components (C2H6O.H2O) and a '
      + 'charge ([C13H26NO2]+). An element this table has no isotope data for is refused by name. '
      + 'The ring-and-double-bond equivalent is withheld for elements the formula is not defined '
      + 'for (metals), and a value that depends on a convention says so. A trailing bare digit is '
      + 'read as a charge magnitude, as the written convention requires, and the ambiguity is '
      + 'reported. Pass `formulas` for a batch of up to 20; the complete table is written to CSV.',
    parameters: {
      formula: {
        type: 'string',
        description: 'One formula, e.g. C9H8O4, (C2H5)2O, C2H6O.H2O or [C13H26NO2]+.',
      },
      formulas: {
        type: 'array',
        items: { type: 'string' },
        description:
          'A batch of up to 20 formulas. Each is reported independently, so one refusal does '
          + 'not hide the others; the worst status becomes the result status.',
      },
      adduct: {
        type: 'string',
        description:
          'Optional ion to compute the m/z for, e.g. [M+H]+ or [M-H]-. It applies to a neutral '
          + 'formula only: giving an adduct together with a charged formula is contradictory and '
          + 'is reported as an error. Without an adduct the result carries the neutral mass and, '
          + 'for a charged formula, the ion mass.',
      },
      outputDir: {
        type: 'string',
        description:
          'Directory for the batch CSV. Defaults to the calling session\'s workspace, under '
          + 'output/dsh-gate; a single formula writes no file. The value is this plugin\'s '
          + 'artifact root, not a workspace it should add a directory to.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const payload = value ?? {}
        const results = Array.isArray(payload.results) ? payload.results : []
        const errors = results.filter((result) => result.status === 'error').length
        const warnings = results.filter((result) => result.status === 'warning').length
        const headline = `gate_formula: ${results.length} formula(s) — `
          + `${errors} error(s), ${warnings} warning(s)`
        const lines = []
        for (const result of results) {
          lines.push(formulaLine(result))
          lines.push(...formulaFindingLines(result))
        }
        let body = lines.join('\n')
        if (payload.csvPath !== undefined) body += `\n\nfull table: ${payload.csvPath}`
        if (body.length > MAX_RENDER_CHARS) {
          body = `${body.slice(0, MAX_RENDER_CHARS)}\n... truncated; the complete table is in `
            + 'the CSV named by `csvPath`.'
        }
        return [{ type: 'text', text: `${headline}\n${body}` }]
      },
    },
    execute: async (args, exec) => {
      const outputDir = outputDirArg(args, exec, configuredOutputDir)
      return bridge.formula({
        ...args.formula === undefined ? {} : { formula: args.formula },
        ...args.formulas === undefined ? {} : { formulas: args.formulas },
        ...args.adduct === undefined ? {} : { adduct: args.adduct },
        ...outputDir === undefined ? {} : { outputDir },
      }, exec.signal)
    },
  })
}

/**
 * Build the composition enumeration tool.
 *
 * The reverse direction: an observed m/z and a stated mass accuracy in, the compositions that
 * fit out. It names what it searched and what the filters removed, so a short list cannot be
 * read as "there is nothing else".
 *
 * @param {import('./bridge.js').GateBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @returns {object} a registry-ready tool definition.
 */
export function enumerateTool(bridge, config, configuredOutputDir) {
  return defineTool({
    name: ENUMERATE_TOOL_NAME,
    description:
      'Enumerate elemental compositions consistent with an observed precursor m/z and a stated '
      + 'mass accuracy, with each composition\'s mass error, ring-and-double-bond equivalent and '
      + 'theoretical isotope pattern. Pure arithmetic: no API key, no network, no model, and it '
      + 'does not choose a compound — it lists what the stated tolerance and element ranges allow. '
      + 'The element bounds are overlaid on the built-in ranges (an element you leave out keeps '
      + 'its default; [0, 0] excludes it), and the ranges actually searched are reported. The '
      + 'walk is bounded: if it cannot finish it refuses and says so, rather than reporting an '
      + 'empty set. A composition whose RDBE is not defined for its elements is shown with the '
      + 'value absent, not dropped.',
    parameters: {
      precursorMz: {
        type: 'number',
        required: true,
        description: 'Observed precursor m/z, in Th. Required; never inferred from a peak list.',
      },
      precisionPpm: {
        type: 'number',
        description:
          "The acquisition's mass accuracy in ppm. Defaults to the deployment setting. A "
          + 'unit-resolution mass cannot constrain a composition and is refused rather than '
          + 'searched.',
      },
      adduct: {
        type: 'string',
        description:
          "Which ion the m/z refers to, e.g. [M+H]+ (default), [M]+, [M+Na]+ or [M-H]-. It "
          + 'changes the neutral mass the enumeration targets, and with it the whole set.',
      },
      bounds: {
        type: 'object',
        additionalProperties: true,
        description:
          'Per-element (min, max) atom counts, e.g. {"C": [1, 40], "H": [0, 80]}. Overlaid on '
          + 'the built-in ranges; [0, 0] excludes an element. The cost is driven by the ranges, '
          + 'not the tolerance: a permissive table can exhaust the budget, and the refusal says '
          + 'so and names this parameter. A range that excludes the true composition removes it '
          + 'silently, so state what the sample can contain rather than narrowing until it fits.',
      },
      requireIntegerRdbe: {
        type: 'boolean',
        description:
          'Keep only compositions whose RDBE is a whole number. Default false: a radical ion '
          + 'has a half-integer value, and a composition whose RDBE is not defined cannot be '
          + 'shown to be closed-shell, so it is dropped when this is true.',
      },
      limit: {
        type: 'integer',
        description:
          'How many compositions to list inline (default 20, at most 200). The complete table '
          + 'is always in the CSV named by `csvPath`.',
      },
      outputDir: {
        type: 'string',
        description:
          "Directory for the composition CSV. Defaults to the calling session's workspace, "
          + 'under output/dsh-gate. The value is this plugin\'s artifact root.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const payload = value ?? {}
        const candidates = Array.isArray(payload.candidates) ? payload.candidates : []
        const headline = `gate_enumerate: ${payload.count ?? 0} composition(s) within `
          + `${payload.precisionPpm ?? '?'} ppm of ${payload.precursorMz ?? '?'} (${payload.adduct ?? '?'})`
        const lines = candidates.map((candidate) => {
          const unsupported = Array.isArray(candidate.rdbe_unsupported)
            ? candidate.rdbe_unsupported
            : []
          const rdbe = candidate.rdbe === undefined
            ? `RDBE not defined${unsupported.length === 0 ? '' : ` (${unsupported.join(', ')})`}`
            : `RDBE ${candidate.rdbe}`
          const m1 = candidate.isotope_theory?.m_plus_1
          return `${candidate.formula} — ${candidate.mass_error_ppm ?? '?'} ppm · ${rdbe}`
            + `${m1 === undefined ? '' : ` · M+1/M ${m1}`}`
        })
        const derivation = payload.derivation ?? {}
        let searched = `searched ${derivation.element_bounds ?? '?'} · visited `
          + `${derivation.combinations_visited ?? '?'} · ${derivation.compositions_within_window ?? '?'} `
          + 'in window'
        const excluded = derivation.excluded ?? {}
        const dropped = Object.entries(excluded)
          .map(([reason, count]) => `${count} ${reason}`)
          .join(', ')
        if (dropped !== '') searched += ` · excluded ${dropped}`
        let body = [searched, ...lines].join('\n')
        if (payload.omitted !== undefined) body += `\n... ${payload.omitted} more in \`csvPath\``
        if (payload.note !== undefined && payload.omitted === undefined) body += `\n${payload.note}`
        if (payload.csvPath !== undefined) body += `\nfull table: ${payload.csvPath}`
        if (body.length > MAX_RENDER_CHARS) {
          body = `${body.slice(0, MAX_RENDER_CHARS)}\n... truncated; the complete table is in `
            + 'the CSV named by `csvPath`.'
        }
        return [{ type: 'text', text: `${headline}\n${body}` }]
      },
    },
    execute: async (args, exec) => {
      const outputDir = outputDirArg(args, exec, configuredOutputDir)
      const precisionPpm = args.precisionPpm ?? config.precisionPpm
      return bridge.enumerate({
        precursorMz: args.precursorMz,
        ...precisionPpm === undefined ? {} : { precisionPpm },
        ...args.adduct === undefined ? {} : { adduct: args.adduct },
        ...args.bounds === undefined ? {} : { bounds: args.bounds },
        ...args.requireIntegerRdbe === undefined
          ? {}
          : { requireIntegerRdbe: args.requireIntegerRdbe },
        ...args.limit === undefined ? {} : { limit: args.limit },
        ...outputDir === undefined ? {} : { outputDir },
      }, exec.signal)
    },
  })
}

/**
 * Build every tool this plugin contributes, in registration order.
 * @param {import('./bridge.js').GateBridge} bridge - the worker handle.
 * @param {object} config - the deployment configuration.
 * @param {string|undefined} configuredOutputDir - the deployment's pinned output directory.
 * @returns {object[]} registry-ready tool definitions.
 */
export function buildTools(bridge, config, configuredOutputDir) {
  return [
    checkTool(bridge, config),
    prepareTool(bridge, config, configuredOutputDir),
    judgeTool(bridge, config, configuredOutputDir),
    readTool(bridge, config, configuredOutputDir),
    formulaTool(bridge, config, configuredOutputDir),
    enumerateTool(bridge, config, configuredOutputDir),
  ]
}
