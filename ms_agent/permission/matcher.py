"""Shared wildcard matching for permission rules.

Rule format: ``server---tool`` or ``server---tool:content_pattern``
Supports ``*`` / ``?`` wildcards via fnmatch, ``|`` to separate alternatives.
"""

from __future__ import annotations

from typing import Any

from ms_agent.utils.pattern_matcher import match_pattern

TOOL_SPLITER = '---'
CONTENT_SEP = ':'


def _extract_content(tool_name: str, tool_args: dict[str, Any]) -> str | None:
    """Extract the primary content string from tool args for content-pattern matching."""
    val = None
    if tool_name.endswith(f'{TOOL_SPLITER}shell_executor'):
        val = tool_args.get('command')
    elif tool_name.endswith(f'{TOOL_SPLITER}write_file'):
        val = tool_args.get('path')
    elif tool_name.endswith(f'{TOOL_SPLITER}select_materials'):
        val = tool_args.get('source')
    elif tool_name.endswith(f'{TOOL_SPLITER}semantic_find'):
        val = tool_args.get('path', '.')
    elif tool_name.endswith(f'{TOOL_SPLITER}read_file'):
        val = tool_args.get('path')
    elif tool_name.endswith(f'{TOOL_SPLITER}edit_file'):
        val = tool_args.get('path')
    elif tool_name.endswith(f'{TOOL_SPLITER}grep'):
        val = tool_args.get('pattern')
    elif tool_name.endswith(f'{TOOL_SPLITER}glob'):
        val = tool_args.get('pattern')
    else:
        for key in ('path', 'command', 'query', 'url', 'pattern'):
            if key in tool_args:
                val = tool_args[key]
                break
    return str(val) if val is not None else None


def _with_bare_command_variants(content_pattern: str) -> str:
    """Add an argument-less variant for every ``<cmd> *`` alternative.

    ``curl *`` means "the curl command with any arguments" — and running it with
    NONE is a case of that. fnmatch disagrees: it wants the space and at least
    one character after it, so bare ``curl`` slipped past a rule written to gate
    exactly that, and a remembered ``whoami *`` failed to match the very
    ``whoami`` it was generated from.

    Only the space-star idiom of shell commands is extended. Path patterns end
    in ``/*`` (``~/.ssh/*``) or ``=*`` (``dd if=*``) and are left alone — there
    the trailing component is meaningful, not an optional argument list.
    """
    alts = [a.strip() for a in content_pattern.split('|')]
    out = list(alts)
    for alt in alts:
        if alt.endswith(' *'):
            out.append(alt[:-2].rstrip())
    return '|'.join(p for p in out if p)


class PermissionMatcher:
    """Wildcard matcher for permission rules, shared by both SafetyGuard and PermissionEnforcer."""

    def match(self, pattern: str, tool_call: str) -> bool:
        """Match a tool call string against a pattern using fnmatch.

        Supports ``|`` separated alternatives: ``read_file|write_file``.
        """
        return match_pattern(pattern, tool_call)

    def match_with_content(
        self,
        pattern: str,
        tool_name: str,
        tool_args: dict[str, Any],
    ) -> bool:
        """Match with optional content pattern after ``:``.

        Examples::

            "file_system---read_file"               → matches tool name only
            "code_executor---shell_executor:pip *"   → matches tool name + command content
            "file_system---*"                        → wildcard on tool name
        """
        if CONTENT_SEP in pattern:
            tool_pattern, content_pattern = pattern.split(CONTENT_SEP, 1)
        else:
            tool_pattern = pattern
            content_pattern = None

        if not self.match(tool_pattern, tool_name):
            return False

        if content_pattern is None:
            return True

        content = _extract_content(tool_name, tool_args)
        if content is None:
            return False

        return self.match(_with_bare_command_variants(content_pattern), content)
