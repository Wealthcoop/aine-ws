import { spawnSync } from 'node:child_process'

const result = spawnSync('python3', ['scripts/audit_indexing_health.py'], {
  stdio: 'inherit',
})

if (result.error) {
  if (result.error.code === 'ENOENT') {
    console.warn('[prebuild] python3 not found in build image; skipping audit_indexing_health.py')
    process.exit(0)
  }
  console.error('[prebuild] Failed to run audit_indexing_health.py:', result.error)
  process.exit(1)
}

process.exit(result.status ?? 0)
