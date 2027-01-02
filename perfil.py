"""/perfil: imagem com os números do membro, desenhada sobre assets/perfil/base.png.

Nada é guardado à parte: tudo é calculado na hora a partir das negociações registradas
(PaymentService.profile_stats).
"""
import asyncio
import io
import logging
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import discord
from discord import app_commands
from PIL import Image, ImageDraw, ImageFont

from payments import ui as payments
from payments.money import brl

log = logging.getLogger("perfil")

ASSETS = Path(__file__).resolve().parent / "assets" / "perfil"
BRASILIA = timezone(timedelta(hours=-3))
WHITE, LILAC, PURPLE = (255, 255, 255), (196, 160, 240), (170, 10, 255)
AVATAR_CENTER, AVATAR_RADIUS = (204, 318), 126  # em pixels da imagem base


def month_start(now=None):
    """Primeiro instante do mês atual no horário de Brasília, em UTC (como as datas do banco)."""
    local = (now or datetime.now(timezone.utc)).astimezone(BRASILIA)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat()


@lru_cache(maxsize=64)
def font(size, weight):
    face = ImageFont.truetype(str(ASSETS / "Inter.ttf"), size)
    face.set_variation_by_axes([32, weight])  # tamanho óptico, peso
    return face


def printable(value):
    """Troca letras "enfeitadas" pelas normais e tira o que a fonte não desenha (emojis, por exemplo)."""
    face = font(32, 400)
    missing = bytes(face.getmask("\U0010fffd"))
    chars = (c for c in unicodedata.normalize("NFKC", value) if c.isprintable())
    return "".join(c for c in chars if c.isspace() or bytes(face.getmask(c)) != missing).strip()


def write(draw, scale, x, baseline, value, size, weight, colour, max_width):
    """Posições na escala 1600x900; textos longos diminuem até caber e, no limite, são cortados."""
    size, max_width = round(size * scale), max_width * scale
    minimum = round(size * 0.55)
    while size > minimum and font(size, weight).getlength(value) > max_width:
        size -= 1
    face = font(size, weight)
    if face.getlength(value) > max_width:
        while value and face.getlength(value + "…") > max_width:
            value = value[:-1]
        value += "…"
    draw.text((x * scale, baseline * scale), value, font=face, fill=colour, anchor="ls")


def render(display_name, username, avatar, stats):
    """Devolve o PNG do perfil. `avatar` são os bytes da foto, ou None."""
    image = Image.open(ASSETS / "base.png").convert("RGB")
    if avatar:
        mask = Image.open(ASSETS / "mascara_foto.png").convert("L")
        photo = Image.open(io.BytesIO(avatar)).convert("RGBA").resize(mask.size, Image.LANCZOS)
        backdrop = Image.new("RGBA", mask.size, (14, 10, 20, 255))
        backdrop.alpha_composite(photo)
        image.paste(backdrop.convert("RGB"), tuple(c - AVATAR_RADIUS for c in AVATAR_CENTER), mask)

    draw = ImageDraw.Draw(image)
    scale = image.width / 1600
    rank = lambda position: f"#{position}" if position else "-"
    write(draw, scale, 368, 248, printable(display_name) or username, 58, 750, WHITE, 880)
    write(draw, scale, 369, 297, f"@{username}", 39, 500, LILAC, 880)
    write(draw, scale, 533, 419, str(stats["trades"]), 36, 750, WHITE, 185)
    write(draw, scale, 905, 419, brl(stats["total_cents"]), 36, 750, WHITE, 205)
    write(draw, scale, 1336, 419, rank(stats["rank"]), 36, 750, WHITE, 185)
    write(draw, scale, 81, 688, brl(stats["biggest_cents"]), 48, 750, WHITE, 325)
    write(draw, scale, 606, 688, rank(stats["month_rank"]), 48, 750, WHITE, 310)
    write(draw, scale, 1111, 688, brl(stats["month_cents"]), 48, 750, PURPLE, 325)

    output = io.BytesIO()
    image.save(output, "PNG")
    output.seek(0)
    return output


@app_commands.command(name="perfil", description="Mostra o seu perfil de Middleman (em testes).")
@app_commands.guild_only()
async def perfil(interaction: discord.Interaction):
    if not payments.enabled(interaction.guild_id):
        return await interaction.response.send_message("Os pagamentos não estão ativos neste servidor.",
                                                       ephemeral=True)
    await interaction.response.defer(thinking=True)
    member = interaction.user
    try:
        stats = payments.service.profile_stats(interaction.guild_id, member.id, month_start())
        try:
            avatar = await member.display_avatar.replace(size=256, format="png").read()
        except discord.HTTPException:
            log.warning("Não foi possível baixar a foto de %s.", member.id)
            avatar = None
        image = await asyncio.to_thread(render, member.display_name, member.name, avatar, stats)
        await interaction.followup.send(file=discord.File(image, filename="perfil.png"))
    except Exception:
        log.exception("Falha ao gerar o perfil de %s.", member.id)
        await interaction.followup.send("Não consegui gerar o perfil agora. Tente novamente.", ephemeral=True)
