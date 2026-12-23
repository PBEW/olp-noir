"""คำสั่งดูแลระบบ: ตรวจสถานะ, โหลด config ใหม่"""
from __future__ import annotations

import datetime as dt

import discord
from discord import app_commands
from discord.ext import commands

from core.cycle import next_cutoff_local
from core.sheets import month_title
from core.embeds import COLOR_INFO, COLOR_OK
from core.utils import fmt_datetime, is_admin


class AdminCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.cfg = bot.cfg
        self.db = bot.db

    def _guard(self, interaction: discord.Interaction) -> bool:
        return is_admin(interaction.user, self.cfg.admin_role_id)

    @app_commands.command(name="health", description="ตรวจสถานะบอทและการตั้งค่า (แอดมิน)")
    async def health(self, interaction: discord.Interaction) -> None:
        if not self._guard(interaction):
            await interaction.response.send_message("เฉพาะแอดมินเท่านั้นค่ะ", ephemeral=True)
            return
        await interaction.response.send_message(embed=await self.health_embed(), ephemeral=True)

    async def health_embed(self) -> discord.Embed:
        now_local = dt.datetime.now(self.cfg.tz)
        active = await self.db.active_jobs()
        tickets = await self.db.tickets_by_status(["OPEN", "ACTIVE"])

        def channel_line(key: str) -> str:
            cid = self.cfg.channel_id(key)
            channel = self.bot.get_channel(cid) if cid else None
            return channel.mention if channel else f"⚠️ ยังไม่ได้ตั้งค่า (`channels.{key}`)"

        embed = discord.Embed(title=f"🩺 สถานะระบบ {self.cfg.shop_name}", color=COLOR_INFO)
        embed.add_field(name="📶 Latency", value=f"{self.bot.latency * 1000:.0f} ms", inline=True)
        embed.add_field(name="🕒 เวลาปัจจุบัน", value=fmt_datetime(now_local, self.cfg.tz), inline=True)
        embed.add_field(name="🧾 งานที่ยังไม่จบ", value=str(len(active)), inline=True)
        embed.add_field(name="💬 Ticket ที่เปิดอยู่", value=str(len(tickets)), inline=True)
        embed.add_field(name="🛠️ ห้องแอดมิน", value=channel_line("admin"), inline=False)
        embed.add_field(name="💖 ห้องรีวิว", value=channel_line("review"), inline=False)
        embed.add_field(
            name="📊 Google Sheets",
            value=(
                f"✅ เชื่อมต่อแล้ว · แท็บเดือนนี้ `{month_title(now_local)}`"
                if self.bot.sheets.ready
                else ("⚠️ เปิดใช้งานแต่เชื่อมต่อไม่สำเร็จ" if self.bot.sheets.enabled else "ปิดใช้งาน")
            ),
            inline=False,
        )
        embed.add_field(
            name="⏭️ ตัดรอบครั้งถัดไป",
            value=fmt_datetime(next_cutoff_local(now_local, self.cfg), self.cfg.tz),
            inline=False,
        )
        tier_lines = [
            f"{t.get('emoji', '')} **{t['name']}** — "
            + (f"<@&{t['role_id']}>" if t.get("role_id") else "⚠️ ยังไม่ตั้ง role_id")
            for t in self.cfg.vip_tiers
        ]
        embed.add_field(
            name="💎 ระดับ VIP", value="\n".join(tier_lines) or "⚠️ ยังไม่ได้ตั้งค่า", inline=False
        )
        return embed

    @app_commands.command(name="reload_config", description="โหลดไฟล์ config.json ใหม่ (แอดมิน)")
    async def reload_config(self, interaction: discord.Interaction) -> None:
        if not self._guard(interaction):
            await interaction.response.send_message("เฉพาะแอดมินเท่านั้นค่ะ", ephemeral=True)
            return
        try:
            self.cfg.reload()
        except ValueError as exc:  # JSON ผิดรูปแบบ
            await interaction.response.send_message(f"❌ อ่าน config.json ไม่ได้: {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=discord.Embed(description="โหลด config ใหม่เรียบร้อยค่ะ", color=COLOR_OK),
            ephemeral=True,
        )


    async def format_sheets(self) -> discord.Embed:
        if not self.bot.sheets.ready:
            return discord.Embed(description="⚠️ ยังไม่ได้เชื่อม Google Sheets (google_sheets.enabled / credentials.json)", color=COLOR_INFO)
        synced = await self.bot.get_cog("PaymentsCog").sync_unlogged_to_sheet()
        done = await self.bot.sheets.restyle(month_title(dt.datetime.now(self.cfg.tz)))
        url = await self.bot.sheets.spreadsheet_url()
        lines = [f"✅ `{t}`" for t in done]
        lines.append(f"🔁 ลงชีตย้อนหลัง: {synced['jobs']} บิล · {synced['donations']} โดเนท · {synced['vip']} VIP")
        if synced["failed"]:
            lines.append(f"⚠️ ลงไม่สำเร็จ {synced['failed']} รายการ (ดู Console / logs)")
        return discord.Embed(
            title="🎨 จัดรูปแบบ & ซิงก์ Google Sheets แล้ว",
            description="\n".join(lines) + (f"\n\n[เปิดชีต]({url})" if url else ""),
            color=COLOR_OK,
        )

    @app_commands.command(name="sheets_format", description="จัดรูปแบบ Google Sheets ใหม่ (สี/หัวตาราง/สรุป) — ข้อมูลเดิมไม่หาย (แอดมิน)")
    async def sheets_format(self, interaction: discord.Interaction) -> None:
        if not self._guard(interaction):
            await interaction.response.send_message("เฉพาะแอดมินเท่านั้นค่ะ", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=await self.format_sheets(), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminCog(bot))
