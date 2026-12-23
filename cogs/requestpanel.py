"""Request Panel สำหรับลูกค้า: สอบถามเจ้าหน้าที่ / เมนู & ราคา / พนักงานวันนี้ / โดเนท / VIP"""
from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from core.embeds import COLOR_MAIN, panel_embed
from core.utils import is_admin, purge_old_panels

COMFORT_NOTE = (
    "ทุกการเข้าห้องบริการขึ้นอยู่กับ**ความสบายใจของพนักงานเป็นหลัก** "
    "พนักงานมีสิทธิ์ปฏิเสธหรือขอหยุดได้ทุกเมื่อ ขอบคุณที่เคารพกันนะคะ"
)


def _vip_price_line(cfg, svc: dict) -> str:
    """ราคา/สิทธิ์ของสมาชิก VIP เฉพาะระดับที่ต่างจากราคาปกติ"""
    normal = svc.get("pricing", {}).get("normal", 0)
    parts = []
    for tier in cfg.vip_tiers:
        entry = svc.get("pricing", {}).get(tier["key"], normal)
        if isinstance(entry, dict):
            if entry.get("unlimited"):
                text = "ฟรีไม่จำกัด"
            else:
                text = f"ฟรี {entry.get('free_per_month', 0)} ครั้ง/เดือน"
                after = entry.get("after_price", normal)
                if after != normal:
                    text += f" แล้ว {after:,.0f}"
        elif entry != normal:
            text = f"{entry:,.0f} บาท"
        else:
            continue
        parts.append(f"{tier.get('emoji', '💎')} {text}")
    return " · ".join(parts)


def menu_embed(cfg) -> discord.Embed:
    """เมนูบริการ + ราคา สร้างจาก config (แก้ราคาที่ ⚙️ ตั้งค่าร้าน แล้วเมนูเปลี่ยนตาม)"""
    tiers = " · ".join(f"{t.get('emoji', '💎')} {t['name']}" for t in cfg.vip_tiers)
    embed = discord.Embed(
        title=f"📜 เมนูบริการ · {cfg.shop_name}",
        description=(
            "จองได้ที่ 💬 **สอบถามเจ้าหน้าที่** ค่ะ" + (f"\n-# ราคาสมาชิก: {tiers}" if tiers else "")
        ),
        color=COLOR_MAIN,
    )
    for svc in cfg.bookable_services()[:22]:
        normal = svc.get("pricing", {}).get("normal", 0)
        lines = [f"💰 **{normal:,.0f} บาท** / {svc.get('duration_minutes', 60)} นาที"]
        if svc.get("description"):
            lines.append(f"┗ {svc['description']}")
        vip = _vip_price_line(cfg, svc)
        if vip:
            lines.append(f"┗ {vip}")
        extra = []
        if int(svc.get("max_staff", 1)) > 1 and svc.get("extra_staff_price"):
            extra.append(f"โฮสต์เพิ่มคนละ {float(svc['extra_staff_price']):,.0f}")
        if int(svc.get("max_customers", 1)) > 1:
            price = float(svc.get("extra_customer_price") or 0)
            extra.append(
                f"มาได้ {svc['max_customers']} คน" + (f" (เพิ่มคนละ {price:,.0f})" if price else "")
                + (" ถ้าโฮสต์ยินยอม" if svc.get("group_consent") else "")
            )
        if extra:
            lines.append("┗ 👥 " + " · ".join(extra))
        embed.add_field(
            name=f"{svc.get('emoji') or '•'} {svc['name']}" + (" 🔞" if svc.get("adult_only") else ""),
            value="\n".join(lines)[:1024],
            inline=False,
        )

    extends = [
        f"{s.get('emoji') or '⏱️'} {s['name']} **{s['pricing'].get('normal', 0):,.0f} บาท** / {s.get('duration_minutes', 0)} นาที"
        for s in cfg.extend_services()
    ]
    if extends:
        embed.add_field(name="⏱️ ต่อเวลา", value="\n".join(extends)[:1024], inline=False)
    embed.add_field(name="🤍 สำคัญ", value=COMFORT_NOTE, inline=False)
    if any(s.get("adult_only") for s in cfg.bookable_services()):
        embed.set_footer(text="🔞 = สำหรับผู้มีอายุ 18 ปีขึ้นไป และต้องตกลงกับโฮสต์ก่อนทุกครั้ง")
    return embed


