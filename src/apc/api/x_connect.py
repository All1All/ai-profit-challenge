"""Callback for connecting the store's X account (D-050, OAuth 2.0 + PKCE). The store site proxies
/x/callback here. The one-time `state` ties the browser redirect to a link the platform sent the owner."""
from __future__ import annotations

import html
import logging
from typing import Callable

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

from apc.engines.x_publisher import XAccount, XError

log = logging.getLogger(__name__)


def _page(title: str, body: str, status: int) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><html lang='ar' dir='rtl'><meta charset='utf-8'>"
                        f"<meta name='viewport' content='width=device-width,initial-scale=1'><title>{html.escape(title)}</title>"
                        f"<body style='font-family:system-ui;max-width:560px;margin:60px auto;padding:0 20px'>"
                        f"<h1>{html.escape(title)}</h1><p>{html.escape(body)}</p></body></html>",
                        status_code=status, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def mount_x_connect(app: FastAPI, account: XAccount, notify: Callable[[str], None] | None = None) -> None:
    @app.get("/x/oauth/callback", include_in_schema=False)
    def x_callback(state: str = "", code: str = "", error: str = ""):
        if error or not state or not code:
            return _page("لم يتم الربط", "ألغيت الموافقة أو الرابط ناقص. سيصلك رابط جديد في تيليجرام.", 400)
        try:
            handle = account.complete(state, code)
        except XError as e:
            log.warning("X connect failed: %s", e)
            return _page("لم يتم الربط", "الرابط مستخدم أو منتهي، أو رفضه X. سيصلك رابط جديد في تيليجرام.", 400)
        if notify:
            try:
                notify(f"✅ تم ربط حساب X للمتجر (@{handle}). منشورات X للوكلاء تُنشر الآن تلقائياً.")
            except Exception:   # the connection itself succeeded
                log.exception("telegram notice failed")
        return _page("تم ربط حساب X", f"الحساب @{handle} مربوط. يمكنك إغلاق هذه الصفحة.", 200)
