"""Telegram delivery of approval requests and reports, and handling of the owner's button presses.

Security:
- The webhook must carry the secret token set with setWebhook (X-Telegram-Bot-Api-Secret-Token).
- The pressing Telegram user is mapped to a principal by principals.telegram_user_id; the database
  (decide_approval) then checks that this principal is the challenge owner. Nobody else can decide.
- The bot token comes from the environment (TELEGRAM_BOT_TOKEN) and is never logged.
Messages to the owner are in Arabic (project language rule); identifiers stay in English.
"""
from __future__ import annotations

import hmac
import logging
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)
API = "https://api.telegram.org"
CALLBACK_RE = re.compile(r"^ap:([0-9a-f-]{36}):([arn])$")
DECISIONS = {"a": "approved", "r": "rejected", "n": "needs_info"}
DECISION_AR = {"approved": "✅ تمت الموافقة", "rejected": "❌ تم الرفض", "needs_info": "❓ طُلبت معلومات إضافية"}
TYPE_AR = {
    "budget_increase": "زيادة ميزانية", "paid_subscription": "اشتراك مدفوع", "credential_access": "وصول لبيانات دخول",
    "financial_commitment": "التزام مالي", "contract": "عقد", "high_risk_action": "إجراء عالي المخاطر",
    "production_change": "تغيير في الإنتاج", "policy_exception": "استثناء من سياسة", "tool": "أداة", "skill": "مهارة",
    "permission": "صلاحية", "revenue_reinvestment": "إعادة استثمار فوق 50%",
}
# D-045: approving these records the decision only. The owner still sets the thing up himself
# (accounts, payment methods, contracts are in his name); no agent or platform does it for him.
OWNER_ACTION_TYPES = {"credential_access", "paid_subscription", "financial_commitment", "contract"}
OWNER_ACTION_AR = (
    "📌 الموافقة سُجّلت، لكن التنفيذ يحتاجك أنت:\n"
    "الطلب: {resource}\n\n"
    "لا يُنشئ أي وكيل أو المنصة حساباً أو يدفع أو يوقّع باسمك. إن أردت المضي فيه:\n"
    "1. أنشئ الحساب أو الاشتراك بنفسك، بهويتك وحساب أرباحك.\n"
    "2. لا ترسل كلمات مرور في تيليجرام أو في المحادثة.\n"
    "3. أخبرني عند الانتهاء لأربطه بالوكيل {code} بصلاحية محدودة.\n"
    "وإلى أن تفعل، يعمل الوكيل على ما لا يعتمد عليه.")
MAX_TEXT = 4000   # Telegram limit is 4096 characters
POST_CALLBACK_RE = re.compile(r"^mp:([0-9a-f-]{36}):([pr])$")
POST_DECISIONS = {"p": "published", "r": "rejected"}
POST_DECISION_AR = {"published": "✅ تم النشر", "rejected": "❌ مرفوض"}


def format_post(p: dict[str, Any], agent_code: str) -> str:
    lines = [f"📣 منشور تسويقي من الوكيل {agent_code}",
             f"القناة: {p['channel']}" + (f" ({p['target']})" if p.get("target") else ""),
             f"الهدف: {p['goal']}", "", "النص (انسخه كما هو):", "", p["content"]]
    if p.get("link_url") and p["link_url"] not in p["content"]:
        lines += ["", f"الرابط: {p['link_url']}"]
    lines += ["", "انشره بنفسك على حساب المتجر في هذه القناة ثم اضغط «نشرته»، أو اضغط «رفض»."]
    return "\n".join(lines)


def post_keyboard(post_id: str) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "✅ نشرته", "callback_data": f"mp:{post_id}:p"},
                                 {"text": "❌ رفض", "callback_data": f"mp:{post_id}:r"}]]}


class TelegramAPI(Protocol):
    def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class TelegramClient:
    def __init__(self, token: str, *, http: httpx.Client | None = None):
        if not token:
            raise ValueError("TELEGRAM_BOT_TOKEN is not set")
        self._token = token
        self._http = http or httpx.Client(timeout=15)

    def call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        r = self._http.post(f"{API}/bot{self._token}/{method}", json=payload)
        data = r.json()
        if not data.get("ok"):
            # Never include the URL (it contains the token) in errors or logs.
            raise RuntimeError(f"telegram {method} failed: {data.get('error_code')} {data.get('description')}")
        return data["result"]


def _money(v: Any) -> str:
    return "—" if v is None else f"{Decimal(v):,.2f}$"


