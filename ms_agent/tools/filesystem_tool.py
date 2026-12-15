from __future__ import annotations

# Copyright (c) Alibaba, Inc. and its affiliates.
import asyncio
import base64
import fnmatch
import json
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Dict, List, Optional

from ms_agent.llm import LLM
from ms_agent.llm.utils import Message, Tool
from ms_agent.tools.base import ToolBase
from ms_agent.utils import get_logger
from ms_agent.utils.artifact_manager import ArtifactManager
from ms_agent.utils.constants import DEFAULT_INDEX_DIR
from ms_agent.utils.workspace_context import WorkspaceContext
from ms_agent.utils.workspace_policy import matches_deny_glob

logger = get_logger()

_FS_TOOL_ALIASES = {
    'read': 'read_file',
    'edit': 'edit_file',
    'write': 'write_file'
}

_TEXT_SUFFIXES = {
    '.py',
    '.md',
    '.txt',
    '.yaml',
    '.yml',
    '.json',
    '.toml',
    '.cfg',
    '.ini',
    '.sh',
    '.bash',
    '.js',
    '.ts',
    '.tsx',
    '.jsx',
    '.css',
    '.html',
    '.xml',
    '.rs',
    '.go',
    '.java',
    '.c',
    '.h',
    '.cpp',
    '.hpp',
    '.cs',
    '.rb',
    '.php',
    '.sql',
    '.vue',
    '.svelte',
    '.m',
    '.swift',
    '.kt',
    '.gradle',
    '.properties',
    '.env',
    '.gitignore',
    '.dockerignore',
    'Dockerfile',
}


