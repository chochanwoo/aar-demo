"""Forward the demo to a local AAR server and admit one AI job at a time."""

import argparse
import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from aiohttp import (
    ClientConnectorError, ClientError, ClientSession, ClientTimeout, DummyCookieJar, web,
)
from yarl import URL


BUSY = "현재 AI가 다른 요청을 처리 중이에요. 잠시 후 다시 시도해 주세요."
BUSY_CODE = "AI_BUSY"
UNCONFIRMED = "이전 AI 작업의 상태를 확인할 수 없어요. 잠시 후 다시 시도해 주세요."
ORIGIN_DOWN = "AAR 서버에 연결할 수 없어요. 잠시 후 다시 시도해 주세요."
JOBS = {"/api/c-tree/ask", "/api/query", "/api/explore/interp"}
UPLOADS = {"/api/uploads", "/api/uploads/interp"}
AI_PATHS = JOBS | UPLOADS
QUESTION_PAGES = {"/", "/c", "/c/", "/static/c.html"}
LOG = logging.getLogger("aar-demo")


def notice(status, message):
    headers = {"Cache-Control": "no-store"}
    payload = {"error": message}
    if status == 429:
        headers["Retry-After"] = "2"
        payload["code"] = BUSY_CODE
    return web.json_response(payload, status=status, headers=headers)


def question_page_with_busy_notice(body):
    """Add the busy badge to AAR's question page when both handlers match."""
    api_error = b"if (!r.ok) throw new Error(j.error || r.status);"
    answer_target = "$q('Ans').innerHTML = "
    error_html = '<span class="tag err">오류</span> ${esc(e.message)}'
    question_error = f"{answer_target}`{error_html}`;".encode("utf-8")
    if body.count(api_error) != 1 or body.count(question_error) != 1:
        return None

    api_error_with_code = (
        b"if (!r.ok) throw Object.assign(new Error(j.error || r.status), "
        b"{ status: r.status, code: j.code });"
    )
    question_error_with_notice = (
        f"{answer_target}e.status === 429 && e.code === {json.dumps(BUSY_CODE)}\n"
        '      ? `<span class="tag rule">안내</span> <span class="muted">${esc(e.message)}</span>`\n'
        f"      : `{error_html}`;"
    ).encode("utf-8")
    body = body.replace(api_error, api_error_with_code, 1)
    return body.replace(question_error, question_error_with_notice, 1)


def json_object(body):
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


class UnknownJobStatus(Exception):
    """The origin may still be working. Keep the reservation."""


@dataclass(frozen=True)
class Work:
    kind: str
    id: str = ""
    src: str = ""


