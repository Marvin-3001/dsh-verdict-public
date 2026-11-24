/**
 * The `.env` reader shared by this plugin's Node layer.
 *
 * It exists because one file decides values on both sides of the process boundary. The worker
 * (python) reads it on every call; this layer reads it **once at composition** so that it can
 * decide whether to forward a value at all. A setting named in the file is deliberately *not*
 * forwarded, which is what lets the file outrank the deployment profile without the profile
 * having to be edited — the profile stays the fallback for whatever the file is silent about.
 *
 * The parsing rules are deliberately identical to `gate_core.jev.read_env_file`: `KEY=value`
 * lines, `#` comments, an optional `export `, paired quotes, a UTF-8 BOM. Two readers that
 * disagreed about what a file says would be worse than one reader and no fallback.
 *
 * @module dsh-verdict/env
 */

import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/**
 * Canonical environment-variable prefix. It names the wire protocol (`POST /v1/systemone`)
 * every supported backend speaks, not the vendor.
 */
export const ENV_PREFIX = 'SYSTEMONE_'

/** The prefix used before this plugin supported more than one backend. Still read. */
export const LEGACY_ENV_PREFIX = 'TYPESAFE_'

/**
 * Every setting that may come from the environment or the `.env` file, as the variable names to
 * try **in order**: canonical name first, legacy alias second.
 */
export const ENV_SETTINGS = {
  api_key: [`${ENV_PREFIX}API_KEY`, `${LEGACY_ENV_PREFIX}API_KEY`],
  base_url: [`${ENV_PREFIX}BASE_URL`, `${LEGACY_ENV_PREFIX}BASE_URL`],
  model: [`${ENV_PREFIX}MODEL`, `${LEGACY_ENV_PREFIX}MODEL`],
  timeout_ms: [`${ENV_PREFIX}TIMEOUT_MS`],
  run_timeout_ms: [`${ENV_PREFIX}RUN_TIMEOUT_MS`],
  max_peaks: [`${ENV_PREFIX}MAX_PEAKS`],
  max_candidates_total: [`${ENV_PREFIX}MAX_CANDIDATES_TOTAL`],
  max_candidates_per_request: [`${ENV_PREFIX}MAX_CANDIDATES_PER_REQUEST`],
}

/**
 * The `.env` beside this plugin's `package.json` — the file the README tells a user to create.
 * @returns {string} an absolute path, whether or not the file exists.
 */
export function defaultEnvFile() {
  return join(dirname(fileURLToPath(import.meta.url)), '..', '.env')
}

/**
 * Read a `.env` file.
 *
 * A missing file is the common case, not an error: it returns an empty mapping, exactly as the
 * worker's reader does. Anything the format does not define is ignored rather than guessed at.
 *
 * @param {string} path - absolute path to the file.
 * @returns {Record<string, string>} the settings it defines.
 */
export function readEnvFile(path) {
  const values = {}
  let text
  try {
    text = readFileSync(path, 'utf8')
  } catch {
    return values
  }
  if (text.charCodeAt(0) === 0xfeff) text = text.slice(1)
  for (const line of text.split(/\r?\n/)) {
    const stripped = line.trim()
    if (stripped === '' || stripped.startsWith('#') || !stripped.includes('=')) continue
    const index = stripped.indexOf('=')
    let name = stripped.slice(0, index).trim()
    if (name.startsWith('export ')) name = name.slice('export '.length).trim()
    let value = stripped.slice(index + 1).trim()
    if (value.length >= 2 && value[0] === value[value.length - 1] && (value[0] === "'" || value[0] === '"')) {
      value = value.slice(1, -1)
    }
    if (name !== '') values[name] = value
  }
  return values
}

/**
 * The variable names to search for one setting, in order.
 *
 * `primary` is a name the deployment chose itself (`apiKeyEnv`). When it is one of the setting's
 * own names it is searched first and its counterpart second; a name that is not one of them is
 * used alone, because a custom variable name means that variable.
 *
 * @param {string} setting - a key of {@link ENV_SETTINGS}.
 * @param {string} [primary] - a name the deployment configured.
 * @returns {string[]} names in search order.
 */
export function envNames(setting, primary) {
  const names = ENV_SETTINGS[setting]
  if (typeof primary !== 'string' || primary.trim() === '') return names
  const chosen = primary.trim()
  if (!names.includes(chosen)) return [chosen]
  return [chosen, ...names.filter((name) => name !== chosen)]
}

/**
 * Find one setting in an already-read `.env`.
 *
 * @param {Record<string, string>} values - the parsed file.
 * @param {string} setting - a key of {@link ENV_SETTINGS}.
 * @param {string} [primary] - a name the deployment configured.
 * @returns {{name: string, value: string} | undefined} the winning name and its value.
 */
export function envSetting(values, setting, primary) {
  for (const name of envNames(setting, primary)) {
    const value = values[name]
    if (typeof value === 'string' && value.trim() !== '') return { name, value: value.trim() }
  }
  return undefined
}
