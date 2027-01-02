"""Parent and ancestor labels for embedded Chromium GPU rows, on synthetic processes."""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from textual.widgets import DataTable, Static

from gputaskman.app import GpuTaskManager
from gputaskman.collector import Collector
from gputaskman.dxgi import Adapter
from gputaskman.nvml import NvDevice
from gputaskman.pdh import AdapterGpu, ProcGpu
from gputaskman.procinfo import ProcDetail, ProcInspector
from gputaskman.report import to_json_dict, to_text
from gputaskman.webview import ProcessLink
from gputaskman.chromium import (read_linux_process_link, read_macos_process_link, read_unix_process_link,
                                resolve_ancestry)
from gputaskman.wslhost import _LINK_SCRIPT, parse_line

GiB = 1 << 30
MiB = 1 << 20
WEBVIEW = r"C:\Program Files (x86)\Microsoft\EdgeWebView\Application\143.0\msedgewebview2.exe"
CEF = r"C:\Program Files\Contoso\CefSharp.BrowserSubprocess.exe"
WSL_LUID = "luid_0x00000000_0x0000ff9b_phys_0"
WSL_KEY = 0xFF9B
USED = 3 * GiB


def detail(pid, name, exe, *args, created=100.0):
    return ProcDetail(pid, name, exe=exe, cmdline=[exe, *args], create_time=created)


def collector(backend, processes, sizes, *, host=None, adapter=None):
    adapter = adapter or Adapter(1, "NVIDIA Test", 0x10DE, 16 * GiB, 0, False)
    c = Collector.__new__(Collector)
    c.adapter = adapter
    c.adapters = [adapter]
    c.drm_card = None
    c.gpu_index, c.scan_budget, c.host, c.host_status = 0, None, host, ""
    c.nvml = Mock(ok=False)
    c.amdsmi = Mock(status="")
    c.adl = Mock()
    c.counters = Mock(host_procs={})
    if backend == "metal":
        c.counters.device = NvDevice(index=0, name="Apple GPU", driver_model="Metal",
                                     mem_total=16 * GiB, mem_used=sum(v for v in sizes.values() if v),
                                     source="IOKit")
        c.counters.status = ""
        c.counters.process_memory_available = c.counters.process_available = True
        c.counters.hidden_unmeasured = False
        key = adapter.luid
        procs = {pid: ProcGpu(dedicated=size, shared=0) for pid, size in sizes.items()}
        c.counters.sample.side_effect = lambda: ({key: procs}, {key: AdapterGpu(dedicated=sum(sizes.values()), shared=0)})
    elif backend == "wsl":
        key = adapter.luid
        procs = {pid: ProcGpu(attributed=False) for pid in sizes}
        c.counters.sample.side_effect = lambda: ({key: procs}, {key: AdapterGpu(dedicated=USED, shared=0)})
        c._host_luid = None
        c._host_restarted = time.time()
        c.tracker = None
        c._own_start = time.time()
    else:
        key = adapter.luid
        procs = {pid: ProcGpu(dedicated=size, shared=0) for pid, size in sizes.items()}
        c.counters.sample.side_effect = lambda: ({key: procs}, {key: AdapterGpu(dedicated=sum(sizes.values()) or USED,
                                                                              shared=0)})
    c.inspector = ProcInspector()
    c.inspector._cache = dict(processes)
    c.inspector._ports_time = float("inf")
    c.inspector.needs_scan = Mock(return_value=False)
    c.prober = Mock()
    return c


def windows_host(rows, names, links=None):
    payload = {"s": rows, "n": names}
    if links is not None:
        payload["p"] = {str(pid): [link.name, link.created, link.parent] for pid, link in links.items()}
    sample = parse_line(json.dumps(payload), now=time.time())

    class Stream:
        status = "ok"
        ended = False

        def latest(self):
            return sample

        def close(self):
            pass

    return Stream()


