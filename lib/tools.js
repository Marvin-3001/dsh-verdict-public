/**
 * The model-facing tools this plugin contributes.
 *
 * Six tools, all following one convention: the complete material goes to disk and only a
 * bounded summary is rendered into the conversation, so a run with forty candidates does
 * not flood the context.
 *
 * `verdict_preview` is the one worth explaining. It builds the exact request body that
 * `verdict_judge` would send — the state, the questions, the token budget — and sends
 * nothing. That makes the most error-prone part of the pipeline (the shaping) reviewable
 * for free, with no key and no network, which is also why it is the place a first-time
 * user should start.
 *
 * @module dsh-verdict/tools
 */

import { isAbsolute, join, resolve } from 'node:path'

import { defineTool } from '@deepseek-ai/dsh-tools'

/** Registered name of the environment check tool. */
export const CHECK_TOOL_NAME = 'verdict_doctor'

/** Registered name of the shaping preview tool. */
export const PREPARE_TOOL_NAME = 'verdict_preview'

/** Registered name of the judgement tool. */
export const JUDGE_TOOL_NAME = 'verdict_judge'

/** Registered name of the re-render tool. */
export const READ_TOOL_NAME = 'verdict_report'

/** Registered name of the formula arithmetic tool. */
export const FORMULA_TOOL_NAME = 'formula_describe'

/** Registered name of the composition enumeration tool. */
export const ENUMERATE_TOOL_NAME = 'formula_enumerate'

/** Cap on the rendered JSON so one call cannot flood the model's context. */
const MAX_RENDER_CHARS = 7000

/**
 * Where this plugin's artifacts go by default inside one session workspace.
 *
 * The value the caller passes as `outputDir` IS this plugin's artifact root: nothing is
 * added below it, so pinning it at `<somewhere>/output/dsh-verdict` keeps these files in
 * their own directory rather than dropping them into a shared `output/` root.
 */
const OUTPUT_ROOT_NAME = 'output'
const OUTPUT_SUBDIR = 'dsh-verdict'

/**
 * This plugin's default output directory inside one session workspace.
 * @param {string} workspace - the session workspace.
 * @returns {string} an absolute directory (not guaranteed to exist).
 */
function pluginOutputDir(workspace) {
  return join(workspace, OUTPUT_ROOT_NAME, OUTPUT_SUBDIR)
}

/**
 * Candidates listed in full in a `verdict_judge` tool result.
 *
 * The archive is the complete record; this is the summary that goes into the conversation. Ten is
 * enough to see what the run decided and small enough that the rendering stays a whole JSON
 * document rather than a truncated one.
 */
const MAX_RENDERED_VERDICTS = 10

/**
 * The bounded projection of a run that a `verdict_judge` call returns to the model.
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
 * `<session workspace>/output/dsh-verdict`.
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
 * The parameter schema shared by `verdict_preview` and `verdict_judge`.
 *
 * Written out once so the two tools cannot drift: the preview is only trustworthy if it
 * accepts exactly what the judge accepts.
 */
