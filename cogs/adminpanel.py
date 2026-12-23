"""เมนูแอดมิน: แผงปุ่มค้างในห้อง รวมงานแอดมินที่ใช้บ่อยไว้ที่เดียว ไม่ต้องจำคำสั่ง"""
from __future__ import annotations

import datetime as dt
import logging

import discord
from discord import app_commands
from discord.ext import commands

from core.cycle import cycle_label
from core.embeds import (
    COLOR_DANGER,
    COLOR_GOLD,
    COLOR_INFO,
    COLOR_MAIN,
    COLOR_OK,
    COLOR_WARN,
    dm_embed,
    panel_embed,
    rows_text,
    split_embed,
)
from core.sheets import month_title
from core.utils import (
    display_name,
    fmt_date,
    fmt_time,
    from_iso,
    is_admin,
    money,
    now_utc,
    purge_old_panels,
    to_iso,
)

log = logging.getLogger("olp.adminpanel")

NOT_ADMIN = "เฉพาะแอดมินเท่านั้นค่ะ"


def _is_admin(interaction: discord.Interaction) -> bool:
    return is_admin(interaction.user, interaction.client.cfg.admin_role_id)


def _member(interaction: discord.Interaction, user: discord.abc.User) -> discord.Member | None:
    if isinstance(user, discord.Member):
        return user
    return interaction.guild.get_member(user.id) if interaction.guild else None


class AdminOnlyView(discord.ui.View):
    """View ชั่วคราว (เห็นคนเดียว) ที่ตรวจสิทธิ์แอดมินทุกครั้งที่กด"""

    def __init__(self) -> None:
        super().__init__(timeout=300)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _is_admin(interaction):
            return True
        await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
        return False


# ---------------------------------------------------------------- เบิกเงิน
def _parse_amount(raw: str) -> float:
    try:
        value = float(raw.replace(",", "").replace("บาท", "").strip())
    except ValueError:
        raise ValueError("**จำนวนเงิน** ต้องเป็นตัวเลข เช่น 350 หรือ 1,200") from None
    if not 0 < value <= 1_000_000:
        raise ValueError("**จำนวนเงิน** ต้องมากกว่า 0 และไม่เกิน 1,000,000 บาท")
    return round(value, 2)


async def withdraw_embed(bot) -> discord.Embed:
    """รายได้ร้าน − เบิกไปแล้ว ของรอบนี้ + รายการเบิกล่าสุด"""
    cfg = bot.cfg
    scheduler = bot.get_cog("SchedulerCog")
    now_local = dt.datetime.now(cfg.tz) + dt.timedelta(seconds=1)
    start = await scheduler.current_period_start(now_local)
    d = await scheduler.collect(start, now_local)
    rows = d["withdrawals"]
    embed = discord.Embed(
        title="💸 เบิกเงินร้าน",
        description=rows_text([
            ("📅", "รอบนี้", f"ตั้งแต่ {start:%d/%m/%Y %H:%M}"),
            ("🏪", "รายได้ร้าน", money(d["shop"])),
            ("💸", "เบิกไปแล้ว", f"{money(d['withdrawn'])} ({len(rows)} รายการ)"),
            ("💵", "คงเหลือร้าน", f"**{money(d['shop'] - d['withdrawn'])}**"),
        ]),
        color=COLOR_GOLD,
    )
    if rows:
        lines = [
            f"`W#{r['id']}` {fmt_date(from_iso(r['created_at']), cfg.tz)} · "
            f"**{money(r['amount'])}** · {r['purpose']} · <@{r['admin_id']}>"
            for r in rows[-10:]
        ]
        while len("\n".join(lines)) > 1024:
            lines.pop(0)
        embed.add_field(name="🧾 รายการล่าสุดของรอบนี้", value="\n".join(lines), inline=False)
    embed.set_footer(text="บันทึกลงห้อง Log + แท็บ เบิกเงิน ใน Google Sheets · หักจากรายได้ร้านในสรุปรอบ")
    return embed


