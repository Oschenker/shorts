import json
import time
from logging import getLogger

from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt

from shorts.handlers import handle_callback, handle_photo, handle_start, handle_text

logger = getLogger(__name__)

@method_decorator(csrf_exempt, name="dispatch")
class WebhookView(View):

    def post(self, request, *args, **kwargs):
        update = json.loads(request.body.decode("utf-8"))

        for k,v in update.items():
            logger.debug(f"{k}:{v}")
        match update:
            case {"message": {"text": "/start", **msg}}:
                handle_start(msg)
            case {"message": {"photo": [*photos], **msg}}:
                handle_photo(msg, photos[-1])
            case {"message": {"text": text, **msg}}:
                handle_text(msg, text)
            case {"callback_query": {"id": cb_id, "data": data, "message": {"chat": {"id": chat_id}}, **cb}}:
                t0 = time.perf_counter()
                logger.debug(f"CB [{data}] total time: {time.perf_counter() - t0:.3f}s", flush=True)
                handle_callback(cb_id, chat_id, cb.get("from", {}), data)

        return HttpResponse(status=200)

    def get(self, request, *args, **kwargs):
        return HttpResponse(status=200)