def format_approval(r: dict[str, Any], agent_code: str, budget_available: Any = None) -> str:
    alts = "، ".join(r.get("alternatives") or []) or "—"
    roi = r.get("expected_roi")
    lines = [
        f"🔔 طلب موافقة من الوكيل {agent_code}",
        f"النوع: {TYPE_AR.get(r['request_type'], r['request_type'])}",
        f"المطلوب: {r['requested_resource']}" + (f" ({r['requested_permission_code']})" if r.get("requested_permission_code") else ""),
        f"السبب: {r['business_justification']}",
        f"القيد الحالي: {r['current_limitation']}",
        f"التكلفة المتوقعة: {_money(r['expected_cost_usd'])}",
        f"العائد المتوقع: {_money(r.get('expected_benefit_usd'))} ({r['expected_benefit']})",
    ]
    if roi is not None:
        lines.append(f"العائد على الاستثمار المتوقع: {Decimal(roi):.2f}x")
    if budget_available is not None:
        lines.append(f"الرصيد المتاح للوكيل الآن: {_money(budget_available)}")
    lines += [
        f"البدائل: {alts}",
        f"المخاطرة: {r['risk_level']}/5 – {r['risk_assessment']}",
        f"مدة التنفيذ: {r['expected_implementation_time']}",
        f"أثر الرفض: {r['rejection_consequences']}",
        f"ينتهي الطلب: {r['expires_at']:%Y-%m-%d %H:%M} UTC",
        f"المعرّف: {r['id']}",
    ]
    text = "\n".join(lines)
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 1] + "…"


def approval_keyboard(request_id: str) -> dict[str, Any]:
    return {"inline_keyboard": [[
        {"text": "✅ موافقة", "callback_data": f"ap:{request_id}:a"},
        {"text": "❌ رفض", "callback_data": f"ap:{request_id}:r"},
        {"text": "❓ معلومات أكثر", "callback_data": f"ap:{request_id}:n"},
    ]]}


@dataclass
class TelegramSettings:
    webhook_secret: str
    owner_chat_id: int | None = None   # defaults to the owner principal's telegram_user_id


