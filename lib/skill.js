/**
 * Register this plugin's skill with the harness.
 *
 * The skill body is `skills/formula-verdict/SKILL.md`: its one-line frontmatter carries the name
 * and the model-visible description, the rest is the instruction body. A missing or malformed file
 * fails at composition — the same policy as a bad `pythonPath` — because a skill that silently
 * never appears is worse than a plugin that refuses to mount.
 *
 * `ctx.inject` is used instead of the plugin's `inject` export on purpose: a profile without the
 * skill service still gets all six tools, and the registration runs as soon as a registry exists.
 *
 * @module dsh-verdict/skill
 */

import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))

/** Directory holding this plugin's skill file and its resources. */
export const SKILL_DIR = join(HERE, '..', 'skills', 'formula-verdict')

/** The skill name the model loads; matches the frontmatter and the directory name. */
export const SKILL_NAME = 'formula-verdict'

/**
 * Read the skill file and split its frontmatter from the instruction body.
 * @returns {{name: string, description: string, body: string}} the parsed skill.
 */
export function readSkill() {
  const file = join(SKILL_DIR, 'SKILL.md')
  const raw = readFileSync(file, 'utf8')
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(raw)
  if (match === null) {
    throw new Error(`${SKILL_NAME}: skills/formula-verdict/SKILL.md has no frontmatter block`)
  }
  const fields = {}
  for (const line of match[1].split(/\r?\n/)) {
    const at = line.indexOf(':')
    if (at > 0) fields[line.slice(0, at).trim()] = line.slice(at + 1).trim()
  }
  if (!fields.name || !fields.description) {
    throw new Error(`${SKILL_NAME}: skills/formula-verdict/SKILL.md needs a name and a description`)
  }
  return { name: fields.name, description: fields.description, body: raw.slice(match[0].length) }
}

/**
 * Register the skill once a skill registry is available.
 * @param {object} ctx - the registrant context.
 */
export function registerSkill(ctx) {
  const skill = readSkill()
  ctx.inject(['skills'], (scoped) => {
    scoped.effect(() => scoped.skills.register({
      name: skill.name,
      description: skill.description,
      content: skill.body,
      source: 'runtime',
      resourceBase: { kind: 'directory', path: SKILL_DIR },
    }))
  })
}