class FileSystemTool(ToolBase):
    """A file system operation tool"""

    MAX_READ_BYTES = 10 * 1024 * 1024  # 10 MB per file
    IMAGE_EXTENSIONS = frozenset({'png', 'jpg', 'jpeg', 'gif', 'webp'})
    # Curly quote → straight quote mapping for fuzzy matching
    CURLY_QUOTE_MAP = {
        '\u2018': "'",
        '\u2019': "'",  # ' '
        '\u201c': '"',
        '\u201d': '"',  # " "
    }

    SYSTEM_FOR_ABBREVIATIONS = """你是一个帮我简化文件信息并返回缩略的机器人，你需要根据输入文件内容来生成压缩过的文件内容。

要求：
1. 如果是代码文件，你需要保留imports、exports、类信息、方法信息、异步或同步等可用于其他文件引用或理解的必要信息
2. 如果是配置文件，你需要保留所有的key
3. 如果是文档，你需要总结所有章节，并给出一个精简的版本

你的返回内容会直接存储下来，因此你需要省略其他非必要符号，例如"```"或者"让我来帮忙..."都不需要。

你的优化目标：
1. 【优先】保留充足的信息，尽量不损失原意
2. 【其次】保留尽量少的token数量
"""

    def __init__(self, config, **kwargs):
        super().__init__(config)
        self.exclude_func(getattr(config.tools, 'file_system', None))
        if self.include_functions:
            self.include_functions = [
                _FS_TOOL_ALIASES.get(n, n) for n in self.include_functions
            ]
        if self.exclude_functions:
            self.exclude_functions = [
                _FS_TOOL_ALIASES.get(n, n) for n in self.exclude_functions
            ]
        self._ws = WorkspaceContext.from_config(config)
        self.output_dir = str(self._ws.root)
        self._config = config
        self.trust_remote_code = kwargs.get('trust_remote_code', False)
        self.allow_read_all_files = getattr(
            getattr(config.tools, 'file_system', {}), 'allow_read_all_files',
            False)
        if not self.trust_remote_code:
            self.allow_read_all_files = False
        # Built at first abbreviated-read, not here: a missing API key must
        # not block ToolManager (TUI setup still needs slash commands).
        self.llm = None
        index_dir = getattr(config, 'index_cache_dir', DEFAULT_INDEX_DIR)
        self.index_dir = os.path.join(self.output_dir, index_dir)
        self.system = self.SYSTEM_FOR_ABBREVIATIONS
        if hasattr(self.config.tools.file_system, 'system_for_abbreviations'):
            self.system = self.config.tools.file_system.system_for_abbreviations
        # read_file dedup only: {real_path: {"mtime", "offset", "limit"}}
        self._read_cache: dict[str, dict] = {}

        fs_cfg = getattr(config.tools, 'file_system', None)
        self._grep_timeout = int(getattr(fs_cfg, 'grep_timeout_s', 120) or 120)
        self._default_grep_head = int(
            getattr(fs_cfg, 'grep_head_limit', 250) or 250)
        self._glob_max_files = int(
            getattr(fs_cfg, 'glob_max_files', 100) or 100)

        try:
            self._ws.root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

        shell_cfg = getattr(
            getattr(config.tools, 'code_executor', None), 'shell', None)
        max_kb = 256
        if shell_cfg and getattr(shell_cfg, 'max_output_kb', None):
            max_kb = int(shell_cfg.max_output_kb)
        self._fs_artifacts = ArtifactManager(
            self._ws.root, max_combined_bytes=max_kb * 1024)

    async def connect(self):
        logger.warning_once(
            '[IMPORTANT]FileSystemTool is not implemented with sandbox, please consider other similar '
            'tools if you want to run dangerous code.')

    async def _get_tools_inner(self):
        tools = {
            'file_system': [
                Tool(
                    tool_name='write_file',
                    server_name='file_system',
                    description=
                    ('Write content to a file. Creates the file if it does not exist, '
                     'or overwrites it if it does.\n\n'
                     'Usage:\n'
                     '- Prefer `edit_file` for modifying existing files — it only changes the relevant section.\n'
                     '- Use this tool to create new files or perform a complete rewrite.\n'
                     '- Parent directories are created automatically if they do not exist.\n\n'
                     'No prior `read_file` is required; the path is resolved and the given `content` is written as-is.'
                     ),
                    parameters={
                        'type': 'object',
                        'properties': {
                            'path': {
                                'type':
                                'string',
                                'description':
                                'The relative path of the file to write',
                            },
                            'content': {
                                'type':
                                'string',
                                'description':
                                'The full content to write into the file',
                            },
                        },
                        'required': ['path', 'content'],
                        'additionalProperties': False
                    }),
                Tool(
                    tool_name='read_file',
                    server_name='file_system',
                    description=
                    ('Read the content of one or more files.\n\n'
                     '- `paths`: list of relative file paths to read (preferred).\n'
                     '- `path`: single relative file path (alias when the model passes one file).\n'
                     '- Image files (png/jpg/jpeg/gif/webp) are returned AS IMAGES, attached to\n'
                     '  the result — look at them directly. They are not readable as text, and\n'
                     '  `offset`/`limit` do not apply. If you cannot see an attached image, the\n'
                     '  current model has image understanding disabled.\n'
                     '- `offset`: line number to start reading from (1-based). '
                     'Only effective when paths has exactly one element. Omit to read from the beginning.\n'
                     '- `limit`: number of lines to read. '
                     'Only effective when paths has exactly one element. Omit to read to the end.\n'
                     '- Returns raw file content (no line-number prefixes) so snippets can be reused in `edit_file`.\n'
                     '- `abbreviate`: if true, use an LLM to return a condensed summary of each file '
                     'instead of the raw content. Cached after first call. '
                     'Use this for a quick structural overview; read the full file if more detail is needed.'
                     ),
                    parameters={
                        'type': 'object',
                        'properties': {
                            'paths': {
                                'type':
                                'array',
                                'items': {
                                    'type': 'string'
                                },
                                'description':
                                'List of relative file path(s) to read. '
                                'Use this OR `path` (single file).',
                            },
                            'path': {
                                'type':
                                'string',
                                'description':
                                'Single relative file path to read (alias for `paths` of length 1).',
                            },
                            'offset': {
                                'type':
                                'integer',
                                'description':
                                'Line number to start reading from (1-based). '
                                'Only provide if the file is too large to read at once.',
                            },
                            'limit': {
                                'type':
                                'integer',
                                'description':
                                'Number of lines to read. '
                                'Only provide if the file is too large to read at once.',
                            },
                            'abbreviate': {
                                'type':
                                'boolean',
                                'description':
                                'If true, return an LLM-generated summary instead of raw content. '
                                'Useful for large files or quick structural overview.',
                            },
                        },
                        'required': [],
                        'additionalProperties': False
                    }),
                Tool(
                    tool_name='edit_file',
                    server_name='file_system',
                    description=
                    ('Edit an existing file by replacing an exact string with new content.\n\n'
                     'The tool reads the file from disk and checks that `old_string` appears in the current '
                     'contents before applying the edit — you do not need a prior `read_file` call for '
                     'staleness. Still use `read_file` or `grep` when you need the exact snippet in the '
                     'conversation so you can form a correct `old_string`.\n\n'
                     'You must provide the exact text to find (`old_string`) and the replacement (`new_string`).\n'
                     '`old_string` must match the file content EXACTLY — including whitespace and line breaks.\n'
                     'If `old_string` appears multiple times and `replace_all` is false, the call will fail '
                     'with the match count so you can add more context to make it unique.\n\n'
                     'Special case — `old_string=""`:\n'
                     '- File does not exist: creates the file with `new_string` as its content.\n'
                     '- File exists and is empty: fills it with `new_string`.\n'
                     '- File exists and has content: returns an error. Use `write_file` for a full rewrite.'
                     ),
                    parameters={
                        'type': 'object',
                        'properties': {
                            'path': {
                                'type':
                                'string',
                                'description':
                                'The relative path of the file to edit.',
                            },
                            'old_string': {
                                'type':
                                'string',
                                'description':
                                'The exact string to find and replace.',
                            },
                            'new_string': {
                                'type': 'string',
                                'description':
                                'The string to replace it with.',
                            },
                            'replace_all': {
                                'type':
                                'boolean',
                                'description':
                                'If true, replace all occurrences. Default is false (replace only the first).',
                            },
                        },
                        'required': ['path', 'old_string', 'new_string'],
                        'additionalProperties': False
                    }),
                Tool(
                    tool_name='grep',
                    server_name='file_system',
                    description=
                    ('Search file contents under the workspace using ripgrep when available, '
                     'otherwise a safe Python scan. Paths must stay under the configured output/workspace roots. '
                     'Read-only.'),
                    parameters={
                        'type': 'object',
                        'properties': {
                            'pattern': {
                                'type':
                                'string',
                                'description':
                                'Regular expression (Rust regex if rg is used).',
                            },
                            'path': {
                                'type':
                                'string',
                                'description':
                                'Directory or file to search (relative to output_dir if not absolute). Default ".".',
                            },
                            'glob': {
                                'type':
                                'string',
                                'description':
                                'Optional glob filter for files, e.g. "*.py"',
                            },
                            'output_mode': {
                                'type':
                                'string',
                                'enum':
                                ['content', 'files_with_matches', 'count'],
                                'description':
                                'content: matching lines; files_with_matches: paths only; count: per-file counts',
                            },
                            'head_limit': {
                                'type':
                                'integer',
                                'description':
                                'Max lines (content) or paths/count entries to return',
                            },
                            'offset': {
                                'type':
                                'integer',
                                'description':
                                'Skip first N lines/entries after collect',
                            },
                            'case_insensitive': {
                                'type': 'boolean',
                                'description': 'Case-insensitive search',
                            },
                        },
                        'required': ['pattern'],
                        'additionalProperties': False,
                    },
                ),
                Tool(
                    tool_name='glob',
                    server_name='file_system',
                    description=
                    ('List files under a workspace directory matching a glob pattern '
                     '(e.g. "**/*.py", "*.md"). Read-only; results are capped.'
                     ),
                    parameters={
                        'type': 'object',
                        'properties': {
                            'pattern': {
                                'type': 'string',
                                'description': 'Glob pattern relative to path',
                            },
                            'path': {
                                'type':
                                'string',
                                'description':
                                'Base directory (relative to output_dir if not absolute).',
                            },
                        },
                        'required': ['pattern'],
                        'additionalProperties': False,
                    },
                ),
            ]
        }
        return tools

    async def call_tool(self, server_name: str, *, tool_name: str,
                        tool_args: dict) -> str:
        return await getattr(self, tool_name)(**tool_args)

    async def grep(
        self,
        pattern: str,
        path: str = '.',
        glob: Optional[str] = None,
        output_mode: str = 'files_with_matches',
        head_limit: Optional[int] = None,
        offset: Optional[int] = None,
        case_insensitive: bool = False,
    ) -> str:
        call_id = f'grep-{pattern[:40]}'
        head_limit = (
            head_limit if head_limit is not None else self._default_grep_head)
        offset = offset or 0
        path = path or '.'
        raw = Path(path).expanduser()
        root = raw.resolve() if raw.is_absolute() else (self._ws.root
                                                        / raw).resolve()

        if pattern is None or (isinstance(pattern, str)
                               and not pattern.strip()):
            return json.dumps(
                {
                    'success': False,
                    'error': 'grep requires a non-empty pattern string.',
                },
                indent=2,
            )
        if isinstance(pattern, str) and ('\n' in pattern or '\r' in pattern):
            return json.dumps(
                {
                    'success':
                    False,
                    'error':
                    ('grep pattern must not contain raw newline characters; '
                     'ripgrep rejects them unless multiline mode is enabled server-side. '
                     'Use several single-line patterns, escape newlines as needed, '
                     'or search with read_file for fixed multi-line text.'),
                },
                indent=2,
            )

        lines: List[str] = []
        try:
            rg = shutil.which('rg')
            if root.is_file() and _is_denied_path(
                    root.resolve(), self._ws.root, self._ws.deny_globs):
                lines = []
            elif rg and root.is_file():
                lines = await self._grep_rg_file(rg, pattern, root,
                                                 case_insensitive, output_mode,
                                                 head_limit, offset, glob)
            elif rg and root.is_dir():
                lines = await self._grep_rg_dir(rg, pattern, root,
                                                case_insensitive, output_mode,
                                                head_limit, offset, glob)
            else:
                lines = self._grep_python(
                    pattern,
                    root,
                    glob,
                    output_mode,
                    head_limit,
                    offset,
                    case_insensitive,
                )
        except Exception as e:
            err = str(e)
            # Expected user/tooling failures (bad regex, rg rules) — log without traceback noise.
            _quiet = ('rg:' in err or 'exited' in err.lower()
                      or 'regex' in err.lower() or 'pattern' in err.lower())
            logger.warning('grep failed: %s', e, exc_info=not _quiet)
            return json.dumps({'success': False, 'error': str(e)}, indent=2)

        text = '\n'.join(lines)
        packed = self._fs_artifacts.pack_text_result(
            tool_name='grep',
            call_id=call_id,
            stdout=text,
            stderr='',
            extra={
                'success': True,
                'output_mode': output_mode,
                'num_lines': len(lines),
            },
        )
        return json.dumps(packed, ensure_ascii=False, indent=2, default=str)

    async def _grep_rg_file(
        self,
        rg: str,
        pattern: str,
        file_path: Path,
        case_insensitive: bool,
        output_mode: str,
        head_limit: int,
        offset: int,
        glob_pat: Optional[str],
    ) -> List[str]:
        args = [rg, '--no-heading', '--color', 'never']
        if case_insensitive:
            args.append('-i')
        for deny_pat in self._ws.deny_globs:
            args.extend(['--glob', f'!{deny_pat}'])
        if glob_pat:
            args.extend(['--glob', glob_pat])
        if output_mode == 'files_with_matches':
            args.extend(['-l', '-e', pattern, str(file_path)])
        elif output_mode == 'count':
            args.extend(['-c', '-e', pattern, str(file_path)])
        else:
            args.extend(['-n', '-e', pattern, str(file_path)])
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._ws.root),
        )
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(), timeout=self._grep_timeout)
        out = (out_b or b'').decode('utf-8', errors='replace').strip('\n')
        err = (err_b or b'').decode('utf-8', errors='replace').strip('\n')
        if proc.returncode not in (0, 1):
            raise RuntimeError(err or f'rg exited {proc.returncode}')
        lines = [ln for ln in out.split('\n') if ln] if out else []
        return _apply_offset_limit(lines, offset, head_limit)

    async def _grep_rg_dir(
        self,
        rg: str,
        pattern: str,
        root: Path,
        case_insensitive: bool,
        output_mode: str,
        head_limit: int,
        offset: int,
        glob_pat: Optional[str],
    ) -> List[str]:
        args = [rg, '--no-heading', '--color', 'never']
        if case_insensitive:
            args.append('-i')
        for deny_pat in self._ws.deny_globs:
            args.extend(['--glob', f'!{deny_pat}'])
        if glob_pat:
            args.extend(['--glob', glob_pat])
        if output_mode == 'files_with_matches':
            args.extend(['-l', '-e', pattern, str(root)])
        elif output_mode == 'count':
            args.extend(['--count-matches', '-e', pattern, str(root)])
        else:
            args.extend(['-n', '-e', pattern, str(root)])
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self._ws.root),
        )
        out_b, err_b = await asyncio.wait_for(
            proc.communicate(), timeout=self._grep_timeout)
        out = (out_b or b'').decode('utf-8', errors='replace').strip('\n')
        err = (err_b or b'').decode('utf-8', errors='replace').strip('\n')
        if proc.returncode not in (0, 1):
            raise RuntimeError(err or f'rg exited {proc.returncode}')
        lines = [ln for ln in out.split('\n') if ln] if out else []
        return _apply_offset_limit(lines, offset, head_limit)

    def _grep_python(
        self,
        pattern: str,
        root: Path,
        glob_pat: Optional[str],
        output_mode: str,
        head_limit: int,
        offset: int,
        case_insensitive: bool,
    ) -> List[str]:
        flags = re.IGNORECASE if case_insensitive else 0
        try:
            rx = re.compile(pattern, flags)
        except re.error as e:
            return [f'[error] invalid regex: {e}']
        lines_out: List[str] = []
        counts: Dict[str, int] = {}

        def consider_file(fp: Path) -> bool:
            if glob_pat:
                rel = str(fp.relative_to(root)) if root.is_dir() else fp.name
                if not fnmatch.fnmatch(fp.name,
                                       glob_pat) and not fnmatch.fnmatch(
                                           rel, glob_pat):
                    return False
            suf = fp.suffix.lower()
            if suf not in _TEXT_SUFFIXES and fp.suffix == '':
                if fp.name not in ('Dockerfile', 'Makefile', 'README'):
                    return False
            return fp.is_file()

        files: List[Path] = []
        if root.is_file():
            files = [root]
        else:
            for fp in _walk_files_limited(root, self._ws.deny_globs, 50_000):
                if consider_file(fp):
                    files.append(fp)

        for fp in files:
            rel = str(fp.relative_to(self._ws.root)) if _is_relative(
                fp, self._ws.root) else str(fp)
            try:
                if output_mode == 'files_with_matches':
                    with fp.open(encoding='utf-8', errors='replace') as f:
                        for line in f:
                            if rx.search(line):
                                lines_out.append(rel)
                                break
                elif output_mode == 'count':
                    with fp.open(encoding='utf-8', errors='replace') as f:
                        n = sum(len(rx.findall(line)) for line in f)
                    if n:
                        counts[rel] = n
                else:
                    with fp.open(encoding='utf-8', errors='replace') as f:
                        for i, line in enumerate(f, start=1):
                            if rx.search(line):
                                stripped_line = line.rstrip('\n\r')
                                lines_out.append(f'{rel}:{i}:{stripped_line}')
                            if len(lines_out) >= head_limit + offset + 5000:
                                break
            except OSError:
                continue
            if output_mode != 'count' and len(
                    lines_out) >= head_limit + offset + 5000:
                break

        if output_mode == 'count':
            lines_out = [f'{k}:{v}' for k, v in sorted(counts.items())]
        return _apply_offset_limit(lines_out, offset, head_limit)

    async def glob(self, pattern: str, path: str = '') -> str:
        call_id = f'glob-{pattern[:40]}'
        raw = Path(path or '.').expanduser()
        base = raw.resolve() if raw.is_absolute() else (self._ws.root
                                                        / raw).resolve()

        if not base.is_dir():
            return json.dumps(
                {
                    'success': False,
                    'error': f'Not a directory: {path}',
                },
                indent=2,
            )

        matches: List[str] = []
        truncated = False
        deny = self._ws.deny_globs

        try:
            for p in sorted(base.glob(pattern)):
                if not p.is_file():
                    continue
                rp = p.resolve()
                if _is_denied_path(rp, base, deny):
                    continue
                rel = str(p.relative_to(self._ws.root)) if _is_relative(
                    p, self._ws.root) else str(p)
                matches.append(rel)
                if len(matches) >= self._glob_max_files:
                    truncated = True
                    break
        except ValueError:
            return json.dumps(
                {
                    'success': False,
                    'error': 'Invalid glob pattern',
                },
                indent=2,
            )

        text = json.dumps(
            {
                'success': True,
                'num_files': len(matches),
                'filenames': matches,
                'truncated': truncated,
            },
            ensure_ascii=False,
            indent=2,
        )
        packed = self._fs_artifacts.pack_text_result(
            tool_name='glob',
            call_id=call_id,
            stdout=text,
            stderr='',
            extra={'success': True},
        )
        return json.dumps(packed, ensure_ascii=False, indent=2, default=str)

    def _normalize_quotes(self, s: str) -> str:
        for curly, straight in self.CURLY_QUOTE_MAP.items():
            s = s.replace(curly, straight)
        return s

    def _preserve_quote_style(self, old_string: str, actual_old: str,
                              new_string: str) -> str:
        """If old_string matched via quote normalization, apply the same curly quotes to new_string."""
        if old_string == actual_old:
            return new_string
        has_double = any(c in actual_old for c in '\u201c\u201d')
        has_single = any(c in actual_old for c in '\u2018\u2019')
        result = new_string
        if has_double:
            out, chars = [], list(result)
            for i, ch in enumerate(chars):
                if ch == '"':
                    prev = chars[i - 1] if i > 0 else None
                    opening = prev is None or prev in ' \t\n\r([{'
                    out.append('\u201c' if opening else '\u201d')
                else:
                    out.append(ch)
            result = ''.join(out)
        if has_single:
            out, chars = [], list(result)
            for i, ch in enumerate(chars):
                if ch == "'":
                    prev = chars[i - 1] if i > 0 else None
                    nxt = chars[i + 1] if i < len(chars) - 1 else None
                    # apostrophe in contraction → right single quote
                    if prev and nxt and prev.isalpha() and nxt.isalpha():
                        out.append('\u2019')
                    else:
                        opening = prev is None or prev in ' \t\n\r([{'
                        out.append('\u2018' if opening else '\u2019')
                else:
                    out.append(ch)
            result = ''.join(out)
        return result

    @staticmethod
    def _strip_trailing_whitespace(s: str) -> str:
        return '\n'.join(line.rstrip() for line in s.split('\n'))

    async def write_file(self, path: str, content: str):
        """Write content to a file.

        Args:
            path(`path`): The relative file path to write into, a prefix dir will be automatically concatenated.
            content:

        Returns:
            <OK> or error message.
        """
        try:
            if not os.path.exists(self.output_dir):
                os.makedirs(self.output_dir, exist_ok=True)
            original_path = path  # Preserve original path for error messages
            real_path = self.get_real_path(path)
            if real_path is None:
                return f'<{original_path}> is out of the valid project path: {self.output_dir}'
            dirname = os.path.dirname(real_path)
            if dirname:
                os.makedirs(dirname, exist_ok=True)
            with open(real_path, 'w', encoding='utf-8') as f:
                f.write(content)
            return f'Save file <{path}> successfully.'
        except Exception as e:
            return f'Write file <{path}> failed, error: ' + str(e)

    def get_real_path(self, path):
        # Check if path is absolute or already starts with output_dir
        if os.path.isabs(path):
            target_path = path
        elif path.startswith(self.output_dir + os.sep) or path.startswith(
                self.output_dir):
            # Path already includes output_dir as prefix
            target_path = path
        else:
            target_path = os.path.join(self.output_dir, path)
        target_path_real = os.path.realpath(target_path)
        output_dir_real = os.path.realpath(self.output_dir)
        is_in_output_dir = target_path_real.startswith(
            output_dir_real + os.sep) or target_path_real == output_dir_real

        if not is_in_output_dir and not self.allow_read_all_files:
            logger.warning(
                f'Attempt to read file outside output directory blocked: {path} -> {target_path_real}'
            )
            return None
        else:
            return target_path_real

    def _normalize_read_paths(self, paths, path) -> List[str]:
        """Accept `paths` (list or lone string) or legacy `path` kwarg."""
        out: List[str] = []
        if paths is not None:
            if isinstance(paths, str) and paths.strip():
                out = [paths.strip()]
            elif isinstance(paths, list):
                out = [
                    p.strip() for p in paths
                    if isinstance(p, str) and p.strip()
                ]
        if not out and path is not None and isinstance(path,
                                                       str) and path.strip():
            out = [path.strip()]
        return out

    def _images_reach_the_model(self) -> bool:
        """Whether an image this tool returns can actually be seen.

        The tool and the transport must not disagree about this. The transport
        drops a tool result's images when the switch is off (see
        ``multimodal.openai_tool_media_message``), so a tool that always said
        "attached as an image" was, in exactly that case, telling the model
        something no layer would make true — and the model then answered as if
        it had looked.

        Reads the same per-model switch the transports resolve from, and fails
        CLOSED: an unusual config that hides the flag makes the tool describe a
        file it cannot show, which is recoverable, rather than promise a picture
        that never arrives, which is not.
        """
        llm = getattr(self._config, 'llm', None) if self._config else None
        if llm is None:
            return False
        from ms_agent.llm.vision import _as_bool
        for name in ('supports_vision', 'vision_supported'):
            value = getattr(llm, name, None)
            if value is not None:
                return _as_bool(value)
        return False

    async def read_file(self,
                        paths: Optional[List[str]] = None,
                        path: Optional[str] = None,
                        offset: int = None,
                        limit: int = None,
                        abbreviate: bool = False):
        """Read the content of file(s).

        Args:
            paths: List of relative file path(s) to read.
            path: Single path (alias); used when `paths` is omitted.
            offset: Line number to start reading from (1-based). Only effective for a single file.
            limit: Number of lines to read. Only effective for a single file.
            abbreviate: If True, return an LLM-generated summary instead of raw content.

        Returns:
            Dictionary mapping file path(s) to their content or error messages.
        """
        paths = self._normalize_read_paths(paths, path)
        if not paths:
            return json.dumps(
                {
                    'success':
                    False,
                    'error':
                    ('read_file requires `paths` (list of strings) or `path` (single string). '
                     'Example: {"paths": ["a.md"]} or {"path": "a.md"}.'),
                },
                indent=2,
            )
        if abbreviate:
            return await self._read_files_abbreviated(paths)

        results = {}
        # Structured image references collected while walking the paths. Returned
        # alongside the text so the transports can put the pixels in the image
        # channel instead of stringifying them into the text one.
        image_refs: list = []
        use_line_range = len(paths) == 1 and (offset is not None
                                              or limit is not None)

        for path in paths:
            try:
                target_path_real = self.get_real_path(path)
                if target_path_real is None:
                    results[path] = (
                        f'Access denied: Reading file <{path}> outside output directory is not allowed. '
                        f'Set allow_read_all_files=true in config to enable.')
                    continue

                ext = os.path.splitext(path)[1].lstrip('.').lower()

                # --- Image files ---
                if ext in self.IMAGE_EXTENSIONS:
                    # Two channels, and the bytes belong in the other one. This
                    # dict is JSON-serialized into the tool message's TEXT
                    # content, so returning base64 here put the image where a
                    # model cannot decode it: tens of thousands of tokens of
                    # literal characters, zero comprehension, and an inflated
                    # context estimate that re-fires compaction every round
                    # (see session/strategies/tool_pruner).
                    #
                    # So: a short status in the text, and a structured reference
                    # collected below into ``attachments``, which the transports
                    # expand into a real image block. The model genuinely sees
                    # the file it asked to read.
                    media_type = f'image/{ext}' if ext != 'jpg' else 'image/jpeg'
                    size = os.path.getsize(target_path_real)
                    if self._images_reach_the_model():
                        image_refs.append({
                            'type':
                            'image',
                            'path':
                            path,
                            'media_type':
                            media_type,
                            'label':
                            f'Image: {os.path.basename(path)}',
                        })
                        results[path] = {
                            'type':
                            'image',
                            'media_type':
                            media_type,
                            'bytes':
                            size,
                            'shown_as_image':
                            True,
                            'message':
                            (f'This {media_type} image ({size} bytes) is '
                             'attached below as an image. Read it from the '
                             'image, not from this text.'),
                        }
                    else:
                        # The switch decides, and the tool has to agree with it.
                        # Claiming "attached as an image" while the transport
                        # attaches nothing is how the model ended up describing
                        # pictures it never received. Producing no attachment
                        # also saves encoding bytes nobody will look at.
                        results[path] = {
                            'type':
                            'image',
                            'media_type':
                            media_type,
                            'bytes':
                            size,
                            'shown_as_image':
                            False,
                            'message':
                            ('Image understanding is off for the current '
                             'model, so this file cannot enter the '
                             'conversation as an image and cannot be read as '
                             'text either. Do not guess or infer its '
                             'contents.'),
                        }
                    continue

                # --- Text files ---
                file_size = os.path.getsize(target_path_real)
                if file_size > self.MAX_READ_BYTES and not use_line_range:
                    results[path] = (
                        f'Error: File <{path}> is too large ({file_size} bytes). '
                        f'Use offset and limit to read specific portions.')
                    continue

                # Whether this path was read before, and looks the same. Used
                # only to ANNOTATE the content — never to withhold it.
                #
                # Withholding assumed the earlier read was still in the model's
                # context, which the tool cannot know: after a truncation or a
                # compaction it is not, and the model is then unable to get the
                # file back at all. Observed consequence — it fell back to the
                # shell, hit an approval it could not clear, and finally edited
                # the file to reconstruct what it could no longer see. The
                # mtime comparison is also not proof of sameness: two writes
                # within one filesystem timestamp tick are indistinguishable,
                # so this could withhold content that HAD changed.
                mtime = os.path.getmtime(target_path_real)
                cached = self._read_cache.get(target_path_real)
                unchanged = bool(cached and cached['mtime'] == mtime
                                 and cached['offset'] == offset
                                 and cached['limit'] == limit)

                with open(target_path_real, 'rb') as f:
                    raw_bytes = f.read()

                try:
                    content = raw_bytes.decode('utf-8')
                except UnicodeDecodeError:
                    results[path] = (
                        f'Error: File <{path}> appears to be binary. '
                        f'Only text and image files are supported.')
                    continue

                # Normalize line endings
                content = content.replace('\r\n', '\n')
                lines = content.splitlines(keepends=True)
                total_lines = len(lines)

                if use_line_range:
                    actual_start = max(1, offset) if offset is not None else 1
                    actual_end = min(
                        actual_start + limit
                        - 1, total_lines) if limit is not None else total_lines

                    if actual_start > total_lines:
                        results[
                            path] = f'Error: offset {offset} exceeds file length ({total_lines} lines)'
                        continue
                    selected = lines[actual_start - 1:actual_end]
                else:
                    selected = lines

                body = ''.join(selected)
                if unchanged:
                    # Says the same thing the old stub said, without taking the
                    # content away to say it. The model can now decide for
                    # itself whether it still had this in context.
                    body = ('[note: unchanged since your last read of this '
                            'file]\n' + body)
                results[path] = body

                # Update dedup cache
                self._read_cache[target_path_real] = {
                    'mtime': mtime,
                    'offset': offset,
                    'limit': limit,
                }

            except FileNotFoundError:
                results[path] = f'Read file <{path}> failed: FileNotFound'
            except Exception as e:
                results[path] = f'Read file <{path}> failed, error: ' + str(e)
        text = json.dumps(results, indent=2, ensure_ascii=False)
        if image_refs:
            # Dict form so the agent's ToolResult picks up ``attachments`` and
            # carries the pixels to the image channel. A read with no images
            # returns the same plain string as before, so nothing else moves.
            return {'result': text, 'attachments': image_refs}
        return text

    def _ensure_llm(self) -> LLM:
        if self.llm is None:
            self.llm = LLM.from_config(self.config)
        return self.llm

    async def _read_files_abbreviated(self, paths: list[str]) -> str:
        results = {}

        def process_file(path):
            try:
                target_path_real = self.get_real_path(path)
                if target_path_real is None:
                    return path, f'Access denied: Reading file <{path}> outside output directory is not allowed.'

                index_file = os.path.join(self.index_dir, path.strip(os.sep))
                if os.path.exists(index_file):
                    src_mtime = os.path.getmtime(target_path_real)
                    idx_mtime = os.path.getmtime(index_file)
                    if idx_mtime >= src_mtime:
                        with open(index_file, 'r', encoding='utf-8') as f:
                            return path, f.read()

                with open(target_path_real, 'r', encoding='utf-8') as f:
                    content = f.read()

                llm = self._ensure_llm()
                messages = [
                    Message(role='system', content=self.system),
                    Message(
                        role='user',
                        content='The content to be abbreviated:\n\n'
                        + content),
                ]
                response = llm.generate(messages=messages, stream=False)
                os.makedirs(os.path.dirname(index_file), exist_ok=True)
                with open(index_file, 'w', encoding='utf-8') as f:
                    f.write(response.content)
                return path, response.content
            except FileNotFoundError:
                return path, f'Read file <{path}> failed: FileNotFound'
            except Exception as e:
                return path, f'Process file <{path}> failed, error: ' + str(e)

        with ThreadPoolExecutor(max_workers=4) as executor:
            future_to_path = {
                executor.submit(process_file, p): p
                for p in paths
            }
            for future in as_completed(future_to_path):
                path, result = future.result()
                results[path] = result

        return json.dumps(results, indent=2, ensure_ascii=False)

    async def edit_file(self,
                        path: str = None,
                        old_string: str = None,
                        new_string: str = None,
                        replace_all: bool = False):
        """Edit a file by replacing an exact string with new content.

        Args:
            path: The relative file path to edit.
            old_string: The exact string to find and replace.
            new_string: The replacement string.
            replace_all: If True, replace all occurrences. Default replaces only the first.

        Returns:
            Success or error message.
        """
        try:
            if not path:
                return 'Error: `path` is required.'
            if old_string is None:
                return 'Error: `old_string` is required.'
            if new_string is None:
                return 'Error: `new_string` is required.'

            target_path_real = self.get_real_path(path)
            if target_path_real is None:
                return f'<{path}> is out of the valid project path: {self.output_dir}'

            # --- Special case: old_string="" ---
            if old_string == '':
                if not os.path.exists(target_path_real):
                    # Create new file
                    os.makedirs(
                        os.path.dirname(target_path_real), exist_ok=True)
                    with open(target_path_real, 'w', encoding='utf-8') as f:
                        f.write(new_string)
                    return f'Created file <{path}> successfully.'
                with open(target_path_real, 'rb') as f:
                    existing = f.read()
                try:
                    existing_text = existing.decode('utf-8')
                except UnicodeDecodeError:
                    return f'Error: File <{path}> appears to be binary and cannot be edited as text.'
                if existing_text.strip() != '':
                    return (
                        'Error: `old_string` is empty but the file already has content. '
                        'Use `write_file` for a full rewrite, or provide an `old_string` anchor to insert content.'
                    )
                with open(target_path_real, 'w', encoding='utf-8') as f:
                    f.write(new_string)
                return f'Edit file <{path}> successfully (filled empty file).'

            if not os.path.exists(target_path_real):
                return f'Error: File <{path}> does not exist.'

            with open(target_path_real, 'rb') as f:
                raw = f.read()
            try:
                content = raw.decode('utf-8')
            except UnicodeDecodeError:
                return f'Error: File <{path}> appears to be binary and cannot be edited as text.'

            # Normalize line endings for matching
            content = content.replace('\r\n', '\n')
            old_string = old_string.replace('\r\n', '\n')

            # --- Fallback 1: exact match ---
            actual_old = old_string if old_string in content else None

            # --- Fallback 2: quote normalization ---
            if actual_old is None:
                norm_old = self._normalize_quotes(old_string)
                norm_content = self._normalize_quotes(content)
                idx = norm_content.find(norm_old)
                if idx != -1:
                    actual_old = content[idx:idx + len(old_string)]

            if actual_old is None:
                return (
                    f'Error: `old_string` not found in <{path}>. '
                    f'Make sure it matches the file content exactly including whitespace.'
                )

            count = content.count(actual_old)
            if count > 1 and not replace_all:
                return (
                    f'Error: Found {count} occurrences of `old_string` in <{path}>. '
                    f'Add more surrounding context to make it unique, or set replace_all=true.'
                )

            # Apply quote style preservation to new_string
            actual_new = self._preserve_quote_style(old_string, actual_old,
                                                    new_string)

            # --- Fallback 3: smart delete — strip trailing newline when deleting ---
            if actual_new == '' and not actual_old.endswith(
                    '\n') and actual_old + '\n' in content:
                actual_old = actual_old + '\n'

            # Strip trailing whitespace from new_string (skip markdown files)
            is_markdown = path.lower().endswith(('.md', '.mdx'))
            if not is_markdown:
                actual_new = self._strip_trailing_whitespace(actual_new)

            if replace_all:
                updated = content.replace(actual_old, actual_new)
            else:
                updated = content.replace(actual_old, actual_new, 1)

            with open(target_path_real, 'w', encoding='utf-8') as f:
                f.write(updated)

            replaced = count if replace_all else 1
            return f'Edit file <{path}> successfully ({replaced} occurrence(s) replaced).'
        except Exception as e:
            return f'Edit file <{path}> failed, error: ' + str(e)


