"""ลูปเบื้องหลัง: แจ้งเตือนเวลางาน, ปิด Ticket ค้าง, VIP หมดอายุ, ตัดรอบรายสัปดาห์"""
from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core.cycle import cycle_label, cycle_start_local, cycle_title, next_cutoff_local, period_start
from core.embeds import COLOR_INFO, COLOR_OK, COLOR_WARN, dm_embed, split_embed
from core.pricing import job_customer_ids, job_shares, job_staff_ids, job_staff_mentions
from core.sheets import month_title
from core.utils import (
    busy,
    discord_ts,
    display_name,
    fmt_datetime,
    from_iso,
    is_admin,
    money,
    now_utc,
    send_dm,
    to_iso,
)

log = logging.getLogger("olp.scheduler")

RUNNING_STATUSES = ["PAID"]  # แจ้งเตือนเวลาเฉพาะบิลที่ชำระเงินแล้วเท่านั้น


class SchedulerCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.cfg = bot.cfg
        self.db = bot.db

    async def cog_load(self) -> None:
        self.tick.change_interval(seconds=self.cfg.loop_seconds)
        self.tick.start()

    async def cog_unload(self) -> None:
        self.tick.cancel()

    # ------------------------------------------------------------- main loop
    @tasks.loop(seconds=35)
    async def tick(self) -> None:
        payments = self.bot.get_cog("PaymentsCog")
        # แยก try ทีละขั้น — ขั้นไหนพังจะไม่ทำให้ขั้นที่เหลือหยุดทำงานไปด้วย
        for name, step in (
            ("แจ้งเตือนเวลางาน", self.check_jobs),
            ("ตั๋วสอบถาม", self.check_tickets),
            ("บิลค้าง", payments.check_stale_bills),
            ("สลิปค้างตรวจ", self.check_stale_slips),
            ("VIP หมดอายุ", self.check_vip_expiry),
            ("ตัดรอบ", self.check_cutoff),
        ):
            try:
                await step()
            except Exception:  # noqa: BLE001 - ลูปต้องไม่ตาย
                log.exception("เกิดข้อผิดพลาดใน background loop (%s)", name)

    @tick.before_loop
    async def before_tick(self) -> None:
        await self.bot.wait_until_ready()
        # ตั้งค่ารอบปัจจุบันครั้งแรก (ไม่ส่งสรุปย้อนหลัง)
        if await self.db.get_meta("current_cycle") is None:
            now_local = dt.datetime.now(self.cfg.tz)
            await self.db.set_meta("current_cycle", cycle_title(self.cfg, now_local))
            await self.db.set_meta(
                "last_cutoff", cycle_start_local(now_local, self.cfg).date().isoformat()
            )
        payments = self.bot.get_cog("PaymentsCog")
        for name, step in (
            ("เก็บกวาดตาราง meta", payments.purge_finished_meta),
            ("เติมรายการที่ยังไม่ได้ลง Google Sheets", payments.sync_unlogged_to_sheet),
        ):
            try:
                result = await step()
                if result:
                    log.info("%s: %s", name, result)
            except Exception:  # noqa: BLE001 - งานเสริมพัง ลูปหลักต้องเริ่มได้
                log.exception("%s ตอนเปิดบอทไม่สำเร็จ", name)

    # ------------------------------------------------------- แจ้งเตือนเวลางาน
    async def check_jobs(self) -> None:
        now = now_utc()
        before_start = dt.timedelta(minutes=self.cfg.before_start_minutes)
        before_end = dt.timedelta(minutes=self.cfg.before_end_minutes)

        for job in await self.db.jobs_by_status(RUNNING_STATUSES):
            start, end = from_iso(job["start_time"]), from_iso(job["end_time"])

            # บิลต่อเวลาจบพร้อมบิลแม่ (บิลแม่แจ้งเตือนอยู่แล้ว) — ไม่ส่ง DM ซ้ำ
            silent = job["job_type"] == "EXTEND"

            if not job["notified_start"] and now >= start - before_start:
                await self.db.update_job(job["id"], notified_start=1)
                if now < end and not silent:
                    await self._notify_start(job, start)

            if not job["notified_end"] and now >= end - before_end:
                await self.db.update_job(job["id"], notified_end=1)
                if not silent:
                    await self._notify_end(job, end)

            if now >= end and not job["review_sent"]:
                await self.db.update_job(job["id"], review_sent=1)
                # เปลี่ยนเฉพาะบิลที่ยัง PAID อยู่จริง (ถ้าแอดมินเพิ่งยกเลิก จะไม่ถูกดึงกลับมาเป็นรายได้)
                if await self.db.claim_job(job["id"], ["PAID"], status="COMPLETED") and not silent:
                    await self.bot.get_cog("ReviewsCog").send_review_invite(job)

    async def _notify_start(self, job: dict, start: dt.datetime) -> None:
        minutes = self.cfg.before_start_minutes
        room = [("🚪", "ห้อง", self.cfg.room_name(job["room"]))] if job.get("room") else []
        staff_embed = dm_embed(
            f"⏰ อีก {minutes} นาทีจะถึงเวลางาน",
            [
                ("🧾", "บิล", f"`#{job['id']}`"),
                ("👤", "ลูกค้า", " ".join(f"<@{c}>" for c in job_customer_ids(job))),
                ("🛎️", "บริการ", self.cfg.service_names(job["services"])),
                *room,
                ("🟢", "เริ่ม", discord_ts(start)),
            ],
            note="เตรียมตัวได้แล้วค่ะ",
            color=COLOR_WARN,
        )
        for sid in job_staff_ids(job):
            await send_dm(self.bot, sid, embed=staff_embed)
        customer_embed = dm_embed(
            f"⏰ อีก {minutes} นาทีจะถึงเวลานัด",
            [
                ("🧾", "บิล", f"`#{job['id']}`"),
                ("💃", "พนักงาน", job_staff_mentions(job)),
                *room,
                ("🟢", "เริ่ม", discord_ts(start)),
            ],
            note="เตรียมเข้าร้านได้แล้วค่ะ",
            color=COLOR_WARN,
        )
        for cid in job_customer_ids(job):
            await send_dm(self.bot, cid, embed=customer_embed)

    async def _notify_end(self, job: dict, end: dt.datetime) -> None:
        embed = dm_embed(
            f"⌛ อีก {self.cfg.before_end_minutes} นาทีจะหมดเวลา",
            [("🧾", "บิล", f"`#{job['id']}`"), ("🔴", "จบเวลา", discord_ts(end))],
            note="อยากต่อเวลา ทักแอดมินให้เปิดบิลต่อเวลาได้เลยค่ะ",
            color=COLOR_WARN,
        )
        for uid in [*job_staff_ids(job), *job_customer_ids(job)]:
            await send_dm(self.bot, uid, embed=embed)

    # ------------------------------------------------------------- Ticket
    async def check_tickets(self) -> None:
        limit = dt.timedelta(minutes=self.cfg.ticket_timeout_minutes)
        now = now_utc()
        tickets = self.bot.get_cog("TicketsCog")

        for ticket in await self.db.tickets_by_status(["OPEN", "ACTIVE"]):
            last = from_iso(ticket["last_activity"])
            if last is None or now - last < limit:
                continue
            reason = (
                f"ไม่มีการสนทนาเกิน {self.cfg.ticket_timeout_minutes} นาที ระบบจึงปิดอัตโนมัติ"
                if ticket["status"] == "ACTIVE"
                else f"ไม่มีแอดมินรับเรื่องภายใน {self.cfg.ticket_timeout_minutes} นาที"
            )
            await tickets.close_ticket(ticket["id"], reason=reason)

    # ------------------------------------------------------- สลิปค้างตรวจ
    async def check_stale_slips(self) -> None:
        """สลิปรอตรวจนานเกิน bill_timeout.slip_review_minutes → แจ้งห้องตรวจสลิป 1 ครั้งต่อรายการ (0 = ปิด)"""
        wait = dt.timedelta(minutes=self.cfg.slip_review_minutes)
        if not wait:
            return
        now = now_utc()
        pending = [
            ("JOB", "บิล", j["id"], j["customer_id"], j["total_price"])
            for j in await self.db.jobs_by_status(["SLIP_PENDING"])
        ]
        pending += [
            ("VIP", "VIP", r["id"], r["customer_id"], r["total_price"])
            for r in await self.db.fetchall("SELECT * FROM vip_orders WHERE status = 'SLIP_PENDING'")
        ]
        pending += [
            ("DON", "โดเนท", r["id"], r["donor_id"], r["amount"])
            for r in await self.db.fetchall("SELECT * FROM donations WHERE status = 'SLIP_PENDING'")
        ]
        payments = self.bot.get_cog("PaymentsCog")
        for kind, label, ref, customer, amount in pending:
            seen_key = f"stale:slipseen:{kind}:{ref}"
            first_seen = await self.db.get_meta(seen_key)
            if first_seen is None:
                await self.db.set_meta(seen_key, to_iso(now))
                continue
            if now - from_iso(first_seen) < wait or await self.db.get_meta(f"stale:slip:{kind}:{ref}"):
                continue
            await self.db.set_meta(f"stale:slip:{kind}:{ref}", to_iso(now))
            await payments.notify_admin(
                embed=dm_embed(
                    "⏰ สลิปค้างตรวจนาน",
                    [
                        ("🧾", "รายการ", f"{label} `#{ref}`"),
                        ("👤", "ลูกค้า", f"<@{customer}>"),
                        ("💰", "ยอด", f"**{money(amount)}**"),
                        ("⏳", "รอมาแล้ว", f"เกิน {self.cfg.slip_review_minutes} นาที"),
                    ],
                    note="กด ✅ / ❌ ที่ข้อความสลิปด้านบนได้เลยค่ะ",
                    color=COLOR_WARN,
                ),
                topic="slip",
            )

    # ---------------------------------------------------------------- VIP
    async def check_vip_expiry(self) -> None:
        now_iso = to_iso(now_utc())
        expired = await self.db.fetchall(
            "SELECT * FROM vip_members WHERE expires_at IS NOT NULL AND expires_at <= ?", (now_iso,)
        )
        if not expired:
            return
        vip = self.bot.get_cog("VipCog")
        for record in expired:
            try:
                await vip.expire_pass(record)
            except Exception:  # noqa: BLE001 - คนหนึ่งพังต้องไม่ทำให้คนที่เหลือค้าง
                log.exception("ถอดสิทธิ์ VIP ของ %s ไม่สำเร็จ", record["user_id"])

    # ------------------------------------------------------------ ตัดรอบ
    async def check_cutoff(self) -> None:
        now_local = dt.datetime.now(self.cfg.tz)
        current_start = cycle_start_local(now_local, self.cfg)
        last = await self.db.get_meta("last_cutoff")
        if last == current_start.date().isoformat():
            return
        cut_at = from_iso(await self.db.get_meta("last_cut_at"))
        if cut_at is not None and cut_at >= current_start:
            # กดตัดรอบเองหลังเวลานี้ไปแล้ว หรือเพิ่งเปลี่ยนวันตัดรอบย้อนหลัง → ไม่มียอดค้างให้สรุป
            await self.db.set_meta("last_cutoff", current_start.date().isoformat())
            return
        await self.run_cutoff(now_local)

    async def current_period_start(self, now_local: dt.datetime | None = None) -> dt.datetime:
        return await period_start(self.db, self.cfg, now_local)

    async def run_cutoff(self, now_local: dt.datetime | None = None, *, manual: bool = False) -> discord.Embed:
        """ตัดยอด: อัตโนมัติ = สรุปรอบที่เพิ่งจบ · manual = สรุปตั้งแต่ตัดครั้งล่าสุดถึงตอนนี้ แล้วเริ่มนับใหม่จากตอนนี้"""
        with busy("cutoff") as ok:
            if not ok:
                raise RuntimeError("กำลังตัดรอบอยู่แล้ว รอสักครู่")
            return await self._run_cutoff(now_local or dt.datetime.now(self.cfg.tz), manual)

    async def _run_cutoff(self, now_local: dt.datetime, manual: bool) -> discord.Embed:
        payments = self.bot.get_cog("PaymentsCog")
        if self.bot.get_channel(self.cfg.channel_id("admin")) is None:
            # ส่งสรุปไม่ได้ = ยังไม่ตัด (ยอดสะสมต่อไป ไม่หาย)
            raise RuntimeError("ไม่พบห้องแอดมิน ตั้งที่ ⚙️ ตั้งค่าร้าน → 🧭 ระบบบอท ก่อน")

        current_start = cycle_start_local(now_local, self.cfg)
        if manual:
            begin, finish = await self.current_period_start(now_local), now_local
        else:
            last = from_iso(await self.db.get_meta("last_cut_at"))
            begin = last.astimezone(self.cfg.tz) if last else current_start - dt.timedelta(days=7)
            finish = current_start

        synced = await payments.sync_unlogged_to_sheet()  # ลงชีตรายการที่ค้างก่อนสรุป
        summary = await self.build_summary(begin, finish)
        summary.add_field(
            name="📊 Google Sheets", value=await self._cutoff_sheet_note(begin, finish, synced), inline=False
        )
        summary.add_field(
            name="⏭️ ตัดรอบครั้งถัดไป",
            value=fmt_datetime(next_cutoff_local(now_local, self.cfg), self.cfg.tz),
            inline=False,
        )

        # ส่งสรุปให้สำเร็จก่อน แล้วค่อยบันทึกว่าตัดรอบแล้ว — ส่งไม่ได้ = ลองใหม่รอบลูปถัดไป สรุปยอดโอนไม่หาย
        for part in split_embed(summary):
            await payments.notify_admin(embed=part)
        await self.db.set_meta("last_cut_at", to_iso(finish))
        await self.db.set_meta("current_cycle", cycle_title(self.cfg, now_local))
        if not manual:
            await self.db.set_meta("last_cutoff", current_start.date().isoformat())
        log.info("ตัดรอบเรียบร้อย %s -> %s", begin.isoformat(), finish.isoformat())

        attendance = self.bot.get_cog("AttendanceCog")
        if attendance is not None:
            try:
                for part in split_embed(await attendance.build_hours_summary(begin, finish)):
                    await payments.notify_admin(embed=part)
            except Exception:  # noqa: BLE001 - ตัดรอบสำเร็จแล้ว สรุปชั่วโมงพังไม่ควรขึ้นว่าตัดรอบไม่สำเร็จ
                log.exception("ส่งสรุปชั่วโมงงานไม่สำเร็จ")
        return summary

    async def _cutoff_sheet_note(self, begin: dt.datetime, finish: dt.datetime, synced: dict) -> str:
        if not self.bot.sheets.ready:
            return "*(ยังไม่ได้เชื่อม Google Sheets)*"
        await self.bot.sheets.ensure_month_sheet(month_title(finish))
        last = max(begin, finish - dt.timedelta(minutes=1))
        tabs = list(dict.fromkeys([month_title(begin), month_title(last)]))
        labels = list(dict.fromkeys([cycle_label(self.cfg, begin), cycle_label(self.cfg, last)]))
        note = (
            "📒 รอบ " + " และ ".join(f"**{x}**" for x in labels) + " อยู่ในแท็บ "
            + " และ ".join(f"**`{t}`**" for t in tabs)
        )
        week = cycle_start_local(last, self.cfg)
        if len(labels) == 1 and begin == week and finish - begin == dt.timedelta(days=7):
            note += "\nดูยอดโอนแต่ละคนได้ที่กล่อง 💸 ด้านขวาของแท็บ (กรองตามรอบ)"
        else:
            note += "\n⚠️ มีการตัดรอบกลางสัปดาห์ แต่กล่อง 💸 ในชีตรวมทั้งสัปดาห์ ให้โอนตาม**ยอดในสรุปนี้**"
        done = synced["jobs"] + synced["donations"] + synced["vip"]
        if done:
            note += f"\n🔁 ลงชีตย้อนหลัง {synced['jobs']} บิล · {synced['donations']} โดเนท · {synced['vip']} VIP"
        if synced["failed"]:
            note += f"\n⚠️ ลงชีตไม่สำเร็จ {synced['failed']} รายการ (ดู log)"
        return note

    # ------------------------------------------------------------ สรุปยอด
    async def collect(self, start: dt.datetime, end: dt.datetime) -> dict:
        """รวมยอดทุกอย่างในช่วงเวลา: บิล + VIP + โดเนท + เบิกเงิน และยอดที่ต้องโอนพนักงานรายคน"""
        begin, finish = to_iso(start), to_iso(end)
        jobs = await self.db.jobs_paid_between(begin, finish)
        vips = await self.db.vip_sales_between(begin, finish)
        withdrawals = await self.db.withdrawals_between(begin, finish)
        donate = self.bot.get_cog("DonateCog")
        donated = (
            await donate.totals_between(start, end)
            if donate is not None
            else {"rows": [], "total": 0, "staff": 0, "shop": 0, "per_staff": {}}
        )

        staff: dict[int, dict] = defaultdict(lambda: {"count": 0, "gross": 0.0, "bill": 0.0, "donate": 0.0, "vip": 0.0})
        for job in jobs:
            for sid, share in job_shares(job).items():
                staff[sid]["count"] += 1
                staff[sid]["gross"] += job["total_price"]
                staff[sid]["bill"] += share
        for v in vips:
            if v.get("seller_id"):
                staff[v["seller_id"]]["vip"] += float(v.get("commission") or 0)
        for sid, amount in donated["per_staff"].items():
            staff[sid]["donate"] += amount
        for row in staff.values():
            row["pay"] = round(row["bill"] + row["donate"] + row["vip"], 2)

        vip_total = sum(v["total_price"] for v in vips)
        commission = sum(float(v.get("commission") or 0) for v in vips)
        return {
            "jobs": jobs,
            "job_total": sum(j["total_price"] for j in jobs),
            "vips": vips,
            "vip_total": vip_total,
            "commission": commission,
            "donated": donated,
            "withdrawals": withdrawals,
            "withdrawn": sum(w["amount"] for w in withdrawals),
            "staff": dict(staff),
            "in": sum(j["total_price"] for j in jobs) + vip_total + donated["total"],
            "out": sum(j["staff_share"] for j in jobs) + commission + donated["staff"],
            "shop": sum(j["shop_share"] for j in jobs) + vip_total - commission + donated["shop"],
        }

    async def build_summary(self, start_local: dt.datetime, end_local: dt.datetime) -> discord.Embed:
        d = await self.collect(start_local, end_local)
        embed = discord.Embed(
            title="📊 สรุปยอดรอบบิล",
            description=(
                f"📅 **{start_local:%d/%m/%Y %H:%M}** → **{end_local:%d/%m/%Y %H:%M}**\n"
                f"🧾 บิลที่ชำระแล้ว **{len(d['jobs'])}** ใบ"
            ),
            color=COLOR_OK,
        )
        embed.add_field(name="📥 รายรับรวม (In)", value=f"**{money(d['in'])}**", inline=True)
        embed.add_field(name="📤 จ่ายพนักงาน (Out)", value=money(d["out"]), inline=True)
        embed.add_field(name="🏪 รายได้เข้าร้าน", value=money(d["shop"]), inline=True)
        if d["vips"] or d["donated"]["rows"]:
            lines = [f"🧾 บิล {money(d['job_total'])}"]
            if d["vips"]:
                lines.append(f"💎 VIP {money(d['vip_total'])} ({len(d['vips'])} รายการ · ค่าคอม {money(d['commission'])})")
            if d["donated"]["rows"]:
                lines.append(
                    f"🎁 โดเนท {money(d['donated']['total'])} ({len(d['donated']['rows'])} รายการ · "
                    f"ให้โฮสต์ {money(d['donated']['staff'])})"
                )
            embed.add_field(name="📥 รายรับมาจาก", value="\n".join(lines), inline=False)
        if d["withdrawals"]:
            embed.add_field(name="💸 เบิกใช้", value=f"{money(d['withdrawn'])} ({len(d['withdrawals'])} รายการ)", inline=True)
            embed.add_field(name="💵 คงเหลือร้าน", value=f"**{money(d['shop'] - d['withdrawn'])}**", inline=True)

        guild = self.bot.get_guild(self.cfg.guild_id)
        payouts = await self.db.all_payouts()
        chunk: list[str] = []
        for sid, row in sorted(d["staff"].items(), key=lambda kv: kv[1]["pay"], reverse=True):
            acc = payouts.get(sid)
            parts = [f"{row['count']} บิล {money(row['bill'])}"] if row["count"] else []
            if row["donate"]:
                parts.append(f"โดเนท {money(row['donate'])}")
            if row["vip"]:
                parts.append(f"ค่าคอม VIP {money(row['vip'])}")
            line = (
                f"💃 **{await display_name(self.bot, guild, sid)}** · {' · '.join(parts) or '-'}\n"
                f"┗ 💸 **โอน {money(row['pay'])}**\n┗ "
                + (
                    f"💳 {acc['bank']} `{acc['account_no']}` ({acc['account_name']})"
                    if acc
                    else "⚠️ ยังไม่ได้ใส่บัญชีรับเงิน"
                )
            )
            # แบ่งเป็นหลาย field ถ้ายาวเกิน 1024 ตัวอักษร (พนักงานเยอะ)
            if chunk and sum(len(x) + 1 for x in chunk) + len(line) > 1000:
                embed.add_field(name="👥 ยอดที่ต้องโอนพนักงาน", value="\n".join(chunk), inline=False)
                chunk = []
            chunk.append(line[:1000])
        if chunk:
            embed.add_field(name="👥 ยอดที่ต้องโอนพนักงาน", value="\n".join(chunk), inline=False)

        url = await self.bot.sheets.spreadsheet_url()
        if url:
            embed.add_field(name="🔗 ลิงก์ชีต", value=url, inline=False)
        return embed

    # ---------------------------------------------------------- คำสั่ง
    @app_commands.command(name="cutoff", description="ตัดรอบบัญชีทันที (แอดมิน)")
    async def cutoff_command(self, interaction: discord.Interaction) -> None:
        if not is_admin(interaction.user, self.cfg.admin_role_id):
            await interaction.response.send_message("เฉพาะแอดมินเท่านั้นค่ะ", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.run_cutoff(manual=True)
        except Exception as exc:  # noqa: BLE001
            log.exception("ตัดรอบด้วยคำสั่งไม่สำเร็จ")
            await interaction.followup.send(f"❌ ตัดรอบไม่สำเร็จ ยังไม่ได้เริ่มรอบใหม่\n`{exc}`", ephemeral=True)
            return
        await interaction.followup.send("ตัดรอบแล้ว สรุปอยู่ในห้องแอดมินค่ะ", ephemeral=True)

    @app_commands.command(name="summary", description="ดูสรุปยอดของรอบปัจจุบัน (แอดมิน)")
    async def summary_command(self, interaction: discord.Interaction) -> None:
        if not is_admin(interaction.user, self.cfg.admin_role_id):
            await interaction.response.send_message("เฉพาะแอดมินเท่านั้นค่ะ", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        for part in split_embed(await self.current_summary()):
            await interaction.followup.send(embed=part, ephemeral=True)

    async def current_summary(self) -> discord.Embed:
        now_local = dt.datetime.now(self.cfg.tz)
        embed = await self.build_summary(await self.current_period_start(now_local), now_local)
        embed.title = "📊 สรุปยอดรอบปัจจุบัน"
        embed.color = COLOR_INFO

        # วันนี้ = วันทำงานของร้าน (นับจากเวลาตัดออกงานล่าสุด)
        attendance = self.bot.get_cog("AttendanceCog")
        if attendance is not None:
            day_start = attendance.workday_start()
            d = await self.collect(day_start, now_local)
            count = len(d["jobs"]) + len(d["vips"]) + len(d["donated"]["rows"])
            embed.insert_field_at(
                0,
                name=f"📅 วันนี้ (ตั้งแต่ {day_start:%d/%m %H:%M})",
                value=(
                    f"💰 รายรับ **{money(d['in'])}** · {count} รายการ\n"
                    f"🏪 รายได้ร้าน **{money(d['shop'])}**"
                    + (f" · 💸 เบิก {money(d['withdrawn'])}" if d["withdrawals"] else "")
                ),
                inline=False,
            )
        return embed


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SchedulerCog(bot))
