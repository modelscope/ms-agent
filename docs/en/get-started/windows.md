# Install and use the WebUI on Windows

Use these commands in an ordinary Windows 10/11 PowerShell terminal. Basic API-backed chat requires no local GPU. Start with the PyPI installation; use the source route below to test changes that have not been released.

## 1. Install and check the tools

Install Python 3.12 from [python.org](https://www.python.org/downloads/windows/) with Python Launcher enabled, and Node.js **22.22.0 or newer** from [nodejs.org](https://nodejs.org/en/download). Open a new PowerShell terminal afterwards:

```powershell
py -3.12 --version
node --version
npm.cmd install --global pnpm@10.17.1
pnpm.cmd --version
Get-Command node, pnpm.cmd | Select-Object Name, Source
```

pnpm should report `10.17.1`; do not use pnpm 11. With multiple installations, check `where.exe node` and `where.exe pnpm` and put the intended versions first on PATH. Without Python Launcher, replace `py -3.12` with the full Python 3.12 executable path, for example `& 'C:\Python312\python.exe'`.

## 2. Install and start

Run this in the directory where you want to keep the environment. Later examples start from this directory:

```powershell
py -3.12 -m venv ms-agent-env
.\ms-agent-env\Scripts\python.exe -m pip install --upgrade pip
.\ms-agent-env\Scripts\python.exe -m pip install --upgrade "ms-agent[webui]"
.\ms-agent-env\Scripts\python.exe -m pip check
.\ms-agent-env\Scripts\ms-agent.exe ui
```

These commands use the environment's executables directly, so activation and PowerShell execution-policy changes are unnecessary. `npm.cmd` / `pnpm.cmd` also avoid blocked `.ps1` wrappers. Bash commands such as `source`, `export`, and `python3` should not be pasted into PowerShell.

The package contains a built frontend. First launch still needs internet access to download Node dependencies. Wait for the terminal's ready URL, usually `http://127.0.0.1:8000`; another port is selected automatically if needed. The PyPI route needs neither Git nor uv.

```powershell
.\ms-agent-env\Scripts\ms-agent.exe ui --no-browser
# Or choose an available port explicitly:
.\ms-agent-env\Scripts\ms-agent.exe ui --port 8080
```

## 3. Complete a first task

1. Change the language under **Settings → Appearance** if needed.
2. Open **Settings → Models**, add or edit a provider, and save its API URL and key. For an OpenAI-compatible service, use its documented compatible URL and an exact model ID available to your account.
3. Add a model under that provider, then select it in chat. Saving a key does not add or select a model. Send a short plain-text question and check that the answer streams.
4. Create a project with an absolute path on the server machine, such as `D:\Projects\中文项目 空格`. Use test files to check reading, editing and saving, nested folder expansion, previews, uploads and downloads.
5. Keep permissions set to **Always ask**. Review commands and paths before approving writes or shell operations. Stop cancels current execution and cleans up that shell's children; inspect files that were already written.
6. Refresh and reopen the session to verify history and saved files. Continue with the [WebUI guide](../user-guide/webui.md) for queued messages, branches and skills.

The local shell uses Windows `cmd.exe` syntax. Explicitly invoke `powershell.exe -NoProfile -Command ...` for PowerShell commands. Install task dependencies in a project environment and use that environment's interpreter path in commands.

## 4. Configure a Windows MCP server

Prefer **Settings → MCP → JSON editor**, keeping `command` and `args` separate. JSON backslashes must be escaped as `\\`:

```json
{
  "mcpServers": {
    "local-python": {
      "command": "D:\\Projects\\mcp-env\\Scripts\\python.exe",
      "args": ["D:\\Projects\\中文项目 空格\\server.py"],
      "env": {"SERVICE_TOKEN": "${SERVICE_TOKEN}"}
    }
  }
}
```

Replace the paths with a real MCP server; an ordinary Python script may not implement MCP. The command form also accepts native Windows quoting, for example `D:\Tools\python.exe "D:\中文项目 空格\server.py"`. Double-quote the executable path too when it contains spaces.

Save and test the connection. **Command exists** does not prove a successful MCP handshake. After a successful connection test, use **Reconnect sessions next turn** for existing sessions and send a new message. `${SERVICE_TOKEN}` must exist in the launch environment, for example `$env:SERVICE_TOKEN = 'your-token'`; restart after setting it. Keep real tokens out of Git. See [Skills and MCP](../user-guide/skills-mcp.md).

## 5. Stop, restart and locate data

Press `Ctrl+C` in the launch terminal and wait for exit. In a new terminal, return to the environment's directory and run `.\ms-agent-env\Scripts\ms-agent.exe ui`. Models, projects and sessions persist; restart does not replay interrupted tool calls.

| Location | Contents |
| --- | --- |
| `$env:USERPROFILE\.ms_agent` | Default settings, project registry, skills/MCP and session state; override with `MS_AGENT_HOME` |
| `$env:USERPROFILE\.ms_agent.secrets\master.key` | Encryption master key paired with the default home; include it in private recovery backups |
| Selected project directory and its `.ms_agent` child | Work files, project configuration, snapshots and other project state |
| `$env:LOCALAPPDATA\ms-agent\webui` | Installed-package frontend and Node runtime cache; override with `MS_AGENT_WEBUI_CACHE` |

`MS_AGENT_HOME` does not relocate the frontend cache. To isolate a test, set both variables before launch:

```powershell
$env:MS_AGENT_HOME = 'D:\MSAgentTest\home'
$env:MS_AGENT_WEBUI_CACHE = 'D:\MSAgentTest\webui-cache'
.\ms-agent-env\Scripts\ms-agent.exe ui
```

Messages and logs may still contain sensitive information. Do not share entire homes or master keys. See [Storage layout](../development/storage.md).

## 6. Install from source and develop

Install [Git for Windows](https://git-scm.com/downloads/win) as well. From the directory where you want the checkout:

```powershell
git clone https://github.com/modelscope/ms-agent.git
cd ms-agent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e . "uv>=0.5"
# Update this terminal's PATH so the launcher and nested commands find uv:
$env:Path = "$((Get-Location).Path)\.venv\Scripts;$env:Path"
.\.venv\Scripts\ms-agent.exe ui
```

The source launcher installs locked backend dependencies in `webui\backend\.venv`, then installs and builds the frontend in `webui\frontend`. First startup takes longer than the PyPI route. Set the PATH above again in each new terminal. For hot reload, run these in two terminals:

```powershell
# Terminal A, starting at the repository root with uv/Node/pnpm on PATH
cd webui\backend
uv.exe sync --locked --inexact
uv.exe run dev
```

```powershell
# Terminal B, starting at the repository root
cd webui\frontend
pnpm.cmd install --frozen-lockfile
pnpm.cmd dev
```

The API defaults to `127.0.0.1:8000`; the development page is at `localhost:5173`. For a production build, use `pnpm.cmd build`, then `uv.exe run webui --no-open` in backend. See the [WebUI development README](https://github.com/modelscope/ms-agent/blob/main/webui/README.md).

## Common problems

| Symptom | Action |
| --- | --- |
| Missing `py` or wrong Python | Open a new terminal, check Python Launcher, or use an explicit Python 3.12 path |
| Execution policy blocks `.ps1` | Use the `.exe` and `.cmd` commands above; no policy relaxation is needed |
| Wrong pnpm version | Install 10.17.1 and check other versions with `where.exe pnpm`; nested builds also use PATH |
| First launch does not immediately open a page | Read dependency/build progress and wait for the ready URL; retain the first error if preparation fails |
| Busy port | Choose an available port with `--port 8080`; an occupied explicit port fails |
| 401/403 or unavailable model | Check provider, compatible URL, key, account access and exact model ID; start with plain text |
| Intermittent `WinError 5/32` | Current versions briefly retry file replacement; persistent failures need exclusive file handles/read-only directories checked before retrying. Preserve projects |
| Old page after upgrading | Stop the old service, check the Python environment and `MS_AGENT_WEBUI_CACHE`; home is not the frontend cache |

Continue with [Troubleshooting](../user-guide/troubleshooting.md).