class WithdrawModal(discord.ui.Modal, title="💸 บันทึกเบิกเงิน"):
    amount = discord.ui.TextInput(label="จำนวนเงิน (บาท)", placeholder="เช่น 350", max_length=12)
    purpose = discord.ui.TextInput(
        label="เบิกไปใช้ทำอะไร", placeholder="เช่น ค่าแรงรีเซปชั่น / ซื้อของตกแต่งห้อง", max_length=100
    )
    note = discord.ui.TextInput(
        label="หมายเหตุ (ถ้ามี)", style=discord.TextStyle.paragraph, required=False, max_length=300,
        placeholder="เช่น ร้านที่ซื้อ / เลขใบเสร็จ",
    )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
            return
        try:
            amount = _parse_amount(self.amount.value)
        except ValueError as exc:
            await interaction.response.send_message(f"⚠️ {exc}", ephemeral=True)
            return
        purpose = self.purpose.value.strip()
        note = self.note.value.strip()
        await interaction.response.defer(ephemeral=True, thinking=True)

        bot = interaction.client
        cfg = bot.cfg
        now = now_utc()
        now_local = now.astimezone(cfg.tz)
        wid = await bot.db.create_withdrawal(
            amount=amount, purpose=purpose, note=note or None, admin_id=interaction.user.id, created_at=to_iso(now)
        )
        saved = await bot.sheets.append_withdraw_row([
            f"W#{wid}",
            fmt_date(now, cfg.tz),
            fmt_time(now, cfg.tz),
            purpose,
            amount,
            await display_name(bot, interaction.guild, interaction.user.id),
            f"'{interaction.user.id}",
            note,
            month_title(now_local),
            cycle_label(cfg, now_local),
        ])
        await bot.get_cog("PaymentsCog").notify_admin(
            topic="log",
            embed=dm_embed(
                "💸 บันทึกเบิกเงิน",
                [
                    ("🧾", "เลขที่", f"`W#{wid}`"),
                    ("💰", "จำนวน", f"**{money(amount)}**"),
                    ("🛒", "ใช้ทำ", purpose),
                    *([("📝", "หมายเหตุ", note)] if note else []),
                    ("👤", "ผู้เบิก", interaction.user.mention),
                ],
                color=COLOR_WARN,
            ),
        )
        sheet_text = "ลง Google Sheets แล้ว" if saved else "⚠️ ยังไม่ได้ลง Google Sheets (ยังไม่เชื่อม/บันทึกไม่สำเร็จ)"
        await interaction.followup.send(
            f"✅ บันทึกเบิกเงิน `W#{wid}` {money(amount)} แล้ว · {sheet_text}",
            embed=await withdraw_embed(bot),
            view=WithdrawView(),
            ephemeral=True,
        )


