# Windows 安装与使用 WebUI

以下命令用于 Windows 10/11 的 PowerShell，在普通用户终端执行。基础模型对话通过 API 完成，无需本地 GPU。先完成 PyPI 安装；需要测试尚未发布的修复时，使用下方的源码安装。

## 1. 安装并确认工具

从 [Python 官网](https://www.python.org/downloads/windows/)安装 Python 3.12（安装器中启用 Python Launcher），从 [Node.js 官网](https://nodejs.org/en/download)安装 **22.22.0 或更高版本**。安装后重新打开 PowerShell，再执行：

```powershell
py -3.12 --version
node --version
npm.cmd install --global pnpm@10.17.1
pnpm.cmd --version
Get-Command node, pnpm.cmd | Select-Object Name, Source
```

pnpm 应显示 `10.17.1`；不要使用 pnpm 11。若已有多个 Node/pnpm，使用 `where.exe node` 和 `where.exe pnpm` 检查顺序，确保正确版本排在 PATH 前面。安装 Python 时未启用 Launcher 的用户，可以用完整的 Python 3.12 可执行文件路径代替 `py -3.12`，例如 `& 'C:\Python312\python.exe'`。

## 2. 安装并启动

在你打算存放环境的目录执行以下命令。后续示例均从该目录开始：

```powershell
py -3.12 -m venv ms-agent-env
.\ms-agent-env\Scripts\python.exe -m pip install --upgrade pip
.\ms-agent-env\Scripts\python.exe -m pip install --upgrade "ms-agent[webui]"
.\ms-agent-env\Scripts\python.exe -m pip check
.\ms-agent-env\Scripts\ms-agent.exe ui
```

这里直接使用虚拟环境中的可执行文件，无需激活环境或修改 PowerShell 执行策略。`npm.cmd` / `pnpm.cmd` 也可避免误执行被策略阻止的 `.ps1` 启动脚本。不要将 Bash 的 `source`、`export` 或 `python3` 命令直接粘贴到 PowerShell。

安装包包含构建好的前端；首次启动仍需联网下载 Node 依赖。等待终端打印就绪地址后再访问，通常为 `http://127.0.0.1:8000`，端口被占用时会自动选择其他端口。PyPI 方式不需要 Git 或 uv。

```powershell
.\ms-agent-env\Scripts\ms-agent.exe ui --no-browser
# 或显式选择空闲端口：
.\ms-agent-env\Scripts\ms-agent.exe ui --port 8080
```

## 3. 完成第一次任务

1. 若页面初始为英文，在 **Settings → Appearance** 中切换语言。
2. 打开 **设置 → 模型**，添加或编辑服务商，填写其 API 地址和 Key。OpenAI 兼容服务使用服务商提供的兼容地址；模型 ID 必须是该账号可访问的型号。
3. 在该服务商下添加模型，再回到聊天框选择它。保存 Key 不会自动添加或选中模型。先发送一个不需要工具的短问题，确认能流式收到回答。
4. 创建项目时填写服务器本机的绝对路径，例如 `D:\Projects\中文项目 空格`。先用测试文件验证读取、编辑和保存；展开多层目录，检查文件预览，再验证上传与下载。
5. 保持权限为 **始终询问 / Always ask**。检查命令及路径后再批准写入或 Shell 操作。点击停止会取消当前执行并清理该 Shell 的子进程；已经写入的内容仍需自行检查。
6. 刷新页面，重新打开会话，确认历史与已保存文件存在。需要排队追问、分支或技能时，继续阅读 [WebUI 教程](../user-guide/webui.md)。

本地 Shell 使用 Windows `cmd.exe` 语法；PowerShell 专属命令需显式调用 `powershell.exe -NoProfile -Command ...`。任务依赖应装在项目自己的虚拟环境中，并在命令中使用它的解释器路径。

## 4. Windows MCP 配置

推荐使用 **设置 → MCP → JSON 编辑**，分别填写 `command` 和 `args`，不把整个命令塞进 `command`。JSON 内反斜杠写成 `\\`：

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

将路径替换为真实存在的 MCP 服务；普通 Python 脚本不一定实现 MCP。命令表单也支持 Windows 引号，例如 `D:\Tools\python.exe "D:\中文项目 空格\server.py"`；可执行文件路径本身有空格时也要加双引号。

保存后执行连接测试。**命令存在**不等于完成 MCP 握手；确认连接成功后，对已有会话执行“下轮重连”，再发送一条新消息。`${SERVICE_TOKEN}` 必须在启动服务的环境中存在，例如 `$env:SERVICE_TOKEN = '你的令牌'`，设置后重启服务。不要将真实令牌提交到仓库。详见 [技能与 MCP](../user-guide/skills-mcp.md)。

## 5. 停止、重启与数据位置

在启动终端按 `Ctrl+C`，等待进程退出。重开终端后，切回虚拟环境所在目录，再运行 `.\ms-agent-env\Scripts\ms-agent.exe ui`。模型、项目和会话会保留；重启不会自动重放中断的工具调用。

| 位置 | 内容 |
| --- | --- |
| `$env:USERPROFILE\.ms_agent` | 默认设置、项目登记、技能/MCP 和会话状态；可用 `MS_AGENT_HOME` 更改 |
| `$env:USERPROFILE\.ms_agent.secrets\master.key` | 与默认 home 配对的加密主密钥；私有备份应一并保存 |
| 用户选择的项目目录及 `.ms_agent` 子目录 | 工作文件、项目配置、快照等 |
| `$env:LOCALAPPDATA\ms-agent\webui` | 安装包的前端与 Node 运行缓存；可用 `MS_AGENT_WEBUI_CACHE` 更改 |

`MS_AGENT_HOME` 不会更改前端缓存位置。需要隔离测试时，在启动前设置两个变量：

```powershell
$env:MS_AGENT_HOME = 'D:\MSAgentTest\home'
$env:MS_AGENT_WEBUI_CACHE = 'D:\MSAgentTest\webui-cache'
.\ms-agent-env\Scripts\ms-agent.exe ui
```

会话、消息和日志仍可能包含敏感内容。不要直接分享整个 home 或加密主密钥。目录详情见 [存储布局](../development/storage.md)。

## 6. 从源码安装与开发

另需安装 [Git for Windows](https://git-scm.com/downloads/win)。在准备存放仓库的目录执行：

```powershell
git clone https://github.com/modelscope/ms-agent.git
cd ms-agent
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e . "uv>=0.5"
# 仅修改当前终端 PATH，让启动器和嵌套命令找到本环境的 uv：
$env:Path = "$((Get-Location).Path)\.venv\Scripts;$env:Path"
.\.venv\Scripts\ms-agent.exe ui
```

源码启动器在 `webui\backend\.venv` 中安装锁定的后端依赖，并在 `webui\frontend` 安装、构建前端。首次执行比 PyPI 方式更久。每次新开终端都要重新设置上面的 PATH。开发热更新请分别在两个终端运行：

```powershell
# 终端 A，从仓库根目录开始（已准备 uv/Node/pnpm 的 PATH）
cd webui\backend
uv.exe sync --locked --inexact
uv.exe run dev
```

```powershell
# 终端 B，从仓库根目录开始
cd webui\frontend
pnpm.cmd install --frozen-lockfile
pnpm.cmd dev
```

API 默认在 `127.0.0.1:8000`，开发页面在 `localhost:5173`。生产方式使用 `pnpm.cmd build`，随后在 backend 运行 `uv.exe run webui --no-open`。详见 [WebUI 开发说明](https://github.com/modelscope/ms-agent/blob/main/webui/README_ZH.md)。

## 常见卡点

| 现象 | 处理 |
| --- | --- |
| 找不到 `py` / Python 版本不对 | 重新打开终端，检查 Python Launcher；使用明确的 3.12 路径 |
| `.ps1` 被执行策略阻止 | 使用本页的 `.exe` 和 `.cmd` 命令，无需放宽执行策略 |
| pnpm 版本不符 | 安装 10.17.1，并用 `where.exe pnpm` 排查 PATH 中其他版本；嵌套构建也使用 PATH |
| 首次启动没有立刻打开网页 | 查看终端依赖下载/构建进度，等待就绪 URL；失败时保留首个错误再重试 |
| 端口被占用 | 用 `--port 8080` 选择空闲端口；显式端口被占用时启动会失败 |
| 401/403 或模型不可用 | 核对服务商、兼容地址、Key、账号权限和准确的模型 ID；先测纯文本 |
| 偶发 `WinError 5/32` | 新版本会短暂重试文件替换；持续失败时检查文件是否被其他程序独占、目录是否只读，再重试。不要先删除项目 |
| 页面与新包不一致 | 停止旧服务并确认终端所用环境；检查 `MS_AGENT_WEBUI_CACHE`，不要把 home 当作前端缓存删除 |

更多排查方法见 [故障排查](../user-guide/troubleshooting.md)。
