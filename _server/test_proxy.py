"""End-to-end admission tests using only loopback servers with synthetic responses."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from proxy import BUSY, make_app


ASK = "/api/c-tree/ask"
QUESTION = {"dataset": "sample", "q": "summary"}
QUESTION_PAGE = """<script>
if (!r.ok) throw new Error(j.error || r.status);
$q('Ans').innerHTML = `<span class="tag err">오류</span> ${esc(e.message)}`;
</script>"""


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state_file = Path(temp.name) / "active.json"
        self.jobs = {}
        self.uploads = {}
        self.last_upload = None
        self.cached = {}
        self.question_page = "<main>Demo</main>"
        self.status_error = False
        self.submit_response = None
        self.post_received = asyncio.Event()
        self.send_ack = asyncio.Event()
        self.send_ack.set()
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.fake_aar)
        self.origin = TestServer(app, host="127.0.0.1")
        await self.origin.start_server()
        self.addAsyncCleanup(self.origin.close)
        await self.start_proxy()

    async def start_proxy(self):
        app = make_app(self.origin.port, self.state_file)
        self.client = TestClient(TestServer(app, host="127.0.0.1"))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def fake_aar(self, req):
        path = req.path
        src = req.query.get("src", "")
        if req.method == "GET" and path == "/api/job":
            if self.status_error:
                return web.json_response({"error": "temporarily unavailable"}, status=503)
            status = self.jobs.get((src, req.query["id"]))
            if status is None:
                return web.json_response({"error": "작업 없음"}, status=404)
            return web.json_response({"status": status, "events": []})
        if req.method == "GET" and path == "/api/uploads":
            return web.json_response({"items": list(self.uploads.values())})
        if path == "/api/explore/interp":
            params = req.query if req.method == "GET" else await req.json()
            record = self.cached.get((src, params.get("dataset"), params.get("id")))
            if req.method == "GET" or record:
                return web.json_response({"interp": record})
        if req.method == "POST" and path in (ASK, "/api/query", "/api/explore/interp"):
            if self.submit_response:
                status, data = self.submit_response
                return web.json_response(data, status=status)
            job = f"j{len(self.jobs) + 1}"
            self.jobs[src, job] = "running"
            self.post_received.set()
            await self.send_ack.wait()
            return web.json_response({"job": job})
        if req.method == "POST" and path == "/api/uploads":
            self.last_upload = (req.headers.get("X-Filename"), await req.read())
            uid = f"u{len(self.uploads) + 1}"
            self.uploads[uid] = {"id": uid, "status": "대기", "interp": None}
            return web.json_response({"id": uid})
        if req.method == "POST" and path == "/api/uploads/interp":
            uid = req.query["id"]
            self.uploads[uid]["interp"] = "해석 중"
            return web.json_response({"id": uid})
        if path in ("/", "/c", "/c/", "/static/c.html", "/explore"):
            return web.Response(text=self.question_page, content_type="text/html", headers={"ETag": '"original"'})
        return web.json_response({"path": path, "src": src})

    async def ask(self, target=ASK):
        return await self.client.post(target, json=QUESTION)

    async def assert_busy(self, response):
        self.assertEqual(response.status, 429)
        self.assertEqual(await response.json(), {"error": BUSY, "code": "AI_BUSY"})
        self.assertIn("Retry-After", response.headers)

    async def test_only_question_pages_show_the_busy_notice(self):
        self.question_page = QUESTION_PAGE
        for path in ("/", "/c", "/c/?src=sample", "/static/c.html"):
            with self.subTest(path=path):
                page = await self.client.get(path)
                html = await page.text()
                self.assertIn('e.status === 429 && e.code === "AI_BUSY"', html)
                self.assertIn('<span class="tag rule">안내</span> <span class="muted">', html)
                self.assertIn('<span class="tag err">오류</span>', html)
                self.assertIn("status: r.status, code: j.code", html)
                self.assertEqual(page.headers["Cache-Control"], "no-store")
                self.assertNotIn("ETag", page.headers)
        other_page = await self.client.get("/explore")
        self.assertEqual(await other_page.text(), QUESTION_PAGE)
        self.assertEqual(other_page.headers["ETag"], '"original"')

    async def test_question_page_with_a_changed_handler_passes_through(self):
        self.question_page = QUESTION_PAGE.replace('class="tag err"', 'class="changed"')
        page = await self.client.get("/")
        self.assertEqual(await page.text(), self.question_page)
        self.assertEqual(page.headers["ETag"], '"original"')

    async def test_one_submission_and_browsing_while_origin_is_accepting(self):
        self.send_ack.clear()
        first = asyncio.create_task(self.ask())
        try:
            await asyncio.wait_for(self.post_received.wait(), timeout=3)
            others = await asyncio.gather(*(self.ask() for _ in range(6)))
            for response in others:
                await self.assert_busy(response)
            page = await self.client.get("/")
            self.assertEqual(await page.text(), "<main>Demo</main>")
            self.assertEqual(page.content_type, "text/html")
            for path in ("/api/timeline", "/api/c-tree/table"):
                response = await self.client.get(path + "?src=sample")
                self.assertEqual(await response.json(), {"path": path, "src": "sample"})
            presence = await self.client.post("/api/presence", json={"id": "visitor"})
            self.assertEqual(presence.status, 200)
        finally:
            self.send_ack.set()
            self.assertEqual((await first).status, 200)
        self.assertEqual(len(self.jobs), 1)

    async def test_cancel_and_browser_disconnect_do_not_release_a_running_job(self):
        self.send_ack.clear()
        async with ClientSession() as visitor:
            request = asyncio.create_task(visitor.post(self.client.make_url(ASK + "?src=file1"), json=QUESTION))
            try:
                await asyncio.wait_for(self.post_received.wait(), timeout=3)
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await request
            finally:
                self.send_ack.set()
        for _ in range(100):
            if json.loads(self.state_file.read_text())["kind"] == "job":
                break
            await asyncio.sleep(0.01)
        self.assertEqual(json.loads(self.state_file.read_text())["id"], "j1")
        await self.client.post("/api/job/cancel?src=file1", json={"id": "j1"})
        await self.assert_busy(await self.ask())
        self.assertEqual(len(self.jobs), 1)
        self.jobs["file1", "j1"] = "cancelled"
        self.assertEqual((await self.ask()).status, 200)

    async def test_legacy_controls_cache_and_non_ai_requests(self):
        self.assertEqual((await self.ask("/api/query?src=u1")).status, 200)
        await self.assert_busy(await self.ask(ASK + "?src=u2"))
        payload = {"dataset": "sample", "id": "event1"}
        await self.assert_busy(await self.client.post("/api/explore/interp?src=u1", json=payload))
        self.cached["u1", "sample", "event1"] = {"text": "saved"}
        cached = await self.client.post("/api/explore/interp?src=u1", json=payload)
        self.assertEqual(await cached.json(), {"interp": {"text": "saved"}})
        lookup = await self.client.get("/api/explore/interp?src=u1&dataset=sample&id=event1")
        self.assertEqual(await lookup.json(), await cached.json())
        no_ai = await self.client.post("/api/query", json={**QUESTION, "llm": False})
        self.assertEqual(no_ai.status, 200)
        headers = {"X-Filename": "sample.xlsx"}
        upload = await self.client.post("/api/uploads?test=1", data=b"sample bytes", headers=headers)
        self.assertEqual(upload.status, 200)
        self.assertEqual(self.last_upload, ("sample.xlsx", b"sample bytes"))
        await self.assert_busy(await self.client.post("/api/uploads", data=b"other"))
        self.jobs["u1", "j1"] = "error"
        self.assertEqual((await self.client.post("/api/explore/interp?src=u2", json=payload)).status, 200)
        await self.assert_busy(await self.ask())

    async def test_upload_and_retry_hold_until_their_own_terminal_status(self):
        upload = await self.client.post("/api/uploads", data=b"sample")
        uid = (await upload.json())["id"]
        await self.assert_busy(await self.ask())
        self.uploads[uid]["status"] = "처리 중"
        await self.assert_busy(await self.ask())
        self.uploads[uid].update(status="준비됨", interp="해석 대기")
        retry = await self.client.post("/api/uploads/interp?id=" + uid)
        self.assertEqual(retry.status, 200)
        await self.assert_busy(await self.ask())
        self.uploads[uid]["interp"] = "해석 있음"
        self.assertEqual((await self.ask()).status, 200)

    async def test_failed_upload_and_lost_job_after_origin_restart(self):
        upload = await self.client.post("/api/uploads", data=b"sample")
        uid = (await upload.json())["id"]
        self.uploads[uid]["status"] = "실패"
        self.assertEqual((await self.ask()).status, 200)
        self.jobs.clear()
        self.assertEqual((await self.ask()).status, 200)
        await self.assert_busy(await self.ask())

    async def test_status_failure_and_restart_recheck_same_child_job(self):
        await self.ask(ASK + "?src=file1")
        await self.client.close()
        await self.start_proxy()
        self.status_error = True
        self.assertEqual((await self.ask()).status, 503)
        self.assertEqual((await self.client.get("/api/timeline")).status, 200)
        self.status_error = False
        del self.jobs["file1", "j1"]
        self.assertEqual((await self.ask()).status, 503)
        self.jobs["file1", "j1"] = "running"
        await self.assert_busy(await self.ask())
        self.jobs["file1", "j1"] = "done"
        self.assertEqual((await self.ask()).status, 200)
        self.assertEqual(len(self.jobs), 2)

    async def test_rejected_and_cached_submissions_leave_room_for_next_question(self):
        for status in (400, 500):
            self.submit_response = (status, {"error": "ValueError: invalid input"})
            self.assertEqual((await self.ask()).status, status)
            self.assertFalse(self.state_file.exists())
        self.submit_response = None
        self.cached["", "sample", "event1"] = {"text": "saved"}
        cached = await self.client.post("/api/explore/interp", json={"dataset": "sample", "id": "event1"})
        self.assertEqual(cached.status, 200)
        self.assertFalse(self.state_file.exists())
        self.assertEqual((await self.ask()).status, 200)

    async def test_unidentified_submission_reserves_only_ai_across_restart(self):
        self.submit_response = (200, {})
        with self.assertLogs("aar-demo", level="ERROR"):
            self.assertEqual((await self.ask()).status, 503)
        await self.client.close()
        await self.start_proxy()
        self.submit_response = None
        self.assertEqual((await self.ask()).status, 503)
        self.assertEqual(len(self.jobs), 0)
        self.assertEqual((await self.client.get("/api/c-tree/table")).status, 200)


if __name__ == "__main__":
    unittest.main()
