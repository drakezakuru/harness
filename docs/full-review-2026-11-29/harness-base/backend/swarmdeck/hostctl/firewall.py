"""Правила INPUT для трафика из сети агентов к самому хосту: разрешён только порт relay, остальное — DROP.

Docker сам закрывает пересылку наружу у внутренней сети, но порты хоста на адресе моста (sshd и др.) остаются доступны.
Любая ошибка настройки — исключение: hostctl закрывает запуск, а не считает хост готовым."""

from __future__ import annotations

from swarmdeck.hostctl.policy import BRIDGE, CHAIN, RELAY_PORT
from swarmdeck.hostctl.runner import Runner

TOOLS = ("iptables", "ip6tables")
JUMP = f"-A INPUT -i {BRIDGE} -j {CHAIN}"


class FirewallError(RuntimeError):
    pass


def expected_rules(tool: str) -> list[str]:
    rules = [f"-N {CHAIN}"]
    if tool == "iptables":
        rules.append(f"-A {CHAIN} -p tcp -m tcp --dport {RELAY_PORT} -j ACCEPT")
    rules.append(f"-A {CHAIN} -j DROP")
    return rules


async def current_rules(run: Runner, tool: str) -> list[str] | None:
    result = await run([tool, "-S", CHAIN], 10)
    if result.returncode != 0:
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


async def _must(run: Runner, argv: list[str]) -> None:
    result = await run(argv, 10)
    if result.returncode != 0:
        raise FirewallError(f"{' '.join(argv[:3])}: код {result.returncode}")


async def _input_first_rule(run: Runner, tool: str) -> str | None:
    result = await run([tool, "-S", "INPUT"], 10)
    if result.returncode != 0:
        raise FirewallError(f"{tool} -S INPUT: код {result.returncode}")
    return next((line.strip() for line in result.stdout.splitlines() if line.startswith("-A INPUT")), None)


async def ensure_rules(run: Runner) -> list[str]:
    """Идемпотентно приводит цепочку к ожидаемому виду и ставит переход в неё ПЕРВЫМ правилом INPUT (ACCEPT выше перехода
    свёл бы запрет на нет). Возвращает фактические правила; на любом сбое или расхождении — `FirewallError`."""
    actual: list[str] = []
    for tool in TOOLS:
        want = expected_rules(tool)
        have = await current_rules(run, tool)
        if have is None:
            await _must(run, [tool, "-N", CHAIN])
            have = []
        if have != want:
            await _must(run, [tool, "-F", CHAIN])
            for rule in want[1:]:
                await _must(run, [tool, *rule.split()])
        if await _input_first_rule(run, tool) != JUMP:
            for _ in range(5):  # убрать прежние переходы (в любой позиции) и вставить один первым
                if (await run([tool, "-C", "INPUT", "-i", BRIDGE, "-j", CHAIN], 10)).returncode != 0:
                    break
                await _must(run, [tool, "-D", "INPUT", "-i", BRIDGE, "-j", CHAIN])
            await _must(run, [tool, "-I", "INPUT", "1", "-i", BRIDGE, "-j", CHAIN])
        if await _input_first_rule(run, tool) != JUMP:
            raise FirewallError(f"{tool}: переход в {CHAIN} не первый в INPUT")
        final = await current_rules(run, tool)
        if final != want:
            raise FirewallError(f"{tool}: цепочка {CHAIN} не совпала с ожидаемой")
        actual += [f"{tool} {line}" for line in final]
        actual.append(f"{tool} {JUMP}")
    return actual
