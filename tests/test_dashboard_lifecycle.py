"""Web restart reuses the running process and drains idle browser sockets."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import socket
import threading
import time
import unittest
from ctypes import wintypes
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import requests

import adaptive_crypto.cli as cli
from adaptive_crypto.core import Rules
from tests.test_deribit_runtime import Binance, Model, Spot


WORKER_NAMES = {"market-scan", "market-brief", "telegram", "ai", "holding-alerts"}

CREDENTIAL_ENV_KEYS = (
    "AI_PROVIDER", "OPENAI_API_KEY", "OPENAI_MODEL",
    "GEMINI_API_KEY", "GEMINI_MODEL", "DEEPSEEK_API_KEY", "DEEPSEEK_MODEL",
    "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
    "DERIBIT_CLIENT_ID", "DERIBIT_CLIENT_SECRET", "PYPTA_CREDENTIAL_KEY",
)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def alive_workers():
    return {t.name for t in threading.enumerate() if t.name in WORKER_NAMES and t.is_alive()}


class CloseTrackingSpot(Spot):
    def __init__(self):
        super().__init__()
        self.closed = 0
        self.workers_alive_when_closed = None

    def close(self):
        self.closed += 1
        self.workers_alive_when_closed = alive_workers()


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def child_pids(pid):
    """Return the immediate child process ids of ``pid`` on Windows, else None."""
    if os.name != "nt":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ProcessEntry)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_ProcessEntry)]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if snapshot is None or snapshot == ctypes.c_void_p(-1).value:
        return None
    entry = _ProcessEntry()
    entry.dwSize = ctypes.sizeof(_ProcessEntry)
    children = set()
    try:
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.th32ParentProcessID == pid:
                    children.add(entry.th32ProcessID)
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snapshot)
    return children


class DashboardLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.settings = self.root / "settings.json"
        self.state = self.root / "state.json"
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.pid = os.getpid()
        self.providers = []
        self.servers = []
        self.cycle_threads = []
        self._sockets = []
        self._slow_entered = threading.Event()
        self.settings.write_text(json.dumps({
            "assets": [{"name": "BTC", "symbol": "BTC/USDC", "enabled": True, "price_decimals": 2}],
            "strategy": asdict(Rules(paper_floor=0)),
            "refresh_seconds": 15,
        }), encoding="utf-8")

        self._env_patcher = mock.patch.dict(os.environ, {key: "" for key in CREDENTIAL_ENV_KEYS})
        self._env_patcher.start()
        self.addCleanup(self._env_patcher.stop)

        real_runtime = cli.DashboardRuntime

        def runtime_factory(*args, **kwargs):
            provider = CloseTrackingSpot()
            kwargs["provider"] = provider
            kwargs["gex_provider"] = lambda *a, **k: {}
            runtime = real_runtime(*args, **kwargs)
            runtime.engine.model = Model()
            runtime.engine.model_error = None
            runtime.engine.feature_provider = Binance()
            runtime.gex.snapshot = lambda name: {"status": "unavailable", "error": "No fixture options"}
            self.providers.append(provider)
            return runtime

        self.runtime_patcher = mock.patch.object(cli, "DashboardRuntime", runtime_factory)
        self.runtime_patcher.start()
        self.addCleanup(self.runtime_patcher.stop)

        real_make_server = cli.make_server

        def make_server_factory(*args, **kwargs):
            server = real_make_server(*args, **kwargs)
            self.servers.append(server)
            return server

        self.server_patcher = mock.patch.object(cli, "make_server", make_server_factory)
        self.server_patcher.start()
        self.addCleanup(self.server_patcher.stop)

        real_create_app = cli.create_app

        def create_app_factory(*args, **kwargs):
            app = real_create_app(*args, **kwargs)
            runtime = args[0]

            @app.get("/api/dashboard/pid")
            def _pid():
                from flask import jsonify
                return jsonify({"pid": os.getpid()})

            @app.post("/api/fixture/slow-mutation")
            def _slow_mutation():
                from flask import jsonify
                self._slow_entered.set()
                time.sleep(0.5)
                runtime.positions.open_position(runtime.assets, "BTC", "long", 100, 1,
                                                "a" * 32, int(time.time() * 1000))
                return jsonify({"done": True})

            return app

        self.app_patcher = mock.patch.object(cli, "create_app", create_app_factory)
        self.app_patcher.start()
        self.addCleanup(self.app_patcher.stop)

    def tearDown(self):
        for sock in self._sockets:
            try:
                sock.close()
            except OSError:
                pass
        for server in list(self.servers):
            try:
                server.shutdown()
            except Exception:
                pass
        for thread in list(self.cycle_threads):
            if thread.is_alive():
                thread.join(timeout=8)

    def _args(self):
        return argparse.Namespace(settings=self.settings, state=self.state,
                                  state_backend="auto", once=False,
                                  host="127.0.0.1", port=self.port)

    def start_cycle(self):
        args = self._args()
        result = {}

        def run():
            from adaptive_crypto.restore import recover_pending_restore
            from adaptive_crypto.core import load_application_settings as load_settings
            from adaptive_crypto.state_paths import open_stores
            try:
                recover_pending_restore(self.state, self.settings)
                assets, rules, refresh = load_settings(self.settings)
                with open_stores(self.state, assets, rules, "auto", settings_path=self.settings) as (store, holdings):
                    result["restart"] = cli._run(args, assets, rules, refresh, store, holdings)
            except BaseException as exc:
                result["error"] = exc

        thread = threading.Thread(target=run, name="dashboard-cycle", daemon=True)
        thread.start()
        self.cycle_threads.append(thread)
        self.wait_status(timeout=15)
        return thread, result

    def wait_status(self, timeout=15):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                with requests.Session() as client:
                    client.trust_env = False
                    response = client.get(self.base + "/api/dashboard/status", timeout=2)
                if response.status_code == 200:
                    return response.json()
                last = response.status_code
            except requests.RequestException:
                last = None
            time.sleep(0.05)
        self.fail(f"dashboard did not come up on {self.base}: {last}")

    def get_json(self, path):
        with requests.Session() as client:
            client.trust_env = False
            response = client.get(self.base + path, timeout=5)
        response.raise_for_status()
        return response.json()

    def generation(self):
        return self.get_json("/api/dashboard/status")["generation"]

    def serving_pid(self):
        return self.get_json("/api/dashboard/pid")["pid"]

    def request_restart(self):
        with requests.Session() as client:
            client.trust_env = False
            response = client.get(self.base + "/settings", timeout=5)
            response.raise_for_status()
            match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
            self.assertIsNotNone(match, "csrf token missing from settings page")
            token = match.group(1)
            response = client.post(self.base + "/api/dashboard/restart",
                                   headers={"X-CSRF-Token": token}, timeout=10)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def finish_cycle(self, thread, result):
        thread.join(timeout=12)
        self.assertFalse(thread.is_alive(), "web restart did not finish")
        self.assertIsNone(result.get("error"))
        self.assertTrue(result["restart"])
        self.assertEqual(alive_workers(), set())

    def test_idle_preconnection_does_not_hang_restart(self):
        thread, result = self.start_cycle()
        before = set(threading.enumerate())
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self._sockets.append(sock)
        deadline = time.time() + 3
        accepted = False
        while time.time() < deadline:
            if set(threading.enumerate()) - before:
                accepted = True
                break
            time.sleep(0.05)
        self.assertTrue(accepted, "idle preconnection was not accepted")

        self.request_restart()
        self.finish_cycle(thread, result)

    def test_repeated_restarts_reuse_process_and_drain_workers(self):
        baseline_children = child_pids(self.pid)
        previous = None
        for _ in range(3):
            thread, result = self.start_cycle()
            current = self.generation()
            if previous is not None:
                self.assertNotEqual(current, previous)
            previous = current
            self.assertEqual(self.serving_pid(), self.pid)
            if baseline_children is not None:
                self.assertEqual(child_pids(self.pid), baseline_children)
            self.request_restart()
            self.finish_cycle(thread, result)

        self.assertEqual(len(self.providers), 3)
        for provider in self.providers:
            self.assertEqual(provider.closed, 1)
            self.assertEqual(provider.workers_alive_when_closed, set())

    def test_admitted_mutation_finishes_before_restart_and_persists(self):
        thread, result = self.start_cycle()
        slow = {}

        def do_slow():
            with requests.Session() as client:
                client.trust_env = False
                response = client.post(self.base + "/api/fixture/slow-mutation", timeout=10)
                slow["status"] = response.status_code

        slow_thread = threading.Thread(target=do_slow, daemon=True)
        slow_thread.start()
        self.assertTrue(self._slow_entered.wait(timeout=5), "slow mutation was not admitted")
        self.request_restart()
        slow_thread.join(timeout=5)
        self.assertFalse(slow_thread.is_alive())
        self.assertEqual(slow.get("status"), 200)
        self.finish_cycle(thread, result)

        thread2, result2 = self.start_cycle()
        holdings = self.get_json("/api/state")["holdings"]
        self.assertEqual(len(holdings["positions"]), 1)
        self.assertEqual(holdings["positions"][0]["asset"], "BTC")
        self.request_restart()
        self.finish_cycle(thread2, result2)

    def test_once_exits_after_single_scan(self):
        from adaptive_crypto.restore import recover_pending_restore
        from adaptive_crypto.core import load_application_settings as load_settings
        from adaptive_crypto.state_paths import open_stores
        args = self._args()
        args.once = True
        recover_pending_restore(self.state, self.settings)
        assets, rules, refresh = load_settings(self.settings)
        with open_stores(self.state, assets, rules, "auto", settings_path=self.settings) as (store, holdings):
            restart = cli._run(args, assets, rules, refresh, store, holdings)
        self.assertIsNone(restart)
        self.assertEqual(len(self.providers), 1)
        self.assertEqual(self.providers[0].closed, 1)


if __name__ == "__main__":
    unittest.main()
