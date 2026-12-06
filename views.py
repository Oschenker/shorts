import json
import threading
from logging import getLogger

from django.db import close_old_connections
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from shorts.handlers import (
    handle_callback,
    handle_inline_query,
    handle_photo,
    handle_start,
    handle_text,
)

logger = getLogger(__name__)


def _dispatch_update(update: dict):
    try:
        close_old_connections()
        match update:
            case {"message": {"text": "/start", **msg}}:
                handle_start(msg)
            case {"message": {"photo": [*photos], **msg}}:
                handle_photo(msg, photos[-1])
            case {"message": {"text": text, **msg}}:
                handle_text(msg, text)
            case {"callback_query": {"id": cb_id, "data": data, "message": {"chat": {"id": chat_id}}, **cb}}:
                handle_callback(cb_id, chat_id, cb.get("from", {}), data)
            case {"inline_query": {"id": iq_id, "query": q, "from": from_user}}:
                handle_inline_query(iq_id, from_user, q)
    except Exception:
        import traceback
        print(f"WEBHOOK WORKER ERROR:\n{traceback.format_exc()}", flush=True)
    finally:
        close_old_connections()


@method_decorator(csrf_exempt, name="dispatch")
class WebhookView(View):

    def post(self, request, *args, **kwargs):
        try:
            update = json.loads(request.body.decode("utf-8"))
            logger.debug(update)
            threading.Thread(target=_dispatch_update, args=(update,)).start()
        except Exception:
            import traceback
            logger.debug(traceback.format_exc(), flush=True)
        return HttpResponse(status=200)

    def get(self, request, *args, **kwargs):
        return HttpResponse(status=200)

