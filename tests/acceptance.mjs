/**
 * Acceptance run: drive the plugin exactly as the harness would, against the real API.
 *
 * This is the operator-run check that decides whether the judgement layer is worth
 * trusting on this data. It is **not** part of the test suite: it spends money, needs a
 * key, and its verdicts depend on a model that moves with new releases.
 *
 * The checks themselves live in `python/gate_bridge/acceptance.py`, which is the single
 * implementation. This file only forwards to it, and it forwards in a specific way: the
 * child's stdio is **inherited**, not piped. Spawning a child whose output is captured
 * requires a pipe, and some sandboxes deny that outright (Windows reports EPERM). With
 * inherited stdio the child writes to the same console and nothing needs to be captured,
 * so this entry point works where the piped version does not.
 *
 * In a restricted environment, prefer the Python entry point directly — it involves no
 * child process at all:
 *
 *   python -m gate_bridge.acceptance      (run from <plugin>/python)
 *
 * Configure with environment variables:
 *
 *   TYPESAFE_API_KEY   the API key                       (required)
 *   DSH_GATE_SAMPLE    a peak CSV or mzML to judge       (required)
 *   DSH_GATE_RT        retention time in minutes, for mzML
 *   DSH_GATE_PRECISION mass accuracy in ppm              (default 3)
 *   DSH_GATE_OUT       output directory                  (default <plugin>/scratch/acceptance)
 *   DSH_GATE_SWEEP     comma-separated ppm values        (default 1,3,10,30,50)
 *
 * Run with: node tests/acceptance.mjs
 */

import { existsSync } from 'node:fs'
import { spawnSync } from 'node:child_process'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const PLUGIN = resolve(dirname(fileURLToPath(import.meta.url)), '..')
const PYTHON_DIR = join(PLUGIN, 'python')

if (!process.env.TYPESAFE_API_KEY) {
  console.error('TYPESAFE_API_KEY is required.')
  process.exit(2)
}
if (!process.env.DSH_GATE_SAMPLE) {
  console.error('DSH_GATE_SAMPLE is required (a peak CSV or mzML file to judge).')
  process.exit(2)
}

const candidates = process.platform === 'win32'
  ? [join(PLUGIN, '.venv', 'Scripts', 'python.exe')]
  : [join(PLUGIN, '.venv', 'bin', 'python3'), join(PLUGIN, '.venv', 'bin', 'python')]
const interpreter = candidates.find((candidate) => existsSync(candidate))
  ?? (process.platform === 'win32' ? 'python' : 'python3')

// Inherited stdio: no pipe, so no capture, so no EPERM. The child's own exit code becomes
// this process's exit code, which is what a CI step or an operator reads.
const outcome = spawnSync(interpreter, ['-u', '-m', 'gate_bridge.acceptance'], {
  cwd: PYTHON_DIR,
  stdio: 'inherit',
  env: {
    ...process.env,
    PYTHONIOENCODING: 'utf-8',
    PYTHONPATH: PYTHON_DIR,
  },
})

if (outcome.error) {
  console.error(`could not start '${interpreter}': ${outcome.error.message}`)
  if (outcome.error.code === 'EPERM') {
    console.error('')
    console.error('This sandbox denies spawning a child process. Run the checks with no child')
    console.error('process at all, from the plugin\'s python directory:')
    console.error('  python -m gate_bridge.acceptance')
  }
  process.exit(3)
}
process.exit(outcome.status ?? 3)