class WithdrawCancelModal(discord.ui.Modal, title="↩️ ยกเลิกรายการเบิก"):
    number = discord.ui.TextInput(label="เลขที่รายการ (ตัวเลขหลัง W#)", placeholder="เช่น 12", max_length=10)
    reason = discord.ui.TextInput(label="เหตุผล", placeholder="เช่น ใส่ยอดผิด", required=False, max_length=200)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
            return
        raw = self.number.value.strip().upper().lstrip("W#").strip()
        if not raw.isdigit():
            await interaction.response.send_message("⚠️ เลขที่ต้องเป็นตัวเลข เช่น 12", ephemeral=True)
            return
        wid = int(raw)
        bot = interaction.client
        row = await bot.db.get_withdrawal(wid)
        if row is None:
            await interaction.response.send_message(f"⚠️ ไม่พบรายการ `W#{wid}`", ephemeral=True)
            return
        if not await bot.db.cancel_withdrawal(wid, interaction.user.id, to_iso(now_utc())):
            await interaction.response.send_message(f"รายการ `W#{wid}` ถูกยกเลิกไปแล้วค่ะ", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        removed = await bot.sheets.delete_withdraw_row(f"W#{wid}")
        reason = self.reason.value.strip()
        await bot.get_cog("PaymentsCog").notify_admin(
            topic="log",
            embed=dm_embed(
                "↩️ ยกเลิกรายการเบิก",
                [
                    ("🧾", "เลขที่", f"`W#{wid}`"),
                    ("💰", "จำนวน", money(row["amount"])),
                    ("🛒", "ใช้ทำ", row["purpose"]),
                    *([("📝", "เหตุผล", reason)] if reason else []),
                    ("👤", "ยกเลิกโดย", interaction.user.mention),
                ],
                color=COLOR_DANGER,
            ),
        )
        sheet_text = (
            "ลบแถวใน Google Sheets แล้ว"
            if removed
            else "⚠️ ไม่ได้ลบแถวใน Google Sheets (ยังไม่เชื่อม/ไม่พบแถว) เช็กแท็บ เบิกเงิน ด้วยค่ะ"
        )
        await interaction.followup.send(
            f"↩️ ยกเลิก `W#{wid}` แล้ว · {sheet_text}",
            embed=await withdraw_embed(bot),
            view=WithdrawView(),
            ephemeral=True,
        )


class WithdrawView(AdminOnlyView):
    @discord.ui.button(label="บันทึกเบิกเงิน", emoji="➕", style=discord.ButtonStyle.success)
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(WithdrawModal())

    @discord.ui.button(label="ยกเลิกรายการ", emoji="↩️", style=discord.ButtonStyle.danger)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(WithdrawCancelModal())


# ---------------------------------------------------------------- ให้ VIP
class VipGrantView(AdminOnlyView):
    def __init__(self, cfg) -> None:
        super().__init__()
        self.member: discord.Member | None = None
        self.tier_key: str | None = None
        self.months = 1

        tiers = cfg.vip_tiers
        self.tier_select.options = [
            discord.SelectOption(label=t["name"], value=t["key"], emoji=t.get("emoji") or None)
            for t in tiers
        ] or [discord.SelectOption(label="ยังไม่ได้ตั้งค่า vip_tiers", value="-")]
        self.months_select.options = [
            discord.SelectOption(label=f"{m} เดือน", value=str(m), default=m == 1)
            for m in (1, 2, 3, 6, 12)
        ]

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="1) เลือกสมาชิก", row=0)
    async def member_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        self.member = _member(interaction, select.values[0])
        await interaction.response.defer()

    @discord.ui.select(placeholder="2) เลือกระดับ VIP", row=1)
    async def tier_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.tier_key = select.values[0]
        await interaction.response.defer()

    @discord.ui.select(placeholder="3) จำนวนเดือน (ค่าเริ่มต้น 1 เดือน)", row=2)
    async def months_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        self.months = int(select.values[0])
        await interaction.response.defer()

    @discord.ui.button(label="ยืนยันให้สิทธิ์", emoji="✅", style=discord.ButtonStyle.success, row=3)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.member is None or not self.tier_key or self.tier_key == "-":
            await interaction.response.send_message("เลือกสมาชิกและระดับ VIP ให้ครบก่อนค่ะ", ephemeral=True)
            return
        self.stop()
        await interaction.client.get_cog("VipCog").grant_vip(interaction, self.member, self.tier_key, self.months)


# ------------------------------------------------------- แก้เวลาเข้างาน
class AttendanceFixModal(discord.ui.Modal):
    clock_in = discord.ui.TextInput(
        label="เวลาเข้างาน (เว้นว่าง = ไม่แก้)",
        placeholder="เช่น 18:00 หรือ 05/09 18:00",
        required=False,
        max_length=20,
    )
    clock_out = discord.ui.TextInput(
        label="เวลาออกงาน (เว้นว่าง = ไม่แก้)",
        placeholder="เช่น 02:30 หรือ 06/09 02:30",
        required=False,
        max_length=20,
    )

    def __init__(self, member: discord.Member, new_shift: bool) -> None:
        title = "เพิ่มวันที่ลืมกดเข้างาน" if new_shift else "แก้เวลาเข้างานล่าสุด"
        super().__init__(title=f"{title} · {member.display_name}"[:45])
        self.member = member
        self.new_shift = new_shift
        self.clock_out.label = "เวลาออกงาน (ไม่ต้องใส่ = ใช้เวลาตัดอัตโนมัติ)"
        if new_shift:
            self.clock_in.label = "เวลาเข้างาน"
            self.clock_in.required = True

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not _is_admin(interaction):
            await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
            return
        await interaction.client.get_cog("AttendanceCog").fix_attendance(
            interaction,
            self.member,
            self.clock_in.value.strip() or None,
            self.clock_out.value.strip() or None,
            self.new_shift,
        )


