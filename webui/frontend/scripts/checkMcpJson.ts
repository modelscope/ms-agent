import assert from 'node:assert/strict'
import { fromMcpServers, toMcpServers } from '../app/components/resources/mcpJson'
import type { Mcp } from '../app/lib/types'

const config = {
  command: 'C:\\Program Files\\Python\\python.exe',
  args: ['D:\\中文 项目\\mcp server.py', '', 'a"b', 'C:\\trailing\\'],
  env: { TOKEN: '${TEST_TOKEN}' }, disabled: false
}
const parsed = fromMcpServers(JSON.stringify({ mcpServers: { test: config } }))[0]
const row = { ...parsed, id: 'test', scope: 'global', created_at: '' } as Mcp
assert.deepEqual(toMcpServers([row]).mcpServers.test, config)
console.log('MCP JSON argv roundtrip passed')
