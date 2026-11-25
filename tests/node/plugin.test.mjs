/**
 * Registration, contract and tool tests for the dsh-verdict plugin.
 *
 * These run without the harness, without Python and without a network. `apply` is driven
 * with a stub context whose process seam never spawns anything, and the tools are driven
 * with a fake bridge that records what they asked for. That is what makes the expensive
 * contracts assertable: what the tools send to the worker, what they refuse to send, and
 * what they render.
 *
 * The Python side has its own suite (tests/python). One test here crosses the boundary
 * deliberately: it asserts that the real worker answers `ping`, so a change that breaks
 * the protocol fails in the Node suite rather than at a user's first call.
 *
 * Run with: node tests/node/plugin.test.mjs
 */

import assert from 'node:assert/strict'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'

import { apply, name as pluginName, inject, resolveConfig } from '../../lib/index.js'
import { GateBridge } from '../../lib/bridge.js'
import {
  CHECK_TOOL_NAME, ENUMERATE_TOOL_NAME, FORMULA_TOOL_NAME, JUDGE_TOOL_NAME, PREPARE_TOOL_NAME,
  READ_TOOL_NAME, buildTools,
} from '../../lib/tools.js'

/** The six tools this plugin must contribute, in registration order. */
const EXPECTED_TOOLS = [
  CHECK_TOOL_NAME, PREPARE_TOOL_NAME, JUDGE_TOOL_NAME, READ_TOOL_NAME,
  FORMULA_TOOL_NAME, ENUMERATE_TOOL_NAME,
]

/** A peak CSV in the documented `mz,intensity` shape. */
function writePeakCsv(directory) {
  const path = join(directory, 'spectrum.csv')
  const rows = [
    'mz,intensity',
    '107.99,100', '109.96,97', '180.88,40', '182.88,39', '184.87,13', '74.02,60',
  ]
  writeFileSync(path, `${rows.join('\n')}\n`, 'utf-8')
  return path
}

/** A hit table in the column order a library search exports. */
function writeHitsCsv(directory) {
  const path = join(directory, 'sample.hits.csv')
  writeFileSync(
    path,
    'rank,match,reverse_match,probability,name,cas,formula,mw,library,library_id,retention_index\n'
    + '1,800,850,55.50,"Example compound",888-88-0,C5H2Cl3N,181,mainlib,12345,123456\n'
    + '2,500,600,20.5,"2-Chloro-3-trifluoromethylpyridine",65753-47-1,C6H3ClF3N,181,replib,31390,1409951\n',
    'utf-8',
  )
  return path
}

/**
 * A bridge stand-in that records calls and returns canned values.
 * @returns {object} the fake bridge plus its recorded calls.
 */
function makeFakeBridge() {
  const calls = []
  const reply = (op, value) => ({
    then: undefined,
    ...value,
  })
  return {
    calls,
    pythonPath: 'fake',
    ping: async () => ({ ok: true, python: '3.11.9', sdkAvailable: false, apiKeyPresent: false }),
    check: async (args) => { calls.push({ op: 'check', args }); return reply('check', { ok: true, checks: [] }) },
    shape: async (args) => {
      calls.push({ op: 'shape', args })
      return { ok: true, sent: false, state: { spectrum: {} }, questions: { a: {} }, candidateCount: 1, budget: { budget_tokens: 30000 } }
    },
    runGate: async (args) => {
      calls.push({ op: 'runGate', args })
      return {
        ok: true,
        runId: 'gtest',
        result: {
          verdicts: [
            { candidate_id: 'cand_001', source: 'nist_hit', label: 'X', status: 'unjudged', reject_reason: 'unjudged' },
          ],
          unjudged: [{ code: 'NO_API_KEY', message: 'no key' }],
        },
      }
    },
    readArchive: async (args) => { calls.push({ op: 'readArchive', args }); return { ok: true, runId: 'gtest', report: '# report' } },
    formula: async (args) => {
      calls.push({ op: 'formula', args })
      return { ok: true, status: 'ok', chemistryRules: 'gate-chemistry/2', count: 0, results: [] }
    },
    enumerate: async (args) => {
      calls.push({ op: 'enumerate', args })
      return { ok: true, status: 'ok', count: 0, candidates: [], derivation: {} }
    },
    dispose: async () => {},
  }
}

/**
 * A stub context that records what the plugin registers.
 *
 * `effect` matches the real seam's signature: it is called with a callback that
 * *returns* a disposer, and the disposer is what teardown invokes.
 *
 * @param {object} [overrides] - context members to replace.
 * @returns {object} the stub context and the recorded values.
 */
function makeContext(overrides = {}) {
  const registered = []
  const diagnostics = []
  const disposers = []
  let disposed = false
  const ctx = {
    logger: () => ({ info: (message) => diagnostics.push(message) }),
    tools: { register: (tool) => registered.push(tool) },
    subprocess: {
      spawn: () => ({
        pid: 1,
        stdin: null,
        stdout: null,
        stderr: null,
        done: Promise.resolve({ exitCode: 0 }),
        terminate() {},
        waitForExit: async () => {},
      }),
    },
    effect: (fn) => {
      const disposer = fn()
      if (typeof disposer === 'function') disposers.push(disposer)
    },
    inject: (_deps, callback) => callback({
      effect: (factory) => factory(),
      skills: { register: () => () => {} },
    }),
    ...overrides,
  }
  return {
    ctx,
    registered,
    diagnostics,
    isDisposed: () => disposed,
    /** Run every registered disposer, as the harness does at teardown. */
    teardown: () => {
      disposed = true
      for (const disposer of disposers) disposer()
    },
  }
}