class AttendanceFixView(AdminOnlyView):
    def __init__(self) -> None:
        super().__init__()
        self.member: discord.Member | None = None

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="เลือกพนักงาน", row=0)
    async def member_select(self, interaction: discord.Interaction, select: discord.ui.UserSelect) -> None:
        self.member = _member(interaction, select.values[0])
        await interaction.response.defer()

    async def _open(self, interaction: discord.Interaction, new_shift: bool) -> None:
        if self.member is None:
            await interaction.response.send_message("เลือกพนักงานก่อนค่ะ", ephemeral=True)
            return
        await interaction.response.send_modal(AttendanceFixModal(self.member, new_shift))

    @discord.ui.button(label="แก้เวลาเข้างานล่าสุด", emoji="✏️", style=discord.ButtonStyle.primary, row=1)
    async def edit_latest(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._open(interaction, False)

    @discord.ui.button(label="เพิ่มวันที่ลืมกดเข้างาน", emoji="➕", style=discord.ButtonStyle.secondary, row=1)
    async def add_shift(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._open(interaction, True)


# ------------------------------------------------------------- ตัดรอบ
class CutoffConfirmView(AdminOnlyView):
    @discord.ui.button(label="ยืนยันตัดรอบ", emoji="✂️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(
            embed=discord.Embed(description="⏳ กำลังตัดรอบ...", color=COLOR_WARN), view=None
        )
        try:
            await interaction.client.get_cog("SchedulerCog").run_cutoff(manual=True)
        except Exception as exc:  # noqa: BLE001 - แจ้งแอดมิน ไม่ให้ข้อความค้างที่ "กำลังตัดรอบ"
            log.exception("ตัดรอบทันทีไม่สำเร็จ")
            await interaction.edit_original_response(
                embed=discord.Embed(
                    description=f"❌ ตัดรอบไม่สำเร็จ ยังไม่ได้เริ่มรอบใหม่ ลองใหม่อีกครั้ง\n`{exc}`", color=COLOR_DANGER
                )
            )
            return
        await interaction.edit_original_response(
            embed=discord.Embed(description="✅ ตัดรอบเรียบร้อย ส่งสรุปเข้าห้องแอดมินแล้วค่ะ", color=COLOR_OK)
        )

    @discord.ui.button(label="ยกเลิก", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(
            embed=discord.Embed(description="ยกเลิกการตัดรอบแล้วค่ะ", color=COLOR_MAIN), view=None
        )


# ---------------------------------------------------------- แผงหลัก
HELP_TEXT = (
    "**🧩 แผงที่โพสต์ได้**\n"
    "`/panel_reception` แผงรีเซปชั่น (แอดมิน/Role รีเซปชั่น) · `/panel_request` แผงลูกค้า\n"
    "`/panel_staff` เมนูพนักงาน · `/panel_attendance` แผงลงเวลา · `/panel_admin` แผงนี้\n\n"
    "**🧾 บิล**\n"
    "`/bill info` ดูบิล · `/bill paid` ยืนยันชำระด้วยมือ · `/bill cancel` ยกเลิกบิล\n\n"
    "**💎 VIP & โดเนท**\n"
    "`/vip_grant` ให้ VIP · `/donate_top` อันดับผู้โดเนท · `/menu` เมนูร้าน\n\n"
    "**🧰 อื่น ๆ**\n"
    "`/summary` สรุปยอด · `/cutoff` ตัดรอบ · `/attendance_fix` แก้เวลาเข้างาน · `/attendance_report` ชั่วโมงงาน\n"
    "`/staff_today` มาทำงานวันนี้ · `/daily_checkin` เช็คชื่อประชุม/อีเวนต์\n"
    "`/sheets_format` จัดรูปแบบชีต · `/health` สถานะระบบ · `/reload_config` โหลด config"
)


class AdminPanel(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if _is_admin(interaction):
            return True
        await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
        return False

    # แถว 1: ดูข้อมูล
    @discord.ui.button(label="สรุปยอดรอบนี้", emoji="📊", style=discord.ButtonStyle.primary, custom_id="olp:admin:summary", row=0)
    async def summary(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        for part in split_embed(await interaction.client.get_cog("SchedulerCog").current_summary()):
            await interaction.followup.send(embed=part, ephemeral=True)

    @discord.ui.button(label="ชั่วโมงงาน", emoji="🕒", style=discord.ButtonStyle.secondary, custom_id="olp:admin:hours", row=0)
    async def hours(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed = await interaction.client.get_cog("AttendanceCog").current_hours_embed()
        await interaction.followup.send(embed=embed, ephemeral=True)

    @discord.ui.button(label="มาทำงานวันนี้", emoji="🟢", style=discord.ButtonStyle.secondary, custom_id="olp:admin:on_duty", row=0)
    async def on_duty(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = await interaction.client.get_cog("AttendanceCog").today_embed(private=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Top Donate", emoji="🏆", style=discord.ButtonStyle.secondary, custom_id="olp:admin:donate_top", row=0)
    async def donate_top(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = await interaction.client.get_cog("DonateCog").leaderboard_embed("month", interaction.guild)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # แถว 2: จัดการ
    @discord.ui.button(label="เบิกเงิน", emoji="💸", style=discord.ButtonStyle.success, custom_id="olp:admin:withdraw", row=1)
    async def withdraw(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(embed=await withdraw_embed(interaction.client), view=WithdrawView(), ephemeral=True)

    @discord.ui.button(label="ให้สิทธิ์ VIP", emoji="💎", style=discord.ButtonStyle.success, custom_id="olp:admin:vip", row=1)
    async def vip(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=discord.Embed(
                title="💎 ให้สิทธิ์ VIP ด้วยมือ",
                description="เลือกสมาชิก → ระดับ → จำนวนเดือน แล้วกด **ยืนยันให้สิทธิ์**",
                color=COLOR_INFO,
            ),
            view=VipGrantView(interaction.client.cfg),
            ephemeral=True,
        )

    @discord.ui.button(label="แก้เวลาเข้างาน", emoji="✏️", style=discord.ButtonStyle.success, custom_id="olp:admin:fix", row=1)
    async def fix(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=discord.Embed(
                title="✏️ แก้เวลาเข้างาน",
                description=(
                    "เลือกพนักงาน แล้วเลือก\n"
                    "✏️ **แก้เวลาเข้างานล่าสุด** กดเข้างานแล้วแต่เวลาไม่ถูก\n"
                    "➕ **เพิ่มวันที่ลืมกดเข้างาน** มาทำงานแต่ลืมกด (เวลาออกใช้เวลาตัดอัตโนมัติ)"
                ),
                color=COLOR_INFO,
            ),
            view=AttendanceFixView(),
            ephemeral=True,
        )

    # แถว 3: ตั้งค่า & ระบบ
    @discord.ui.button(label="ตั้งค่าร้าน", emoji="⚙️", style=discord.ButtonStyle.primary, custom_id="olp:admin:settings", row=2)
    async def settings(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.client.get_cog("ShopSettingsCog").open_settings(interaction)

    @discord.ui.button(label="จัดรูปแบบชีต", emoji="🎨", style=discord.ButtonStyle.secondary, custom_id="olp:admin:sheets", row=2)
    async def sheets(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed = await interaction.client.get_cog("AdminCog").format_sheets()
        await interaction.followup.send(embed=embed, ephemeral=True)

    @discord.ui.button(label="สถานะระบบ", emoji="🩺", style=discord.ButtonStyle.secondary, custom_id="olp:admin:health", row=2)
    async def health(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = await interaction.client.get_cog("AdminCog").health_embed()
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="โหลด config ใหม่", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="olp:admin:reload", row=2)
    async def reload(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        try:
            interaction.client.cfg.reload()
        except ValueError as exc:  # JSON ผิดรูปแบบ
            await interaction.response.send_message(f"❌ อ่าน config.json ไม่ได้: {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            embed=discord.Embed(description="โหลด config ใหม่เรียบร้อยค่ะ", color=COLOR_OK), ephemeral=True
        )

    @discord.ui.button(label="คำสั่งทั้งหมด", emoji="📖", style=discord.ButtonStyle.secondary, custom_id="olp:admin:help", row=2)
    async def help(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_message(
            embed=discord.Embed(title="📖 คำสั่งทั้งหมด", description=HELP_TEXT, color=COLOR_MAIN), ephemeral=True
        )

    # แถว 4: ย้อนกลับไม่ได้ — แยกไว้แถวเดียวกันกดพลาด
    @discord.ui.button(label="ตัดรอบทันที", emoji="✂️", style=discord.ButtonStyle.danger, custom_id="olp:admin:cutoff", row=3)
    async def cutoff(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        start = await interaction.client.get_cog("SchedulerCog").current_period_start()
        await interaction.response.send_message(
            embed=discord.Embed(
                title="✂️ ยืนยันตัดรอบ?",
                description=(
                    f"บอทจะสรุปยอดตั้งแต่ **{start:%d/%m/%Y %H:%M}** ถึงตอนนี้ ส่งเข้าห้องแอดมิน "
                    "แล้วเริ่มนับรอบใหม่จากตอนนี้ **ย้อนกลับไม่ได้**"
                ),
                color=COLOR_DANGER,
            ),
            view=CutoffConfirmView(),
            ephemeral=True,
        )


class AdminPanelCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.cfg = bot.cfg

    @app_commands.command(name="panel_admin", description="โพสต์เมนูแอดมิน (แผงปุ่มรวมงานแอดมิน)")
    async def panel_admin(self, interaction: discord.Interaction) -> None:
        if not is_admin(interaction.user, self.cfg.admin_role_id):
            await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        removed = await purge_old_panels(interaction.channel, self.bot.user.id, "olp:admin:")

        embed = panel_embed(
            f"🛠️ {self.cfg.shop_name} · เมนูแอดมิน",
            "กดปุ่มได้เลย ผลลัพธ์เห็นเฉพาะคนกด · **ใช้ได้เฉพาะแอดมิน**\n"
            "-# งานบิล/สลิปของรีเซปชั่นอยู่ที่ `/panel_reception`",
            [
                ("📊 ดูข้อมูล", [
                    ("📊 สรุปยอดรอบนี้", "ยอดวันนี้ + รอบนี้ · ยอดโอนพนักงานพร้อมเลขบัญชี"),
                    ("🕒 ชั่วโมงงาน", "ชั่วโมงสะสมของพนักงานรอบนี้"),
                    ("🟢 มาทำงานวันนี้", "ใครเข้างาน รับงานแบบไหน และไม่รับใคร"),
                    ("🏆 Top Donate", "อันดับผู้โดเนทของเดือนนี้"),
                ]),
                ("🧰 จัดการ", [
                    ("💸 เบิกเงิน", "บันทึกเงินร้านที่เบิกใช้ หักจากรายได้ร้านให้อัตโนมัติ"),
                    ("💎 ให้สิทธิ์ VIP", "เลือกสมาชิก → ระดับ → จำนวนเดือน"),
                    ("✏️ แก้เวลาเข้างาน", "แก้เวลาล่าสุด หรือเพิ่มวันที่ลืมกด"),
                ]),
                ("⚙️ ตั้งค่า & ระบบ", [
                    ("⚙️ ตั้งค่าร้าน", "ห้อง/Role · ห้องบริการ · ราคา · VIP · ส่วนแบ่ง · โค้ด · การชำระเงิน"),
                    ("🎨 จัดรูปแบบชีต", "ทำสีและกล่องสรุปใน Google Sheets ใหม่ ข้อมูลเดิมไม่หาย"),
                    ("🩺 สถานะระบบ · 🔄 โหลด config ใหม่ · 📖 คำสั่งทั้งหมด", ""),
                ]),
                ("⚠️ ย้อนกลับไม่ได้", [
                    ("✂️ ตัดรอบทันที", "สรุปยอดถึงตอนนี้เข้าห้องแอดมิน แล้วเริ่มรอบใหม่"),
                ]),
            ],
            footer="โพสต์ไว้ในห้องที่เห็นแค่แอดมินนะคะ คนอื่นกดไปก็ใช้ไม่ได้",
            guild=interaction.guild,
        )
        await interaction.channel.send(embed=embed, view=AdminPanel())

        note = f" (ลบแผงเก่าออก {removed} อัน)" if removed else ""
        await interaction.followup.send(f"โพสต์เมนูแอดมินแล้วค่ะ{note}", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    bot.add_view(AdminPanel())
    await bot.add_cog(AdminPanelCog(bot))
