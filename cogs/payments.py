"""ระบบชำระเงิน: ส่ง QR ให้ลูกค้า, รับสลิป, ให้แอดมินตรวจสอบ, บันทึกบัญชี"""
from __future__ import annotations

import datetime as dt
import logging
import re

import discord
from discord.ext import commands

from core.cycle import cycle_label
from core.sheets import month_title
from core.pricing import job_customer_ids, job_shares, job_staff_ids, job_staff_mentions, release_quota_for_job
from core.embeds import (
    COLOR_DANGER,
    COLOR_GOLD,
    COLOR_INFO,
    COLOR_OK,
    COLOR_WARN,
    dm_embed,
    job_embed,
    payment_embed,
    rows_text,
)
from core.utils import (
    display_name,
    fmt_date,
    fmt_time,
    from_iso,
    NOT_RECEPTION,
    is_reception,
    money,
    now_utc,
    send_dm,
    to_iso,
)

log = logging.getLogger("olp.payments")

OPEN_BILL = ["PENDING_STAFF", "ACCEPTED", "SLIP_PENDING"]  # บิลที่ยังไม่ได้จ่ายเงิน


def _minutes(value: dt.timedelta) -> int:
    return int(value.total_seconds() // 60)


# --------------------------------------------------------------------- ปุ่ม
class SlipConfirmButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"olp:slip_confirm:(?P<kind>JOB|VIP|DON):(?P<ref>\d+)",
):
    """ปุ่มให้ลูกค้ายืนยันว่าจะส่งสลิปภาพนี้ให้แอดมินตรวจ"""

    def __init__(self, kind: str, ref_id: int) -> None:
        self.kind = kind
        self.ref_id = ref_id
        super().__init__(
            discord.ui.Button(
                label="ยืนยันส่งสลิป",
                emoji="📤",
                style=discord.ButtonStyle.success,
                custom_id=f"olp:slip_confirm:{kind}:{ref_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(match["kind"], int(match["ref"]))

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        cog: PaymentsCog = interaction.client.get_cog("PaymentsCog")  # type: ignore[assignment]
        await cog.submit_slip_to_admin(interaction, self.kind, self.ref_id)


class SlipDecisionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"olp:slip_(?P<action>ok|no):(?P<kind>JOB|VIP|DON):(?P<ref>\d+)",
):
    """ปุ่มฝั่งแอดมิน: ยืนยันสลิปถูกต้อง / ยกเลิกบิล"""

    def __init__(self, action: str, kind: str, ref_id: int) -> None:
        self.action = action
        self.kind = kind
        self.ref_id = ref_id
        approve = action == "ok"
        reject_label = {"JOB": "ปฏิเสธสลิป", "VIP": "ปฏิเสธสลิป VIP", "DON": "ปฏิเสธสลิปโดเนท"}[kind]
        super().__init__(
            discord.ui.Button(
                label="ยืนยันสลิปถูกต้อง" if approve else reject_label,
                emoji="✅" if approve else "❌",
                style=discord.ButtonStyle.success if approve else discord.ButtonStyle.danger,
                custom_id=f"olp:slip_{action}:{kind}:{ref_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(match["action"], match["kind"], int(match["ref"]))

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        cog: PaymentsCog = interaction.client.get_cog("PaymentsCog")  # type: ignore[assignment]
        if not is_reception(interaction.user, cog.cfg):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        if self.action == "ok":
            await cog.approve_slip(interaction, self.kind, self.ref_id)
        else:
            await interaction.response.send_modal(SlipRejectReasonModal(self.kind, self.ref_id))


class JobAckButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"olp:job_ack:(?P<ref>\d+)",
):
    """บิลยอด 0 บาท (ใช้สิทธิ์ฟรี) — ลูกค้ากดรับทราบแทนการส่งสลิป เพื่อยืนยันนัดและเปิดแจ้งเตือนเวลา"""

    def __init__(self, ref_id: int) -> None:
        self.ref_id = ref_id
        super().__init__(
            discord.ui.Button(
                label="รับทราบนัด",
                emoji="👍",
                style=discord.ButtonStyle.success,
                custom_id=f"olp:job_ack:{ref_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["ref"]))

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        cog: PaymentsCog = interaction.client.get_cog("PaymentsCog")  # type: ignore[assignment]
        await cog.acknowledge_free_job(interaction, self.ref_id)


class SlipRejectReasonModal(discord.ui.Modal, title="ปฏิเสธสลิป"):
    reason = discord.ui.TextInput(
        label="หมายเหตุ (ถ้ามี)",
        placeholder="เช่น โอนไม่ครบยอด / สลิปไม่ใช่ของบิลนี้ / สลิปปลอม",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=300,
    )

    def __init__(self, kind: str, ref_id: int) -> None:
        super().__init__()
        self.kind = kind
        self.ref_id = ref_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog: PaymentsCog = interaction.client.get_cog("PaymentsCog")  # type: ignore[assignment]
        await cog.reject_slip(interaction, self.kind, self.ref_id, str(self.reason).strip())


def slip_view(kind: str, ref_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(SlipConfirmButton(kind, ref_id))
    return view


def admin_slip_view(kind: str, ref_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(SlipDecisionButton("ok", kind, ref_id))
    view.add_item(SlipDecisionButton("no", kind, ref_id))
    return view


# --------------------------------------------------------------------- cog
class PaymentsCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.cfg = bot.cfg
        self.db = bot.db

    # ------------------------------------------------------- เริ่มเก็บเงิน
    async def start_job_payment(self, job: dict) -> None:
        """ส่งสรุปยอด + QR ให้ลูกค้าใน DM และเปิดสถานะรอสลิป (ยอด 0 บาท → ส่งปุ่มรับทราบแทน)"""
        if job["total_price"] <= 0:
            await self._send_free_job_ack(job)
            return
        embed = payment_embed(
            self.cfg,
            title="💳 สรุปยอดชำระเงิน",
            description=(
                f"บิล `#{job['id']}` · {self.cfg.service_names(job['services'])}\n"
                f"พนักงาน: {job_staff_mentions(job)}"
            ),
            amount=job["total_price"],
        )
        await self.db.set_pending_slip(job["customer_id"], "JOB", job["id"], to_iso(now_utc()))
        sent = await send_dm(self.bot, job["customer_id"], embed=embed)
        if sent is None:
            await self.notify_admin_text(
                f"⚠️ ส่ง DM แจ้งยอดชำระบิล `#{job['id']}` ถึง <@{job['customer_id']}> ไม่สำเร็จ "
                f"(ลูกค้าปิด DM)",
                topic="slip",
            )

    async def _send_free_job_ack(self, job: dict) -> None:
        embed = job_embed(self.cfg, job, title="🎟️ ยืนยันนัด (ใช้สิทธิ์ฟรี)", color=COLOR_INFO)
        embed.description = (
            "บิลนี้ยอด **0 บาท** ไม่ต้องโอนและไม่ต้องส่งสลิปค่ะ\n"
            "กด **👍 รับทราบนัด** เพื่อยืนยัน แล้วบอทจะแจ้งเตือนก่อนถึงเวลาให้นะคะ"
        )
        view = discord.ui.View(timeout=None)
        view.add_item(JobAckButton(job["id"]))
        sent = await send_dm(self.bot, job["customer_id"], embed=embed, view=view)
        if sent is None:
            await self.notify_admin_text(
                f"⚠️ ส่ง DM ยืนยันนัดบิล `#{job['id']}` (ยอด 0 บาท) ถึง <@{job['customer_id']}> ไม่สำเร็จ "
                "(ลูกค้าปิด DM) — กด ✅ ชำระแล้ว ในเมนูรีเซปชั่นแทนได้",
                topic="slip",
            )

    async def acknowledge_free_job(self, interaction: discord.Interaction, job_id: int) -> None:
        job = await self.db.get_job(job_id)
        if job is None or interaction.user.id != job["customer_id"]:
            await interaction.response.send_message("ปุ่มนี้สำหรับลูกค้าของบิลนี้ค่ะ", ephemeral=True)
            return
        if job["total_price"] > 0:
            await interaction.response.send_message("บิลนี้มียอดชำระ ต้องส่งสลิปค่ะ", ephemeral=True)
            return
        await interaction.response.defer()
        ok, _ = await self.mark_job_paid(job_id, interaction.user)
        if not ok:
            await interaction.followup.send("บิลนี้ยืนยันไปแล้ว หรือถูกยกเลิกแล้วค่ะ")
            return
        await interaction.edit_original_response(view=None)
        await self.notify_admin_text(
            f"👍 <@{job['customer_id']}> กดรับทราบนัดบิล `#{job_id}` (ยอด 0 บาท · ใช้สิทธิ์ฟรี) แล้ว",
            topic="slip",
        )

    async def release_pending_slip(self, customer_id: int, kind: str, ref_id: int) -> None:
        """ปิดช่องรอสลิปของรายการนี้ (ถ้ายังชี้อยู่) แล้วชี้ไปที่รายการอื่นที่ลูกค้ายังค้างจ่าย

        ลูกค้ามีได้ช่องเดียว — ถ้ามีบิลค้างจ่าย 2 ใบ (เช่น บิลหลัก + บิลต่อเวลา) ใบหลังจะทับใบแรก
        พอใบหลังจบ ต้องย้ายช่องกลับไปที่ใบแรก ไม่งั้นสลิปของใบแรกไม่มีทางเข้าระบบ
        """
        if not await self.db.clear_pending_slip(customer_id, kind, ref_id):
            return
        waiting = (
            ("JOB", "บิล", "#",
             "SELECT id, total_price AS amount FROM jobs WHERE customer_id = ? AND status = 'ACCEPTED' "
             "AND total_price > 0 ORDER BY id DESC LIMIT 1"),
            ("VIP", "คำสั่งซื้อ VIP", "V#",
             "SELECT id, total_price AS amount FROM vip_orders WHERE customer_id = ? "
             "AND status = 'AWAITING_PAYMENT' ORDER BY id DESC LIMIT 1"),
            ("DON", "โดเนท", "D#",
             "SELECT id, amount FROM donations WHERE donor_id = ? AND status = 'AWAITING_PAYMENT' "
             "ORDER BY id DESC LIMIT 1"),
        )
        for next_kind, label, mark, sql in waiting:
            row = await self.db.fetchone(sql, (customer_id,))
            if row is None:
                continue
            await self.db.set_pending_slip(customer_id, next_kind, row["id"], to_iso(now_utc()))
            if next_kind == "JOB":  # VIP/โดเนทลูกค้ากดเอง ไม่ต้องทวง
                await send_dm(
                    self.bot,
                    customer_id,
                    embed=dm_embed(
                        "🧾 ยังมีบิลรอชำระ",
                        [("🧾", label, f"`{mark}{row['id']}`"), ("💰", "ยอด", f"**{money(row['amount'])}**")],
                        note="ส่งภาพสลิปของบิลนี้ใน DM นี้ได้เลยค่ะ",
                        color=COLOR_INFO,
                    ),
                )
            return

    async def start_vip_payment(self, order: dict) -> None:
        package = self.cfg.vip_package(order["package_key"])
        name = package["name"] if package else order["package_key"]
        detail = f"แพ็กเกจ: **{name}**\nราคาปกติ: {money(order['base_price'])}"
        if order["discount_amount"]:
            detail += f"\nส่วนลด ({order['discount_code']}): -{money(order['discount_amount'])}"

        embed = payment_embed(
            self.cfg,
            title="💎 สรุปยอดชำระ VIP",
            description=f"คำสั่งซื้อ `V#{order['id']}`\n{detail}",
            amount=order["total_price"],
        )
        await self.db.set_pending_slip(order["customer_id"], "VIP", order["id"], to_iso(now_utc()))
        await send_dm(self.bot, order["customer_id"], embed=embed)

    # ------------------------------------------------------------ รับสลิป
    async def receive_slip_image(self, message: discord.Message, pending: dict) -> None:
        """ลูกค้าส่งภาพสลิปเข้ามาใน DM"""
        attachment = next(
            (a for a in message.attachments if (a.content_type or "").startswith("image")), None
        )
        if attachment is None:
            return

        kind, ref_id = pending["kind"], pending["ref_id"]
        if kind == "JOB":
            await self.db.update_job(ref_id, slip_url=attachment.url)
        elif kind == "DON":
            await self.db.update_donation(ref_id, slip_url=attachment.url)
        else:
            await self.db.update_vip_order(ref_id, slip_url=attachment.url)

        mark = {"JOB": "#", "VIP": "V#", "DON": "D#"}[kind]
        embed = dm_embed(
            "📎 ได้รับภาพสลิปแล้ว",
            [("🧾", "รายการ", f"`{mark}{ref_id}`")],
            note="ตรวจภาพให้ถูกต้อง แล้วกด **ยืนยันส่งสลิป** · ส่งภาพผิด ส่งภาพใหม่ได้เลยค่ะ",
            color=COLOR_GOLD,
        )
        embed.set_image(url=attachment.url)
        await message.reply(embed=embed, view=slip_view(kind, ref_id))

    async def submit_slip_to_admin(
        self, interaction: discord.Interaction, kind: str, ref_id: int
    ) -> None:
        if kind == "JOB":
            record = await self.db.get_job(ref_id)
        elif kind == "DON":
            record = await self.db.get_donation(ref_id)
        else:
            record = await self.db.get_vip_order(ref_id)
        if record is None:
            await interaction.response.send_message("ไม่พบรายการนี้ในระบบค่ะ", ephemeral=True)
            return
        if not record.get("slip_url"):
            await interaction.response.send_message(
                "ยังไม่เห็นรูปสลิปเลยค่ะ ส่งรูปมาใน DM นี้ก่อนนะคะ", ephemeral=True
            )
            return
        if record["status"] not in ("ACCEPTED", "AWAITING_PAYMENT", "SLIP_PENDING"):
            await interaction.response.send_message(
                "รายการนี้ไม่อยู่ในสถานะรอชำระเงินแล้วค่ะ", ephemeral=True
            )
            return

        # เปลี่ยนเป็นรอตรวจแบบมีเงื่อนไข — ถ้าแอดมินเพิ่งยืนยัน/ยกเลิกไปแล้ว จะไม่ดึงสถานะกลับ
        table = {"JOB": "jobs", "VIP": "vip_orders", "DON": "donations"}[kind]
        if not await self.db.claim(
            table, ref_id, ["ACCEPTED", "AWAITING_PAYMENT", "SLIP_PENDING"], status="SLIP_PENDING"
        ):
            await interaction.response.send_message("รายการนี้ไม่อยู่ในสถานะรอชำระเงินแล้วค่ะ", ephemeral=True)
            return
        await interaction.response.defer()

        if kind == "JOB":
            title = f"🔎 สลิปรอตรวจสอบ · บิล #{ref_id}"
            rows = [
                ("👤", "ลูกค้า", f"<@{record['customer_id']}>"),
                ("💃", "พนักงาน", job_staff_mentions(record)),
                ("🛎️", "บริการ", self.cfg.service_names(record["services"])),
                ("💰", "ยอด", f"**{money(record['total_price'])}**"),
            ]
        elif kind == "DON":
            title = f"🔎 สลิปรอตรวจสอบ · โดเนท #{ref_id}"
            rows = [
                ("👤", "ผู้โดเนท", f"<@{record['donor_id']}>" + (" *(ไม่เปิดเผยชื่อ)*" if record["anonymous"] else "")),
                ("🎁", "ให้", f"<@{record['recipient_id']}>" if record["recipient_id"] else "ร้าน"),
                ("💰", "ยอด", f"**{money(record['amount'])}**"),
            ]
            if record.get("message"):
                rows.append(("💬", "ข้อความ", record["message"]))
        else:
            package = self.cfg.vip_package(record["package_key"])
            title = f"🔎 สลิปรอตรวจสอบ · VIP #{ref_id}"
            rows = [
                ("👤", "ลูกค้า", f"<@{record['customer_id']}>"),
                ("💎", "แพ็กเกจ", package["name"] if package else record["package_key"]),
                ("💰", "ยอด", f"**{money(record['total_price'])}**"),
            ]

        embed = discord.Embed(title=title, description=rows_text(rows), color=COLOR_GOLD)
        embed.set_image(url=record["slip_url"])
        await self.notify_admin(embed=embed, view=admin_slip_view(kind, ref_id), topic="slip")

        await interaction.edit_original_response(
            embed=dm_embed(
                "📤 ส่งสลิปให้แอดมินแล้ว",
                lead="รอแอดมินตรวจสอบสักครู่นะคะ ⏳",
                note="ผลการตรวจจะแจ้งกลับมาทาง DM นี้ค่ะ",
                color=COLOR_INFO,
            ),
            view=None,
        )

    # -------------------------------------------------------- ตัดสินใจสลิป
    async def approve_slip(self, interaction: discord.Interaction, kind: str, ref_id: int) -> None:
        await interaction.response.defer()
        if kind == "JOB":
            ok, msg = await self.mark_job_paid(ref_id, interaction.user)
        elif kind == "DON":
            ok, msg = await self.bot.get_cog("DonateCog").approve(ref_id, interaction.user)
        else:
            vip = self.bot.get_cog("VipCog")
            ok, msg = await vip.activate_order(ref_id, interaction.user)

        await self._finish_admin_message(interaction, msg, COLOR_OK if ok else COLOR_DANGER)

    async def reject_slip(
        self, interaction: discord.Interaction, kind: str, ref_id: int, reason: str = ""
    ) -> None:
        await interaction.response.defer()
        if kind == "JOB":
            # ปฏิเสธสลิป = ยกเลิกได้เฉพาะบิลที่ยังไม่จ่าย (กันแอดมินอีกคนเพิ่งยืนยันสลิปอีกใบของบิลเดียวกัน)
            ok, msg = await self.cancel_job(
                ref_id, interaction.user, reason or None, from_statuses=["ACCEPTED", "SLIP_PENDING"]
            )
        elif kind == "DON":
            ok, msg = await self.bot.get_cog("DonateCog").reject(ref_id, interaction.user, reason)
        else:
            order = await self.db.get_vip_order(ref_id)
            if order is None:
                ok, msg = False, "ไม่พบคำสั่งซื้อนี้"
            elif not await self.db.claim(
                "vip_orders", ref_id, ["AWAITING_PAYMENT", "SLIP_PENDING"], status="CANCELLED"
            ):
                ok, msg = False, "คำสั่งซื้อนี้ถูกดำเนินการไปแล้ว (ยืนยัน/ยกเลิกแล้ว)"
            else:
                await self.release_pending_slip(order["customer_id"], "VIP", ref_id)
                await self.clear_stale_meta("VIP", ref_id)
                await send_dm(
                    self.bot,
                    order["customer_id"],
                    embed=dm_embed(
                        "❌ คำสั่งซื้อ VIP ถูกยกเลิก",
                        [("💎", "คำสั่งซื้อ", f"`V#{ref_id}`"), *([("📝", "เหตุผล", reason)] if reason else [])],
                        note="หากมีข้อสงสัย พิมพ์ถามแอดมินใน DM นี้ได้เลยค่ะ",
                        color=COLOR_DANGER,
                    ),
                )
                reason_suffix = f"\nเหตุผล: {reason}" if reason else ""
                ok, msg = True, (
                    f"ยกเลิกคำสั่งซื้อ VIP `#{ref_id}` แล้ว โดย {interaction.user.mention}{reason_suffix}"
                )

        await self._finish_admin_message(interaction, msg, COLOR_OK if ok else COLOR_DANGER)

    async def _finish_admin_message(
        self, interaction: discord.Interaction, text: str, color: int
    ) -> None:
        message = interaction.message
        if message is None:
            await interaction.followup.send(text, ephemeral=True)
            return
        embed = message.embeds[0] if message.embeds else discord.Embed()
        embed.color = color
        embed.add_field(name="📋 ผลการตรวจสอบ", value=text, inline=False)
        await message.edit(embed=embed, view=None)

    # ------------------------------------------------------------ สถานะบิล
    async def mark_job_paid(self, job_id: int, admin: discord.abc.User) -> tuple[bool, str]:
        job = await self.db.get_job(job_id)
        if job is None:
            return False, "ไม่พบบิลนี้ในระบบ"
        if job["status"] in ("PAID", "COMPLETED"):
            return False, "บิลนี้จ่ายแล้ว"
        if job["status"] == "CANCELLED":
            return False, "บิลนี้ถูกยกเลิกไปแล้ว"

        # เปลี่ยนสถานะแบบมีเงื่อนไข — แอดมิน 2 คนกดพร้อมกัน จะมีแค่คนเดียวที่ผ่าน (กัน DM/Sheets ซ้ำ)
        if not await self.db.claim_job(job_id, OPEN_BILL, status="PAID", paid_at=to_iso(now_utc())):
            return False, "บิลนี้ถูกดำเนินการไปแล้ว (ชำระแล้ว/ยกเลิกแล้ว)"
        await self.release_pending_slip(job["customer_id"], "JOB", job_id)
        await self.clear_job_meta(job_id)
        job = await self.db.get_job(job_id)

        free = job["total_price"] <= 0
        paid_embed = job_embed(
            self.cfg, job, title="✅ ยืนยันนัดแล้ว" if free else "✅ ชำระเงินสำเร็จ ขอบคุณค่ะ 💜", color=COLOR_OK
        )
        paid_embed.set_footer(text="บอทจะแจ้งเตือนก่อนถึงเวลาและก่อนหมดเวลาให้อัตโนมัติ")
        await send_dm(self.bot, job["customer_id"], embed=paid_embed)
        for sid, share in job_shares(job).items():
            await send_dm(
                self.bot,
                sid,
                embed=dm_embed(
                    "👍 ลูกค้ายืนยันนัดแล้ว (ใช้สิทธิ์ฟรี)" if free else "💰 ลูกค้าชำระเงินแล้ว",
                    [
                        ("🧾", "บิล", f"`#{job_id}`"),
                        ("💵", "ยอดบิล", money(job["total_price"])),
                        ("💜", "ส่วนแบ่งของคุณ", f"**{money(share)}**"),
                    ],
                    color=COLOR_OK,
                ),
            )

        await self.log_job_to_sheet(job)
        return True, f"ยืนยันสลิปแล้ว โดย {admin.mention} · บิล `#{job_id}` สถานะ **ชำระแล้ว**"

    async def cancel_core(self, job: dict, from_statuses: list[str]) -> bool:
        """งานยกเลิกบิลที่ทุกทางต้องทำเหมือนกัน (แอดมินยกเลิก / พนักงานปฏิเสธ / หมดเวลาจ่าย)

        เปลี่ยนสถานะแบบมีเงื่อนไข → ปลดช่องรอสลิป → คืนสิทธิ์ฟรี → ถอนเวลาต่อออกจากบิลแม่
        → ลบตัวกันแจ้งเตือนซ้ำ · คืน False ถ้ามีคนดำเนินการบิลนี้ไปก่อนแล้ว
        (ส่วนการแจ้งเตือนแต่ละทางต่างกัน ให้ผู้เรียกทำเอง)
        """
        job_id = job["id"]
        if not await self.db.claim_job(job_id, from_statuses, status="CANCELLED", cancelled_at=to_iso(now_utc())):
            return False
        await self.release_pending_slip(job["customer_id"], "JOB", job_id)

        # คืนสิทธิ์ฟรีที่เคยล็อกไว้ตอนเปิดบิล (ถ้ามี)
        if job.get("quota_services") and job.get("quota_cycle"):
            await release_quota_for_job(self.db, job["customer_id"], job["quota_services"], job["quota_cycle"])

        # ถ้าเป็นบิลต่อเวลา ให้ถอนเวลาที่ต่อออกจากบิลแม่
        if job["job_type"] == "EXTEND" and job.get("parent_job_id"):
            parent = await self.db.get_job(job["parent_job_id"])
            if parent is not None:
                new_end = from_iso(parent["end_time"]) - dt.timedelta(minutes=job["duration_minutes"])
                await self.db.update_job(
                    parent["id"],
                    end_time=to_iso(new_end),
                    duration_minutes=max(parent["duration_minutes"] - job["duration_minutes"], 0),
                )
        await self.clear_job_meta(job_id)
        return True

    async def clear_stale_meta(self, kind: str, ref_id: int) -> None:
        """ลบตัวกันแจ้งเตือน "สลิปค้างตรวจ" ของรายการที่จบแล้ว"""
        await self.db.delete_meta(f"stale:slipseen:{kind}:{ref_id}", f"stale:slip:{kind}:{ref_id}")

    async def clear_job_meta(self, job_id: int) -> None:
        """ลบตัวกันแจ้งเตือนซ้ำของบิลที่จบแล้ว (ไม่ให้ตาราง meta โตขึ้นเรื่อยๆ)"""
        await self.clear_stale_meta("JOB", job_id)
        await self.db.delete_meta(f"stale:staff:{job_id}", f"stale:pay:{job_id}", f"stale:ack:{job_id}")

    async def purge_finished_meta(self) -> int:
        """เก็บกวาดตัวกันแจ้งเตือนของบิล/VIP/โดเนทที่จบไปแล้ว (ค้างจากเวอร์ชันก่อน)"""
        removed = 0
        ref = "CAST(substr(key, length(rtrim(key, '0123456789')) + 1) AS INTEGER)"
        for pattern, table, done in (
            ("stale:slip%:JOB:%", "jobs", "'PAID','COMPLETED','CANCELLED'"),
            ("stale:staff:%", "jobs", "'PAID','COMPLETED','CANCELLED'"),
            ("stale:pay:%", "jobs", "'PAID','COMPLETED','CANCELLED'"),
            ("stale:ack:%", "jobs", "'PAID','COMPLETED','CANCELLED'"),
            ("stale:slip%:VIP:%", "vip_orders", "'ACTIVE','EXPIRED','CANCELLED'"),
            ("stale:slip%:DON:%", "donations", "'PAID','CANCELLED'"),
        ):
            removed += await self.db.execute_count(
                f"DELETE FROM meta WHERE key LIKE ? AND {ref} IN (SELECT id FROM {table} WHERE status IN ({done}))",
                (pattern,),
            )
        return removed

    async def cancel_job(
        self,
        job_id: int,
        admin: discord.abc.User,
        reason: str | None = None,
        *,
        from_statuses: list[str] | None = None,
    ) -> tuple[bool, str]:
        job = await self.db.get_job(job_id)
        if job is None:
            return False, "ไม่พบบิลนี้ในระบบ"
        if job["status"] == "CANCELLED":
            return False, "บิลนี้ถูกยกเลิกไปแล้ว"
        allowed = from_statuses or [*OPEN_BILL, "PAID", "COMPLETED"]
        if job["status"] not in allowed:
            return False, "บิลนี้ถูกดำเนินการไปแล้ว ยกเลิกจากตรงนี้ไม่ได้ (ถ้าต้องการยกเลิกจริงใช้ ❌ ยกเลิกบิล)"
        if not await self.cancel_core(job, allowed):
            return False, "บิลนี้ถูกดำเนินการไปแล้ว"

        note = dm_embed(
            "❌ บิลถูกยกเลิก",
            [("🧾", "บิล", f"`#{job_id}`"), *([("📝", "เหตุผล", reason)] if reason else [])],
            note="ยอดเงินจะไม่ถูกบันทึกลงบัญชีค่ะ",
            color=COLOR_DANGER,
        )
        # บิลที่พนักงานยังไม่กดรับ ลูกค้ายังไม่เคยได้รับแจ้ง — ไม่ต้อง DM ให้งง
        customers = [] if job["status"] == "PENDING_STAFF" else job_customer_ids(job)
        for uid in [*customers, *job_staff_ids(job)]:
            await send_dm(self.bot, uid, embed=note)

        # ยกเลิกบิลแม่ = ยกเลิกบิลต่อเวลาที่ยังไม่จ่ายด้วย (ไม่งั้นลูกค้ายังถูกเก็บเงินค่าต่อเวลา)
        extra = ""
        if job["job_type"] == "NORMAL":
            for child in await self.db.child_jobs(job_id, [*OPEN_BILL, "PAID", "COMPLETED"]):
                if child["status"] in ("PAID", "COMPLETED"):
                    extra += f"\n⚠️ บิลต่อเวลา `#{child['id']}` ชำระแล้ว ตรวจสอบ/ยกเลิกแยกเองถ้าต้องคืนเงิน"
                    continue
                ok, _ = await self.cancel_job(child["id"], admin, f"ยกเลิกตามบิลหลัก #{job_id}")
                if ok:
                    extra += f"\nยกเลิกบิลต่อเวลา `#{child['id']}` ด้วย"

        sheet_note = await self.remove_job_from_sheet(job)
        reason_suffix = f"\nเหตุผล: {reason}" if reason else ""
        return True, f"ยกเลิกบิล `#{job_id}` แล้ว โดย {admin.mention}\n{sheet_note}{reason_suffix}{extra}"

    async def remove_job_from_sheet(self, job: dict) -> str:
        """ลบแถวของบิลที่ถูกยกเลิกออกจาก Google Sheets — คืนข้อความบอกผล"""
        if not job.get("sheet_logged"):
            return "(บิลนี้ยังไม่ได้ลง Google Sheets)"
        paid = from_iso(job.get("paid_at"))
        prefer = month_title(paid.astimezone(self.cfg.tz)) if paid else None
        removed = await self.bot.sheets.delete_rows(str(job["id"]), prefer)
        for n in range(2, len(job_shares(job)) + 1):
            extra = await self.bot.sheets.delete_rows(f"{job['id']}-{n}", prefer)
            if removed is not None:
                removed = None if extra is None else removed + extra
        if removed is None:
            return f"⚠️ ลบแถวบิล `#{job['id']}` ใน Google Sheets ไม่สำเร็จ ลบในชีตเองด้วยนะคะ ไม่งั้นยอดจะไม่ตรง"
        await self.db.update_job(job["id"], sheet_logged=0)
        if removed == 0:
            return f"(ไม่เจอแถวบิล `#{job['id']}` ในชีต อาจถูกลบไปแล้ว)"
        return f"🗑️ ลบแถวบิล `#{job['id']}` ออกจาก Google Sheets แล้ว"

    async def reject_job_by_staff(self, job: dict, staff: discord.abc.User, reason: str) -> bool:
        """พนักงานปฏิเสธงาน — ยกเลิกบิลเงียบๆ (ลูกค้ายังไม่เคยรู้เรื่องบิลนี้) · False ถ้าบิลไม่ได้รอรับงานแล้ว"""
        if not await self.cancel_core(job, ["PENDING_STAFF"]):
            return False

        for sid in job_staff_ids(job):
            if sid != staff.id:
                await send_dm(
                    self.bot,
                    sid,
                    embed=dm_embed(
                        "❌ บิลถูกยกเลิก",
                        [("🧾", "บิล", f"`#{job['id']}`")],
                        note="มีพนักงานในทีมไม่สะดวกรับงานนี้ รีเซปชั่นจะเปิดบิลใหม่ให้ถ้าจำเป็นค่ะ",
                        color=COLOR_DANGER,
                    ),
                )

        await self.notify_admin(
            embed=dm_embed(
                "❌ พนักงานปฏิเสธงาน",
                [
                    ("🧾", "บิล", f"`#{job['id']}`"),
                    ("💃", "ปฏิเสธโดย", staff.mention),
                    *([("📝", "เหตุผล", reason)] if reason else []),
                    ("👤", "ลูกค้า", f"<@{job['customer_id']}>"),
                    ("🛎️", "บริการ", self.cfg.service_names(job["services"])),
                ],
                note="เช็กแล้วเปิดบิลใหม่ให้ถูกต้อง หรือเปลี่ยนพนักงานค่ะ",
                color=COLOR_DANGER,
            )
        )
        return True

    # -------------------------------------------------- บิลค้าง (เรียกจากลูป)
    async def _once(self, key: str) -> bool:
        """คืน True ครั้งแรกที่เจอ key นี้ (กันแจ้งเตือนซ้ำทุกรอบลูป)"""
        if await self.db.get_meta(key):
            return False
        await self.db.set_meta(key, to_iso(now_utc()))
        return True

    async def check_stale_bills(self) -> None:
        """จัดการบิลที่ค้าง (ตั้งนาทีได้ที่ ⚙️ ตั้งค่าร้าน · 0 = ปิดข้อนั้น)

        - พนักงานยังไม่กดรับงาน → เตือนพนักงานที่ยังไม่กด + แจ้งรีเซปชั่น 1 ครั้ง
        - ลูกค้ายังไม่ส่งสลิป → DM เตือน 1 ครั้ง แล้วยกเลิกอัตโนมัติเมื่อเลยกำหนด
          (กำหนด = รับงาน + payment_cancel_minutes แต่ไม่ก่อนเวลาเริ่มงาน เผื่อจองล่วงหน้า)
        - บิล 0 บาท (ใช้สิทธิ์ฟรี) ไม่มีเงินให้ทวง → เตือนให้กดรับทราบ และแจ้งรีเซปชั่น ไม่ยกเลิกให้
        (สลิปค้างตรวจ ดูที่ SchedulerCog.check_stale_slips)
        """
        now = now_utc()
        staff_wait = dt.timedelta(minutes=self.cfg.staff_accept_minutes)
        pay_remind = dt.timedelta(minutes=self.cfg.payment_remind_minutes)
        pay_cancel = dt.timedelta(minutes=self.cfg.payment_cancel_minutes)

        for job in await self.db.jobs_by_status(["PENDING_STAFF", "ACCEPTED"]):
            jid = job["id"]
            if job["status"] == "PENDING_STAFF":
                if not staff_wait or now - from_iso(job["created_at"]) < staff_wait:
                    continue
                if not await self._once(f"stale:staff:{jid}"):
                    continue
                from .reception import accept_view  # import ตรงนี้กัน import วนกัน

                waiting = [s for s in job_staff_ids(job) if s not in job["accepted_by"]]
                for sid in waiting:
                    await send_dm(
                        self.bot,
                        sid,
                        embed=dm_embed(
                            "⏳ มีงานรอคุณกดรับ",
                            [("🧾", "บิล", f"`#{jid}`"), ("🕒", "เริ่ม", f"<t:{int(from_iso(job['start_time']).timestamp())}:t>")],
                            note="กด **รับงาน** หรือ **ปฏิเสธงาน** ด้านล่างได้เลยค่ะ",
                            color=COLOR_WARN,
                        ),
                        view=accept_view(jid),
                    )
                await self.notify_admin_text(
                    f"⏳ บิล `#{jid}` รอ {' '.join(f'<@{s}>' for s in waiting)} กดรับงานเกิน {_minutes(staff_wait)} นาทีแล้ว "
                    "ทักพนักงาน หรือกด ❌ ยกเลิกบิล แล้วเปิดใหม่"
                )
                continue

            # ACCEPTED = ลูกค้ายังไม่ได้ยืนยันส่งสลิป (รวมกรณีอัปรูปแล้วแต่ไม่กดยืนยัน)
            accepted = from_iso(job.get("accepted_at") or job["created_at"])
            waited = now - accepted
            if job["total_price"] <= 0:
                if pay_remind and waited >= pay_remind and await self._once(f"stale:ack:{jid}"):
                    await self._send_free_job_ack(job)
                    await self.notify_admin_text(
                        f"👍 บิล `#{jid}` (ยอด 0 บาท) <@{job['customer_id']}> ยังไม่กดรับทราบนัด บอทส่งปุ่มให้ใหม่แล้ว "
                        "— กด ✅ ยืนยันชำระเงิน แทนลูกค้าได้",
                        topic="slip",
                    )
                continue

            deadline = max(accepted + pay_cancel, from_iso(job["start_time"])) if pay_cancel else None
            if deadline is not None and now >= deadline:
                ok, _ = await self.cancel_job(
                    jid, self.bot.user, "ไม่ได้ชำระเงินภายในเวลาที่กำหนด", from_statuses=["ACCEPTED"]
                )
                if ok:
                    await self.notify_admin_text(
                        f"⌛ ยกเลิกบิล `#{jid}` อัตโนมัติ <@{job['customer_id']}> ไม่ได้ส่งสลิปตามกำหนด", topic="slip"
                    )
            elif pay_remind and waited >= pay_remind and await self._once(f"stale:pay:{jid}"):
                rows = [("🧾", "บิล", f"`#{jid}`"), ("💰", "ยอด", f"**{money(job['total_price'])}**")]
                note = "ส่งภาพสลิปใน DM นี้ แล้วกด **ยืนยันส่งสลิป** ได้เลยค่ะ"
                if deadline is not None:
                    rows.append(("⏳", "ชำระภายใน", f"<t:{int(deadline.timestamp())}:t>"))
                    note += " เลยเวลาแล้วระบบจะยกเลิกบิลให้อัตโนมัติ"
                await send_dm(
                    self.bot,
                    job["customer_id"],
                    embed=dm_embed("💳 อย่าลืมชำระเงินนะคะ", rows, note=note, color=COLOR_GOLD),
                )

    # ----------------------------------------------------- Google Sheets
    # ----------------------------------------------------- Google Sheets
    def _sheet_place(self, paid_iso: str | None) -> tuple[str, str, dt.datetime]:
        """(ชื่อแท็บเดือน, ชื่อรอบ, เวลาชำระแบบเวลาไทย) ของรายการที่ชำระตอนนั้น"""
        paid = (from_iso(paid_iso) or now_utc()).astimezone(self.cfg.tz)
        return month_title(paid), cycle_label(self.cfg, paid), paid

    async def log_job_to_sheet(self, job: dict) -> None:
        if not self.bot.sheets.ready or job.get("sheet_logged"):
            return

        tz = self.cfg.tz
        guild = self.bot.get_guild(job["guild_id"])
        start, end = from_iso(job["start_time"]), from_iso(job["end_time"])
        title, label, _ = self._sheet_place(job.get("paid_at"))
        shares = job_shares(job)
        main_share = shares.get(job["staff_id"], job["staff_share"])
        row = [
            job["id"],
            label,
            fmt_date(start, tz),
            f"{fmt_time(start, tz)}–{fmt_time(end, tz)}",
            ", ".join([await display_name(self.bot, guild, cid) for cid in job_customer_ids(job)]),
            f"'{job['customer_id']}",
            await display_name(self.bot, guild, job["staff_id"]),
            f"'{job['staff_id']}",
            self.cfg.service_names(job["services"]),
            self.cfg.room_name(job.get("room")),
            job["total_price"],
            main_share,
            job["shop_share"],
            "ต่อเวลา" if job["job_type"] == "EXTEND" else "ปกติ",
            self.cfg.vip_tier_name(job.get("vip_tier")) if job.get("vip_tier") else "ลูกค้าทั่วไป",
            " · ".join(filter(None, [
                job.get("note") or "",
                f"พนักงาน {len(shares)} คน" if len(shares) > 1 else "",
                f"กลุ่มบิล #{job['group_id']}" if job.get("group_id") else "",
                f"ลูกค้า {len(job_customer_ids(job))} คน (คนแรกจ่าย)" if len(job_customer_ids(job)) > 1 else "",
                "คีย์ย้อนหลัง" if job.get("backfilled") else "",
            ])),
        ]
        # ลงแท็บเดือนที่บิลนี้ชำระ (ไม่ใช่เดือนปัจจุบันเสมอไป — กันบิลย้อนหลังไปลงผิดแท็บ)
        ok = await self.bot.sheets.append_job_row(title, row)
        # พนักงานร่วม: แถวละคน (เลขที่ 12-2, 12-3 …) ยอด In = 0 ร้าน = 0 ส่วนแบ่ง = ของคนนั้น → สรุปจ่ายรายคนในชีตถูกต้อง
        for n, sid in enumerate([s for s in shares if s != job["staff_id"]], start=2):
            extra = list(row)
            extra[0] = f"{job['id']}-{n}"
            extra[6] = await display_name(self.bot, guild, sid)
            extra[7] = f"'{sid}"
            extra[10], extra[11], extra[12] = 0, shares[sid], 0
            extra[13] = "พนักงานร่วม"
            extra[15] = f"ทำงานร่วมบิล #{job['id']}"
            ok = await self.bot.sheets.append_job_row(title, extra) and ok
        if ok:
            await self.db.update_job(job["id"], sheet_logged=1)
        # มีคนกดยกเลิกบิลระหว่างที่กำลังลงชีต → ตอนนั้นยังไม่มีแถวให้ลบ ต้องลบตรงนี้ ไม่งั้นยอดในชีตเกิน
        latest = await self.db.get_job(job["id"])
        if latest is not None and latest["status"] == "CANCELLED":
            await self.remove_job_from_sheet({**latest, "sheet_logged": 1})

    async def log_vip_to_sheet(self, order: dict) -> bool:
        """ลงการขาย VIP ในแท็บบัญชี 1 แถว (เลขที่ V#…) — มีพนักงานแนะนำ = ได้ค่าคอม ที่เหลือเข้าร้าน"""
        if not self.bot.sheets.ready or order.get("sheet_logged"):
            return False
        guild = self.bot.get_guild(order["guild_id"])
        title, label, paid = self._sheet_place(order.get("paid_at"))
        pkg = self.cfg.vip_package(order["package_key"]) or {}
        seller = order.get("seller_id")
        commission = float(order.get("commission") or 0)
        notes = []
        if order.get("discount_code"):
            notes.append(f"โค้ด {order['discount_code']} -{order['discount_amount']:,.0f}")
        if seller:
            notes.append(f"ค่าคอม {self.cfg.vip_commission_percent:g}%")
        row = [
            f"V#{order['id']}",
            label,
            fmt_date(paid, self.cfg.tz),
            fmt_time(paid, self.cfg.tz),
            await display_name(self.bot, guild, order["customer_id"]),
            f"'{order['customer_id']}",
            await display_name(self.bot, guild, seller) if seller else "ร้าน",
            f"'{seller or 0}",
            f"💎 {pkg.get('name', order['package_key'])}",
            "",
            order["total_price"],
            commission,
            round(order["total_price"] - commission, 2),
            "VIP",
            self.cfg.vip_tier_name(pkg.get("tier")) if pkg.get("tier") else "",
            " · ".join(notes),
        ]
        if not await self.bot.sheets.append_job_row(title, row):
            return False
        await self.db.update_vip_order(order["id"], sheet_logged=1)
        return True

    async def sync_unlogged_to_sheet(self) -> dict:
        """ลงชีตย้อนหลังให้บิล/โดเนทที่ชำระแล้วแต่ยังไม่ได้ลง (เช่น ตอนนั้น Sheets ล่ม / ยังไม่ได้เปิดใช้)"""
        result = {"jobs": 0, "donations": 0, "vip": 0, "failed": 0}
        if not self.bot.sheets.ready:
            return result
        jobs = await self.db.fetchall(
            "SELECT id FROM jobs WHERE status IN ('PAID','COMPLETED') AND COALESCE(sheet_logged,0) = 0 ORDER BY paid_at"
        )
        for row in jobs:
            job = await self.db.get_job(row["id"])
            await self.log_job_to_sheet(job)
            if (await self.db.get_job(row["id"])).get("sheet_logged"):
                result["jobs"] += 1
            else:
                result["failed"] += 1
        for o in await self.db.fetchall(
            "SELECT * FROM vip_orders WHERE status = 'ACTIVE' AND paid_at IS NOT NULL AND COALESCE(sheet_logged,0) = 0 ORDER BY paid_at"
        ):
            if await self.log_vip_to_sheet(o):
                result["vip"] += 1
            else:
                result["failed"] += 1
        donate = self.bot.get_cog("DonateCog")
        if donate is not None:
            for d in await self.db.fetchall(
                "SELECT * FROM donations WHERE status = 'PAID' AND COALESCE(sheet_logged,0) = 0 ORDER BY paid_at"
            ):
                await donate._log_to_sheet(d)
                if (await self.db.get_donation(d["id"])).get("sheet_logged"):
                    result["donations"] += 1
                else:
                    result["failed"] += 1
        return result

    # -------------------------------------------------------------- utils
    async def notify_admin(
        self,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
        topic: str | None = None,
    ) -> discord.Message | None:
        """ส่งเข้าห้องแอดมิน — topic = ห้องแยกตามเรื่อง (ticket / slip / attendance / log) ถ้าไม่ได้ตั้งจะส่งห้องแอดมิน"""
        channel = self.bot.get_channel(self.cfg.channel_id(topic)) if topic else None
        if channel is None:
            channel = self.bot.get_channel(self.cfg.channel_id("admin"))
        if channel is None:
            log.warning("ไม่พบห้องแอดมิน (channels.admin) ใน config")
            return None
        kwargs: dict = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        return await channel.send(**kwargs)

    async def notify_admin_text(self, text: str, *, topic: str | None = None) -> None:
        await self.notify_admin(content=text, topic=topic)


async def setup(bot: commands.Bot) -> None:
    bot.add_dynamic_items(SlipConfirmButton, SlipDecisionButton, JobAckButton)
    await bot.add_cog(PaymentsCog(bot))
