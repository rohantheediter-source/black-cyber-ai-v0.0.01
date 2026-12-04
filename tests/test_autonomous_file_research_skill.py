"""tests/test_autonomous_file_research_skill.py — Tests for the Autonomous File Research & Download skill."""
from __future__ import annotations

import http.server
import importlib.util
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _load_helper_module():
    script_path = (
        _REPO_ROOT
        / ".agents"
        / "skills"
        / "autonomous-file-research-download"
        / "scripts"
        / "research_and_download.py"
    )
    spec = importlib.util.spec_from_file_location("autonomous_file_research_helper", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AutonomousFileResearchSkillTests(unittest.TestCase):
    def test_antigravity_skill_structure_and_loader_discovery(self):
        from core import skills_loader

        # Discover from repo root AND parent workspace manifest (.agents/skills.json)
        skills_repo = skills_loader.discover_skills(_REPO_ROOT)
        names_repo = [s.name for s in skills_repo]
        self.assertIn("autonomous-file-research-download", names_repo)

        parent_ws = _REPO_ROOT.parent.parent
        manifest = parent_ws / ".agents" / "skills.json"
        if manifest.exists():
            skills_ws = skills_loader.discover_skills(parent_ws)
            self.assertIn("autonomous-file-research-download", [s.name for s in skills_ws])

        spec_md = skills_loader.read_skill_instructions("autonomous-file-research-download", _REPO_ROOT)
        self.assertIn("Autonomous File Research & Download", spec_md)
        self.assertIn("background_tasks", spec_md)

        prompt_block = skills_loader.format_skills_for_prompt(skills_repo)
        self.assertIn("[REGISTERED AGENT SKILLS]", prompt_block)
        self.assertIn("file_researcher", prompt_block)

    def test_agent_profile_discovery_and_background_tool_isolation(self):
        from core.tasks import agents as task_agents
        from core.tasks.tools import TaskTools

        profs = task_agents.load([_REPO_ROOT / "agents"])
        self.assertIn("file_researcher", profs)
        prof = profs["file_researcher"]
        self.assertIn("download_file", prof.tools)
        self.assertIn("extract_page_links", prof.tools)
        self.assertIn("search_web", prof.tools)

        with tempfile.TemporaryDirectory() as tmp:
            # Verify memory exfiltration protection remains active alongside web/download tools
            tt = TaskTools(Path(tmp), prof.tools + ["recall_memory"])
            self.assertNotIn("recall_memory", tt.names)
            self.assertIn("download_file", tt.names)
            self.assertIn("extract_page_links", tt.names)

            # Verify SSRF guard rejects loopback URLs when invoked inside background task
            ssrf_res = tt.execute("download_file", {
                "url": "http://127.0.0.1:8080/secret.txt",
                "destination": tmp,
            })
            self.assertIn("status=failed", ssrf_res)

    def test_autonomous_research_download_verify_and_non_overwrite(self):
        helper = _load_helper_module()

        pdf_bytes = b"%PDF-1.4\n%ValidTestPDF\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n"
        zip_bytes = b"PK\x03\x04\x14\x00\x00\x00test-archive-content"

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/maths-papers":
                    html = (
                        "<html><body><h1>MP Board Class 10 Maths</h1>"
                        "<a href='/files/MP_Board_Class10_Maths_2025.pdf'>2025 Maths Paper PDF</a>"
                        "<a href='/files/Maths_Formula_Pack.zip'>Formula Pack ZIP</a>"
                        "<a href='/files/disguised.pdf'>Fake HTML Disguised PDF</a>"
                        "<a href='/gated/secret.pdf'>Login Gated PDF</a>"
                        "</body></html>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(html)
                elif self.path == "/files/MP_Board_Class10_Maths_2025.pdf":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.end_headers()
                    self.wfile.write(pdf_bytes)
                elif self.path == "/files/Maths_Formula_Pack.zip":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.end_headers()
                    self.wfile.write(zip_bytes)
                elif self.path == "/files/disguised.pdf":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(b"<!DOCTYPE html><html><body>Please log in</body></html>")
                elif self.path == "/gated/secret.pdf":
                    self.send_response(403)
                    self.end_headers()
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *_args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "Study" / "Class 10" / "Maths"
                # Pre-create one existing file to test strict non-overwrite preservation
                dest.mkdir(parents=True, exist_ok=True)
                existing_file = dest / "Maths_Formula_Pack.zip"
                existing_file.write_bytes(b"ORIGINAL_DO_NOT_OVERWRITE")

                # Mock _ddg_search to point to mock board index page (no real internet needed)
                search_results = [
                    {
                        "title": "MP Board Official Class 10 Maths Papers",
                        "url": f"http://127.0.0.1:{port}/maths-papers",
                        "snippet": "Download previous year question papers.",
                    }
                ]
                with mock.patch("actions.web_search._ddg_search", return_value=search_results):
                    res = helper.research_and_download(
                        query="MP Board Class 10 Mathematics previous year question papers",
                        destination=str(dest),
                        extensions=["pdf", "zip"],
                        max_files=5,
                        overwrite=False,
                        skip_if_exists=True,
                        allow_private=True,
                    )

                self.assertTrue(res["ok"])
                self.assertEqual(res["verified_count"], 1)
                saved_pdf = dest / "MP_Board_Class10_Maths_2025.pdf"
                self.assertTrue(saved_pdf.exists())
                self.assertEqual(saved_pdf.read_bytes(), pdf_bytes)

                # Pre-existing ZIP must NOT have been overwritten
                self.assertEqual(existing_file.read_bytes(), b"ORIGINAL_DO_NOT_OVERWRITE")
                self.assertTrue(any(s.get("skipped_existing") for s in res["skipped_existing"]))

                # Disguised HTML pretending to be PDF MUST NOT exist on disk and must be recorded failed
                self.assertFalse((dest / "disguised.pdf").exists())
                self.assertTrue(any("disguised.pdf" in str(f.get("url", "")) for f in res["failed_urls"]))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_asynchronous_background_task_engine_runs_file_researcher(self):
        from core.tasks.engine import TaskEngine

        events: list[tuple[str, str]] = []

        def fake_ask(system, messages, tools):
            # Confirm skill prompt & download tools were wired into background worker
            self.assertIn("Autonomous File Research & Download", system)
            tool_names = [t.get("name") for t in (tools or [])]
            self.assertIn("download_file", tool_names)
            self.assertIn("extract_page_links", tool_names)
            return {
                "text": "Downloaded verified paper to target folder.",
                "calls": [],
            }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "tasks"
            reports = Path(tmp) / "reports"
            eng = TaskEngine(
                root,
                reports,
                [_REPO_ROOT / "agents"],
                notify=lambda ev, task, _txt: events.append((ev, (task or {}).get("agent", ""))),
                ask_fn=fake_ask,
                tick=0.05,
                autostart=True,
            )
            try:
                task = eng.start(
                    "Find MP Board Class 10 Maths papers and save in D:\\Study\\Class 10\\Maths",
                    agent="file_researcher",
                    deliver="silent",
                )
                self.assertEqual(task["agent"], "file_researcher")
                self.assertIn(task["status"], ("queued", "running", "done"))

                # Wait briefly for async background scheduler thread to finish
                import time as _t
                deadline = _t.time() + 5.0
                final_task = task
                while _t.time() < deadline:
                    final_task = eng.get(task["id"]) or final_task
                    if final_task["status"] in ("done", "failed"):
                        break
                    _t.sleep(0.05)

                self.assertEqual(final_task["status"], "done")
                self.assertTrue(any(ev == "done" and ag == "file_researcher" for ev, ag in events))
            finally:
                eng.shutdown(wait=1.0)

    def test_end_to_end_real_background_download_and_voice_notification(self):
        """Real multi-round TaskEngine -> extract_page_links -> download_file -> desktop._notify."""
        from core.tasks import desktop as tasks_desktop
        from core.tasks.engine import TaskEngine

        pdf_bytes = b"%PDF-1.4\n%RealBackgroundFlow\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n"

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/board":
                    body = (
                        "<html><body><iframe src='/embed/Class10_Maths_2025.pdf'></iframe>"
                        "<a href='/docs/Class10_Maths_2025.pdf'>Download 2025 Paper</a></body></html>"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path in ("/docs/Class10_Maths_2025.pdf", "/embed/Class10_Maths_2025.pdf"):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/pdf")
                    self.end_headers()
                    self.wfile.write(pdf_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *_args):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        class _FakePlayer:
            def __init__(self):
                self.logs = []
                self.contents = []
                self.spoken = []

            def write_log(self, msg):
                self.logs.append(msg)

            def show_content(self, title, body):
                self.contents.append((title, body))

            def request_say(self, instr):
                self.spoken.append(instr)

        player = _FakePlayer()
        prev_player = getattr(tasks_desktop, "_player", None)
        tasks_desktop._player = player

        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest_dir = Path(tmp) / "Study" / "Class 10" / "Maths"
                root = Path(tmp) / "tasks"
                reports = Path(tmp) / "reports"
                turn_no = {"n": 0}
                saved_expected = dest_dir / "Class10_Maths_2025.pdf"

                def multi_round_ask(system, turns, decls):
                    self.assertIn("AUTHORIZED FILE RESEARCH & DOWNLOAD", system)
                    turn_no["n"] += 1
                    if turn_no["n"] == 1:
                        return {
                            "text": "",
                            "calls": [{
                                "id": "c1",
                                "name": "extract_page_links",
                                "args": {"url": f"http://127.0.0.1:{port}/board", "extensions": "pdf"},
                            }],
                        }
                    if turn_no["n"] == 2:
                        return {
                            "text": "",
                            "calls": [{
                                "id": "c2",
                                "name": "download_file",
                                "args": {
                                    "url": f"http://127.0.0.1:{port}/docs/Class10_Maths_2025.pdf",
                                    "destination": str(dest_dir),
                                },
                            }],
                        }
                    return {
                        "text": f"Downloaded and verified paper saved at {saved_expected.resolve()}",
                        "calls": [],
                    }

                eng = TaskEngine(
                    root,
                    reports,
                    [_REPO_ROOT / "agents"],
                    notify=tasks_desktop._notify,
                    ask_fn=multi_round_ask,
                    tick=0.05,
                    autostart=True,
                )
                try:
                    # Bypass loopback SSRF block ONLY for our in-process localhost test server,
                    # and ensure requests skips env proxy for loopback
                    import requests as _rq
                    orig_get = _rq.get

                    def _no_proxy_get(u, *a, **kw):
                        if "127.0.0.1" in str(u):
                            kw["proxies"] = {"http": None, "https": None}
                        return orig_get(u, *a, **kw)

                    with mock.patch("core.tasks.web.check_url", side_effect=lambda u: u), \
                         mock.patch("requests.get", side_effect=_no_proxy_get):
                        task = eng.start(
                            f"Find MP Board Class 10 Maths paper and save in {dest_dir}",
                            agent="file_researcher",
                            deliver="voice",
                        )
                        import time as _t
                        deadline = _t.time() + 8.0
                        final_task = task
                        while _t.time() < deadline:
                            final_task = eng.get(task["id"]) or final_task
                            if final_task["status"] in ("done", "failed"):
                                break
                            _t.sleep(0.05)

                    self.assertEqual(final_task["status"], "done")
                    self.assertTrue(saved_expected.exists())
                    self.assertEqual(saved_expected.read_bytes(), pdf_bytes)
                    self.assertTrue(any("Class10_Maths_2025.pdf" in s for s in player.spoken))
                    self.assertTrue(any("BACKGROUND TASK" in t for t, _ in player.contents))
                finally:
                    eng.shutdown(wait=1.0)
        finally:
            tasks_desktop._player = prev_player
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
