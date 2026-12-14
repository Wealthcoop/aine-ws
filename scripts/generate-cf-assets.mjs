import fs from 'node:fs'
import path from 'node:path'

const rootDir = process.cwd()
const outDir = path.join(rootDir, 'out')

if (!fs.existsSync(outDir)) {
  console.error('[postbuild] Expected static export directory out/ does not exist.')
  process.exit(1)
}

const redirectsPath = path.join(rootDir, 'src/config/legacy_wire_redirects.json')
const staticRules = []
const dynamicRules = []
const seen = new Set()

if (fs.existsSync(redirectsPath)) {
  const entries = JSON.parse(fs.readFileSync(redirectsPath, 'utf-8'))
  for (const item of entries) {
    if (!item || !item.source || !item.destination) continue
    const code = item.permanent === false ? 302 : 301
    const line = `${item.source} ${item.destination} ${code}`
    if (seen.has(line)) continue
    seen.add(line)
    if (item.source.includes('*') || item.source.includes(':')) {
      dynamicRules.push(line)
    } else {
      staticRules.push(line)
    }
  }
}

const redirectsContent = [
  '# Cloudflare Pages redirects (generated from src/config/legacy_wire_redirects.json)',
  '# Static rules precede dynamic rules to stay within Cloudflare Pages limits.',
  ...staticRules,
  ...(dynamicRules.length ? ['', '# Dynamic rules', ...dynamicRules] : []),
  '',
].join('\n')

fs.writeFileSync(path.join(outDir, '_redirects'), redirectsContent, 'utf-8')

const headersContent = `# Cloudflare Pages response headers
/*
  X-Content-Type-Options: nosniff
  X-Frame-Options: SAMEORIGIN
  X-XSS-Protection: 1; mode=block
  Referrer-Policy: strict-origin-when-cross-origin

/feed.xml
  Content-Type: application/xml; charset=utf-8
  Cache-Control: public, max-age=1800, s-maxage=3600

/news-sitemap.xml
  Content-Type: application/xml; charset=utf-8
  Cache-Control: public, max-age=1800, s-maxage=3600

/sitemap.xml
  Content-Type: application/xml; charset=utf-8
  Cache-Control: public, max-age=1800, s-maxage=3600

/llms.txt
  Content-Type: text/plain; charset=utf-8
  Cache-Control: public, max-age=1800, s-maxage=3600

/_next/static/*
  Cache-Control: public, max-age=31536000, immutable
`

fs.writeFileSync(path.join(outDir, '_headers'), headersContent, 'utf-8')

console.log(`[postbuild] Wrote out/_redirects (${staticRules.length} static, ${dynamicRules.length} dynamic) and out/_headers.`)