class Readers:
    def __init__(self, local, windows=None, details=None):
        self.local = dict(local)
        self.windows = dict(windows or {})
        self.details = details or {}

    def link(self, pid):
        return self.local.get(pid)

    def windows_link(self, pid):
        return self.windows.get(pid)

    def any_link(self, pid):
        return self.local.get(pid) or self.windows.get(pid)

    def process(self, pid):
        link = self.any_link(pid)
        if link is None:
            raise OSError(pid)
        stored = self.details.get(pid)

        def parent():
            return None if link.parent <= 0 else self.process(link.parent)

        return SimpleNamespace(
            pid=pid, ppid=lambda: link.parent, parent=parent, name=lambda: link.name,
            create_time=lambda: link.created, exe=lambda: stored.exe if stored else link.name,
            cmdline=lambda: list(stored.cmdline) if stored else [link.name],
            is_running=lambda: True)


def sample(c, backend, readers):
    created = {pid: d.create_time for pid, d in c.inspector._cache.items()}
    created.update({pid: link.created for pid, link in readers.local.items()})
    created.update({pid: link.created for pid, link in readers.windows.items()})
    with ExitStack() as stack:
        stack.enter_context(patch("gputaskman.collector.BACKEND", backend))
        stack.enter_context(patch("gputaskman.procinfo._create_time",
                                  side_effect=lambda pid: created.get(pid, 0.0)))
        stack.enter_context(patch("gputaskman.collector.read_process_link", side_effect=readers.any_link))
        stack.enter_context(patch("gputaskman.webview.read_process_link", side_effect=readers.any_link))
        stack.enter_context(patch("gputaskman.collector.read_unix_process_link", side_effect=readers.link))
        stack.enter_context(patch("psutil.Process", side_effect=readers.process))
        return c.sample()


class ChromiumAncestryUiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(GpuTaskManager, "poll"))

    async def select(self, app, pilot, key):
        table = app.query_one("#procs", DataTable)
        table.move_cursor(row=table.get_row_index(key))
        await pilot.pause()
        self.assertEqual(app.selected_key, key)
        panel = app.query_one("#inspector", Static)
        title = app.query_one("#inspector-scroll").border_title
        return str(title), "\n".join(getattr(part, "plain", "") for part in panel.content.renderables)

    async def inspect(self, backend, snap, key):
        with patch("gputaskman.app.BACKEND", backend):
            app = GpuTaskManager(interval=60, host=False, system=False)
            async with app.run_test(size=(180, 50)) as pilot:
                app.apply(snap)
                await pilot.pause()
                return await self.select(app, pilot, key)

    async def test_nested_webview2_gpu_row_shows_parent_and_two_hop_ancestor(self):
        processes = {3000: detail(3000, "msedgewebview2.exe", WEBVIEW, "--type=gpu-process")}
        readers = Readers({
            3000: ProcessLink("msedgewebview2.exe", 100.0, 2000),
            2000: ProcessLink("msedgewebview2.exe", 90.0, 1000),
            1000: ProcessLink("WhatsApp.exe", 80.0, 900),
        }, details=processes)
        snap = sample(collector("wddm", processes, {3000: 412 * MiB}), "wddm", readers)
        row = next(r for r in snap.procs if r.pid == 3000)
        self.assertEqual(row.pid, 3000)
        self.assertEqual(row.gpu.dedicated, 412 * MiB)
        title, text = await self.inspect("wddm", snap, "3000")
        self.assertEqual(title, "msedgewebview2.exe (3000) - browser")
        self.assertIn("VRAM 412 MB", text)
        self.assertIn("Parent · msedgewebview2.exe [2000]", text)
        self.assertIn("Ancestor (2 hops) · WhatsApp.exe [1000]", text)
        with_labels = to_json_dict(snap), to_text(snap)
        row.chromium_ancestry = None
        self.assertEqual((to_json_dict(snap), to_text(snap)), with_labels)

    async def test_cefsharp_uses_os_parent_not_a_misleading_999_argument(self):
        processes = {4200: detail(4200, "CefSharp.BrowserSubprocess.exe", CEF, "--type=gpu-process",
                                  "--parent-process-id=999")}
        readers = Readers({
            4200: ProcessLink("CefSharp.BrowserSubprocess.exe", 100.0, 410),
            410: ProcessLink("Ledger.exe", 90.0, 1),
            999: ProcessLink("FakeHost.exe", 70.0, 1),
        }, details=processes)
        snap = sample(collector("wddm", processes, {4200: 412 * MiB}), "wddm", readers)
        title, text = await self.inspect("wddm", snap, "4200")
        self.assertEqual(title, "CefSharp.BrowserSubprocess.exe (4200) - app")
        self.assertIn("VRAM 412 MB", text)
        self.assertIn("Parent · Ledger.exe [410]", text)
        self.assertNotIn("[999]", text)
        self.assertNotIn("FakeHost.exe", text)

    async def test_linux_qt_two_hop_ancestor(self):
        exe = "/usr/lib/qt6/libexec/QtWebEngineProcess"
        processes = {4300: detail(4300, "QtWebEngineProcess", exe, "--type=gpu-process")}
        readers = Readers({
            4300: ProcessLink("QtWebEngineProcess", 100.0, 431),
            431: ProcessLink("QtWebEngineProcess", 90.0, 430),
            430: ProcessLink("Notes", 80.0, 1),
        }, details=processes)
        snap = sample(collector("nvml", processes, {4300: 412 * MiB}), "nvml", readers)
        title, text = await self.inspect("nvml", snap, "4300")
        self.assertEqual(title, "QtWebEngineProcess (4300) - app")
        self.assertIn("VRAM 412 MB", text)
        self.assertIn("Parent · QtWebEngineProcess [431]", text)
        self.assertIn("Ancestor (2 hops) · Notes [430]", text)

    async def test_linux_qt_truncated_comm_name_still_shows_ancestors(self):
        exe = "/usr/lib/qt6/libexec/QtWebEngineProcess"
        processes = {4300: detail(4300, "QtWebEngineProc", exe, "--type=gpu-process")}
        readers = Readers({
            4300: ProcessLink("QtWebEngineProcess", 100.0, 431),
            431: ProcessLink("QtWebEngineProcess", 90.0, 430),
            430: ProcessLink("Notes", 80.0, 1),
        }, details=processes)
        snap = sample(collector("nvml", processes, {4300: 412 * MiB}), "nvml", readers)
        title, text = await self.inspect("nvml", snap, "4300")
        self.assertEqual(title, "QtWebEngineProc (4300) - app")
        self.assertIn("VRAM 412 MB", text)
        self.assertIn("Parent · QtWebEngineProcess [431]", text)
        self.assertIn("Ancestor (2 hops) · Notes [430]", text)

    async def test_macos_electron_parent(self):
        exe = "/Applications/Orbit.app/Contents/Frameworks/Orbit Helper (GPU).app/Contents/MacOS/Orbit Helper (GPU)"
        processes = {3000: detail(3000, "Orbit Helper (GPU)", exe, "--type=gpu-process")}
        readers = Readers({
            3000: ProcessLink("Orbit Helper (GPU)", 100.0, 440),
            440: ProcessLink("Orbit", 90.0, 1),
        }, details=processes)
        adapter = Adapter(1, "Apple GPU", 0x106B, 16 * GiB, 0, False)
        snap = sample(collector("metal", processes, {3000: 412 * MiB}, adapter=adapter), "metal", readers)
        title, text = await self.inspect("metal", snap, "3000")
        self.assertEqual(title, "Orbit Helper (GPU) (3000) - app")
        self.assertIn("412 MB", text)
        self.assertIn("Parent · Orbit [440]", text)

    async def test_two_wsl_electron_trees_keep_their_own_ancestors(self):
        processes = {
            3100: detail(3100, "electron", "/opt/Slack/electron", "--type=gpu-process"),
            3200: detail(3200, "electron", "/opt/Discord/electron", "--type=gpu-process"),
        }
        readers = Readers({
            3100: ProcessLink("electron", 100.0, 2100),
            2100: ProcessLink("electron", 90.0, 1100),
            1100: ProcessLink("Slack", 80.0, 1),
            3200: ProcessLink("electron", 100.0, 2200),
            2200: ProcessLink("electron", 90.0, 1200),
            1200: ProcessLink("Discord", 80.0, 1),
        }, details=processes)
        host = windows_host(
            [["dedicated usage", WSL_LUID, USED],
             ["local usage", f"pid_42_{WSL_LUID}", USED]],
            {"42": "vmwp"})
        adapter = Adapter(WSL_KEY, "NVIDIA Test", 0x10DE, 16 * GiB, 0, False)
        snap = sample(collector("wsl", processes, {3100: None, 3200: None}, host=host, adapter=adapter),
                      "wsl", readers)
        first_title, first = await self.inspect("wsl", snap, "3100")
        second_title, second = await self.inspect("wsl", snap, "3200")
        self.assertEqual(first_title, "electron (3100) - app")
        self.assertEqual(second_title, "electron (3200) - app")
        self.assertIn("Parent · electron [2100]", first)
        self.assertIn("Ancestor (2 hops) · Slack [1100]", first)
        self.assertNotIn("Discord", first)
        self.assertNotIn("[2200]", first)
        self.assertIn("Parent · electron [2200]", second)
        self.assertIn("Ancestor (2 hops) · Discord [1200]", second)
        self.assertNotIn("Slack", second)
        self.assertNotIn("[2100]", second)

    async def test_wsl_guest_and_windows_host_rows_use_their_own_namespaces(self):
        processes = {3000: detail(3000, "electron", "/opt/Notes/electron", "--type=gpu-process")}
        readers = Readers({
            3000: ProcessLink("electron", 100.0, 2000),
            2000: ProcessLink("NotesLinux", 90.0, 1),
        }, windows={
            3000: ProcessLink("msedgewebview2.exe", 100.0, 2000),
            2000: ProcessLink("WhatsApp.exe", 90.0, 900),
        }, details=processes)
        host = windows_host(
            [["dedicated usage", WSL_LUID, USED],
             ["local usage", f"pid_42_{WSL_LUID}", 2 * GiB],
             ["local usage", f"pid_3000_{WSL_LUID}", 412 * MiB],
             ["non local usage", f"pid_3000_{WSL_LUID}", 0]],
            {"42": "vmwp", "3000": "msedgewebview2"},
            readers.windows)
        adapter = Adapter(WSL_KEY, "NVIDIA Test", 0x10DE, 16 * GiB, 0, False)
        snap = sample(collector("wsl", processes, {3000: None}, host=host, adapter=adapter), "wsl", readers)
        guest_title, guest = await self.inspect("wsl", snap, "3000")
        host_title, host_text = await self.inspect("wsl", snap, "w3000")
        self.assertEqual(guest_title, "electron (3000) - app")
        self.assertEqual(host_title, "msedgewebview2.exe (Windows PID 3000) - browser")
        self.assertIn("Parent · NotesLinux [2000]", guest)
        self.assertNotIn("WhatsApp.exe", guest)
        self.assertNotIn("msedgewebview2.exe", guest)
        self.assertIn("Parent · WhatsApp.exe [W:2000]", host_text)
        self.assertIn("VRAM 412 MB", host_text)
        self.assertNotIn("NotesLinux", host_text)

        bare = windows_host(
            [["dedicated usage", WSL_LUID, USED],
             ["local usage", f"pid_42_{WSL_LUID}", 2 * GiB],
             ["local usage", f"pid_3000_{WSL_LUID}", 412 * MiB],
             ["non local usage", f"pid_3000_{WSL_LUID}", 0]],
            {"42": "vmwp", "3000": "msedgewebview2"})
        bare_snap = sample(collector("wsl", processes, {3000: None}, host=bare, adapter=adapter), "wsl", readers)
        _, bare_text = await self.inspect("wsl", bare_snap, "w3000")
        self.assertNotIn("Parent · WhatsApp.exe", bare_text)
        self.assertNotIn("[W:2000]", bare_text)

    def test_wsl_host_links_keep_json_started_at_unknown(self):
        processes = {3000: detail(3000, "electron", "/opt/Notes/electron", "--type=gpu-process")}
        readers = Readers({
            3000: ProcessLink("electron", 100.0, 2000),
            2000: ProcessLink("NotesLinux", 90.0, 1),
        }, windows={
            3000: ProcessLink("msedgewebview2.exe", 100.0, 2000),
            2000: ProcessLink("WhatsApp.exe", 90.0, 900),
        }, details=processes)
        host = windows_host(
            [["dedicated usage", WSL_LUID, USED],
             ["local usage", f"pid_42_{WSL_LUID}", 2 * GiB],
             ["local usage", f"pid_3000_{WSL_LUID}", 412 * MiB],
             ["non local usage", f"pid_3000_{WSL_LUID}", 0]],
            {"42": "vmwp", "3000": "msedgewebview2"},
            readers.windows)
        adapter = Adapter(WSL_KEY, "NVIDIA Test", 0x10DE, 16 * GiB, 0, False)
        snap = sample(collector("wsl", processes, {3000: None}, host=host, adapter=adapter), "wsl", readers)
        host_row = next(r for r in snap.procs if r.host and r.pid == 3000)
        self.assertEqual(host_row.chromium_ancestry.lines("W:"), ["Parent · WhatsApp.exe [W:2000]"])
        exported = next(p for p in to_json_dict(snap)["processes"] if p["host"] == "windows" and p["pid"] == 3000)
        self.assertIsNone(exported["started_at"])
        self.assertEqual(exported["name"], "msedgewebview2.exe")
        self.assertEqual(exported["vram_bytes"], 412 * MiB)

    async def test_broker_stops_the_walk_before_a_nicer_ancestor(self):
        processes = {3000: detail(3000, "msedgewebview2.exe", WEBVIEW, "--type=gpu-process")}
        readers = Readers({
            3000: ProcessLink("msedgewebview2.exe", 100.0, 2000),
            2000: ProcessLink("msedgewebview2.exe", 90.0, 1500),
            1500: ProcessLink("RuntimeBroker.exe", 80.0, 1000),
            1000: ProcessLink("WhatsApp.exe", 70.0, 900),
        }, details=processes)
        snap = sample(collector("wddm", processes, {3000: 412 * MiB}), "wddm", readers)
        title, text = await self.inspect("wddm", snap, "3000")
        self.assertEqual(title, "msedgewebview2.exe (3000) - browser")
        self.assertIn("VRAM 412 MB", text)
        self.assertIn("Parent · msedgewebview2.exe [2000]", text)
        self.assertNotIn("WhatsApp.exe", text)
        self.assertNotIn("Ancestor (3 hops)", text)


