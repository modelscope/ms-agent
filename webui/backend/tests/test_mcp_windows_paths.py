"""The form command line and JSON editor both preserve MCP argv boundaries."""
import os

import pytest
from app.backends.ms_agent import mcps
from app.backends.ms_agent.bootstrap import bootstrap
from app.schemas.mcp import McpCreate, McpUpdate


def test_structured_mcp_roundtrip():
    bootstrap()
    command = r'C:\Program Files\Python\python.exe'
    args = [r'D:\中文 项目\mcp server.py', '', 'a"b', 'C:\\trailing\\']
    row = mcps.create_mcp(McpCreate(
        name='windows-argv', scope='global', endpoint='display only',
        command=command, args=args, env={'TOKEN': '${TEST_TOKEN}'}))
    try:
        assert (row.command, row.args) == (command, args)
        updated = mcps.update_mcp(row.id, McpUpdate(description='changed'))
        assert (updated.command, updated.args) == (command, args)
        assert updated.env == {'TOKEN': '${TEST_TOKEN}'}
        rebuilt = mcps._server(row.transport, row.endpoint)
        assert (rebuilt['command'], rebuilt['args']) == (command, args)
    finally:
        mcps.delete_mcp(row.id)


@pytest.mark.skipif(os.name != 'nt', reason='Native Windows command syntax')
def test_windows_form_preserves_unquoted_backslashes():
    server = mcps._server('stdio', r'D:\Tools\python.exe "D:\中文 项目\server.py" --name "hello world"')
    assert server == {'command': r'D:\Tools\python.exe',
                      'args': [r'D:\中文 项目\server.py', '--name', 'hello world']}
