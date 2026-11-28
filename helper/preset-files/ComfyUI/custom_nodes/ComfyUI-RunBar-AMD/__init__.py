"""Frontend-only run timer, memory readout and memory buttons in ComfyUI's Run bar,
plus a Windows ProactorEventLoop accept guard against transient WinError 64 socket resets."""
import sys


def _install_win_proactor_accept_guard() -> None:
    if sys.platform != "win32":
        return
    try:
        import _overlapped
        import socket
        import struct
        import asyncio.windows_events as we
    except Exception:
        return

    proactor_cls = getattr(we, "IocpProactor", None)
    if proactor_cls is None or getattr(proactor_cls, "_winerror64_accept_guarded", False):
        return

    transient_winerrors = {64, 995, 1236, 10053, 10054}

    def _resilient_accept(self, listener):
        self._register_with_iocp(listener)
        outer = self._loop.create_future()
        state = {"inner": None, "conn": None}

        def _post_accept():
            if outer.done() or self._loop.is_closed() or listener.fileno() == -1:
                if not outer.done():
                    outer.cancel()
                return
            conn = self._get_accept_socket(listener.family)
            state["conn"] = conn
            try:
                ov = _overlapped.Overlapped(we.NULL)
                ov.AcceptEx(listener.fileno(), conn.fileno())
            except OSError as exc:
                conn.close()
                if listener.fileno() != -1 and not self._loop.is_closed() and (
                    isinstance(exc, (ConnectionResetError, ConnectionAbortedError))
                    or getattr(exc, "winerror", None) in transient_winerrors
                ):
                    self._loop.call_soon(_post_accept)
                    return
                if not outer.done():
                    outer.set_exception(exc)
                return

            def finish_accept(trans, key, ov_inner):
                ov_inner.getresult()
                buf = struct.pack("@P", listener.fileno())
                conn.setsockopt(socket.SOL_SOCKET, _overlapped.SO_UPDATE_ACCEPT_CONTEXT, buf)
                conn.settimeout(listener.gettimeout())
                return conn, conn.getpeername()

            inner = self._register(ov, listener, finish_accept)
            state["inner"] = inner
            inner.add_done_callback(_on_inner_done)

        def _on_inner_done(inner):
            conn = state["conn"]
            if inner.cancelled():
                if conn is not None:
                    conn.close()
                if not outer.done():
                    outer.cancel()
                return
            exc = inner.exception()
            if exc is not None:
                if conn is not None:
                    conn.close()
                if (
                    not outer.done()
                    and not self._loop.is_closed()
                    and listener.fileno() != -1
                    and (
                        isinstance(exc, (ConnectionResetError, ConnectionAbortedError))
                        or getattr(exc, "winerror", None) in transient_winerrors
                    )
                ):
                    _post_accept()
                    return
                if not outer.done():
                    outer.set_exception(exc)
                return
            res = inner.result()
            if outer.done():
                conn.close()
            else:
                outer.set_result(res)

        def _on_outer_done(fut):
            if fut.cancelled():
                inner = state["inner"]
                if inner is not None and not inner.done():
                    inner.cancel()
                elif state["conn"] is not None:
                    state["conn"].close()

        outer.add_done_callback(_on_outer_done)
        _post_accept()
        return outer

    proactor_cls._orig_accept = proactor_cls.accept
    proactor_cls.accept = _resilient_accept
    proactor_cls._winerror64_accept_guarded = True


_install_win_proactor_accept_guard()

WEB_DIRECTORY = "./web"
NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

__all__ = ["WEB_DIRECTORY", "NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS"]