class AncestryGuardTests(unittest.TestCase):
    def test_another_runtime_at_the_same_pid_is_not_the_same_process(self):
        links = {
            3000: ProcessLink("electron.exe", 100.0, 2000),
            2000: ProcessLink("Notes.exe", 90.0, 1),
        }
        self.assertIsNone(resolve_ancestry(3000, "msedgewebview2.exe", 100.0, links.get))
        self.assertIsNone(resolve_ancestry(3000, "electron.exe", float("nan"), links.get))

    def test_start_time_mismatch_gives_no_ancestry(self):
        links = {
            3000: ProcessLink("msedgewebview2.exe", 50.0, 2000),
            2000: ProcessLink("WhatsApp.exe", 40.0, 1),
        }
        self.assertIsNone(resolve_ancestry(3000, "msedgewebview2.exe", 100.0, links.get))

    def test_unknown_start_time_gives_no_ancestry(self):
        links = {
            3000: ProcessLink("msedgewebview2.exe", 100.0, 2000),
            2000: ProcessLink("WhatsApp.exe", 90.0, 1),
        }
        self.assertIsNone(resolve_ancestry(3000, "msedgewebview2.exe", 0.0, links.get))

    def test_linux_comm_truncation_still_matches_the_executable_name(self):
        links = {
            4300: ProcessLink("QtWebEngineProcess", 100.0, 431),
            431: ProcessLink("QtWebEngineProcess", 90.0, 430),
            430: ProcessLink("Notes", 80.0, 1),
        }
        self.assertIsNone(resolve_ancestry(4300, "QtWebEngineProc", 100.0, links.get))
        ancestry = resolve_ancestry(4300, "QtWebEngineProc", 100.0, links.get, linux_comm=True)
        self.assertIsNotNone(ancestry)
        self.assertEqual(ancestry.lines(), [
            "Parent · QtWebEngineProcess [431]",
            "Ancestor (2 hops) · Notes [430]",
        ])
        self.assertIsNone(resolve_ancestry(4300, "QtWebEngineProc", 100.0, {
            4300: ProcessLink("NotesHelperProc", 100.0, 431),
            431: ProcessLink("Notes", 90.0, 1),
        }.get, linux_comm=True))

    def test_newer_parent_does_not_keep_a_stale_chain(self):
        links = {
            3000: ProcessLink("msedgewebview2.exe", 100.0, 2000),
            2000: ProcessLink("WhatsApp.exe", 110.0, 1),
        }
        self.assertIsNone(resolve_ancestry(3000, "msedgewebview2.exe", 100.0, links.get))

    def test_walk_stops_at_four_hops(self):
        links = {
            10: ProcessLink("electron", 100.0, 9),
            9: ProcessLink("electron", 90.0, 8),
            8: ProcessLink("electron", 80.0, 7),
            7: ProcessLink("electron", 70.0, 6),
            6: ProcessLink("electron", 60.0, 5),
            5: ProcessLink("Slack", 50.0, 1),
        }
        ancestry = resolve_ancestry(10, "electron", 100.0, links.get)
        self.assertIsNotNone(ancestry)
        self.assertEqual(ancestry.lines(), [
            "Parent · electron [9]",
            "Ancestor (2 hops) · electron [8]",
            "Ancestor (3 hops) · electron [7]",
            "Ancestor (4 hops) · electron [6]",
        ])
        self.assertNotIn("Slack", " ".join(ancestry.lines()))


class HostProducerTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell host")
    def test_host_opens_only_gpu_runtime_chains_and_survives_disappearing_processes(self):
        script = r"""
$ErrorActionPreference = 'Stop'
Add-Type -TypeDefinition @'
public static class GtmProc {
    public static string Reads = "";
    public static object[] Read(int pid, long sampled) {
        Reads += pid + ",";
        switch (pid) {
            case 11: return null;
            case 12: throw new System.InvalidOperationException();
            case 13: return new object[] {"electron.exe", 100.0, 21};
            case 14: return new object[] {"msedgewebview2.exe", 100.0, 22};
            case 21: return new object[] {"Newer.exe", 101.0, 31};
            case 22: return new object[] {"Notes.exe", 90.0, 32};
            default: throw new System.ArgumentException();
        }
    }
}
'@
""" + _LINK_SCRIPT + r"""
$names = @{'10'='other'; '11'='electron'; '12'='electron'; '13'='electron';
           '14'='msedgewebview2'; '15'='QtWebEngineProcess'}
$links = Get-GtmLinks @('10','11','12','13','14') $names 1
[Console]::WriteLine([GtmProc]::Reads)
[Console]::WriteLine(($links | ConvertTo-Json -Compress))
"""
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        output = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                capture_output=True, check=True, timeout=30, text=True).stdout
        reads, links = output.splitlines()
        self.assertEqual(reads, "11,12,13,21,14,22,")
        self.assertEqual({pid: link[2] for pid, link in json.loads(links).items()},
                         {"13": 0, "14": 22, "22": 0})

    def test_parse_line_keeps_verified_links_and_drops_bad_ones(self):
        sample = parse_line(json.dumps({
            "s": [], "n": {"3000": "msedgewebview2"},
            "p": {
                "3000": ["msedgewebview2.exe", 100.0, 2000],
                "2000": ["WhatsApp.exe", 90.0, 900],
                "1": ["bad", True, 0],
                "2": ["missing"],
                "3": ["zero", 0, 0],
                "4": ["fractional", 10, 2000.5],
                "5": ["bad parent", 10, float("inf")],
                "6": "a12",
                "7": ["bad time", 10 ** 400, 0],
            },
        }), now=1.0)
        self.assertEqual(sample.links[3000].name, "msedgewebview2.exe")
        self.assertEqual(sample.links[3000].parent, 2000)
        self.assertEqual(sample.links[2000].name, "WhatsApp.exe")
        self.assertEqual(set(sample.links), {3000, 2000})
        older = parse_line(json.dumps({"s": [], "n": {}}), now=1.0)
        self.assertEqual(older.links, {})