def _apply_offset_limit(lines: List[str], offset: int,
                        head_limit: int) -> List[str]:
    if offset:
        lines = lines[offset:]
    if head_limit and head_limit > 0:
        lines = lines[:head_limit]
    return lines


def _is_relative(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _is_denied_path(path: Path, root: Path, deny: tuple[str, ...]) -> bool:
    if not deny:
        return False
    try:
        rel = path.relative_to(root).as_posix()
    except ValueError:
        rel = path.as_posix()
    return matches_deny_glob(rel, deny)


def _walk_files_limited(root: Path, deny: tuple[str, ...],
                        max_files: int) -> List[Path]:
    out: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(
            root, topdown=True, followlinks=False):
        dp = Path(dirpath)
        pruned = []
        for d in list(dirnames):
            child = dp / d
            try:
                rel = child.relative_to(root).as_posix()
            except ValueError:
                rel = child.as_posix()
            if matches_deny_glob(rel, deny, for_dir_prune=True):
                continue
            pruned.append(d)
        dirnames[:] = pruned
        for name in filenames:
            fp = dp / name
            if deny:
                try:
                    rel_fp = fp.relative_to(root).as_posix()
                except ValueError:
                    rel_fp = fp.as_posix()
                if matches_deny_glob(rel_fp, deny):
                    continue
            out.append(fp)
            if len(out) >= max_files:
                return out
    return out