class ApprovalBot:
    def __init__(self, db, api: TelegramAPI, settings: TelegramSettings):
        self.db, self.api, self.settings = db, api, settings
        self._system = db.system_principal()

    # ---------------------------------------------------------------- outbound
    def _owner_chat(self, c, challenge_id) -> int | None:
        if self.settings.owner_chat_id:
            return self.settings.owner_chat_id
        return c.execute("select owner_telegram_chat(%s) as v", (challenge_id,)).fetchone()["v"]

    def notify_pending(self) -> int:
        """Send every pending, not yet delivered approval request to the owner. Returns how many were sent."""
        sent = 0
        with self.db.session(self._system) as c:
            rows = c.execute("select r.*, a.code as agent_code, b.id as budget_id from approval_requests r "
                             "join agents a on a.id=r.agent_id left join budgets b on b.agent_id=r.agent_id "
                             "where r.status='pending' and r.notified_at is null and r.expires_at > now() "
                             "order by r.created_at").fetchall()
            for r in rows:
                chat = self._owner_chat(c, r["challenge_id"])
                if chat is None:
                    log.warning("no owner Telegram chat configured; approval %s not delivered", r["id"])
                    continue
                avail = (c.execute("select budget_available(%s) as v", (r["budget_id"],)).fetchone()["v"]
                         if r["budget_id"] else None)
                msg = self.api.call("sendMessage", {"chat_id": chat, "text": format_approval(r, r["agent_code"], avail),
                                                    "reply_markup": approval_keyboard(str(r["id"]))})
                c.execute("select mark_approval_notified(%s,%s,%s)", (r["id"], chat, msg["message_id"]))
                sent += 1
        return sent

    def notify_marketing_posts(self, skip_x: bool = False) -> int:
        """Send every new marketing post proposal to the owner. Returns how many were sent.
        skip_x: X posts are published automatically (D-050), so they are not sent to the owner."""
        from apc.engines.x_publisher import is_x_channel
        sent = 0
        with self.db.session(self._system) as c:
            rows = c.execute("select m.*, a.code as agent_code from marketing_posts m join agents a on a.id=m.agent_id "
                             "where m.status='pending' and m.notified_at is null order by m.created_at").fetchall()
            for r in rows:
                if skip_x and is_x_channel(r["channel"]):
                    continue
                chat = self._owner_chat(c, r["challenge_id"])
                if chat is None:
                    continue
                msg = self.api.call("sendMessage", {"chat_id": chat, "text": format_post(r, r["agent_code"])[:MAX_TEXT],
                                                    "reply_markup": post_keyboard(str(r["id"]))})
                c.execute("update marketing_posts set notified_at=now(), owner_message=%s where id=%s",
                          (f"{chat}:{msg['message_id']}", r["id"]))
                sent += 1
        return sent

    def send_report(self, report_id: str) -> None:
        with self.db.session(self._system) as c:
            rep = c.execute("select * from reports where id=%s", (report_id,)).fetchone()
            chat = self._owner_chat(c, rep["challenge_id"])
            if chat is None:
                return
            text = f"{rep['title']}\n\n{rep['content_md']}"
            self.api.call("sendMessage", {"chat_id": chat, "text": text[:MAX_TEXT]})
            c.execute("select mark_report_delivered(%s)", (report_id,))

    def notify_owner(self, challenge_id, text: str) -> None:
        """A plain notice to the owner (e.g. a new verified sale)."""
        with self.db.session(self._system) as c:
            chat = self._owner_chat(c, challenge_id)
        if chat is not None:
            self.api.call("sendMessage", {"chat_id": chat, "text": text[:MAX_TEXT]})

    # ---------------------------------------------------------------- inbound
    def verify_secret(self, header_value: str | None) -> bool:
        return bool(header_value) and hmac.compare_digest(header_value, self.settings.webhook_secret)

    def _owner_action_notice(self, principal_id, request_id: str, chat_id) -> None:
        if not chat_id:
            return
        with self.db.session(principal_id) as c:
            r = c.execute("select r.request_type, r.requested_resource, a.code from approval_requests r "
                          "join agents a on a.id=r.agent_id where r.id=%s", (request_id,)).fetchone()
        if r and r["request_type"] in OWNER_ACTION_TYPES:
            text = OWNER_ACTION_AR.format(resource=(r["requested_resource"] or "")[:600], code=r["code"])
            self.api.call("sendMessage", {"chat_id": chat_id, "text": text[:MAX_TEXT]})

    def handle_update(self, update: dict[str, Any]) -> dict[str, Any]:
        cq = update.get("callback_query")
        if not cq:
            return {"handled": False}
        pm = POST_CALLBACK_RE.match(cq.get("data") or "")
        if pm:
            return self._handle_post(cq, pm.group(1), POST_DECISIONS[pm.group(2)])
        m = CALLBACK_RE.match(cq.get("data") or "")
        if not m:
            self.api.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "زر غير معروف"})
            return {"handled": False}
        request_id, decision = m.group(1), DECISIONS[m.group(2)]
        tg_user = cq.get("from", {}).get("id")
        with self.db.session(self._system) as c:
            p = c.execute("select principal_for_telegram(%s) as id", (tg_user,)).fetchone()
        if p is None or p["id"] is None:
            log.warning("approval button pressed by unknown Telegram user %s", tg_user)
            self.api.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "غير مصرّح لك"})
            return {"handled": True, "ok": False, "reason": "unknown user"}
        msg = cq.get("message") or {}
        ref = f"{msg.get('chat', {}).get('id')}:{msg.get('message_id')}"
        try:
            with self.db.session(p["id"]) as c:
                c.execute("select decide_approval(%s,%s,'telegram',%s,%s)",
                          (request_id, decision, "via Telegram", ref))
        except Exception as e:  # noqa: BLE001 - report the database's reason back to the owner
            reason = getattr(getattr(e, "diag", None), "message_primary", None) or str(e)
            self.api.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": f"لم يُنفَّذ: {reason}"[:190]})
            return {"handled": True, "ok": False, "reason": reason}
        self.api.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": DECISION_AR[decision]})
        if decision == "approved":
            self._owner_action_notice(p["id"], request_id, msg.get("chat", {}).get("id"))
        if msg.get("message_id"):
            self.api.call("editMessageText", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                              "text": (msg.get("text") or "")[: MAX_TEXT - 40] + f"\n\n{DECISION_AR[decision]}"})
        return {"handled": True, "ok": True, "decision": decision}

    def _handle_post(self, cq: dict[str, Any], post_id: str, decision: str) -> dict[str, Any]:
        tg_user = cq.get("from", {}).get("id")
        with self.db.session(self._system) as c:
            p = c.execute("select principal_for_telegram(%s) as id", (tg_user,)).fetchone()
        if p is None or p["id"] is None:
            self.api.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "غير مصرّح لك"})
            return {"handled": True, "ok": False, "reason": "unknown user"}
        msg = cq.get("message") or {}
        ref = f"{msg.get('chat', {}).get('id')}:{msg.get('message_id')}"
        try:
            with self.db.session(p["id"]) as c:
                c.execute("select decide_marketing_post(%s,%s,%s)", (post_id, decision, ref))
        except Exception as e:  # noqa: BLE001
            reason = getattr(getattr(e, "diag", None), "message_primary", None) or str(e)
            self.api.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": f"لم يُنفَّذ: {reason}"[:190]})
            return {"handled": True, "ok": False, "reason": reason}
        self.api.call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": POST_DECISION_AR[decision]})
        if msg.get("message_id"):
            self.api.call("editMessageText", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                              "text": (msg.get("text") or "")[: MAX_TEXT - 40] + f"\n\n{POST_DECISION_AR[decision]}"})
        return {"handled": True, "ok": True, "decision": decision}
