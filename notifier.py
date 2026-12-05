"""
Synchronous Telegram helpers for code that runs outside the bot's event loop
(Flask request handlers and the scheduler thread).

A fresh Bot instance is created per call so that no httpx client is shared
across event loops.
"""
import asyncio
import base64
import json
import logging
import os
import threading
from urllib.parse import urlparse

import telegram

from database import session, NotificationLog, Employee, PushSubscription

try:
    from pywebpush import webpush, WebPushException
    from py_vapid import Vapid02 as Vapid
except ImportError:  # pragma: no cover - dependency missing in a broken install
    webpush = None
    WebPushException = Exception
    Vapid = None

logger = logging.getLogger(__name__)


def _token():
    return os.getenv("TELEGRAM_BOT_TOKEN")


def _run(coro_factory):
    """Run an async bot operation from a synchronous context."""
    token = _token()
    if not token:
        logger.warning("TELEGRAM_BOT_TOKEN not set; notification skipped.")
        return None

    async def runner():
        bot = telegram.Bot(token=token)
        async with bot:
            return await coro_factory(bot)

    try:
        return asyncio.run(runner())
    except RuntimeError:
        # Already inside a running loop (rare): use a dedicated loop.
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(runner())
        finally:
            loop.close()


def run_in_background(fn, *args, **kwargs):
    """
    Run a (Telegram) notification job without making the web request wait.
    Errors are logged, never raised. NOTIFY_SYNC=1 runs it inline (tests).
    """
    def job():
        try:
            fn(*args, **kwargs)
        except Exception as e:
            logger.error("Background notification failed: %s", e)
        finally:
            session.remove()

    if os.getenv("NOTIFY_SYNC") == "1":
        job()
        return
    import threading
    threading.Thread(target=job, daemon=True, name="notify").start()


def send_many(chat_ids, text) -> int:
    """Send the same text to several Telegram chats, skipping employees without Telegram."""
    return sum(1 for cid in chat_ids if cid and send_message(cid, text))


def send_message(chat_id, text) -> bool:
    if not chat_id:
        return False
    try:
        _run(lambda bot: bot.send_message(chat_id=chat_id, text=text))
        logger.info("Notification sent to %s: %s", chat_id, text[:60])
        return True
    except Exception as e:
        logger.error("Failed to send notification to %s: %s", chat_id, e)
        return False


def notify_managers(text, exclude_telegram_id=None) -> int:
    managers = session.query(Employee).filter_by(is_manager=True, status='approved').all()
    sent = 0
    for m in managers:
        if exclude_telegram_id and m.telegram_id == exclude_telegram_id:
            continue
        if send_message(m.telegram_id, text):
            sent += 1
    return sent


def finalize_leave_notifications(req_id: int, text: str) -> None:
    """
    Replace the manager messages (with approve/reject buttons) logged for a
    leave request by a final text, then forget the logs. Falls back to a
    plain broadcast to managers when no logs exist.
    """
    logs = session.query(NotificationLog).filter_by(request_type='leave', target_id=req_id).all()
    if not logs:
        notify_managers(text)
        return

    async def edit_all(bot):
        for log in logs:
            try:
                await bot.edit_message_text(
                    chat_id=log.manager_telegram_id, message_id=log.message_id, text=text
                )
            except Exception as e:
                logger.warning("Could not edit manager message %s: %s", log.message_id, e)
                try:
                    await bot.send_message(chat_id=log.manager_telegram_id, text=text)
                except Exception as e2:
                    logger.error("Could not notify manager %s: %s", log.manager_telegram_id, e2)

    try:
        _run(edit_all)
    except Exception as e:
        logger.error("finalize_leave_notifications failed: %s", e)
    finally:
        try:
            session.query(NotificationLog).filter_by(request_type='leave', target_id=req_id).delete()
            session.commit()
        except Exception:
            session.rollback()