class RequestPanel(discord.ui.View):
    """แผงลูกค้า 3 แถว: บริการ / สนับสนุน / VIP (custom_id เดิม แผงเก่ายังกดได้)"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    # แถว 1: บริการลูกค้า
    @discord.ui.button(
        label="สอบถามเจ้าหน้าที่",
        emoji="💬",
        style=discord.ButtonStyle.primary,
        custom_id="olp:request:ticket",
        row=0,
    )
    async def ticket(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = interaction.client.get_cog("TicketsCog")
        await cog.open_ticket(interaction)

    @discord.ui.button(
        label="เมนู & ราคา",
        emoji="📜",
        style=discord.ButtonStyle.secondary,
        custom_id="olp:request:menu",
        row=0,
    )
    async def menu(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(embed=menu_embed(interaction.client.cfg), ephemeral=True)

    @discord.ui.button(
        label="พนักงานวันนี้",
        emoji="👥",
        style=discord.ButtonStyle.secondary,
        custom_id="olp:request:staff_today",
        row=0,
    )
    async def staff_today(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        # private=False: ลูกค้าเห็นแค่ใครเข้างานและรับงานอะไร ไม่เห็นรายชื่อคนที่พนักงานไม่รับ
        embed = await interaction.client.get_cog("AttendanceCog").today_embed(private=False)
        embed.add_field(name="🤍 สำคัญ", value=COMFORT_NOTE, inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # แถว 2: สนับสนุน
    @discord.ui.button(
        label="โดเนท",
        emoji="🎁",
        style=discord.ButtonStyle.success,
        custom_id="olp:request:donate",
        row=1,
    )
    async def donate(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = interaction.client.get_cog("DonateCog")
        await cog.open_donate(interaction)

    @discord.ui.button(
        label="อันดับผู้โดเนท",
        emoji="🏆",
        style=discord.ButtonStyle.secondary,
        custom_id="olp:request:donate_top",
        row=1,
    )
    async def donate_top(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = interaction.client.get_cog("DonateCog")
        embed = await cog.leaderboard_embed("month", interaction.guild)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # แถว 3: VIP
    @discord.ui.button(
        label="ซื้อ VIP / ต่ออายุ",
        emoji="💎",
        style=discord.ButtonStyle.success,
        custom_id="olp:request:vip",
        row=2,
    )
    async def vip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = interaction.client.get_cog("VipCog")
        await cog.open_vip_shop(interaction)

    @discord.ui.button(
        label="ตรวจสอบสิทธิ์ VIP",
        emoji="🔍",
        style=discord.ButtonStyle.secondary,
        custom_id="olp:request:vip_check",
        row=2,
    )
    async def vip_check(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cog = interaction.client.get_cog("VipCog")
        await cog.check_vip(interaction)


def _vip_section_title(cfg) -> str:
    """เช่น 💎 สมาชิก VIP · Lace 199 · Desire 399 บาท/เดือน (ราคาจาก config)"""
    prices = []
    for tier in cfg.purchasable_vip_tiers():
        monthly = [p["price"] for p in cfg.vip_packages if p["tier"] == tier["key"] and p["unit"] == "month"]
        if monthly:
            prices.append(f"{tier['name'].removeprefix('VIP ')} {min(monthly):,.0f}")
    return "💎 สมาชิก VIP" + (f" · {' · '.join(prices)} บาท/เดือน" if prices else "")


def request_panel_embed(cfg, guild: discord.Guild | None = None) -> discord.Embed:
    """หน้าตาแผงลูกค้า — 1 หมวดต่อ 1 แถวปุ่ม เรียงตรงกัน"""
    return panel_embed(
        f"✨ {cfg.shop_name} · บริการลูกค้า",
        "ยินดีต้อนรับค่ะ 🤍\nกดปุ่มด้านล่างได้เลย บอทจะตอบกลับทาง **DM** ของคุณ",
        [
            ("🛎️ บริการลูกค้า", [
                ("💬 สอบถามเจ้าหน้าที่", "คุยกับทีมงานตัวต่อตัว · จองโฮสต์ / สั่งบริการ"),
                ("📜 เมนู & ราคา", "ดูบริการและราคาทั้งหมดของร้าน"),
                ("👥 พนักงานวันนี้", "ใครเข้างาน และรับงานแบบไหนบ้าง"),
            ]),
            ("🎁 สนับสนุน", [
                ("🎁 โดเนท", "สนับสนุนร้านหรือโฮสต์คนโปรด พร้อมฝากข้อความ"),
                ("🏆 อันดับผู้โดเนท", "Top ผู้สนับสนุนประจำเดือน"),
            ]),
            (_vip_section_title(cfg), [
                ("💎 ซื้อ VIP / ต่ออายุ", "เลือกแพ็กเกจ ใส่โค้ดส่วนลด แล้วชำระผ่าน QR ได้เอง"),
                ("🔍 ตรวจสอบสิทธิ์ VIP", "ดูระดับ วันหมดอายุ และสิทธิ์ฟรีที่เหลือ"),
            ]),
            ("🤍 สำคัญ", COMFORT_NOTE),
        ],
        footer="📩 เปิดรับข้อความ DM จากสมาชิกในเซิร์ฟเวอร์ก่อนใช้งานนะคะ",
        guild=guild,
    )


class RequestPanelCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.cfg = bot.cfg

    @app_commands.command(name="panel_request", description="โพสต์ Request Panel สำหรับลูกค้า")
    async def panel_request(self, interaction: discord.Interaction) -> None:
        if not is_admin(interaction.user, self.cfg.admin_role_id):
            await interaction.response.send_message("เฉพาะแอดมินเท่านั้นค่ะ", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        removed = await purge_old_panels(interaction.channel, self.bot.user.id, "olp:request:")
        await interaction.channel.send(embed=request_panel_embed(self.cfg, interaction.guild), view=RequestPanel())

        note = f" (ลบแผงเก่าออก {removed} อัน)" if removed else ""
        await interaction.followup.send(f"โพสต์ Request Panel แล้วค่ะ{note}", ephemeral=True)

    @app_commands.command(name="menu", description="ดูเมนูบริการและราคาของร้าน")
    async def menu(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=menu_embed(self.cfg), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    bot.add_view(RequestPanel())
    await bot.add_cog(RequestPanelCog(bot))
