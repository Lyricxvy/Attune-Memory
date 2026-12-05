import { spawnSync } from 'node:child_process'
import { readdirSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const directory = new URL('./', import.meta.url)
const names = readdirSync(directory).filter((name) => name.endsWith('.test.mjs')).sort()
if (!names.length) throw new Error('No plugin tests discovered')

for (const name of names) {
  const result = spawnSync(process.execPath, [fileURLToPath(new URL(name, directory))], { stdio: 'inherit' })
  if (result.error) throw result.error
  if (result.status !== 0) process.exit(result.status ?? 1)
}
console.log(`${names.length} plugin test files passed`)
