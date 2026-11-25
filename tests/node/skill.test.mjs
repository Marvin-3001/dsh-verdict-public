/**
 * Tests for this plugin's skill: file format, shared preamble, and registration wiring.
 *
 * The skill is shipped as data (a Markdown file), so nothing else would fail when its frontmatter,
 * its duplicated preamble, or its description drifts. These tests are that guard.
 *
 * Run with: node tests/node/skill.test.mjs
 */

import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

import { SKILL_NAME, readSkill, registerSkill } from '../../lib/skill.js'

const here = dirname(fileURLToPath(import.meta.url))
const skillDir = join(here, '..', '..', 'skills', SKILL_NAME)
const raw = readFileSync(join(skillDir, 'SKILL.md'), 'utf8')

const BEGIN = '<!-- tier-preamble:begin -->'
const END = '<!-- tier-preamble:end -->'

/** Plugins this repository must not reference by name. */
const SIBLINGS = ['dsh-ms', 'dsh-nist']

/**
 * Extract the marked preamble block.
 * @param {string} text - file content.
 * @returns {string} the block, markers included.
 */
function blockOf(text) {
  const start = text.indexOf(BEGIN)
  const end = text.indexOf(END)
  assert.ok(start >= 0 && end > start, 'SKILL.md must contain the tier-preamble block')
  return text.slice(start, end + END.length)
}

/**
 * Normalize a block the same way `tools/skill-preamble.mjs` does.
 * @param {string} text - the block.
 * @returns {string} LF-joined lines without trailing spaces or leading/trailing blanks.
 */
function normalize(text) {
  const lines = text.split(/\r?\n/).map((line) => line.replace(/[ \t]+$/, ''))
  while (lines.length > 0 && lines[0] === '') lines.shift()
  while (lines.length > 0 && lines[lines.length - 1] === '') lines.pop()
  return lines.join('\n')
}

test('frontmatter carries a usable name and description', () => {
  const skill = readSkill()
  assert.equal(skill.name, SKILL_NAME)
  assert.match(skill.name, /^[a-z0-9]+(?:-[a-z0-9]+)*$/)
  assert.ok(skill.description.length > 80, 'the description must be specific enough to route on')
  assert.ok(skill.description.length <= 500, 'the catalog truncates at 500 characters')
  assert.ok(!skill.description.includes('\n'), 'the description must stay on one line')
})

test('the shared preamble matches preamble.sha256', () => {
  const digest = createHash('sha256').update(normalize(blockOf(raw)), 'utf8').digest('hex')
  const recorded = readFileSync(join(skillDir, 'preamble.sha256'), 'utf8').trim()
  assert.equal(recorded, digest, 'run `node tools/skill-preamble.mjs write` from the workspace')
})

test('the skill never names a sibling plugin', () => {
  const skill = readSkill()
  const text = `${skill.description}\n${skill.body}`
  for (const sibling of SIBLINGS) {
    assert.ok(!text.includes(sibling), `${SKILL_NAME} must not reference ${sibling}`)
  }
})

test('the skill carries no machine-specific path', () => {
  assert.ok(!/[A-Za-z]:\\/.test(raw), 'no Windows absolute paths')
  assert.ok(!raw.includes('/Users/'), 'no POSIX home paths')
})

test('the body stays small enough to load on demand', () => {
  assert.ok(raw.length <= 6000)
})

test('registration passes the name, description, body and resource base', () => {
  const registered = []
  const injected = []
  const scoped = {
    effect: (factory) => factory(),
    skills: { register: (definition) => { registered.push(definition); return () => {} } },
  }
  registerSkill({
    inject: (deps, callback) => { injected.push(deps); callback(scoped) },
  })
  assert.deepEqual(injected, [['skills']])
  assert.equal(registered.length, 1)
  const [definition] = registered
  assert.equal(definition.name, SKILL_NAME)
  assert.equal(definition.source, 'runtime')
  assert.equal(definition.resourceBase.kind, 'directory')
  assert.ok(definition.resourceBase.path.endsWith(join('skills', SKILL_NAME)))
  assert.ok(definition.content.includes('执行层级'))
})
