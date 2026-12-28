"""Servidor HTTP do webhook (roda dentro do bot). Responde rápido e processa em segundo plano."""
import asyncio
import logging

from aiohttp import web

from .rzmpay import valid_signature

log = logging.getLogger("pagamentos.webhook")
PATH = "/webhook/rzmpay"


def build_app(service, secret, on_event):
    """on_event(event_id): corrotina que processa o evento já gravado."""
    tasks = set()

    async def receive(request):
        raw = await request.read()
        if not valid_signature(secret, raw, request.headers.get("X-Webhook-Signature")):
            log.warning("Webhook recusado: assinatura inválida (origem %s).", request.remote)
            return web.Response(status=401)
        try:
            event_id = service.record_event(raw)
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            return web.Response(status=400)
        if event_id:
            task = asyncio.create_task(on_event(event_id))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return web.json_response({"received": True})

    async def health(_request):
        return web.json_response({"ok": True})

    app = web.Application(client_max_size=64 * 1024)
    app.router.add_post(PATH, receive)
    app.router.add_get("/health", health)
    return app


async def start(app, port):
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Webhook escutando na porta %s em %s", port, PATH)
    return runner