class DemoProxy:
    def __init__(self, aar_port, state_file):
        self.origin = f"http://127.0.0.1:{aar_port}"
        self.state_file = state_file
        self.submission = asyncio.Lock()
        try:
            self.active = Work(**json.loads(state_file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            self.active = None
        except (ValueError, TypeError, OSError):
            LOG.error("Cannot read the active job in %s", state_file)
            self.active = Work("pending")

    async def session(self, app):
        timeout = ClientTimeout(total=None, sock_connect=5, sock_read=900)
        async with ClientSession(timeout=timeout, cookie_jar=DummyCookieJar()) as self.client:
            yield

    def remember(self, work):
        # Record the reservation before submitting, then atomically replace it with the ID.
        if work is None:
            self.state_file.unlink(missing_ok=True)
        else:
            self.state_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temp = self.state_file.with_suffix(".tmp")
            temp.write_text(json.dumps(asdict(work)), encoding="utf-8")
            temp.replace(self.state_file)
        self.active = work

    async def forward(self, method, target, body=None, headers=None, **options):
        url = URL(self.origin + target, encoded=True)
        async with self.client.request(method, url, data=body, headers=headers,
                                       allow_redirects=False, **options) as resp:
            keep = ("Content-Type", "Cache-Control", "Content-Disposition", "Location",
                    "ETag", "Last-Modified", "Content-Range", "Accept-Ranges")
            response_headers = {k: resp.headers[k] for k in keep if k in resp.headers}
            response_body = await resp.read()
            if (method == "GET" and url.raw_path in QUESTION_PAGES
                    and resp.status == 200 and resp.content_type == "text/html"):
                question_page = question_page_with_busy_notice(response_body)
                if question_page is not None:
                    response_body = question_page
                    response_headers["Cache-Control"] = "no-store"
                    response_headers.pop("ETag", None)
                    response_headers.pop("Last-Modified", None)
            return web.Response(status=resp.status, headers=response_headers, body=response_body)

    async def active_finished(self):
        work = self.active
        if work is None:
            return True
        if work.kind == "job" and work.id:
            # The job lives in the uploaded dataset's child server when src is present.
            query = {"id": work.id, "since": sys.maxsize}
            if work.src:
                query["src"] = work.src
            target = "/api/job?" + urlencode(query)
        elif work.kind == "upload" and work.id:
            target = "/api/uploads"
        else:
            raise UnknownJobStatus()

        resp = await self.forward("GET", target, timeout=ClientTimeout(total=5))
        data = json_object(resp.body)
        if work.kind == "job" and not work.src and resp.status == 404 and data.get("error") == "작업 없음":
            # Jobs live in the AAR process. A missing ID in a replacement child
            # server is ambiguous because its previous process may still be alive.
            return True
        if resp.status != 200:
            raise UnknownJobStatus()
        if work.kind == "job":
            status = data.get("status")
            if status == "running":
                return False
            if status in ("done", "error", "cancelled"):
                return True
        elif isinstance(data.get("items"), list):
            for item in data["items"]:
                if isinstance(item, dict) and item.get("id") == work.id:
                    # A retry keeps status '준비됨' throughout and updates interp instead.
                    return item.get("status") in ("준비됨", "실패") and item.get("interp") != "해석 중"
        raise UnknownJobStatus()

    async def cached_interp(self, payload, src):
        if not payload.get("id") or not payload.get("dataset"):
            return None
        query = {"id": payload["id"], "dataset": payload["dataset"], "src": src}
        resp = await self.forward("GET", "/api/explore/interp?" + urlencode(query), timeout=ClientTimeout(total=5))
        if resp.status == 200:
            try:
                cached = json_object(resp.body).get("interp")
            except ValueError:
                return None
            if cached:
                return web.json_response({"interp": cached}, headers={"Cache-Control": "no-store"})
        return None

    async def submit(self, target, path, src, body, headers):
        if self.submission.locked():
            return notice(429, BUSY)
        async with self.submission:
            try:
                if not await self.active_finished():
                    return notice(429, BUSY)
            except (UnknownJobStatus, ClientError, asyncio.TimeoutError, ValueError):
                return notice(503, UNCONFIRMED)

            self.remember(Work("pending"))
            try:
                resp = await self.forward("POST", target, body, headers)
            except ClientConnectorError:
                self.remember(None)  # No connection was made, so nothing was submitted.
                return notice(502, ORIGIN_DOWN)
            except (ClientError, asyncio.TimeoutError):
                LOG.error("Lost the submission acknowledgement. Check AAR and %s", self.state_file)
                return notice(503, UNCONFIRMED)

            # AAR returns validation/handler errors as JSON. A transport failure
            # inside its child proxy can also arrive as a 500 without a job ID.
            try:
                data = json_object(resp.body)
            except ValueError:
                data = {}
            error = data.get("error")
            child_job = src and path in JOBS
            validation_error = isinstance(error, str) and error.startswith(("ValueError:", "TypeError:", "KeyError:"))
            rejected = resp.status == 500 and error and (not child_job or validation_error)
            if 400 <= resp.status < 500 or rejected:
                self.remember(None)
                return resp
            if resp.status == 200:
                if path in UPLOADS and isinstance(data.get("id"), str) and data["id"]:
                    self.remember(Work("upload", data["id"]))
                    return resp
                if path in JOBS and isinstance(data.get("job"), str) and data["job"]:
                    self.remember(Work("job", data["job"], src))
                    return resp
                if path == "/api/explore/interp" and data.get("interp"):
                    self.remember(None)
                    return resp
            LOG.error("Unexpected submission response (%s). Check AAR and %s", resp.status, self.state_file)
            return notice(503, UNCONFIRMED)

    async def handle(self, request):
        target = "/" + request.rel_url.raw_path_qs.lstrip("/")
        parts = urlparse(target)
        path = parts.path
        # Match AAR's first non-empty value rule, including for uploads and child servers.
        params = {k: v[0] for k, v in parse_qs(parts.query).items()}
        forward_headers = ("Content-Type", "X-Filename", "Range", "If-None-Match", "If-Modified-Since")
        headers = {k: request.headers[k] for k in forward_headers if k in request.headers}
        try:
            body = await request.read() if request.can_read_body else None
        except web.HTTPRequestEntityTooLarge:
            return notice(413, "한 번에 50MB까지 보낼 수 있어요.")
        try:
            uses_ai = request.method == "POST" and path in AI_PATHS
            if uses_ai and path == "/api/uploads" and params.get("test") == "1":
                uses_ai = False
            if uses_ai and path in JOBS:
                try:
                    payload = json_object(body or b"{}")
                except ValueError:
                    return notice(400, "올바른 JSON 요청을 보내 주세요.")
                if path == "/api/query":
                    uses_ai = bool(payload.get("llm", True))
                elif path == "/api/explore/interp" and (self.active or self.submission.locked()):
                    cached = await self.cached_interp(payload, params.get("src", ""))
                    if cached is not None:
                        return cached
            if uses_ai:
                return await self.submit(target, path, params.get("src", ""), body, headers)
            return await self.forward(request.method, target, body, headers)
        except (ClientError, asyncio.TimeoutError):
            return notice(502, ORIGIN_DOWN)
        except OSError:
            LOG.exception("Cannot update the reservation in %s", self.state_file)
            return notice(503, UNCONFIRMED)


def make_app(aar_port, state_file):
    proxy = DemoProxy(aar_port, state_file)
    # Finish recording AAR's acknowledgement even if the visitor closes the tab.
    app = web.Application(client_max_size=50 * 1024**2 + 1, handler_args={"handler_cancellation": False})
    app.cleanup_ctx.append(proxy.session)
    app.router.add_route("*", "/{path:.*}", proxy.handle)
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8013, help="local port for Cloudflare Tunnel")
    parser.add_argument("--aar-port", type=int, default=8012, help="local AAR server port")
    args = parser.parse_args()
    if not all(1 <= port <= 65535 for port in (args.port, args.aar_port)):
        parser.error("ports must be in the range 1 to 65535")
    if args.port == args.aar_port:
        parser.error("the proxy and AAR must listen on different ports")
    state_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    state_file = state_dir / "aar-demo" / f"aar-{args.aar_port}.json"
    web.run_app(make_app(args.aar_port, state_file), host="127.0.0.1", port=args.port, access_log=None)
