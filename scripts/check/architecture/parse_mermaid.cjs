// Parse only. Resolve the same Mermaid build as the desktop Markdown editor.
const { readFileSync } = require('node:fs')
const { createRequire } = require('node:module')
const { resolve } = require('node:path')

async function main() {
  const frontend = createRequire(resolve('frontend/package.json'))
  const editor = createRequire(frontend.resolve('cherry-markdown'))
  const { JSDOM } = frontend('jsdom')
  const dom = new JSDOM('', { runScripts: 'outside-only' })
  try {
    // Only the installed renderer runs as JS. Documents are data passed to its parser.
    dom.window.eval(readFileSync(editor.resolve('mermaid'), 'utf8'))
    const parser = dom.window.mermaid
    parser.initialize({ startOnLoad: false, securityLevel: 'strict' })
    for (const { location, source } of JSON.parse(readFileSync(0, 'utf8'))) {
      try {
        if (await parser.parse(source) === false) throw Error('invalid diagram')
      } catch (error) {
        console.error(location + ': ' + error.message)
        process.exitCode = 1
      }
    }
  } finally {
    dom.window.close()
  }
}

main().catch(error => {
  console.error('Mermaid parser unavailable. Run scripts/frontend/install.sh or install.ps1 with optional dependencies.', error.message)
  process.exitCode = 2
})