const INPUT_PARAMETERS = {
  source: {
    type: 'string',
    required: true,
    description:
      'Path to an mzML or a "mz,intensity" CSV; format is detected by content. Vendor raw, '
      + 'images and text are refused.',
  },
  hitTable: {
    type: 'string',
    description:
      'Candidate source A: a CSV of library hits (needs name and formula). Omit to enumerate '
      + 'from the precursor m/z.',
  },
  precisionPpm: {
    type: 'number',
    description:
      'Acquisition mass accuracy in ppm. Required for enumeration; optional for a hit table '
      + '(else no mass error).',
  },
  precursorMz: {
    type: 'number',
    description:
      'Precursor m/z for the mass error; read from the mzML precursor list, never inferred '
      + 'from peaks.',
  },
  adduct: {
    type: 'string',
    description:
      "Ion for the precursor m/z: '[M+H]+' (default), '[M]+', '[M+Na]+', '[M-H]-'. One "
      + 'adduct; sets the neutral mass.',
  },
  enumerateCandidates: {
    type: 'boolean',
    description:
      'Force (true) or suppress (false) enumeration. Default: runs only when no hitTable is given.',
  },
  requireIntegerRdbe: {
    type: 'boolean',
    description:
      'Keep only enumerated compositions with a whole-number RDBE (closed-shell neutrals).',
  },
  bounds: {
    type: 'object',
    additionalProperties: true,
    description:
      'Per-element [min,max] counts, e.g. {"C":[1,40]}, overlaid on the defaults; [0,0] excludes. '
      + 'Cost follows the ranges, not ppm. A range that excludes the true composition removes '
      + 'it silently.',
  },
  retentionTimeMin: {
    type: 'number',
    description: 'Retention time in minutes; required for mzML, ignored for a peak CSV.',
  },
  readMsLevel: {
    type: 'integer',
    description: 'Which MS level to read: 1=MS1/EI, 2=MS2 product-ion scans. Integer.',
  },
  scanMode: {
    type: 'string',
    enum: ['nearest', 'apex', 'window'],
    description:
      "'nearest' (default) = closest scan; 'apex' = most intense in windowMin; 'window' = "
      + 'merge. Peak CSV: nearest only.',
  },
  windowMin: {
    type: 'number',
    description: 'Half-width of the apex/merge window, minutes. Default 0.05.',
  },
  mergeTolerance: {
    type: 'number',
    description: "m/z span merged into one peak in 'window' mode, Da. Default 0.01.",
  },
  maxPeaks: {
    type: 'integer',
    description:
      'Strongest peaks put in the state (default 20). The full peak list is never sent.',
  },
  maxCandidatesTotal: {
    type: 'integer',
    description:
      'Candidate-set ceiling; beyond it the closest mass errors are kept and the dropped count '
      + 'is archived.',
  },
  model: {
    type: 'string',
    description:
      'TypeSafe model id for this call, overriding the deployment setting. Pin a version once '
      + 'a threshold is tuned.',
  },
  outputDir: {
    type: 'string',
    description:
      'Artifact root; the value IS the root (default <workspace>/output/dsh-verdict). Preview '
      + 'accepts and ignores it.',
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
  // 参数根是开放对象：旧键会被静默丢弃，然后走默认值。改名必须响亮地失败。
  if (Object.hasOwn(args, 'mode')) {
    throw new Error(
      'mode was renamed to scanMode; this call was rejected rather than silently '
      + 'taking the default.',
    )
  }
  const payload = {
    source: requirePath(args.source, 'dsh-verdict'),
    apiKeyEnv: config.apiKeyEnv,
  }
  if (config.envFile !== undefined) payload.envFile = config.envFile
  if (outputDir !== undefined) payload.outputDir = outputDir
  for (const key of [
    'hitTable', 'precisionPpm', 'precursorMz', 'adduct', 'enumerateCandidates', 'requireIntegerRdbe',
    'bounds', 'retentionTimeMin', 'readMsLevel', 'scanMode', 'windowMin', 'mergeTolerance',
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
      'Diagnose whether this machine can run a judgement; run it when a call fails, not every '
      + 'run. Reports the API key, client SDK, chemistry toolkit (RDKit), output-directory '
      + 'writability and the configured mass accuracy, and optionally probes the API host with '
      + 'one unauthenticated request (probeEndpoint=false keeps it fully offline). It never '
      + 'changes a setting: a missing key is reported, not fixed; everything except '
      + 'verdict_judge works without one.',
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
          'Set false to skip the unauthenticated reachability probe; the check then touches '
          + 'no network.',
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
          ? `verdict environment ready (${value.checks.length} checks, ${warned.length} warning(s))`
          : `verdict environment NOT ready: ${failed.length} check(s) failed`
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
      'Start here: build the exact request verdict_judge would send — the state, the questions, '
      + 'the token budget — and send nothing. Free: no API key, no network, no files — it writes '
      + 'nothing. It accepts exactly the judge\'s parameters, so a successful preview means the '
      + 'judge will shape the same request; outputDir is accepted and ignored because nothing is '
      + 'archived. Run verdict_judge when the request must be kept.',
    parameters: INPUT_PARAMETERS,
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const budget = value.budget ?? {}
        const headline = `verdict_preview: ${value.candidateCount} candidate(s), `
          + `${Object.keys(value.questions).length} question(s), `
          + `~${budget.state_plus_longest_question ?? '?'} of ${budget.budget_tokens ?? '?'} tokens `
          + '(nothing sent)'
        return renderValue(headline, value, (totalChars) =>
          `... truncated (${totalChars} chars total). This preview writes no files: nothing was `
          + 'sent and nothing was archived, so there is no path to follow. Lower `maxPeaks` to '
          + 'shrink the state, or run `verdict_judge`, which archives the whole request and can be '
          + 're-read with `verdict_report`.')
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
      'Send a paid TypeSafe (Jev) request and archive the verdict; run verdict_preview first — '
      + 'it is free and shows exactly what will be sent. Candidates come only from a hit table or '
      + 'from compositions enumerated by this plugin, never from a language model. Mass error, '
      + 'RDBE and theoretical isotope intensities are computed here before the model sees '
      + 'anything, and the model only decides whether those values are acceptable. Verdicts are '
      + 'ordered by |mass error|, not confidence. If the API is unavailable or the response does '
      + 'not fit, every candidate is unjudged — reported, never guessed.',
    parameters: {
      ...INPUT_PARAMETERS,
      maxCandidatesPerRequest: {
        type: 'integer',
        description:
          'Candidates per API request (default 10); more candidates mean more requests.',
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
          ? `verdict_judge: NOT JUDGED (${unjudged.length} candidate(s)) — see unjudged in the payload`
          : `verdict_judge: ${carried.length} of ${verdicts.length} candidate(s) carried forward`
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
      'Re-render the report from an archived result file; re-decides nothing and contacts no '
      + 'API. Use it to read a past run again or to recreate a lost report. Every readable '
      + 'result file was written by verdict_judge and carries the state, the response and the '
      + 'model version it came from.',
    parameters: {
      resultPath: {
        type: 'string',
        required: true,
        description: 'Path to a `<run>.result.json` written by verdict_judge.',
      },
      runId: {
        type: 'string',
        description: 'Label for the rendered report. Defaults to the file name.',
      },
      outputDir: {
        type: 'string',
        description:
          'Directory for the report; default <workspace>/output/dsh-verdict. No session: no '
          + 'report file.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => renderValue(
        `verdict_report: report for '${value.runId}' re-rendered from the archive`,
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
 * @param {object} result - one entry of `formula_describe`'s `results`.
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
 * @param {object} result - one entry of `formula_describe`'s `results`.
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
      'Describe elemental formulas locally: Hill formula, per-component composition, charge, '
      + 'mono/avg mass, RDBE, and the theoretical isotope pattern. Pure arithmetic — no key, no '
      + 'network, no model — using the same functions the judgement path uses, so a mass quoted '
      + 'here is the mass a candidate is judged on. Accepts nested groups, dot-separated '
      + 'components and a charge; up to 20 formulas per call, full table in CSV. RDBE is '
      + 'withheld where undefined.',
    parameters: {
      formula: {
        type: 'string',
        description: 'One formula, e.g. C9H8O4, (C2H5)2O, C2H6O.H2O or [C13H26NO2]+.',
      },
      formulas: {
        type: 'array',
        items: { type: 'string' },
        description: 'A batch of up to 20 formulas; each is reported independently.',
      },
      adduct: {
        type: 'string',
        description:
          'Ion for the m/z, e.g. [M+H]+. Neutral formulas only; a charged formula plus adduct '
          + 'is an error.',
      },
      outputDir: {
        type: 'string',
        description: 'Directory for the batch CSV; default <workspace>/output/dsh-verdict.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const payload = value ?? {}
        const results = Array.isArray(payload.results) ? payload.results : []
        const errors = results.filter((result) => result.status === 'error').length
        const warnings = results.filter((result) => result.status === 'warning').length
        const headline = `formula_describe: ${results.length} formula(s) — `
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
      'Enumerate elemental compositions that fit an observed precursor m/z within a stated ppm, '
      + 'with mass error, RDBE and theoretical isotope pattern. Pure arithmetic: no key, no '
      + 'network, no model; it does not choose a compound. bounds are overlaid on the defaults '
      + 'and the searched ranges are reported; a range that excludes the true composition '
      + 'removes it silently. A budgeted walk: if it cannot finish it refuses, not reports an '
      + 'empty set.',
    parameters: {
      precursorMz: {
        type: 'number',
        required: true,
        description: 'Observed precursor m/z, in Th. Required; never inferred from a peak list.',
      },
      precisionPpm: {
        type: 'number',
        description: 'Acquisition mass accuracy in ppm; defaults to the deployment setting.',
      },
      adduct: {
        type: 'string',
        description:
          'Ion the m/z refers to: [M+H]+ (default), [M]+, [M+Na]+ or [M-H]-. Changes the whole '
          + 'set.',
      },
      bounds: {
        type: 'object',
        additionalProperties: true,
        description:
          'Per-element [min,max] counts, overlaid on the defaults; [0,0] excludes. Cost follows '
          + 'the ranges; a narrow range can silently drop the truth.',
      },
      requireIntegerRdbe: {
        type: 'boolean',
        description:
          'Keep only compositions with a whole-number RDBE. Default false: radical ions have '
          + 'half-integer values.',
      },
      limit: {
        type: 'integer',
        description:
          'Compositions listed inline (default 20, max 200); the full table is always in the CSV.',
      },
      outputDir: {
        type: 'string',
        description: 'Directory for the CSV; default <workspace>/output/dsh-verdict.',
      },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => {
        const payload = value ?? {}
        const candidates = Array.isArray(payload.candidates) ? payload.candidates : []
        const headline = `formula_enumerate: ${payload.count ?? 0} composition(s) within `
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
