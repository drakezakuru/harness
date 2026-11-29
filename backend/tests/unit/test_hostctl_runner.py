"""run_command: реальные процессы без docker; нет бинарника, таймаут, коды выхода."""

import sys

from swarmdeck.hostctl.runner import run_command


async def test_run_command_captures_output_and_exit_code():
    result = await run_command([sys.executable, "-c", "import sys; print('ok'); sys.stderr.write('e'); sys.exit(3)"])
    assert (result.returncode, result.stdout.strip(), result.stderr) == (3, "ok", "e")


async def test_run_command_success_has_zero_code():
    assert (await run_command([sys.executable, "-c", "pass"])).returncode == 0


async def test_run_command_missing_binary_is_127():
    result = await run_command(["/нет/такого/бинарника"])
    assert result.returncode == 127 and "не найдено" in result.stderr


async def test_run_command_timeout_kills_process():
    result = await run_command([sys.executable, "-c", "import time; time.sleep(30)"], 0.3)
    assert (result.returncode, result.stderr) == (124, "таймаут")


async def test_run_command_decodes_invalid_utf8_with_replacement():
    result = await run_command([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'a\\xffb')"])
    assert result.stdout == "a\ufffdb"
