"""Cliente da API RZMPay. Só usa o que está em https://docs.rzmpay.com/.

Regras da documentação respeitadas aqui:
- os POST não são idempotentes: nunca são repetidos após timeout, erro de rede ou 5xx;
- 429 significa "não processado": espera o Retry-After e tenta de novo;
- timeout de pelo menos 40 segundos.
"""
import asyncio
import hashlib
import hmac
import json
import logging
from decimal import Decimal

import aiohttp

log = logging.getLogger("pagamentos.rzmpay")
BASE_URL = "https://api.rzmpay.com/api/v1"


class APIError(Exception):
    """A API respondeu recusando o pedido."""
    def __init__(self, status, message, payload=None):
        super().__init__(f"HTTP {status}: {message}")
        self.status, self.message, self.payload = status, message, payload or {}


class UncertainError(Exception):
    """Sem resposta confiável (timeout, rede, 5xx): o pedido PODE ter sido executado."""


def valid_signature(secret, raw_body: bytes, signature):
    """X-Webhook-Signature = HMAC-SHA256 hexadecimal do corpo bruto, com o token da credencial."""
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), str(signature).strip().lower().encode("utf-8", "replace"))


class RZMPayClient:
    def __init__(self, token, client_id="", base_url=BASE_URL, timeout=45):
        self.token, self.client_id = token, client_id
        self.base_url = base_url.rstrip("/")
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        self._session = None

    async def close(self):
        if self._session:
            await self._session.close()

    async def _send(self, method, path, body=None, params=None):
        """Uma única chamada HTTP. Retorna (status, headers, texto). Substituída nos testes."""
        if not self._session or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=self.timeout)
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        if self.client_id:
            headers["X-Client-ID"] = self.client_id
        async with self._session.request(method, self.base_url + path, json=body, params=params,
                                         headers=headers, allow_redirects=False) as response:
            return response.status, response.headers, await response.text()

    async def request(self, method, path, body=None, params=None):
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                status, headers, text = await self._send(method, path, body, params)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                if method == "GET" and attempt < attempts:
                    await asyncio.sleep(attempt)
                    continue
                raise UncertainError(f"{method} {path}: {type(exc).__name__}") from None
            try:
                payload = json.loads(text, parse_float=Decimal)
            except ValueError:
                payload = None
            log.info("%s %s -> HTTP %s", method, path, status)
            if status == 429 and attempt < attempts:
                await asyncio.sleep(min(int(headers.get("Retry-After") or 5), 60))
                continue
            if status >= 500 and method == "GET" and attempt < attempts:
                await asyncio.sleep(attempt)
                continue
            if 200 <= status < 300 and isinstance(payload, dict) and payload.get("success"):
                return payload
            message = str((payload or {}).get("message") or "resposta inesperada da gateway")[:300]
            errors = (payload or {}).get("errors")
            if isinstance(errors, dict):
                message = " ".join(str(v[0]) for v in errors.values() if v)[:300] or message
            # 503 é a recusa documentada de "cobrança temporariamente indisponível".
            if (status >= 500 and status != 503) or payload is None and status < 400:
                raise UncertainError(f"{method} {path}: HTTP {status}")
            raise APIError(status, message, payload)

    async def create_pix(self, *, amount: Decimal, payer_name, payer_email, payer_cpf, description, expires_in_minutes=30):
        return (await self.request("POST", "/payments/pix", {
            "amount": float(amount),  # só serialização JSON; o cálculo é feito em centavos
            "payer_name": payer_name, "payer_email": payer_email, "payer_cpf": payer_cpf,
            "description": description, "expires_in_minutes": expires_in_minutes,
            "splits": [],  # o valor fica na conta até o comprador confirmar o recebimento
        }))["data"]

    async def get_payment(self, uuid):
        return (await self.request("GET", f"/payments/{uuid}"))["data"]

    async def list_pix(self, start_date):
        return (await self.request("GET", "/transactions",
                                   params={"type": "pix", "start_date": start_date, "per_page": "100"}))["data"]

    async def cashout(self, *, amount: Decimal, pix_key, pix_key_type):
        return (await self.request("POST", "/cashout/pix", {
            "amount": float(amount), "pix_key": pix_key, "pix_key_type": pix_key_type}))["withdrawal"]

    async def get_cashout(self, withdrawal_id):
        return (await self.request("GET", f"/cashout/pix/{int(withdrawal_id)}"))["withdrawal"]

    async def balance(self):
        return (await self.request("GET", "/balance"))["data"]

    async def get_med(self, med_id):
        return (await self.request("GET", f"/med/{int(med_id)}"))["data"]

    async def list_med(self):
        return (await self.request("GET", "/med", params={"per_page": "100"}))["data"]
