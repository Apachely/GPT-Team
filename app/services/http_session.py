"""Keep curl's idle DNS-resolver teardown off the application's event loop.

The adapter targets curl-cffi 0.16.x. Requests, TLS and active-transfer shutdown
remain library-owned; only an owned, idle multi handle is detached here.
"""
import asyncio
from contextlib import suppress

from curl_cffi import CurlMOpt
from curl_cffi.aio import ffi, lib
from curl_cffi.requests import AsyncSession


def _cleanup_multi(handle):
    return lib.curl_multi_cleanup(handle)


class ResponsiveAsyncSession(AsyncSession):
    _idle_close_task = None

    async def close(self):
        if self._idle_close_task is not None:
            return await asyncio.shield(self._idle_close_task)
        acurl = self._acurl
        if not self._owns_acurl or acurl is None or acurl._curl2future or not acurl._curlm:
            return await super().close()
        # No transfer is running. Reject new requests before yielding so this
        # handle cannot be reused while its native cleanup runs in a worker.
        self._closed = True
        self._idle_close_task = asyncio.create_task(self._close_idle(acurl))
        self._idle_close_task.add_done_callback(
            lambda task: None if task.cancelled() else task.exception())
        return await asyncio.shield(self._idle_close_task)

    async def _close_idle(self, acurl):
        acurl._timeout_checker.cancel()
        with suppress(asyncio.CancelledError):
            await acurl._timeout_checker
        # All loop callbacks must be removed on their owning thread. Native
        # cleanup must not call these callbacks from its worker thread.
        acurl._check_error(acurl.setopt(CurlMOpt.SOCKETFUNCTION, ffi.NULL))
        acurl._check_error(acurl.setopt(CurlMOpt.TIMERFUNCTION, ffi.NULL))
        for descriptor in tuple(acurl._sockfds):
            acurl.loop.remove_reader(descriptor)
            acurl.loop.remove_writer(descriptor)
        acurl._sockfds.clear()
        if acurl._timer:
            acurl._timer.cancel()
            acurl._timer = None
        handle, acurl._curlm = acurl._curlm, None
        self._owns_acurl = False
        curls = []
        while not self.pool.empty():
            curl = self.pool.get_nowait()
            if curl is not None:
                curls.append(curl)

        def cleanup():
            try:
                return _cleanup_multi(handle)
            finally:
                for curl in curls:
                    curl.close()

        try:
            result = await asyncio.to_thread(cleanup)
            acurl._check_error(result)
        finally:
            # Both native handle kinds stay on the same worker even when
            # application shutdown cancels the coroutine awaiting cleanup.
            await super().close()