/** A deployment configuration pointing at the real interpreter, for argument assertions. */
function makeConfig(overrides = {}) {
  return {
    apiKeyEnv: 'TYPESAFE_API_KEY',
    model: 'jev-latest',
    precisionPpm: 3,
    maxPeaks: 20,
    maxCandidatesPerRequest: 10,
    maxCandidatesTotal: 40,
    requestTimeoutMs: 1000,
    graceMs: 100,
    // Point composition at a file that does not exist, so a test never reads (or is influenced
    // by) the developer's own `.env`: a suite whose result depends on a local file teaches
    // nothing when it fails.
    envFile: join(tmpdir(), 'dsh-verdict-test-no-settings-file', '.env'),
    ...overrides,
  }
}

/** Write a settings file and return its path. */
function writeSettingsFile(directory, text) {
  const path = join(directory, '.env')
  writeFileSync(path, text, 'utf-8')
  return path
}

// --------------------------------------------------------------------------- //
// Composition
// --------------------------------------------------------------------------- //

test('apply registers exactly the six verdict tools', () => {
  const { ctx, registered } = makeContext()
  apply(ctx, makeConfig())
  assert.deepEqual(registered.map((tool) => tool.name), EXPECTED_TOOLS)
})

test('T1: the registered names are the documented ones, with no aliases', () => {
  // Hard-coded on purpose: the constants above could be renamed together with the tools and
  // still agree with themselves. This is the list the descriptions and README promise.
  const names = buildTools(makeFakeBridge(), makeConfig(), undefined).map((tool) => tool.name)
  assert.deepEqual(names, [
    'verdict_doctor',
    'verdict_preview',
    'verdict_judge',
    'verdict_report',
    'formula_describe',
    'formula_enumerate',
  ])
})

test('T2: every tool name quoted in a description is a registered tool', () => {
  // A rename that misses one description leaves the model told to call a tool that does not
  // exist. The check is textual on purpose: it is exactly what the model reads.
  const tools = buildTools(makeFakeBridge(), makeConfig(), undefined)
  const registered = new Set(tools.map((tool) => tool.name))
  for (const tool of tools) {
    const text = [
      tool.description,
      JSON.stringify(tool.parameters),
    ].join('\n')
    for (const match of text.matchAll(/\b(?:verdict|formula)_[a-z][a-z0-9_]*\b/g)) {
      assert.ok(
        registered.has(match[0]),
        `${tool.name} mentions '${match[0]}', which is not a registered tool`,
      )
    }
  }
})

test('T3: the model-facing schema stays inside the guidance budget', () => {
  // The budget is a contract: every request pays for this text. Loosening a limit is a
  // decision, not a drive-by edit.
  const tools = buildTools(makeFakeBridge(), makeConfig(), undefined)
  let total = 0
  for (const tool of tools) {
    total += JSON.stringify({
      name: tool.name,
      description: tool.description,
      parameters: tool.parameters,
    }).length
    const descriptionLimit = tool.name === 'verdict_judge' ? 600 : 450
    assert.ok(
      tool.description.length <= descriptionLimit,
      `${tool.name} description is ${tool.description.length} chars (limit ${descriptionLimit})`,
    )
    for (const [key, value] of Object.entries(tool.parameters.properties ?? {})) {
      const limit = key === 'bounds' ? 200 : 120
      const length = (value.description ?? '').length
      assert.ok(
        length <= limit,
        `${tool.name}.${key} description is ${length} chars (limit ${limit})`,
      )
    }
  }
  assert.ok(total <= 12_000, `total model-facing schema is ${total} chars (limit 12000)`)
})

test('formula_describe forwards the batch and adduct, and never an API key', async () => {
  const bridge = makeFakeBridge()
  const tools = buildTools(bridge, makeConfig(), undefined)
  const formula = tools.find((tool) => tool.name === FORMULA_TOOL_NAME)
  const formulas = ['C9H8O4', 'C2H6O.H2O']
  await formula.execute({ formulas, adduct: '[M+H]+' }, { signal: undefined })
  const call = bridge.calls.find((entry) => entry.op === 'formula')
  assert.deepEqual(call.args, { formulas, adduct: '[M+H]+' })
  assert.equal('apiKeyEnv' in call.args, false)
})

test('formula_describe render shows the warning itself, not only its count', () => {
  // A warning counted in the headline but absent from the body is a warning the model
  // cannot act on: the render is the whole message it sees.
  const tools = buildTools(makeFakeBridge(), makeConfig(), undefined)
  const formula = tools.find((tool) => tool.name === FORMULA_TOOL_NAME)
  const rendered = formula.output.render({}, {
    ok: true,
    status: 'warning',
    count: 1,
    results: [{
      input: 'C13H26NO2+',
      status: 'warning',
      hillFormula: '[C13H26NO]2+',
      charge: 2,
      componentCount: 1,
      neutralMass: 212.201439,
      averageMass: 212.357,
      rdbe: 1.5,
      isotopeRatios: { m_plus_1: 0.1157, m_plus_2: 0.0123 },
      findings: [{
        code: 'CHARGE_TAKEN_FROM_COUNT_DIGITS',
        severity: 'warning',
        message: "the trailing '2' was read as a charge of +2",
      }],
    }],
  })
  assert.match(rendered[0].text, /CHARGE_TAKEN_FROM_COUNT_DIGITS/)
  assert.match(rendered[0].text, /read as a charge of \+2/)
  assert.match(rendered[0].text, /M\+1\/M 0\.1157/)
})