class UnixReaderTests(unittest.TestCase):
    def test_procfs_identity_must_survive_the_executable_lookup(self):
        def stat(start):
            return io.StringIO(f"42 (Notes (GPU)) S 7 " + "0 " * 17 + str(start))

        with patch("builtins.open", side_effect=[stat(100), stat(101)]), \
                patch("os.readlink", return_value="/bin/electron"), \
                patch("gputaskman.chromium._linux_created", return_value=100.0):
            self.assertIsNone(read_linux_process_link(42))

    def test_linux_reader_strips_deleted_suffix_from_exe(self):
        with patch("gputaskman.chromium._linux_stat", side_effect=[(2000, "100", "electron")] * 2), \
                patch("os.readlink", return_value="/opt/Slack/electron (deleted)"), \
                patch("gputaskman.chromium._linux_created", return_value=100.0):
            link = read_linux_process_link(3000)
        self.assertIsNotNone(link)
        self.assertEqual(link.name, "electron")
        ancestry = resolve_ancestry(
            3000, "electron", 100.0,
            {3000: link, 2000: ProcessLink("Slack", 90.0, 1)}.get,
            linux_comm=True,
        )
        self.assertIsNotNone(ancestry)
        self.assertEqual(ancestry.lines(), ["Parent · Slack [2000]"])

    def test_missing_libproc_omits_ancestry(self):
        with patch("gputaskman.chromium._macos_libproc", side_effect=OSError):
            self.assertIsNone(read_macos_process_link(42))

    def test_macos_reader_pins_libproc_identity_for_this_process(self):
        if sys.platform != "darwin":
            self.skipTest("libproc is the macOS reader")
        link = read_macos_process_link(os.getpid())
        self.assertIsNotNone(link)
        self.assertEqual(link.parent, os.getppid())
        self.assertGreater(link.created, 0)
        self.assertTrue(link.name)
        self.assertEqual(read_unix_process_link(os.getpid()).parent, os.getppid())

    def test_linux_reader_pins_procfs_identity_for_this_process(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("procfs is the Linux reader")
        link = read_linux_process_link(os.getpid())
        self.assertIsNotNone(link)
        self.assertEqual(link.parent, os.getppid())
        self.assertGreater(link.created, 0)
        with open(f"/proc/{os.getpid()}/stat", encoding="utf-8") as fh:
            start = fh.read().rsplit(")", 1)[1].split()[19]
        again = read_linux_process_link(os.getpid())
        self.assertEqual(again.created, link.created)
        self.assertTrue(start)


if __name__ == "__main__":
    unittest.main()
