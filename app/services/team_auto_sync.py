"""Join the same bounded seat-sync worker used by the one-minute timer."""
import asyncio
import json
import sys

_task = None


async def latest_status():
    """Read the timer worker's result without starting an upstream sync."""
    from app.services.team_live_sync import database_path

    def read():
        path = database_path().parent / ".team-seat-sync-result.json"
        try:
            value = json.loads(path.read_text())
            if not isinstance(value, dict):
                raise ValueError("Invalid sync status")
            rows = value.get("results") or []
            return {"checked_at": value.get("checked_at"), "total": value.get("total", 0),
                    "failed": sum(row.get("status") != "synced" for row in rows if isinstance(row, dict)),
                    "available": bool(value.get("checked_at"))}
        except (OSError, ValueError, TypeError):
            return {"checked_at": None, "total": 0, "failed": 0, "available": False}

    return await asyncio.to_thread(read)


async def _run_worker():
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-u', '-m', 'app.services.team_live_sync', '--ensure',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=125)
        if process.returncode:
            raise RuntimeError('SYNC_WORKER_FAILED')
        return json.loads(stdout.decode().strip().splitlines()[-1])
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise


async def synchronize():
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_run_worker())
    # Closing a browser tab must not cancel the shared synchronization pass.
    return await asyncio.shield(_task)