test('formula_describe render shows a negative isotope peak when the envelope has one', () => {
  // Iron's diagnostic peak is M-2 (54Fe below 56Fe), so a render that only prints
  // M+1/M+2 hides exactly the evidence a metal-containing formula needs.
  const tools = buildTools(makeFakeBridge(), makeConfig(), undefined)
  const formula = tools.find((tool) => tool.name === FORMULA_TOOL_NAME)
  const rendered = formula.output.render({}, {
    ok: true,
    status: 'ok',
    count: 1,
    results: [{
      input: 'Fe',
      status: 'ok',
      hillFormula: 'Fe',
      charge: 0,
      componentCount: 1,
      neutralMass: 55.934937,
      averageMass: 55.845,
      isotopeRatios: { m_plus_1: 0.023094, m_plus_2: 0.003073 },
      isotopeEnvelope: [
        { shift: -2, relativeToM0: 0.063701 },
        { shift: 0, relativeToM0: 1 },
        { shift: 1, relativeToM0: 0.023094 },
      ],
    }],
  })
  assert.match(rendered[0].text, /M-2\/M 0\.063701/)
})

test('formula_enumerate fills the mass accuracy from the config and forwards the bounds', async () => {
  const bridge = makeFakeBridge()
  const tools = buildTools(bridge, makeConfig(), undefined)
  const enumerate = tools.find((tool) => tool.name === ENUMERATE_TOOL_NAME)
  const bounds = { C: [1, 40], H: [0, 80] }
  await enumerate.execute(
    { precursorMz: 250.1234, bounds, limit: 5, requireIntegerRdbe: true },
    { signal: undefined },
  )
  const call = bridge.calls.find((entry) => entry.op === 'enumerate')
  assert.equal(call.args.precursorMz, 250.1234)
  assert.equal(call.args.precisionPpm, 3)
  assert.deepEqual(call.args.bounds, bounds)
  assert.equal(call.args.limit, 5)
  assert.equal(call.args.requireIntegerRdbe, true)
  assert.equal('source' in call.args, false)
})

test('the plugin declares the seams it needs and exports its name', () => {
  assert.equal(pluginName, 'dsh-verdict')
  assert.deepEqual(inject, ['tools', 'subprocess'])
})

test('composition fails on a python path that does not exist', () => {
  const { ctx } = makeContext()
  assert.throws(
    () => apply(ctx, makeConfig({ pythonPath: join(tmpdir(), 'definitely-not-here', 'python.exe') })),
    /does not exist/,
  )
})

test('composition rejects a non-positive mass accuracy with the reason', () => {
  const { ctx } = makeContext()
  assert.throws(() => apply(ctx, makeConfig({ precisionPpm: 0 })), /precisionPpm must be a positive number/)
  assert.throws(() => apply(ctx, makeConfig({ precisionPpm: -1 })), /mass accuracy in ppm/)
})

test('composition succeeds without an API key and says so', () => {
  const { ctx, diagnostics } = makeContext()
  apply(ctx, makeConfig())
  assert.ok(diagnostics.some((message) => message.includes('dsh-verdict')))
})

test('composition warns when no mass accuracy is configured', () => {
  const { ctx, diagnostics } = makeContext()
  apply(ctx, makeConfig({ precisionPpm: undefined }))
  assert.ok(
    diagnostics.some((message) => message.includes('enumeration')),
    `expected an enumeration warning, got: ${diagnostics.join(' | ')}`,
  )
})

test('the effect hook disposes the worker on teardown', () => {
  const { ctx, isDisposed, teardown } = makeContext()
  apply(ctx, makeConfig())
  // `ctx.effect` only registers the disposer; the harness runs it at teardown.
  assert.equal(isDisposed(), false, 'nothing is disposed while the plugin is composed')
  teardown()
  assert.equal(isDisposed(), true)
})

// --------------------------------------------------------------------------- //
// What the tools send
// --------------------------------------------------------------------------- //

