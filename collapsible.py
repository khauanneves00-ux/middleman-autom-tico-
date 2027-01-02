"""Seção expansível nativa do Discord (Collapsible, tipo 24).

O discord.py ainda não tem esse componente, então ele é enviado no formato da API:
https://docs.discord.com/developers/components/reference#collapsible
Abrir e fechar acontece só no aplicativo do usuário; o bot não recebe interação.
"""
import discord
from discord.enums import try_enum

TYPE = 24


class Collapsible(discord.ui.Item):
    def __init__(self, label, content):
        super().__init__()
        self.label = label  # texto simples, até 100 caracteres
        self.content = discord.ui.TextDisplay(content)

    @property
    def type(self):
        return try_enum(discord.ComponentType, TYPE)

    @property
    def width(self):
        return 5

    @property
    def _total_count(self):
        return 2  # o próprio componente e o texto dentro dele

    def _is_v2(self):
        return True

    def to_component_dict(self):
        return {"type": TYPE, "items": [
            {"label": self.label, "expanded": False, "components": [self.content.to_component_dict()]}]}
