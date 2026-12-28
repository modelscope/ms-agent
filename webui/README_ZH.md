# MS-Agent WebUI

在浏览器里使用 MS-Agent，让智能体围绕你的项目完成资料检索、代码编写和文件处理。对话、工具调用和生成结果都在同一个工作台中，方便查看过程并继续追问。[English](README.md)

- **按项目开展工作**：打开本地文件夹，管理多个会话，浏览和编辑项目文件。
- **看清任务进展**：流式查看回复、思考过程、工具调用和生成的文件。
- **运行中补充输入**：排队追问或插话调整当前任务；待发送消息可编辑，刷新页面后仍保留。
- **选择模型与工具**：配置模型服务，接入 MCP 工具，并为项目启用所需的技能。
- **延续项目上下文**：保留会话记录，管理记忆，在后续对话中继续工作。

## 快速开始

以下从 PyPI 安装 MS-Agent 1.7.0 并启动 WebUI。参与开发请看[从源码运行与开发](#从源码运行与开发)。

### 1. 准备环境

| 工具 | 要求 | 用途 |
| --- | --- | --- |
| [Python](https://www.python.org/downloads/) | 3.12 或更高版本 | 运行 MS-Agent 和 WebUI 后端 |
| [Node.js](https://nodejs.org/en/download) | 22.22.0 或更高版本 | 运行 WebUI 前端服务 |
| pnpm | 10.17.1 | 安装前端依赖 |

<a id="首次配置"></a>

#### 首次配置

Python、Node.js 的安装方法及 Windows 环境激活方式见[文档快速开始](../docs/zh/get-started/quick-start.md)。已有环境时，可直接按下方步骤继续。

<a id="安装-nodejs"></a>
<a id="安装-python"></a>

#### 检查并激活环境

已有 Python 和 Node.js 时，先用 `python3 --version`、`node --version` 检查版本，再安装 pnpm：

```bash
npm install --global pnpm@10.17.1
pnpm --version
```

如果还没有 Python 环境，确认 `python3` 为 3.12+ 后创建一个：

```bash
python3 -m venv ms-agent-env
source ms-agent-env/bin/activate
```

已有虚拟环境或 Conda 环境的用户直接激活即可；如果已按快速开始创建并激活环境，无需重复操作。Windows PowerShell 使用 `python -m venv ms-agent-env` 和 `.\ms-agent-env\Scripts\Activate.ps1`。后续命令都在已激活的环境中运行。

<a id="2-克隆源码安装并启动"></a>

### 2. 安装并启动

```bash
python -m pip install -U "ms-agent[webui]"
ms-agent ui
```

`[webui]` 扩展会将后端依赖安装到当前 Python 环境。安装包已包含构建好的前端，首次启动仍需联网下载 Node 依赖并存入本地缓存，请等待终端显示访问地址。后续启动会复用有效的依赖缓存。

浏览器会自动打开 WebUI，通常是 **http://127.0.0.1:8000**。如果端口被占用，会选择后续可用端口，以终端打印的地址为准。按 **Ctrl-C** 停止服务。

### 3. 开始对话

1. 打开 **设置 → 模型设置**，配置服务商：
   - **内置服务商**：选择 ModelScope、OpenAI 等已列出的服务商，点击 **编辑** 填写 API Key 并保存，接口地址已预设。ModelScope 的 Key 可在[访问令牌页面](https://modelscope.cn/my/myaccesstoken)获取。
   - 点击 **添加供应商**，填写唯一的 **供应商名称** 和服务的 **Base URL**，选择 **协议**，按需填写 **API Key**。**展示名称** 可选，保存后仍可修改。
2. 在该服务商下点击 **添加模型**，填写其支持的模型 ID，例如 ModelScope 的 `Qwen/Qwen3.8-Flash-Next`。保存 Key 不会自动添加或选中模型。
3. 返回对话页，使用默认项目或新建项目，在输入框下方选中模型。权限模式保持为 **总是询问**，发送一句简短请求，例如：“用两句话介绍你能怎样帮助我。”

密钥和会话默认保存在本机的 `~/.ms_agent` 目录，可用 `MS_AGENT_HOME` 指定其他目录。不要提交 `.env` 文件，也不要在聊天内容或截图中暴露 API Key。

### 4. 下次启动

重新打开终端后，切到创建 Python 环境的目录，激活环境并启动服务：

```bash
source ms-agent-env/bin/activate
ms-agent ui
```

模型配置和会话会保留，无需重复填写 API Key。如果通过 nvm 安装 Node.js，确认新终端能运行 `node --version`；找不到命令时，先执行 `source "$HOME/.nvm/nvm.sh"`。

升级时先停止服务，在同一环境中执行 `python -m pip install -U "ms-agent[webui]"`，再重新启动。

完整操作指引见 [WebUI 教程](../docs/zh/user-guide/webui.md)、[模型设置](../docs/zh/user-guide/model-settings.md)和[技能与 MCP](../docs/zh/user-guide/skills-mcp.md)。若请求失败，见[故障排查](../docs/zh/user-guide/troubleshooting.md)。

## 决策模式（实验功能）

在“设置 → 个性化 → 决策模型”中配置支持 System One 协议的供应商与模型，例如百炼 `decision-model-preview`。新建会话后，从输入框上方选择“决策模式”。首次执行后模式锁定；显式选择会成为新会话默认值，恢复旧会话不会改写默认值。

决策模式按需筛选工具输出、保留可恢复的原文，并在出现重复执行或准备交付时复核证据。筛选不足时使用 LLM 摘要，主聊天模型和工具权限仍独立配置。这是实验功能，收益取决于任务与模型，不能保证更快或更准确。详见 [SDK 配置、执行边界与验证方式](../docs/zh/core/decision-mode.md)。

同一设置面板还可为新会话同时开启**语义定位与材料筛选**，并按需开启**起始模型选择**。工具返回原文证据，明确保留待复核和未处理项；路由只在默认模型与已配置候选模型间选择一次，手动选模型优先。已有会话继续使用保存的策略。

SDK 还提供分类结果精简交付、分阶段代码定位和按时间顺序整理交接证据的可选策略，默认不启用，详见[工具改版配置](../docs/zh/core/decision-mode.md#可选的工具改版)。工具卡片展示当次判断，后续复核的修正以最终交付结果为准。
## 在任务进行中补充输入

智能体工作时，仍可输入、添加附件或选择技能。新消息**默认排队**，当前任务完成后依次执行。在 **设置 → 个性化 → 对话行为** 中选择 **插话**，新消息会在当前模型响应或已启动的工具操作结束后加入当前任务。修改设置只影响之后提交的消息。

待发送消息显示在输入框上方，可以编辑或撤回；开始处理后，显示为普通对话消息。刷新页面或切换会话不会停止任务。

运行中，输入框右侧的按钮在没有草稿时显示“停止”，输入文字、添加附件或选择技能后切回“发送”。清空或成功发送后，若任务仍在进行则恢复“停止”。

**停止**会取消当前任务并暂停待发送消息。点击 **继续发送** 后，这些消息作为新任务执行，不会恢复已取消的操作。也可以先发送一个新任务，让此前的消息继续保持暂停。服务重启后，待发送消息同样保持暂停，等待手动继续。

## 从历史回复分支

在已完成回复下方，点击复制按钮旁的 **分支**，即可保留截至该回复的历史，进入新会话继续聊。新会话依次命名为 `原标题 (2)`、`原标题 (3)`，会继承历史工具结果和已经保存的摘要。历史末尾的分隔线可以点击，返回原会话。

原会话仍在运行时，也可以从前面已完成的回复分支；中断或未完成的回合不可选。新会话沿用原会话当前选择的模型，输入框留空，打开它不会修改全局默认模型。返回原会话时，同一浏览器标签页会保留尚未发送的草稿；刷新页面后草稿不会保留。

各会话的聊天记录独立，项目文件、配置和记忆仍然共享当前状态。分支不会复制或回退工作目录。

<a id="模型能力与上下文"></a>

## 模型与上下文

### 目录更新

WebUI 使用 SDK 随包提供的 models.dev 快照查询模型能力、上下文长度和价格。目录中没有的模型仍可手动添加，实际访问权限取决于供应商账号和端点。

| 安装方式 | 默认更新行为 |
| --- | --- |
| 源码安装，包括 `pip install -e .` | 仅在 WebUI 启动时检查。成功后间隔 24 小时、失败后间隔 15 分钟，再次启动时才会重试 |
| wheel 或镜像 | 使用随包数据或较新的兼容本地缓存 |
| 两种方式均支持 | 在 **设置 → 模型设置 → 立即更新** 下载数据，重启服务后生效 |

WebUI 不会在后台定时更新。启动时下载的超时时间为 8 秒，手动更新不受上述间隔限制，下载超时时间为 30 秒。下载器读取 WebUI 服务进程的 `HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY`、`SSL_CERT_FILE` 和 `SSL_CERT_DIR`，并始终校验 TLS 证书。更新失败时，可在模型设置中查看原因。

下载存入 `$MS_AGENT_HOME/cache/models.dev/v1`；更新失败时继续使用当前有效的本地数据。设置页显示正在使用的目录和等待重启的版本。重启时，SDK 从随包快照和兼容缓存中选择较新的数据。

通过 `MS_AGENT_MODEL_CATALOG` 设置更新策略：

| 值 | 行为 |
| --- | --- |
| `auto`（默认） | 按上表中对应安装方式处理 |
| `local` | 跳过启动检查，保留手动更新 |
| `bundled` | 只使用随包快照，关闭更新 |

`ms-agent ui --skip-install` 也会跳过自动检查。pip 安装、元数据查询和包构建本身不下载目录。TUI 暂未提供更新控件。

### 思考与图片

在模型设置或对话输入框的模型名称旁选择思考档位。每段对话会记住各模型的选择；修改时同时更新新会话的默认值，切回已有对话则恢复其保存的档位。列表只显示模型支持的选项。高级 JSON 中的原生思考参数优先，此时快捷选择禁用。

图像理解提供 **自动 / 开启 / 关闭** 三种设置。自动按目录判断，未知模型默认关闭。原有开启或关闭设置会保留，选择自动可恢复识别。关闭图像理解时，WebUI 会提示并只传文件路径。自定义部署确认支持图片后，可手动开启。目录中的音频、视频和 PDF 标签描述模型能力，本界面尚未支持这些格式的原生上传。

### 上下文占用与压缩

输入框的圆环只显示当前模型最近一次完整回复的用量，按协议返回的输入和输出之和计算。缓存、推理用量不重复相加。切换模型、修改配置或压缩后，等新请求返回用量再显示百分比。供应商未返回完整用量时，圆环不会用本地估算值补齐。能区分各部分时，圆环会按系统指令、工具定义、自定义指令、技能和对话展示估算分布。

模型设置中的“上下文窗口（tokens）”可缩小已知模型的窗口，或为未知模型指定上限；清空可恢复默认值。自动压缩通常在有效窗口的 85% 触发，输入上限和输出预留可能使它提前。

会话空闲且用量达到窗口的 20% 时，可点击 **压缩上下文**。若输入硬上限或已启用的自动阈值更低，以较低值为准。还需至少 128 tokens 可压缩的较早消息，以及能容纳新摘要的空间。悬停在置灰的按钮上可查看原因。手动压缩与自动压缩共用 SDK `/compact` 的执行逻辑，不追加用户消息。离开页面后压缩继续运行，可用输入框的停止按钮取消。手动和自动压缩显示相同的进度，刷新后仍可在对话中看到结果。悬停、聚焦或点按失败记录可查看原因。原始消息保留在会话日志中。

摘要失败时保留原上下文。系统指令、工具定义和最新请求受保护。如果这些内容已超限，请调大窗口、停用不需要的工具或缩短消息，再自行发送。调整设置和点击 **压缩上下文** 都不会重发消息。

### 记忆与用量记录

开启项目记忆后，压缩前可先提取长期事实。普通记忆提取失败时保留旧记忆和重试来源，合格摘要仍可提交。系统指令会在下一次请求前重新加载。摘要使用单独的低开销思考设置，可能遗漏细节，重要证据应保存在项目文件中。

SDK 独立记录每次响应的用量，压缩失败不会丢弃已经收到的数据。费用估算标记为完整、部分或未知，金额目前不在 WebUI 展示。存储、恢复和定价细节见 [上下文](../docs/zh/core/context.md)、[模型](../docs/zh/core/models.md)与[记忆](../docs/zh/core/memory.md)。

## 安装与更新 Skill

在 **设置 → MCP / Skills → Skills** 或项目的 **Skills** 面板，点击 **添加 Skill → 从链接安装**，粘贴 GitHub 仓库、子目录或 ModelScope Skill / 合集页面链接。可以多选 Skill，安装位置可选全局或项目。

应用打开时会低频检查已关联来源的 Skill，也可点击 **检查更新**。点击标为 **待更新** 的卡片查看文件差异，再确认更新；更新后的详情菜单提供 **恢复旧版**。本地修改会先提示，明确覆盖时保留一份备份。相关任务运行期间可以检查和预览，文件替换需等待任务结束。

原有本地导入继续可用。没有来源记录的托管 Skill 可在详情中 **关联来源**；标准目录中的 Skill 保持只读发现。来源规则与 SDK 接口见 [Skill 安装与更新](../docs/zh/user-guide/skill-management.md)。

## 编辑项目文件

打开项目的工作区，可以新建文件或文件夹、直接重命名，并编辑文本文件。切换文件时，尚未保存的编辑会暂存在当前页面；按 **Cmd/Ctrl+S** 保存当前文件，或在关闭工作区编辑器时选择 **全部保存并关闭**。离开页面或刷新浏览器前请先保存，这些草稿不会自动持久化。

其他编辑器或智能体修改文件后，工作区会在重新检查当前文件时发现变化。如果你也有未保存的编辑，请先查看提示，再选择从磁盘重新加载或用当前版本覆盖。重新加载会放弃当前草稿。

## 常用启动方式

```bash
# 指定访问端口
ms-agent ui --port 8080

# 只启动服务，不自动打开浏览器
ms-agent ui --no-browser

# 允许通过本机的其他网络地址访问
ms-agent ui --host 0.0.0.0 --port 8000
```

本地使用默认关闭认证。通过网络开放服务前，请启用下方的内置登录，或通过已认证且无法绕过的网关提供访问。

| 参数 | 说明 |
| --- | --- |
| `--host HOST` | 监听地址，默认 `127.0.0.1` |
| `--port PORT` | 指定浏览器访问的端口；省略时从 8000 开始选择 |
| `--backend-port PORT` | 指定内部 API 端口，通常无需设置 |
| `--no-browser` | 不自动打开浏览器 |
| `--skip-install` | 跳过依赖安装，仍校验页面和样式；源码构建过期时仍会重新构建 |
| `--prepare-only` | 准备依赖后退出，不启动服务 |
| `--startup-timeout SECONDS` | 启动等待时间，默认 120 秒 |
| `--production` | 兼容参数，默认已使用构建后的前端 |
| `--reload` | 暂不支持，热更新请使用下方开发命令 |

手动指定的端口必须空闲，且前端与内部 API 端口不能相同。任一服务异常退出时，启动器会停止另一服务并报告错误。

## 可选登录认证

MS-Agent 是面向本地使用的 Agent 框架。WebUI 默认监听 `127.0.0.1`，打开后直接进入对话。需要登录保护时，在启动前设置以下环境变量；源码安装也可将这些变量写入 `webui/backend/.env`：

```bash
export MS_AGENT_WEBUI_AUTH_ENABLED=true
export MS_AGENT_WEBUI_USERNAME=admin
export MS_AGENT_WEBUI_PASSWORD='请替换为足够长且不重复使用的密码'
```

重新启动 `ms-agent ui` 后，使用配置的用户名和密码登录。每个实例只有一个账号，无需注册。用户名默认为 `admin`；开启认证却未设置密码时，服务会拒绝启动。登录状态保留 7 天，重启服务后仍然有效。使用共享浏览器时，可在**设置 → 退出登录**中退出。修改用户名或密码并重启后，原有登录状态失效；忘记密码时也可通过这种方式重设。

开启后，页面和后端 API 都需要登录，包括文件、配置和流式对话接口。登录 Cookie 使用 HttpOnly、SameSite=Lax，HTTPS 登录时同时使用 Secure。浏览器写入请求只接受同源或 `MS_AGENT_CORS_ORIGINS` 明确列出的来源，开启认证时不允许通配来源。远程访问请使用 HTTPS。

设置 `MS_AGENT_WEBUI_AUTH_ENABLED=false`（默认值）即可直接进入对话。关闭登录本身不限制 API 访问；关闭认证并监听非回环地址时，启动器会输出提醒。`MS_AGENT_FRONTEND_HOSTED_MODE` 只调整界面控件，不提供访问控制。

## 配置与数据

模型、工具和记忆通常可以直接在界面的设置中配置。也可通过环境变量提供配置，例如 `OPENAI_API_KEY`、`OPENAI_BASE_URL`，以及首次启动时的 `MS_AGENT_LLM_PROVIDER`、`MS_AGENT_LLM_MODEL` 默认值。

项目配置、会话和托管技能默认保存在 `~/.ms_agent`，可通过 `MS_AGENT_HOME` 指定其他目录；项目工作目录中的文件保存在原位置。PyPI 安装使用当前 Python 环境，前端依赖保存在用户缓存中，可用 `MS_AGENT_WEBUI_CACHE` 更改缓存目录。源码安装的后端环境位于 `webui/backend/.venv`，前端依赖和构建结果位于 `webui/frontend/`，与项目数据分开。

保存的模型和搜索 API Key 会加密。主密钥默认位于规范化后的 `${MS_AGENT_HOME}.secrets/master.key`，通常是 `~/.ms_agent.secrets/master.key`，与应用数据目录分开。升级或搬迁自己的服务时应保留主密钥；分享模板时应排除它。共享配置的 WebUI、TUI、CLI 和 SDK 应一起升级，旧版不能读取新密文。迁移、外部密钥文件与恢复方法见[密钥保存与恢复](../docs/zh/user-guide/credentials.md)，扩展接口见[凭据存储设计](../docs/zh/development/credential-storage.md)。

PyPI 安装读取已保存的 SDK 设置和进程环境变量，不会加载当前目录或安装目录中的 `.env`。可编辑源码安装还会依次加载仓库根目录、`webui/`、`webui/backend/` 下的 `.env`，后者优先；进程环境变量的优先级始终最高。可参考[配置示例](backend/.env.example)。

本地向量记忆需要额外安装 `fastembed`，首次使用时会下载 Embedding 模型。PyPI 用户在 WebUI 所用环境中执行 `python -m pip install fastembed`；源码开发者在 `webui/backend/` 执行 `uv sync --locked --extra local-embed`。普通对话无需安装本地 Embedding 模型，其他模型和搜索服务按各自配置使用。

## 从源码运行与开发

开发时建议使用独立的 Python 环境。除上方列出的 Python、Node.js 和 pnpm 外，还需准备 Git 和 uv 0.5+：

```bash
git clone https://github.com/modelscope/ms-agent.git
cd ms-agent
python -m pip install "uv>=0.5"
python -m pip install -e .
ms-agent ui
```

可编辑安装会使用当前仓库中的 SDK。首次启动会在 `webui/backend/.venv` 中准备后端环境，安装前端依赖并构建前端，无需另装 `[webui]` 扩展。修改源码后，再次运行 `ms-agent ui` 会检查并更新过期的前端构建。

需要热更新时，在仓库根目录打开两个终端：

```bash
# 终端 1：后端
cd webui/backend
uv sync --locked
uv run dev
```

```bash
# 终端 2：前端
cd webui/frontend
pnpm install --frozen-lockfile
pnpm dev
```

访问 **http://localhost:5173**。前端开发服务器默认连接本机 8000 端口的后端。

运行后端测试前需先安装前端依赖，启动测试会使用其中的 `tsx` 执行构建清单脚本。运行检查：在 `webui/backend/` 执行 `uv run pytest`；在 `webui/frontend/` 执行 `pnpm typecheck` 和 `pnpm build`。完整构建会同时生成 CSS、页面和服务端文件，请使用 `pnpm build`，不要只运行其中一个子步骤。

在 `webui/frontend/` 执行 `pnpm check:skills`，可回归验证 Skill 操作的中间进度、部分结果和取消行为。该检查使用可控 HTTP 响应，不访问 Skill 平台或调用模型。

Windows 使用相同的安装和启动命令。源码运行时也可使用 PowerShell 脚本：

```powershell
.\webui\scripts\start-webui.ps1 --no-browser
```

开发约定见 [AGENTS.md](AGENTS.md)，构建安装包的命令见 [构建工具说明](../.dev_scripts/webui/README.md)。

## Docker 运行

使用 Docker 时无需在宿主机安装 Python、Node.js 或 pnpm。将下面的 `TAG` 替换为要使用的已发布镜像标签：

```bash
docker run --rm -p 127.0.0.1:9000:8000 \
  -e MS_AGENT_HOME=/data -v ms-agent-data:/data \
  -v ms-agent-secrets:/data.secrets \
  modelscope-registry.us-west-1.cr.aliyuncs.com/modelscope-repo/ms-agent:TAG
```

打开 **http://127.0.0.1:9000**。`ms-agent-data` 保存应用数据，`ms-agent-secrets` 保存默认主密钥；替换容器时须保留两个卷。需要操作宿主机的项目文件时，另行挂载对应目录。更改访问端口只需调整 `9000:8000` 左侧的值。平台提供只读主密钥时，按[部署指南](../docs/zh/user-guide/deployment.md)替换默认密钥卷。

设置 `MS_AGENT_FRONTEND_HOSTED_MODE=1` 可隐藏不适合远程用户操作的本地路径控件；访问控制仍需单独配置。

### Agent 的 Python 环境

服务运行在 `/opt/venv` 中；Agent 的 shell 默认使用容器内 `/usr/local/bin` 下的 Python 和 pip，预装 `requests`、`PyYAML`、`beautifulsoup4`。Git、Node.js、npm/npx、pnpm 和 uv/uvx 也可以直接使用。普通 `pip install` 不会改变服务环境里的依赖。

项目已有虚拟环境时优先复用；需要不同版本的依赖时，可以为项目新建环境。每次工具调用都会启动一个新的 shell，因此应直接使用虚拟环境中的命令路径，或在同一次调用中激活环境并执行命令。使用 uv 安装到容器系统 Python 时，运行 `uv pip install --system 包名`；安装到项目虚拟环境时不加 `--system`。

`MS_AGENT_SHELL_PATH` 指定 shell 默认使用的工具路径，不改变服务的 PATH；显式的 `tools.code_executor.shell_env` 配置优先。本地安装 SDK 时，如果未设置该变量，就沿用原有 PATH。运行中安装到容器系统 Python 的包不会在替换容器后保留，长期需要的依赖应加入派生镜像。

### MCP 启动与恢复

MCP 是可选能力。部分或全部服务启动失败时，普通聊天和内置工具仍可使用，界面会提示缺失的能力。启动过程包括建立连接、完成初始化和首次获取工具列表。每个服务获得并发名额后，默认有 60 秒启动时间；最多同时启动 8 个服务，清理资源另有等待上限。可通过 `MCP_STARTUP_TIMEOUT`，或服务 JSON 配置中大于零的 `startup_timeout` 调整启动时间。普通工具调用使用独立超时。

stdio 服务的初步检查只确认命令存在，显示**连接尚未验证**。**测试连接**会建立独立连接并读取工具列表，不会修复现有会话。卡片菜单中的**下轮重连相关会话**会安排受影响的会话在下一轮空闲时重建；当前回复继续，会话 ID 和历史记录保留。已禁用的服务不会被重新启用。业务工具调用不会自动重放。

远程服务的自动检测最多等待 6 秒，手动连接测试最多等待 45 秒；服务自身较小的 `startup_timeout` 仍然生效。并发检测只有在实际等待时限相同时才共用任务。单个服务配置有误，不会阻止其他服务返回健康检查结果。

启动提示只展示受控的错误类别和 HTTP 状态码，不展示服务原始输出、命令参数或连接地址。无法识别的详情会被省略，以避免泄露凭据。模型收到固定的能力缺失提示，不接收外部错误详情。
MCP 连接任务中的依赖库日志也会省略原始详情；其他请求使用这些库时，仍保留正常日志。

### Python 软件源

镜像中的 `pip`、`uv` 和 `uvx` 在运行时默认使用清华 PyPI 镜像源。npm/npx 默认使用 `https://registry.npmmirror.com/`，配置写入 npm 的全局配置文件，可通过 `npm config get globalconfig` 查询位置。

需要使用其他镜像源或公司内部源时，在宿主机创建两个配置文件。例如，切换到官方 PyPI 源，将以下内容保存为 `pip.conf`：

```ini
[global]
index-url = https://pypi.org/simple
```

将以下内容保存为 `uv.toml`：

```toml
[[index]]
url = "https://pypi.org/simple"
default = true
```

在上方 `docker run` 命令的镜像名称之前加入：

```bash
--mount type=bind,src="$PWD/pip.conf",dst=/etc/pip.conf,readonly \
--mount type=bind,src="$PWD/uv.toml",dst=/etc/uv/uv.toml,readonly \
```

挂载文件可设置容器内的默认源。MCP 子进程和 Agent shell 也会继承明确允许的包管理器变量：`PIP_INDEX_URL`、`PIP_CONFIG_FILE`、`PIP_CACHE_DIR`、`UV_INDEX_URL`、`UV_DEFAULT_INDEX`、`UV_CONFIG_FILE`、`UV_CACHE_DIR`，以及 npm 的 registry、cache、userconfig、globalconfig 大小写变量。显式的 MCP `env` 和工具 `shell_env` 配置优先，其他应用凭据不会自动继承。

部署验收应在实际网络中下载 wheel/tarball，并使用空缓存验证 MCP 初始化和工具列表。索引可访问不足以证明安装可用；系统不会自动切换到第二个源。缓存目录必须允许运行用户写入，能否跨容器保留取决于卷挂载。Git 仓库和模型下载仍使用各自的地址。

## 常见问题

| 现象 | 处理方式 |
| --- | --- |
| 找不到 `ms-agent`、`node` 或 `pnpm` | 确认工具已安装、Python 环境已激活，且当前终端能运行相应命令；源码启动还需检查 uv |
| `python` / `pip` 不存在，或出现 `externally-managed-environment` | 先按环境准备章节创建并激活虚拟环境；不要向系统 Python 安装。激活后检查 `python --version` 与 `pip --version` |
| `npm install --global` 提示 `EACCES` | 按[快速开始](../docs/zh/get-started/quick-start.md#准备-python-环境)中的 nvm 安装方法，将 Node.js 和 pnpm 安装到用户目录 |
| Python 或 Node 版本不满足要求 | 使用上方列出的版本，确认终端中实际使用的解释器 |
| 指定端口被占用 | 更换 `--port`，或省略它让启动器自动选择 |
| 页面或样式缺失 | PyPI 安装若提示包内资源无效，请重新安装对应版本；源码安装可重新运行 `ms-agent ui` 构建前端，并按报错检查 Node.js、pnpm 或网络 |
| 默认项目记录丢失 | 在 WebUI 恢复页面选择“暂不恢复”，或点击“恢复默认项目”并确认。系统先备份默认项目目录，再重建记录；已有会话和全局配置保留，项目设置恢复为默认值 |
| 模型连接或认证失败 | 检查模型设置中的 API Key、接口地址、模型名称及网络连接 |
| 缺少 WebUI 的 Python 依赖 | PyPI 用户在当前环境执行 `python -m pip install -U "ms-agent[webui]"`；源码用户确认 uv 可用，再运行不带 `--skip-install` 的 `ms-agent ui` |
