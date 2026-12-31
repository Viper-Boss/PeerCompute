"""The seller's console: a page in the browser in front of the admin port of a provider on this computer.

It reads the admin token from the private folder and uses it for the few requests below, and for nothing else. The
page never gets it.
"""

from pathlib import Path

import httpx
from fastapi import Body, FastAPI

from .local import load_or_create_token
from .webui import REFUSALS, Problem, new_app

POSTS = {
    "pause": "/pause", "resume": "/resume", "price": "/owner/price", "idle": "/owner/idle",
    "idle-allow": "/owner/idle/allow", "idle-revoke": "/owner/idle/revoke", "publish": "/owner/publish",
    "limits": "/limits", "withdraw": "/owner/withdraw", "recover": "/recovery/settle", "appeal": "/owner/appeal", "fleet": "/owner/fleet",
    "collect": "/owner/collect", "case": "/owner/case", "case-check": "/owner/case/check", "case-evidence": "/owner/case/evidence",
}


UNSURE = "这次操作可能已经生效，也可能还没有。待核实：请先核对现在的状态，不要重复操作。"


class Console:
    def __init__(self, home: Path, admin_port: int, client=None):
        self._home, self._base = home, f"http://127.0.0.1:{admin_port}"
        self._http = client or httpx.Client(timeout=90, follow_redirects=False, trust_env=False)

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {load_or_create_token(self._home)}"}
        asked = method != "GET"  # for something that has an effect, so without a clear answer nobody knows whether it did
        try:
            response = self._http.request(method, self._base + path, headers=headers, json=body)
        except httpx.HTTPError as error:
            if asked and not isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)):
                raise Problem("provider_silent", "没有收到卖家程序的回应，" + UNSURE, 503, unsure=True) from None
            raise Problem("provider_down", "连不上卖家程序。请确认 provider run 正在运行，管理端口也一致。", 503) from None
        try:
            said = response.json()
        except ValueError:
            said = None
        if response.status_code == 200:
            if isinstance(said, dict) and "error" not in said:
                return said
            raise Problem("provider_failed", "卖家程序出错了，请查看它的终端。" + (UNSURE if asked else ""), 502, unsure=asked)
        if response.status_code == 401:
            raise Problem("wrong_folder", "这个文件夹不属于正在运行的卖家程序。请检查 --home。", 409)
        if response.status_code == 404:
            raise Problem("old_provider", "卖家程序是旧版本，请更新后重启。", 409)
        raw_code = said.get("error") if isinstance(said, dict) else None
        if isinstance(said, dict) and "error" in said and not isinstance(raw_code, str):
            raise Problem("provider_failed", "卖家程序出错了，请查看它的终端。" + (UNSURE if asked else ""), 502, unsure=asked)
        code = raw_code if isinstance(raw_code, str) else None
        if response.status_code == 422 and code == "invalid":
            raise Problem("bad_settings", REFUSALS["bad_settings"], 422)
        if code == "chain_unavailable":
            raise Problem("chain_unavailable", "卖家程序暂时没有得到测试链的回应" + ("，" + UNSURE if asked else "。请稍后刷新。"), 503, unsure=asked)
        if response.status_code == 503 and (method, path, code) == ("POST", "/resume", "still_paused"):
            raise Problem(code, REFUSALS[code], 409)
        if not (400 <= response.status_code < 500):
            # No refusal: something may have been done before it broke.
            raise Problem("provider_failed", "卖家程序出错了，请查看它的终端。" + (UNSURE if asked else ""), 502, unsure=asked)
        raise Problem(code if code in REFUSALS else "refused", REFUSALS.get(code, "卖家程序没有接受这次操作。"), 409)

    def state(self) -> dict:
        return {"status": self.call("GET", "/status"), "owner": self.call("GET", "/owner")}


def console_app(console: Console) -> FastAPI:
    app = new_app({"/": "console.html", "/static/ui.css": "ui.css", "/static/ui.js": "ui.js",
                   "/static/console.js": "console.js", "/static/case.js": "case.js"})

    @app.get("/api/state")
    def state():
        return console.state()

    @app.get("/api/cases")
    def cases():
        return console.call("GET", "/owner/cases")

    def forward(name: str, path: str) -> None:
        @app.post(f"/api/{name}")
        def post(body: dict | None = Body(None)):
            return console.call("POST", path, body or {})

    for name, path in POSTS.items():
        forward(name, path)
    return app
