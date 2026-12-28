# WebUI workspace

The WebUI brings conversations, tool activity, and project files into one workspace. Install and configure a model through {ref}`Quick start <webui>`, then use this guide for everyday work.

## Start and continue a conversation

1. Select a project and choose **New chat**. The Default project is suitable for an initial test before opening your own directory.
2. Select a model below the input. Saving a provider is not enough: add a model and select it in the conversation.
3. Enter a task and press Enter. Begin with bounded read-only work before permitting changes.
4. Follow streamed replies and tool activity. Continue after completion or reopen a conversation from project history.

Saved messages remain accessible after refresh; unsent input and editor drafts are not durable records. If a request fails, retain the task, fix model settings, and retry rather than deleting the project first.

## Use slash commands in a conversation

Type `/` in an empty composer in an existing chat. Use the arrow keys to highlight a command, press Enter to complete it, then press Enter to run it. If you type the full command, press Enter once. Esc closes the menu.

| Command | Action |
| --- | --- |
| `/branch` or `/fork` | Branch from the latest reply while the chat is idle. If that reply was interrupted, use the branch button below an earlier reply |
| `/context` | View context usage, even while a task is running |
| `/compact` or `/compress` | Compress context using the same availability checks and progress display as the button in the context panel |
| `/new` | Open a new chat in the current project while the original task continues |

Enter each command on its own. These commands do not send chat messages. Within a sentence, type a space followed by `/` to insert a skill. If a skill shares a command name, select its tag from the Skills group.

## Understand execution

Text, reasoning, and tool calls are distinct display items. A tool whose arguments are still being generated has not executed. Approval requests must be resolved before execution continues. During processing, inspect the current stage rather than equating silence with inactivity. Completed activity may collapse under “Processed”; expand it, the tool group, and an individual call to inspect arguments and results. You can also preview images returned by MCP tools here. The model receives those images only if its capabilities and settings allow image input. See [Multimodal input](../core/multimodal.md).

The permission selector controls interaction. **Always ask** is a suitable initial choice. Review tool, command, and target paths before approval. Approval offers “Reject”, “Run once”, and “Always run”; prefer one-time approval while learning. During generation, use the stop button beside the composer. You can send another message after interruption. Inspect artifacts after stopping; stop is not undo. Do not grant unrestricted access merely to suppress prompts.

## Add input while a task runs

Keep typing, attaching files, or selecting skills while the agent works. New messages queue by default and start separate tasks in order after normal completion. Choose **Steer** in **Settings → Personalization → Conversation behavior** to add later submissions to the current task after its current model response or dispatched tool batch finishes. Steering does not forcibly interrupt those operations or replace tool approval.

Pending messages appear above the composer and can be edited or withdrawn. Delivered messages move into the conversation and cannot be withdrawn. While running, an empty draft shows **Stop**; typing, attachments, or selected skills switch it to **Send**. Sending or clearing the draft restores **Stop** if the task is still active.

Stopping or task failure holds pending inputs and preserves existing artifacts. **Continue sending** releases them as new tasks, not resumed cancelled operations. You may also send another task while earlier inputs stay on hold. Refreshing, switching sessions, or disconnecting does not stop execution, and accepted inputs persist. A service restart restores pending inputs on hold until resumed. Unsubmitted composer drafts are different: they do not survive refresh.

## Model capabilities and context

Choose supported reasoning levels beside the model name and set image understanding to **Auto / On / Off**; see [Model settings](model-settings.md). Capability information comes from models.dev data bundled with the SDK. Source installations check for updates only at startup, with an 8-second download timeout. The next check runs on a subsequent startup at least 24 hours after success or 15 minutes after failure. Wheels and images use local data by default.

Choose **Settings → Models → Update now** to bypass those intervals. The download has a 30-second timeout. Restart the service to apply a new catalog. If the update fails, Settings shows the reason and the current catalog remains available. For a proxy or private CA, configure `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE` or `SSL_CERT_DIR` in the WebUI service environment. Use `MS_AGENT_MODEL_CATALOG=local` for offline startup, or `bundled` to pin bundled data and disable updates.

The ring uses the input and output counts from the current model’s latest complete response. Cache and reasoning tokens are counted once. After a model switch, settings change or compression, the percentage stays blank until a new request reports usage. **Compress context** normally becomes available at 20% of the window and requires at least 128 tokens of eligible earlier messages. Automatic compression defaults to 85% and can start earlier when input limits are lower. When available, the ring shows an estimated breakdown by system instructions, tools, custom instructions, skills and conversation. Hover over a disabled button to see why. Compression progress appears above the left edge of the composer. Automatic compression folds into the activity log when the agent answers. If you stop automatic compression or a compression failure stops the turn, the log stays open. The header shows **Interrupted** and the elapsed time. The step shows **Compression interrupted** or **Compression failed**. Each manual compression appears separately below the reply actions. Interruptions and failures stay visible. Expand **Processed** to see a successful result. Hover over, focus or tap a failed result to see why. If manual compression fails, the original context stays intact and you can try again. If the turn stops because the request exceeds the window, adjust the settings or shorten the message and send it again. **Compress context** never resends a message. Original logs remain available. Keep important evidence in project files. See [Context management](../core/context.md).

## Files and attachments

Conversation attachments provide input for a request. Workspace files manage lasting project artifacts. These are separate entry points. Check model/service location before uploading private content.

Open **Workspace** and select a file to preview it. Markdown supports preview/source views. Save source edits with **Cmd/Ctrl+S**. The **Add files** menu offers new files, new folders, file uploads, and folder uploads. Downloads use your browser's download location.

Drafts can remain in the current page when switching files, but save before refreshing or choose **Save all and close** when closing the editor. If another program or agent changes the file, a recheck shows “Changed elsewhere”. Click it and confirm “Reload” to discard the local draft and read the disk version. Saving after a conflict notice may overwrite that disk version; do not repeatedly press save to dismiss the warning.

## Project settings and extensions

Project settings expose workspace, instructions, and skill/MCP scope. Global model, search, and personalization settings serve different purposes. Globally disabling a resource is not equivalent to leaving it unselected for one session.

- [Projects and sessions](projects-sessions.md): directories, history, deletion boundaries.
- [Model settings](model-settings.md): providers, models, defaults.
- [Skills and MCP](skills-mcp.md): installation/connections and enabling.
- [Memory management](memory.md): viewing, editing, and refresh timing.

## Leave the workspace

Closing the browser does not stop accepted session tasks; use **Stop** to interrupt them first. Stop the service with Ctrl-C in its terminal; reactivate the environment and run `ms-agent ui` next time. Source changes may trigger a frontend rebuild, while valid existing builds are reused.

This workspace is not a universal launcher for every domain application. Run specialized workflows through their [application guides](../applications/deep-research.md). See [Projects and sessions](projects-sessions.md) for branching, and [Deployment](deployment.md) for remote access and optional login.
