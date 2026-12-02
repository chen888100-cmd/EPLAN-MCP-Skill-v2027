"""EPLANConnectionManager: the Remote Client connection, composed from the
connection package's mixins."""

import re
import threading
import time

from connection.action_scaffold import ScaffoldMixin
from connection.clr_bootstrap import ClrBootstrapMixin
from connection.dialogs import DialogMixin
from connection.logs import LogMixin, logger
from connection.processes import (
    _STATE_WORDS,
    _blocking_dialogs,
    eplan_listening_ports,
    eplan_state,
    PID_SETTLE_S,
    pid_alive,
)
from connection.runner import (
    RunnerMixin,
    _SingleThreadClrWorker,
    action_timeout_s,
    call_with_timeout,
    DIALOG_CHECK_S,
    queue_wait_s,
    _dialog_failfast,
)
from connection.shaping import ShapingMixin


class EPLANConnectionManager(ClrBootstrapMixin, RunnerMixin, DialogMixin,
                             ScaffoldMixin, ShapingMixin, LogMixin):
    """Manages the connection to EPLAN via Remote Client API."""

    DEFAULT_PORT = "49152"
    DEFAULT_HOST = "localhost"
    TIMEOUT_SECONDS = 10
    HEARTBEAT_TTL_S = 5.0

    # Hosts treated as "this workstation". EPLAN remoting has no authentication,
    # so connecting anywhere else is a trust decision, not a configuration
    # detail: whoever runs that EPLAN sees every project this session touches
    # and every action it runs. Kept as a set so get_status() and the action
    # trace can both label the target.
    LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", ""})

    def __init__(self, target_version: str = None):
        # target_version: EPLAN major version like "2026".
        # None = auto-detect (newest installed version).
        self.target_version = str(target_version) if target_version else None
        self.client = None
        self.connected = False
        self.pid = None         # EPLAN.exe behind the connection, when local
        # The connected EPLAN's own version, as server enumeration reported it
        # (e.g. "2027.0.3"), else the local listener's EPLAN.exe file version.
        # None when neither is known; target_version (the loaded DLLs) is the
        # fallback then.
        self.server_version = None
        self._inflight = None   # action string of a call still stuck in EPLAN
        self._inflight_since = 0.0
        self._not_responding_s = 0.0   # seen Not Responding during the last call
        self._recorded = set()  # (hwnd, title) of dialogs already in dialogs.jsonl
        # Tools run on worker threads, so two calls can overlap; this keeps the
        # in-flight check-and-set atomic and sends EPLAN one call at a time.
        self._exec_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._clr_worker = _SingleThreadClrWorker()
        self._last_ok_mono = 0.0
        self._pid_ok_mono = 0.0
        self._was_connected = False
        self._explicit_disconnect = False
        self._last_host = None
        self._last_port = None
        self.host = self.DEFAULT_HOST
        self.port = self.DEFAULT_PORT
        self.last_error = ""
        # Lazy: DLLs load on first use so tools like eplan_versions can run
        # without committing this process to one version's .NET runtime.
        self._clr_initialized = False

    def _dispose_client(self, client) -> None:
        """Best-effort disposal of an EplanRemoteClient on the CLR worker thread."""
        if client is None:
            return
        for method_name in ("Disconnect", "Dispose"):
            fn = getattr(client, method_name, None)
            if fn is not None:
                try:
                    self._clr_call(fn, 10)
                except Exception:
                    pass

    def get_active_servers(self) -> list:
        """Get active EPLAN servers on the local machine."""
        with self._state_lock:
            if not self._clr_initialized:
                self._clr_initialized = self._setup_api()
            if not self._clr_initialized:
                return []

            temp = None
            try:
                from Eplan.EplApi.RemoteClient import EplanRemoteClient, EplanServerData
                from System.Collections.Generic import List as NetList

                temp = self._clr_call(EplanRemoteClient, 10)[0]
                # pythonnet returns an out parameter as the call's result and leaves
                # the list passed in empty (measured on EPLAN 2027).
                returned, timed_out, err = self._clr_call(
                    temp.GetActiveEplanServersOnLocalMachine, 10, NetList[EplanServerData]())
                if err is not None:
                    raise err
                if timed_out:
                    raise TimeoutError("server enumeration did not answer within 10s")

                servers = returned[-1] if isinstance(returned, tuple) else returned
                result = []
                for s in servers or []:
                    result.append({
                        "version": str(s.EplanVersion),
                        "variant": str(s.EplanVariant),
                        "port": str(s.ServerPort)
                    })
                    logger.info(f"Found: EPLAN {s.EplanVersion} on port {s.ServerPort}")

                return result

            except Exception as e:
                self.last_error = f"Error getting servers: {e}"
                logger.error(self.last_error)
                return []
            finally:
                if temp is not None:
                    try:
                        self._clr_call(temp.Dispose, 10)
                    except Exception:
                        pass

    def _quick_reuse_alive(self) -> bool:
        """Verify an existing connection is still usable (never tear down an actively working channel)."""
        if not self.connected or self.client is None:
            return False
        pid_ok = (not self.pid or self.host not in self.LOCAL_HOSTS or self._pid_alive_fast() is not False)
        if not pid_ok:
            return False
        if (time.monotonic() - self._last_ok_mono) < self.HEARTBEAT_TTL_S:
            return True
        if self._inflight and (time.monotonic() - self._inflight_since) < action_timeout_s():
            return True
        if not self._exec_lock.acquire(timeout=DIALOG_CHECK_S):
            return bool(self.connected and self.client is not None)
        client = self.client
        try:
            if not self.connected or client is None:
                return False
            if self._inflight:
                return True
            alive, timed_out, err = self._clr_call(client.Ping, 5.0)
            if not timed_out and err is None and alive:
                self._last_ok_mono = time.monotonic()
                return True
            return False
        finally:
            self._exec_lock.release()

    def connect(self, host: str = None, port: str = None) -> dict:
        """Connect to an EPLAN instance (reuses an existing healthy channel)."""
        with self._state_lock:
            if not self._clr_initialized:
                self._clr_initialized = self._setup_api()
            if not self._clr_initialized:
                return {"success": False, "message": self.last_error}

            req_host = host or self.DEFAULT_HOST
            req_port = str(port) if port else None

            if (
                self.connected
                and self.client is not None
                and self.host == req_host
                and (req_port is None or str(self.port) == req_port)
                and self._quick_reuse_alive()
            ):
                return {
                    "success": True,
                    "reused": True,
                    "message": f"Connected to EPLAN at {self.host}:{self.port} (reused)",
                    "host": self.host,
                    "port": self.port,
                }

            host = req_host

            try:
                from Eplan.EplApi.RemoteClient import EplanRemoteClient
                import System

                server_version = None
                if req_port:
                    candidates = [req_port]
                else:
                    servers = self.get_active_servers()
                    if servers:
                        candidates = [servers[-1]["port"]]
                        server_version = servers[-1].get("version")
                        logger.info(f"Auto-detected port: {candidates[0]}")
                    else:
                        candidates = (eplan_listening_ports() if host in ("localhost", "127.0.0.1")
                                      else []) or [self.DEFAULT_PORT]
                        logger.info(f"Server enumeration empty; trying ports: {candidates}")

                timeout = System.TimeSpan.FromSeconds(self.TIMEOUT_SECONDS)
                last_exc = None
                for candidate in candidates:
                    client = None
                    keep = False
                    try:
                        logger.info(f"Connecting to {host}:{candidate}...")
                        client = self._clr_call(EplanRemoteClient, 10)[0]

                        def _connect_and_ping(cl=client, h=host, c=candidate, t=timeout):
                            cl.Connect(h, c, t)
                            return cl.Ping()

                        alive, timed_out, err = self._clr_call(_connect_and_ping, self.TIMEOUT_SECONDS + 5)
                        if err is not None:
                            raise err
                        if timed_out:
                            raise TimeoutError(f"Connect/Ping on port {candidate} did not answer "
                                               f"within {self.TIMEOUT_SECONDS}s")
                        if alive:
                            old_client = None
                            acquired = self._exec_lock.acquire(timeout=5.0)
                            try:
                                old_client = self.client
                                self.client = client
                                self.host = host
                                self.port = candidate
                                self.connected = True
                                self._inflight = None
                                self.pid = None
                                self.server_version = server_version
                                self._last_ok_mono = time.monotonic()
                                self._was_connected = True
                                self._explicit_disconnect = False
                                self._last_host = host
                                self._last_port = candidate
                                if host in self.LOCAL_HOSTS:
                                    try:
                                        from process_control import _listener_pid, eplan_version
                                        self.pid = _listener_pid(candidate)
                                        if self.pid:
                                            self._pid_ok_mono = self._last_ok_mono
                                        if not self.server_version:
                                            self.server_version = eplan_version(self.pid)
                                    except Exception:
                                        pass
                            finally:
                                if acquired:
                                    self._exec_lock.release()
                            if old_client is not None:
                                self._dispose_client(old_client)
                            keep = True
                            logger.info(f"Connected to EPLAN at {host}:{candidate}")
                            return {
                                "success": True,
                                "message": f"Connected to EPLAN at {host}:{candidate}",
                                "host": host,
                                "port": candidate
                            }
                    except Exception as exc:
                        last_exc = exc
                    finally:
                        if client is not None and not keep:
                            self._dispose_client(client)
                if last_exc is not None:
                    raise last_exc
                return {"success": False, "message": "Connected but ping failed"}

            except Exception as e:
                self.last_error = f"Connection failed: {e}"
                logger.error(self.last_error)
                self.connected = False
                return {"success": False, "message": self.last_error}

    def ensure_connected(self, auto_reconnect: bool = True) -> bool:
        """Ensure an active EplanRemoteClient exists, auto-reconnecting if a
        previously established session was dropped unexpectedly."""
        if self.connected and self.client is not None:
            if (time.monotonic() - self._last_ok_mono) < self.HEARTBEAT_TTL_S:
                if not self.pid or self.host not in self.LOCAL_HOSTS or self._pid_alive_fast() is not False:
                    return True
            elif not self.pid or self.host not in self.LOCAL_HOSTS or self._pid_alive_fast() is not False:
                return True

        if not auto_reconnect or not self._was_connected or self._explicit_disconnect:
            return False

        with self._state_lock:
            if self.connected and self.client is not None:
                if not self.pid or self.host not in self.LOCAL_HOSTS or self._pid_alive_fast() is not False:
                    return True
            target_host = self._last_host or self.DEFAULT_HOST
            if target_host in self.LOCAL_HOSTS and not eplan_listening_ports():
                return False
            res = self.connect(
                host=target_host,
                port=None if target_host in self.LOCAL_HOSTS else self._last_port,
            )
            if not res.get("success") and target_host in self.LOCAL_HOSTS and self._last_port:
                res = self.connect(host=target_host, port=self._last_port)
            return bool(res.get("success"))

    def ping(self, timeout_seconds: float = 15.0) -> dict:
        """
        Check if EPLAN is responding.

        Serialized behind normal active calls up to min(timeout_seconds, queue_wait_s())
        so concurrent bursts succeed instead of false-positive EplanBusy, while still
        bounding against wedged calls / modal dialogs.
        """
        if not self.connected or not self.client:
            if not self.ensure_connected(auto_reconnect=True):
                return {"alive": False, "message": "Not connected"}

        wait_deadline = time.monotonic() + min(timeout_seconds, queue_wait_s())
        acquired = False
        while True:
            rem = wait_deadline - time.monotonic()
            if self._exec_lock.acquire(timeout=max(0.0, min(DIALOG_CHECK_S, rem))):
                acquired = True
                break
            pids = self._watch_pids() if self.pid else None
            if (pids and _dialog_failfast() and [d for d in _blocking_dialogs(pids) if d.get("modal")]) or time.monotonic() >= wait_deadline:
                busy = self._busy_failure("Ping")
                busy.pop("action", None)
                return dict(busy, alive=False)

        try:
            if not self.connected or not self.client:
                return {"alive": False, "message": "Not connected"}
            if self._inflight:
                busy = self._busy_failure("Ping")
                busy.pop("action", None)
                return dict(busy, alive=False)

            client = self.client

            def _ping():
                try:
                    return client.Ping()
                finally:
                    if self.client is client and self._inflight == "Ping":
                        self._inflight = None

            alive, timed_out, error = self._clr_call(_ping, timeout_seconds)
        finally:
            self._exec_lock.release()

        if timed_out:
            if not self._inflight:
                self._inflight, self._inflight_since = "Ping", time.monotonic()
            result = {"alive": False, "timed_out": True,
                      "message": f"EPLAN did not answer Ping within {timeout_seconds}s - "
                                 "it is running but not servicing remoting calls "
                                 "(a modal dialog or a long operation will do this)"}
            pids = self._watch_pids()
            dialogs = _blocking_dialogs(pids) if pids else []
            result["process_alive"] = pid_alive(self.pid) if self.pid else None
            result["eplan_state"] = eplan_state(pids)
            if not dialogs:
                result["message"] += _STATE_WORDS.get(result["eplan_state"], "")
            if result["process_alive"] is False:
                result["next_step"] = "EPLAN is no longer running: call eplan_app_launch."
            elif dialogs:
                result["dialogs"] = dialogs
                result["next_step"] = self._dialog_next_step(dialogs[0])
            elif self._inflight:
                result["next_step"] = self._stuck_next_step()
            else:
                result["next_step"] = ("Wait a few seconds and call eplan_ping again; if it "
                                       "stays silent, check eplan_list_dialogs.")
            if self._inflight:
                result["in_flight_action"] = self._inflight
            return result
        if error is not None:
            self.connected = False
            if self._was_connected and not self._explicit_disconnect and self.ensure_connected(auto_reconnect=True):
                return {"alive": True, "reconnected": True, "message": "EPLAN responding (reconnected)"}
            return {"alive": False, "message": f"Ping failed: {error}"}
        if not alive and self.pid and self.host in self.LOCAL_HOSTS and pid_alive(self.pid, PID_SETTLE_S) is False:
            self.connected = False
            if self._was_connected and not self._explicit_disconnect and self.ensure_connected(auto_reconnect=True):
                return {"alive": True, "reconnected": True, "message": "EPLAN responding (reconnected)"}
            return {"alive": False, "process_alive": False,
                    "message": f"EPLAN (pid {self.pid}) is no longer running",
                    "next_step": "EPLAN is no longer running: call eplan_app_launch."}
        if alive:
            self._last_ok_mono = time.monotonic()
        return {
            "alive": bool(alive),
            "message": "EPLAN responding" if alive else "No response"
        }

    def eplan_major(self):
        """Major version of the EPLAN this server talks to (2027, 2026, 2 for
        2.9), or None when it cannot be told. The connected EPLAN's own
        version when known, else the loaded DLLs' version."""
        for raw in (self.server_version, self.target_version):
            m = re.match(r"\s*(\d+)", str(raw or ""))
            if m:
                return int(m.group(1))
        return None

    def disconnect(self) -> dict:
        """Disconnect from EPLAN."""
        with self._state_lock:
            self._explicit_disconnect = True
            self._was_connected = False
            self._last_ok_mono = 0.0
            self._pid_ok_mono = 0.0
            acquired = self._exec_lock.acquire(timeout=5.0)
            client = self.client
            self.client = None
            self.connected = False
            self.pid = None
            self.server_version = None
            self._inflight = None
            if acquired:
                self._exec_lock.release()
            try:
                if client is not None:
                    for name in ("Disconnect", "Dispose"):
                        _, timed_out, err = self._clr_call(getattr(client, name), 10)
                        if err is not None:
                            raise err
                        if timed_out:
                            raise TimeoutError(f"EPLAN did not answer {name} within 10s")
                logger.info("Disconnected")
                return {"success": True, "message": "Disconnected"}
            except Exception as e:
                return {"success": False,
                        "message": f"Disconnect failed: {e}. The client was dropped anyway; "
                                   "call eplan_connect to reconnect."}

    def get_status(self) -> dict:
        """
        Get current connection status.

        "host" is reported because EPLAN remoting is UNAUTHENTICATED and this
        manager is a process-wide singleton: once something retargets it at
        another machine, every later action runs there. Without the host in the
        status (and in the action trace) neither the user nor a post-incident
        reviewer could tell a session had left the workstation.
        """
        return {
            "connected": self.connected,
            "api_loaded": self._clr_initialized,
            "target_version": self.target_version,
            "server_version": self.server_version if self.connected else None,
            "host": self.host if self.connected else None,
            "is_local": (self.host in self.LOCAL_HOSTS) if self.connected else None,
            "port": self.port if self.connected else None,
            "last_error": self.last_error
        }