# --------------------------------------------------------------------------
# Web push (browser / phone notifications for the employee portal)
# --------------------------------------------------------------------------
# Only real push services are contacted, so a crafted "subscription" cannot make
# the server send requests to arbitrary hosts.
PUSH_SERVICE_HOSTS = (
    'fcm.googleapis.com',            # Chrome / Android / Edge (Chromium)
    'android.googleapis.com',
    'push.services.mozilla.com',     # Firefox
    'push.apple.com',                # Safari / iPhone (web.push.apple.com)
    'notify.windows.com',            # legacy Edge
)

_vapid_lock = threading.Lock()
_vapid_cache = None


def is_allowed_push_endpoint(endpoint) -> bool:
    try:
        url = urlparse(endpoint or '')
    except ValueError:
        return False
    host = (url.hostname or '').lower()
    return url.scheme == 'https' and any(host == h or host.endswith('.' + h) for h in PUSH_SERVICE_HOSTS)


def _generate_vapid_pem():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def _vapid():
    """The server's VAPID key pair, created once and stored in the database."""
    global _vapid_cache
    with _vapid_lock:
        if _vapid_cache is None:
            from database import get_or_create_setting
            pem = get_or_create_setting('vapid_private_pem', _generate_vapid_pem)
            _vapid_cache = Vapid.from_pem(pem.encode())
        return _vapid_cache


def vapid_public_key() -> str:
    """Public key in the URL-safe base64 form browsers expect as applicationServerKey."""
    from cryptography.hazmat.primitives import serialization
    raw = _vapid().public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def _vapid_subject() -> str:
    subject = os.getenv('VAPID_SUBJECT') or os.getenv('RENDER_EXTERNAL_URL')
    if subject and (subject.startswith('mailto:') or subject.startswith('https://')):
        return subject
    return 'mailto:admin@leave-bot.invalid'


def send_push(employee_ids, body, title='نظام الإجازات', url='/me', tag=None) -> int:
    """
    Deliver a notification to every registered device of the given (active)
    employees. Expired subscriptions are removed. Returns the number delivered.
    """
    ids = sorted({i for i in employee_ids if i})
    if not ids or webpush is None:
        return 0
    subs = (
        session.query(PushSubscription)
        .join(Employee, Employee.id == PushSubscription.employee_id)
        .filter(PushSubscription.employee_id.in_(ids), Employee.status == 'approved')
        .all()
    )
    if not subs:
        return 0
    payload = json.dumps({'title': title, 'body': body, 'url': url, 'tag': tag}, ensure_ascii=False)
    vapid = _vapid()
    sent, dead = 0, []
    for sub in subs:
        if not is_allowed_push_endpoint(sub.endpoint):
            dead.append(sub)
            continue
        try:
            webpush(
                subscription_info={'endpoint': sub.endpoint, 'keys': {'p256dh': sub.p256dh, 'auth': sub.auth}},
                data=payload,
                vapid_private_key=vapid,
                vapid_claims={'sub': _vapid_subject()},
                ttl=24 * 3600,
                timeout=10,
                headers={'Urgency': 'high'},
            )
            sent += 1
        except WebPushException as e:
            status = getattr(getattr(e, 'response', None), 'status_code', None)
            if status in (404, 410):
                dead.append(sub)  # the browser unsubscribed or the subscription expired
            else:
                logger.warning("Web push to employee %s failed (%s): %s", sub.employee_id, status, e)
        except Exception as e:
            logger.warning("Web push to employee %s failed: %s", sub.employee_id, e)
    if dead:
        for sub in dead:
            session.delete(sub)
        session.commit()
    return sent


def push(employee_ids, body, title='نظام الإجازات', url='/me', tag=None):
    """Send a web push notification in the background."""
    ids = [i for i in employee_ids if i]
    if ids:
        run_in_background(send_push, ids, body, title=title, url=url, tag=tag)


def manager_ids(exclude_employee_id=None):
    managers = session.query(Employee).filter_by(is_manager=True, status='approved').all()
    return [m.id for m in managers if m.id != exclude_employee_id]
