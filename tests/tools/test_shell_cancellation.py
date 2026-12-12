"""Real processes must stop writing after Stop, timeout or tool cleanup."""
import asyncio
import json
import os
import shlex
import subprocess
import sys

import pytest
from omegaconf import OmegaConf

from ms_agent.tools.code.local_code_executor import LocalCodeExecutionTool
from ms_agent.utils.task_manager import TaskManager


def _command(args):
    return subprocess.list2cmdline(args) if os.name == 'nt' else shlex.join(
        args)


@pytest.mark.parametrize('action', ['cancel', 'timeout', 'kill', 'cleanup'])
def test_stops_shell_and_grandchild(tmp_path, action):
    marker = tmp_path / '中文 marker.txt'
    script = tmp_path / 'child.py'
    script.write_text(
        "from pathlib import Path\nimport time\n"
        f"p = Path({str(marker)!r})\n"
        "p.write_text('STARTED')\ntime.sleep(1.5)\n"
        "p.write_text('FINISHED')\n",
        encoding='utf-8')
    # Add a parent process between the shell and the writing grandchild.
    code = f'import subprocess; subprocess.run({[sys.executable, str(script)]!r})'
    command = _command([sys.executable, '-c', code])

    async def run():
        tool = LocalCodeExecutionTool(
            OmegaConf.create({
                'output_dir': str(tmp_path),
                'tools': {
                    'code_executor': {
                        'include': ['shell_executor']
                    }
                },
            }))
        manager = TaskManager()
        tool.set_task_manager(manager)
        background = action in ('kill', 'cleanup')
        task = asyncio.create_task(
            tool.shell_executor(
                command,
                timeout=0.8 if action == 'timeout' else 10,
                run_in_background=background))
        try:
            for _ in range(200):
                if marker.exists():
                    break
                if task.done() and not background:
                    pytest.fail(f'Shell exited early: {task.result()}')
                await asyncio.sleep(0.02)
            assert marker.exists(), 'Grandchild did not start'
            if action == 'cancel':
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif action == 'timeout':
                assert 'timed out' in json.loads(await task)['error']
            elif action == 'kill':
                launched = json.loads(await task)
                manager.kill(launched['task_id'])
                await asyncio.gather(
                    *tool._watcher_tasks, return_exceptions=True)
                assert manager.get_task(launched['task_id']).status == 'killed'
            else:
                await task
                await tool.cleanup()
                assert not tool._watcher_tasks
            await asyncio.sleep(1.7)
            assert marker.read_text() == 'STARTED'
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await tool.cleanup()

    asyncio.run(run())


def test_success_and_failure_preserve_output_and_exit_code(tmp_path):

    async def run():
        tool = LocalCodeExecutionTool(
            OmegaConf.create({
                'output_dir': str(tmp_path),
                'tools': {
                    'code_executor': {
                        'include': ['shell_executor']
                    }
                },
            }))
        try:
            for code in (0, 7):
                command = _command([
                    sys.executable, '-c',
                    f'import sys; print("hello"); print("err", file=sys.stderr); sys.exit({code})'
                ])
                result = json.loads(await tool.shell_executor(command))
                assert result['return_code'] == code
                assert result['success'] == (code == 0)
                assert result['output'].strip() == 'hello'
                assert result['error'].strip() == 'err'
        finally:
            await tool.cleanup()

    asyncio.run(run())


def test_success_cleans_up_descendants_after_shell_exits(tmp_path):
    """Closing a completed shell still owns children that outlive its leader."""
    marker = tmp_path / 'orphan.txt'
    child = tmp_path / 'child.py'
    child.write_text(
        'import time\nfrom pathlib import Path\n'
        f'p = Path({str(marker)!r})\n'
        "p.write_text('STARTED')\ntime.sleep(1.5)\n"
        "p.write_text('FINISHED')\n", encoding='utf-8')
    parent = tmp_path / 'parent.py'
    parent.write_text(
        'import subprocess, sys, time\nfrom pathlib import Path\n'
        f'p = Path({str(marker)!r})\n'
        f'subprocess.Popen([sys.executable, {str(child)!r}], '
        'stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
        'deadline = time.monotonic() + 5\n'
        'while not p.exists():\n'
        '    assert time.monotonic() < deadline\n'
        '    time.sleep(.01)\n', encoding='utf-8')

    async def run():
        tool = LocalCodeExecutionTool(OmegaConf.create({
            'output_dir': str(tmp_path),
            'tools': {'code_executor': {'include': ['shell_executor']}},
        }))
        try:
            result = json.loads(await tool.shell_executor(
                _command([sys.executable, str(parent)]), timeout=10))
            assert result['success'], result
            await asyncio.sleep(1.7)
            assert marker.read_text() == 'STARTED'
        finally:
            await tool.cleanup()
    asyncio.run(run())
