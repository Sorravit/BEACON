"""Kill a process together with every descendant (and their process groups)."""

import asyncio
import os
import signal


async def _ps_table() -> dict[int, tuple[int, int, str]]:
    """Return {pid: (ppid, pgid, stat)} for every process on the system."""
    proc = await asyncio.create_subprocess_exec(
        "ps", "-A", "-o", "pid=,ppid=,pgid=,stat=",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await proc.communicate()
    table = {}
    for line in out.decode(errors="replace").splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            table[int(parts[0])] = (int(parts[1]), int(parts[2]), parts[3])
        except ValueError:
            continue
    return table


def _signal_all(pids: set[int], pgids: set[int], sig: int):
    for pgid in pgids:
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    for pid in pids:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass


async def kill_process_tree(pid: int, grace_seconds: float = 3.0) -> bool:
    """SIGTERM `pid` and all its descendants, SIGKILL whatever survives the grace period.

    Returns True if anything was signalled.
    """
    table = await _ps_table()
    if pid not in table:
        return False

    # Snapshot the tree BEFORE signalling — once a parent dies, its children are
    # reparented to launchd/init and can no longer be found via ppid.
    children: dict[int, list[int]] = {}
    for p, (ppid, _, _) in table.items():
        children.setdefault(ppid, []).append(p)
    tree, stack = set(), [pid]
    while stack:
        p = stack.pop()
        if p in tree:
            continue
        tree.add(p)
        stack.extend(children.get(p, []))

    # Only signal process groups led by a member of the tree, and never our own.
    own_pgid = os.getpgid(0)
    pgids = {table[p][1] for p in tree if table[p][1] in tree and table[p][1] != own_pgid}

    _signal_all(tree, pgids, signal.SIGTERM)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + grace_seconds
    while loop.time() < deadline:
        await asyncio.sleep(0.2)
        table = await _ps_table()
        alive = {p for p in tree if p in table and "Z" not in table[p][2]}
        alive |= {p for p, (_, pgid, stat) in table.items() if pgid in pgids and "Z" not in stat}
        if not alive:
            return True

    _signal_all(tree, pgids, signal.SIGKILL)
    return True
