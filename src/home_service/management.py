"""托管管理页及表单的共同输入和响应约束。"""

import secrets
from pathlib import Path
from typing import Annotated

from fastapi import Request
from fastapi.responses import HTMLResponse, Response
from pydantic import Field, ValidationError

Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")]


async def read_form(request, model, invalid):
    # 按实际流量限制长度，不信任 Content-Length。校验错误不得回显正文。
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 4096:
            return invalid(413)
        body.extend(chunk)
    types = request.headers.getlist("content-type")
    if len(types) != 1 or types[0].partition(";")[0].strip().lower() != "application/json":
        return invalid(415)
    try:
        return model.model_validate_json(body)
    except ValidationError:
        return invalid(400)


def management_page(request: Request, template: str):
    if request.scope["scheme"] != "https":
        return Response(status_code=403, headers={"Cache-Control": "no-store"})
    nonce = secrets.token_urlsafe(24)
    page = Path(__file__).with_name(template).read_text(encoding="utf-8")
    return HTMLResponse(page.replace("__NONCE__", nonce), headers={
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
        "Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        ),
    })