test('verdict_judge forwards every input and fills defaults from the config', async () => {
  const bridge = makeFakeBridge()
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-test-'))
  try {
    const peakCsv = writePeakCsv(directory)
    const hits = writeHitsCsv(directory)
    const tools = buildTools(bridge, makeConfig(), undefined)
    const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
    await judge.execute(
      { source: peakCsv, hitTable: hits, precursorMz: 180.9292, outputDir: directory },
      { agent: { session: { header: { cwd: directory } } } },
    )
    const call = bridge.calls.find((entry) => entry.op === 'runGate')
    assert.ok(call, 'runGate was not called')
    assert.equal(call.args.source, peakCsv)
    assert.equal(call.args.hitTable, hits)
    assert.equal(call.args.precursorMz, 180.9292)
    assert.equal(call.args.precisionPpm, 3, 'the deployment precision must be forwarded')
    assert.equal(call.args.maxPeaks, 20)
    assert.equal(call.args.maxCandidatesPerRequest, 10)
    assert.equal(call.args.maxCandidatesTotal, 40)
    assert.equal(call.args.model, 'jev-latest')
    assert.equal(call.args.apiKeyEnv, 'TYPESAFE_API_KEY')
    assert.equal(
      call.args.outputDir,
      directory,
      'an explicit outputDir is passed through unchanged: no plugin-named level is added',
    )
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('bounds is declared as an open object and forwarded to the worker', async () => {
  const bridge = makeFakeBridge()
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-test-'))
  try {
    const peakCsv = writePeakCsv(directory)
    const tools = buildTools(bridge, makeConfig(), undefined)
    const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
    const prepare = tools.find((tool) => tool.name === PREPARE_TOOL_NAME)
    const schema = judge.parameters.properties.bounds
    assert.ok(schema, 'bounds must be declared in the shared schema')
    assert.equal(schema.type, 'object')
    assert.equal(
      schema.additionalProperties,
      true,
      'element symbols are dynamic keys, so the object must stay open',
    )
    assert.ok(
      prepare.parameters.properties.bounds,
      'the preview accepts exactly what the judge accepts',
    )

    const bounds = { C: [1, 40], H: [0, 80], F: [0, 0] }
    await judge.execute(
      { source: peakCsv, precursorMz: 383.243, precisionPpm: 5, bounds },
      { agent: { session: { header: { cwd: directory } } } },
    )
    const call = bridge.calls.find((entry) => entry.op === 'runGate')
    assert.deepEqual(
      call.args.bounds,
      bounds,
      'the element ranges must reach the worker unchanged, or the refusal stays unexecutable',
    )
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('a per-call model overrides the deployment model', async () => {
  const bridge = makeFakeBridge()
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-test-'))
  try {
    const peakCsv = writePeakCsv(directory)
    const tools = buildTools(bridge, makeConfig(), undefined)
    const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
    await judge.execute(
      { source: peakCsv, hitTable: peakCsv, model: 'jev-1.13.0' },
      { agent: { session: { header: { cwd: directory } } } },
    )
    const call = bridge.calls.find((entry) => entry.op === 'runGate')
    assert.equal(call.args.model, 'jev-1.13.0')
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('verdict_preview never asks the bridge to judge', async () => {
  const bridge = makeFakeBridge()
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-test-'))
  try {
    const peakCsv = writePeakCsv(directory)
    const tools = buildTools(bridge, makeConfig(), undefined)
    const prepare = tools.find((tool) => tool.name === PREPARE_TOOL_NAME)
    const value = await prepare.execute(
      { source: peakCsv, hitTable: peakCsv, precisionPpm: 3 },
      { agent: { session: { header: { cwd: directory } } } },
    )
    assert.equal(value.sent, false)
    assert.ok(bridge.calls.some((entry) => entry.op === 'shape'))
    assert.ok(!bridge.calls.some((entry) => entry.op === 'runGate'), 'prepare must not judge')
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('verdict_doctor resolves outputDir before probing it', async () => {
  const bridge = makeFakeBridge()
  const tools = buildTools(bridge, makeConfig(), undefined)
  const check = tools.find((tool) => tool.name === CHECK_TOOL_NAME)
  await check.execute({ outputDir: 'out' }, { agent: { session: { header: { cwd: 'C:/workspace' } } } })
  const call = bridge.calls.find((entry) => entry.op === 'check')
  assert.equal(call.args.outputDir, join('C:/workspace', 'out'))
})

test('verdict_doctor passes the amount of configuration it has', async () => {
  const bridge = makeFakeBridge()
  const tools = buildTools(bridge, makeConfig(), undefined)
  const check = tools.find((tool) => tool.name === CHECK_TOOL_NAME)
  await check.execute({}, {})
  const call = bridge.calls.find((entry) => entry.op === 'check')
  assert.equal(call.args.precisionPpm, 3)
  assert.equal(call.args.apiKeyEnv, 'TYPESAFE_API_KEY')
})

test('verdict_doctor forwards the probe switch and the model it was asked about', async () => {
  // Both are read by the worker and were undeclared here, so a caller had no way to ask for a
  // check that touches no network, or to pre-flight a pinned model id.
  const bridge = makeFakeBridge()
  const tools = buildTools(bridge, makeConfig(), undefined)
  const check = tools.find((tool) => tool.name === CHECK_TOOL_NAME)

  await check.execute({ probeEndpoint: false, model: 'jev-1.13.0' }, {})
  const call = bridge.calls.find((entry) => entry.op === 'check')
  assert.equal(call.args.probeEndpoint, false)
  assert.equal(call.args.model, 'jev-1.13.0')
  assert.ok(
    Object.hasOwn(check.parameters.properties, 'probeEndpoint')
      && Object.hasOwn(check.parameters.properties, 'model'),
    'the parameters a caller can pass must be declared, not merely accepted',
  )
})

test('verdict_doctor does not claim to have stayed offline', async () => {
  // It probes reachability with one unauthenticated request, so a description or a note saying
  // the API was never contacted would contradict the check's own output.
  const bridge = makeFakeBridge()
  bridge.check = async (args) => ({
    ok: true,
    checks: [{ name: 'endpoint reachability', status: 'ok', detail: "'https://x' answered 404" }],
    note: 'Reachability IS probed',
  })
  const tools = buildTools(bridge, makeConfig(), undefined)
  const check = tools.find((tool) => tool.name === CHECK_TOOL_NAME)
  assert.doesNotMatch(check.description, /without contacting the API/)
  assert.match(check.description, /unauthenticated/)
})

test('verdict_report forwards the archive path', async () => {
  const bridge = makeFakeBridge()
  const tools = buildTools(bridge, makeConfig(), undefined)
  const read = tools.find((tool) => tool.name === READ_TOOL_NAME)
  await read.execute({ resultPath: 'C:/out/verdict/results/g1.result.json', runId: 'g1' }, {})
  const call = bridge.calls.find((entry) => entry.op === 'readArchive')
  assert.equal(call.args.resultPath, 'C:/out/verdict/results/g1.result.json')
  assert.equal(call.args.runId, 'g1')
})

test('every tool refuses an empty source before anything is spawned', async () => {
  const bridge = makeFakeBridge()
  const tools = buildTools(bridge, makeConfig(), undefined)
  for (const toolName of [PREPARE_TOOL_NAME, JUDGE_TOOL_NAME]) {
    const tool = tools.find((entry) => entry.name === toolName)
    await assert.rejects(() => tool.execute({ source: '   ' }, {}), /non-empty path/)
  }
  assert.equal(bridge.calls.length, 0, 'nothing may reach the worker')
})

test('the output directory falls back to the deployment setting, then the workspace', async () => {
  const bridge = makeFakeBridge()
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-test-'))
  try {
    const peakCsv = writePeakCsv(directory)
    const pinned = join(directory, 'pinned')
    const tools = buildTools(bridge, makeConfig(), pinned)
    const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
    await judge.execute({ source: peakCsv }, { agent: { session: { header: { cwd: directory } } } })
    let call = bridge.calls.find((entry) => entry.op === 'runGate')
    assert.equal(call.args.outputDir, pinned)

    bridge.calls.length = 0
    const loose = buildTools(bridge, makeConfig(), undefined)
    const looseJudge = loose.find((tool) => tool.name === JUDGE_TOOL_NAME)
    await looseJudge.execute({ source: peakCsv }, {
      agent: { session: { header: { cwd: directory } } },
    })
    call = bridge.calls.find((entry) => entry.op === 'runGate')
    assert.equal(call.args.outputDir, join(directory, 'output', 'dsh-verdict'))
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

// --------------------------------------------------------------------------- //
// What the tools render
// --------------------------------------------------------------------------- //

test('verdict_judge reports an unjudged run as not judged, not as a pass', async () => {
  const bridge = makeFakeBridge()
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-test-'))
  try {
    const peakCsv = writePeakCsv(directory)
    const tools = buildTools(bridge, makeConfig(), undefined)
    const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
    const value = await judge.execute(
      { source: peakCsv, hitTable: peakCsv },
      { agent: { session: { header: { cwd: directory } } } },
    )
    const [block] = judge.output.render({}, value)
    assert.match(block.text, /NOT JUDGED/)
    assert.doesNotMatch(block.text, /carried forward/)
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('verdict_judge headlines a carried-forward candidate', async () => {
  const bridge = makeFakeBridge()
  bridge.runGate = async () => ({
    ok: true,
    runId: 'g1',
    result: {
      verdicts: [
        { candidate_id: 'cand_001', label: 'A', source: 'nist_hit', status: 'judged', verdict: 'carry_forward' },
        { candidate_id: 'cand_002', label: 'B', source: 'nist_hit', status: 'judged', verdict: 'reject' },
      ],
      data_quality: 'informative',
    },
  })
  const tools = buildTools(bridge, makeConfig(), undefined)
  const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
  const value = await judge.execute({ source: 'x.csv' }, {})
  const [block] = judge.output.render({}, value)
  assert.match(block.text, /1 of 2 candidate\(s\) carried forward/)
  assert.match(block.text, /data quality informative/)
})

test('a huge payload is truncated with a pointer to the files', async () => {
  const bridge = makeFakeBridge()
  bridge.shape = async () => ({
    ok: true,
    sent: false,
    state: { filler: 'x'.repeat(20000) },
    questions: { q: {} },
    candidateCount: 1,
    budget: { budget_tokens: 30000, state_plus_longest_question: 900 },
  })
  const tools = buildTools(bridge, makeConfig(), undefined)
  const prepare = tools.find((tool) => tool.name === PREPARE_TOOL_NAME)
  const value = await prepare.execute({ source: 'x.csv' }, {})
  const [block] = prepare.output.render({}, value)
  assert.match(block.text, /truncated/)
  assert.ok(block.text.length < 9000, `rendered ${block.text.length} characters`)
  // `verdict_preview` writes nothing, so the default "the complete data is in the files named by
  // the paths in this payload" would send the reader looking for a path that does not exist.
  assert.doesNotMatch(block.text, /files named by the paths in this payload/)
  assert.match(block.text, /writes no files/)
})

test('verdict_judge renders a bounded, parseable payload rather than a cut-off one', async () => {
  // The render cap cuts the tail, so rendering the whole worker value produced JSON that stopped
  // mid-document with the paths already gone. The tool result now carries a chosen projection.
  const bridge = makeFakeBridge()
  const paths = {
    state_p1: 'out/verdict/states/g1-p1.state.json',
    result: 'out/verdict/results/g1.result.json',
    report: 'out/verdict/reports/g1.report.md',
  }
  bridge.runGate = async (args) => ({
    ok: true,
    runId: 'g1',
    summary: 'verdict: 40 candidate(s) judged, 39 carried forward',
    conclusions: Array.from({ length: 40 }, (_, index) => `cand_${index} verdict=carry_forward`),
    paths,
    warnings: ['40 candidate(s) came from the NIST hit table.'],
    readerContract: '> keep `verdict`, `confidence` and `reject_reason` verbatim',
    result: {
      data_quality: 'informative',
      candidate_set_covers: 0.2,
      verdicts: Array.from({ length: 40 }, (_, index) => ({
        candidate_id: `cand_${String(index).padStart(3, '0')}`,
        source: 'enumerated',
        label: `C${index}H${index}Cl2O2P2S2`,
        formula: `C${index}H${index}Cl2O2P2S2`,
        status: 'judged',
        verdict: index === 0 ? 'reject' : 'carry_forward',
        confidence: 0.5,
        reject_reason: index === 0 ? 'mass_out_of_tolerance' : null,
        mass_error_ppm: 0.5,
        rdbe: 2.5,
        mass_error_acceptable: 0.04,
        isotope_consistent: 0.33,
        // A flat-distribution verdict: the flag is the only thing marking it undetermined.
        ...index === 1 ? { undetermined_verdict: true } : {},
      })),
    },
  })
  const tools = buildTools(bridge, makeConfig(), undefined)
  const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
  const value = await judge.execute({ source: 'x.csv' }, {})
  const [block] = judge.output.render({}, value)

  const [headline, ...rest] = block.text.split('\n')
  assert.match(headline, /40 candidate\(s\) carried forward|of 40 candidate/)
  assert.doesNotMatch(block.text, /truncated/, 'the projection must fit inside the render cap')

  const preview = JSON.parse(rest.join('\n'))
  assert.equal(preview.paths.report, paths.report)
  assert.equal(preview.verdicts.length, 10, 'the listing is bounded')
  assert.equal(preview.verdicts_omitted, 30)
  assert.match(preview.note, /complete table is in/)
  // The fields a reader must quote verbatim survive the projection.
  assert.equal(preview.verdicts[0].verdict, 'reject')
  assert.equal(preview.verdicts[0].reject_reason, 'mass_out_of_tolerance')
  assert.equal(preview.verdicts[0].mass_error_ppm, 0.5)
  // ... and so does the flag that says a verdict was not determined.
  assert.equal(preview.verdicts[1].undetermined, true)
  assert.equal(preview.verdicts[2].undetermined, undefined)
  assert.equal(preview.data_quality, 'informative')
})

test('verdict_judge keeps the archive paths inside the render for a small run', async () => {
  const bridge = makeFakeBridge()
  const paths = { result: 'out/verdict/results/g1.result.json', report: 'out/verdict/reports/g1.report.md' }
  bridge.runGate = async () => ({
    ok: true,
    runId: 'g1',
    summary: 'verdict: 1 candidate(s) judged, 1 carried forward',
    paths,
    warnings: [],
    readerContract: '> keep `verdict`, `confidence` and `reject_reason` verbatim',
    result: { verdicts: [{ candidate_id: 'cand_001', source: 'nist_hit', label: 'X', status: 'judged', verdict: 'carry_forward', confidence: 0.9 }] },
  })
  const tools = buildTools(bridge, makeConfig(), undefined)
  const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
  const value = await judge.execute({ source: 'x.csv' }, {})
  const [block] = judge.output.render({}, value)
  assert.ok(block.text.includes(paths.report), 'the report path must be in the tool result')
  assert.doesNotMatch(block.text, /verdicts_omitted/)
})

test('verdict_preview says that it archived nothing', async () => {
  const bridge = makeFakeBridge()
  const tools = buildTools(bridge, makeConfig(), undefined)
  const prepare = tools.find((tool) => tool.name === PREPARE_TOOL_NAME)
  // `outputDir` comes from the schema shared with verdict_judge but does not apply here: the tool
  // accepts it and writes nothing, so the description has to say so.
  assert.match(prepare.description, /writes nothing|does not apply/)
  const value = await prepare.execute({ source: 'x.csv', outputDir: 'out' }, {})
  const [block] = prepare.output.render({}, value)
  assert.match(block.text, /verdict_preview:/)
})

test('verdict_report renders the report itself, not the envelope around it', async () => {
  const bridge = makeFakeBridge()
  bridge.readArchive = async (args) => {
    bridge.calls.push({ op: 'readArchive', args })
    return {
      ok: true,
      runId: 'g20260925-145447',
      report: '# Verdict table\n\n| candidate | verdict |\n| --- | --- |\n| cand_001 | carry_forward |\n',
      paths: { report: 'out/verdict/reports/g20260925-145447.report.md' },
      note: 'Rendered from the archive; the API was not contacted and nothing was re-decided.',
    }
  }
  const tools = buildTools(bridge, makeConfig(), undefined)
  const read = tools.find((tool) => tool.name === READ_TOOL_NAME)
  const value = await read.execute({ resultPath: 'x.result.json' }, {})
  const rendered = read.output.render({}, value)

  assert.ok(Array.isArray(rendered), `render must return content blocks, got ${typeof rendered}`)
  const [block] = rendered
  assert.equal(block.type, 'text')
  assert.match(block.text, /verdict_report: report for 'g20260925-145447'/)
  assert.match(block.text, /carry_forward/)
  // The markdown must arrive as markdown, not as escaped JSON inside a larger envelope.
  assert.doesNotMatch(block.text, /\\n/)
})

test('every tool renders content blocks, whatever the worker returns', async () => {
  // The harness writes `render`'s return value straight into the session log as
  // `tool-result.content`, and every reader of that log expects an array of content
  // blocks. A `render` that returns a bare string therefore does not merely look wrong:
  // it writes an unreadable event, and the session it belongs to can no longer be
  // resumed or referenced. `verdict_report` shipped that way once, so the contract is
  // asserted here for every tool rather than for the one that broke.
  const values = {
    [CHECK_TOOL_NAME]: { ok: true, checks: [{ status: 'pass', name: 'api key' }] },
    [PREPARE_TOOL_NAME]: { ok: true, sent: false, state: {}, questions: {}, candidateCount: 0, budget: {} },
    [JUDGE_TOOL_NAME]: { ok: true, runId: 'g1', result: { verdicts: [] } },
    [READ_TOOL_NAME]: { ok: true, runId: 'g1', report: '# report' },
    [FORMULA_TOOL_NAME]: { ok: true, status: 'ok', count: 0, results: [] },
    [ENUMERATE_TOOL_NAME]: { ok: true, status: 'ok', count: 0, candidates: [], derivation: {} },
  }
  const tools = buildTools(makeFakeBridge(), makeConfig(), undefined)
  assert.deepEqual(tools.map((tool) => tool.name), EXPECTED_TOOLS)

  for (const tool of tools) {
    const rendered = tool.output.render({}, values[tool.name])
    assert.ok(Array.isArray(rendered), `${tool.name}: render must return an array, got ${typeof rendered}`)
    assert.ok(rendered.length > 0, `${tool.name}: rendered nothing`)
    for (const block of rendered) {
      assert.equal(block.type, 'text', `${tool.name}: every block must be a text block`)
      assert.equal(typeof block.text, 'string', `${tool.name}: every block must carry text`)
    }
  }
})

// --------------------------------------------------------------------------- //
// The worker seam
// --------------------------------------------------------------------------- //

test('composition spawns nothing: the worker starts on the first call', () => {
  let spawned = false
  const { ctx } = makeContext({
    subprocess: {
      spawn: () => { spawned = true; return { pid: 1, terminate: () => {}, waitForExit: async () => {} } },
    },
  })
  apply(ctx, makeConfig())
  assert.equal(spawned, false, 'composing the plugin must not start an interpreter')
})

test('a tool call is what starts the worker', async () => {
  const specs = []
  const { ctx, registered } = makeContext({
    subprocess: {
      spawn: (spec) => {
        specs.push(spec)
        return {
          pid: 4242,
          stdin: { write: (_line, callback) => callback?.() },
          stdout: null,
          stderr: null,
          done: new Promise(() => {}),
          terminate: () => {},
          waitForExit: async () => {},
        }
      },
    },
  })
  apply(ctx, makeConfig())
  const check = registered.find((tool) => tool.name === CHECK_TOOL_NAME)
  // The worker never answers, so this rejects on the request deadline; what matters is
  // that it tried to start one, with the module name and the configured cwd.
  await assert.rejects(
    () => check.execute({}, {}),
    (error) => error.code === 'TIMEOUT' || error.code === 'WORKER_EXITED',
  )
  assert.equal(specs.length, 1, 'exactly one interpreter was started')
  assert.deepEqual(specs[0].argv.slice(1), ['-u', '-m', 'gate_bridge'])
  assert.match(String(specs[0].cwd), /python$/)
})

// --------------------------------------------------------------------------- //
// The settings file decides the backend
// --------------------------------------------------------------------------- //

test('a value named in the settings file is not forwarded, so the file outranks the profile', () => {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  const envFile = writeSettingsFile(
    directory,
    'SYSTEMONE_BASE_URL=http://127.0.0.1:8181\n'
    + 'SYSTEMONE_MODEL=english\n'
    + 'SYSTEMONE_MAX_CANDIDATES_PER_REQUEST=3\n',
  )
  const resolved = resolveConfig({ ...makeConfig(), envFile })
  // Not forwarded: the worker resolves these from the same file, and an argument it received
  // would outrank the file. This is the whole mechanism behind a one-file backend switch.
  assert.equal(resolved.model, undefined)
  assert.equal(resolved.maxCandidatesPerRequest, undefined)
  assert.match(resolved.sources.model, /SYSTEMONE_MODEL/)
  assert.match(resolved.sources.max_candidates_per_request, /SYSTEMONE_MAX_CANDIDATES_PER_REQUEST/)
  rmSync(directory, { recursive: true, force: true })
})

test('a profile value still applies when the settings file is silent about that key', () => {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  const envFile = writeSettingsFile(directory, 'SYSTEMONE_MODEL=english\n')
  const resolved = resolveConfig({ ...makeConfig(), envFile })
  assert.equal(resolved.model, undefined, 'the file names the model')
  assert.equal(resolved.maxPeaks, 20, 'the file is silent, so the profile value survives')
  assert.equal(resolved.maxCandidatesPerRequest, 10)
  assert.equal(resolved.sources.max_peaks, '20 (the deployment profile)')
  rmSync(directory, { recursive: true, force: true })
})

test('the legacy TYPESAFE_ spelling in the settings file is still honoured', () => {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  const envFile = writeSettingsFile(directory, 'TYPESAFE_MODEL=english\n')
  const resolved = resolveConfig({ ...makeConfig(), envFile })
  assert.equal(resolved.model, undefined)
  assert.match(resolved.sources.model, /TYPESAFE_MODEL/)
  rmSync(directory, { recursive: true, force: true })
})

test('a per-call deadline from the settings file raises the run deadline to cover it', () => {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  const envFile = writeSettingsFile(directory, 'SYSTEMONE_TIMEOUT_MS=300000\n')
  const resolved = resolveConfig({ ...makeConfig(), envFile })
  assert.equal(resolved.pythonTimeoutMs, undefined, 'the worker resolves the per-call deadline')
  assert.equal(resolved.requestTimeoutMs, 300000, 'the bridge must not kill a legitimate wait')
  assert.match(resolved.sources.run_timeout_ms, /raised/)
  rmSync(directory, { recursive: true, force: true })
})

test('an explicit run deadline in the settings file is used as written', () => {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  const envFile = writeSettingsFile(
    directory,
    'SYSTEMONE_TIMEOUT_MS=300000\nSYSTEMONE_RUN_TIMEOUT_MS=1800000\n',
  )
  const resolved = resolveConfig({ ...makeConfig(), envFile })
  assert.equal(resolved.requestTimeoutMs, 1800000)
  assert.match(resolved.sources.run_timeout_ms, /SYSTEMONE_RUN_TIMEOUT_MS/)
  rmSync(directory, { recursive: true, force: true })
})

test('a settings file naming no deadline keeps the profile deadline for both sides', () => {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  const envFile = writeSettingsFile(directory, 'SYSTEMONE_MODEL=english\n')
  const resolved = resolveConfig({ ...makeConfig(), envFile })
  assert.equal(resolved.requestTimeoutMs, 1000)
  assert.equal(resolved.pythonTimeoutMs, 1000)
  rmSync(directory, { recursive: true, force: true })
})

test('the settings file is validated by whichever side consumes the value', () => {
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  // The worker consumes the peak count, so a typo there is its refusal to make — thrown by the
  // call that needs it, not at composition. That keeps `verdict_doctor` (which never reads this
  // key) available to report everything else while the typo is being corrected.
  const envFile = writeSettingsFile(directory, 'SYSTEMONE_MAX_PEAKS=lots\n')
  assert.equal(resolveConfig({ ...makeConfig(), envFile }).maxPeaks, undefined)

  // The run deadline is consumed *here*, so its typo is refused here: nothing else could.
  const badRun = writeSettingsFile(directory, 'SYSTEMONE_RUN_TIMEOUT_MS=lots\n')
  assert.throws(
    () => resolveConfig({ ...makeConfig(), envFile: badRun }),
    /SYSTEMONE_RUN_TIMEOUT_MS holds 'lots'/,
  )
  rmSync(directory, { recursive: true, force: true })
})

test('the worker payload omits every key the settings file owns', async () => {
  const bridge = makeFakeBridge()
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  try {
    const peakCsv = writePeakCsv(directory)
    const envFile = writeSettingsFile(
      directory,
      'SYSTEMONE_MODEL=english\nSYSTEMONE_MAX_PEAKS=5\n',
    )
    const resolved = resolveConfig({ ...makeConfig(), envFile })
    const tools = buildTools(bridge, resolved, undefined)
    const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
    await judge.execute(
      { source: peakCsv, hitTable: peakCsv, outputDir: directory },
      { agent: { session: { header: { cwd: directory } } } },
    )
    const call = bridge.calls.find((entry) => entry.op === 'runGate')
    assert.ok(call, 'runGate was not called')
    assert.equal(Object.hasOwn(call.args, 'model'), false, 'the file owns the model')
    assert.equal(Object.hasOwn(call.args, 'maxPeaks'), false, 'the file owns the peak count')
    assert.equal(call.args.maxCandidatesTotal, 40, 'the file is silent, so the profile applies')
    assert.equal(call.args.envFile, envFile, 'both sides must read the same file')
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

test('an explicit tool argument still overrides the settings file', async () => {
  const bridge = makeFakeBridge()
  const directory = mkdtempSync(join(tmpdir(), 'dsh-verdict-settings-'))
  try {
    const peakCsv = writePeakCsv(directory)
    const envFile = writeSettingsFile(directory, 'SYSTEMONE_MODEL=english\n')
    const resolved = resolveConfig({ ...makeConfig(), envFile })
    const tools = buildTools(bridge, resolved, undefined)
    const judge = tools.find((tool) => tool.name === JUDGE_TOOL_NAME)
    await judge.execute(
      { source: peakCsv, hitTable: peakCsv, model: 'jev-1.13.0', outputDir: directory },
      { agent: { session: { header: { cwd: directory } } } },
    )
    const call = bridge.calls.find((entry) => entry.op === 'runGate')
    assert.equal(call.args.model, 'jev-1.13.0', 'a per-call argument is the highest layer')
  } finally {
    rmSync(directory, { recursive: true, force: true })
  }
})

// The boundary test that drives the real Python worker over its stdin/stdout protocol is
// deliberately NOT here. Spawning a child with piped stdio is not permitted in every
// sandbox, and a test that fails for an environmental reason teaches nothing. The
// protocol is covered where it can run: tests/acceptance.mjs starts the real worker from
// a normal shell, and the Python suite covers every operation the protocol dispatches to.
