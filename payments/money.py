"""Dinheiro sempre em centavos (int). Nenhum cálculo usa float."""
import re
from decimal import Decimal, ROUND_HALF_UP

_AMOUNT = re.compile(r"^\s*(?:R\$)?\s*(\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*(?:reais)?\s*$", re.I)


def parse_cents(text):
    """'R$ 1.234,56', '100', '99.90' -> centavos. Retorna None para qualquer texto ambíguo."""
    match = _AMOUNT.match(str(text or ""))
    if not match:
        return None
    number = match.group(1)
    if "," in number or re.fullmatch(r"\d{1,3}(?:\.\d{3})+", number):
        number = number.replace(".", "").replace(",", ".")
    return to_cents(Decimal(number))


def to_cents(value):
    """Converte número/texto em reais (ex.: resposta da API) para centavos."""
    return int((Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def reais(cents):
    return Decimal(cents) / 100


def brl(cents):
    sign = "-" if cents < 0 else ""
    whole, frac = divmod(abs(int(cents)), 100)
    return f"{sign}R$ {whole:,}".replace(",", ".") + f",{frac:02d}"
