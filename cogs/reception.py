"""ส่วนงานรีเซปชั่น: แผงควบคุมแอดมิน, เปิดบิล, ต่อเวลา, พนักงานรับงาน"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands

from core.cycle import period_start
from core.embeds import (
    COLOR_DANGER,
    COLOR_INFO,
    COLOR_MAIN,
    COLOR_OK,
    COLOR_WARN,
    STATUS_LABEL,
    dm_embed,
    job_embed,
    panel_embed,
)
from core.pricing import (
    job_customer_ids,
    job_shares,
    job_staff_ids,
    job_staff_mentions,
    quote_services,
    reserve_quota_for_job,
    split_quote_multi,
    validate_selection,
)
from core.staffpick import PagedSelect, has_staff_role, role_staff
from core.utils import (
    NOT_RECEPTION,
    TimeParseError,
    discord_ts,
    display_name,
    fmt_time,
    from_iso,
    is_reception,
    money,
    now_utc,
    parse_start_time,
    purge_old_panels,
    send_dm,
    to_iso,
)
from core.vip_logic import active_tier, cycle_month_key

BACKFILL_MAX_DAYS = 31

log = logging.getLogger("olp.reception")

ACTIVE_STATUSES = ("PENDING_STAFF", "ACCEPTED", "SLIP_PENDING", "PAID")


# ------------------------------------------------------------ ปุ่มรับงาน
class JobAcceptButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"olp:job_accept:(?P<job_id>\d+)",
):
    def __init__(self, job_id: int) -> None:
        self.job_id = job_id
        super().__init__(
            discord.ui.Button(
                label="รับงาน",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=f"olp:job_accept:{job_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["job_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        cog: ReceptionCog = interaction.client.get_cog("ReceptionCog")  # type: ignore[assignment]
        await cog.staff_accept(interaction, self.job_id)


class JobRejectButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"olp:job_reject:(?P<job_id>\d+)",
):
    """ปุ่มให้พนักงานปฏิเสธงาน (ใช้ได้เฉพาะก่อนทีมรับงานครบ)"""

    def __init__(self, job_id: int) -> None:
        self.job_id = job_id
        super().__init__(
            discord.ui.Button(
                label="ปฏิเสธงาน",
                emoji="❌",
                style=discord.ButtonStyle.danger,
                custom_id=f"olp:job_reject:{job_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["job_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:  # type: ignore[override]
        cog: ReceptionCog = interaction.client.get_cog("ReceptionCog")  # type: ignore[assignment]
        await cog.staff_reject_prompt(interaction, self.job_id)


class JobRejectReasonModal(discord.ui.Modal, title="ปฏิเสธงาน"):
    reason = discord.ui.TextInput(
        label="เหตุผล (ถ้ามี)",
        placeholder="เช่น ไม่สะดวก / คีย์ผิดคน / ผิดบริการ / ผิดเวลา",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=300,
    )

    def __init__(self, job_id: int) -> None:
        super().__init__()
        self.job_id = job_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        cog: ReceptionCog = interaction.client.get_cog("ReceptionCog")  # type: ignore[assignment]
        await cog.staff_reject(interaction, self.job_id, str(self.reason).strip())


def accept_view(job_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(JobAcceptButton(job_id))
    view.add_item(JobRejectButton(job_id))
    return view


# ---------------------------------------------------------------- helpers
def _service_hint(svc: dict) -> str:
    """คำอธิบายสั้นใต้ตัวเลือกบริการ (สูงสุด 100 ตัวอักษรตามข้อจำกัด Discord)"""
    price = float(svc.get("pricing", {}).get("normal", 0) or 0)
    if svc.get("per_unit"):
        text = f"{price:,.0f} บาท / {svc.get('unit_label', 'หน่วย')} · กรอกจำนวนตอนยืนยัน"
    else:
        text = f"{price:,.0f} บาท / {svc.get('duration_minutes', 60)} นาที"
    if int(svc.get("max_staff", 1)) > 1 and svc.get("extra_staff_price"):
        text += f" · พนักงานเพิ่ม +{float(svc['extra_staff_price']):,.0f}/คน"
    return text[:100]


def _plain(text: str) -> str:
    return text.replace("**", "")


def _progress(steps: list[tuple[str, bool]]) -> str:
    return "　".join(f"{'✅' if done else '⬜'} {name}" for name, done in steps)


def has_adult_service(cfg, service_keys: list[str]) -> bool:
    return any((cfg.service(k) or {}).get("adult_only") for k in service_keys)


def adult_problem(cfg, customer: discord.abc.User | None, service_keys: list[str]) -> str | None:
    """บริการ 18+ ต้องให้ลูกค้ามี Role ยืนยันอายุ — ถ้ายังไม่ได้ตั้ง Role นี้ไว้จะไม่ตรวจ"""
    adult = [k for k in dict.fromkeys(service_keys) if (cfg.service(k) or {}).get("adult_only")]
    role_ids = set(cfg.adult_role_ids)
    if not adult or not role_ids:
        return None
    if isinstance(customer, discord.Member) and role_ids & {r.id for r in customer.roles}:
        return None
    who = f" <@{customer.id}>" if customer is not None else ""
    return f"**{cfg.service_names(adult)}** เปิดได้เฉพาะลูกค้าที่มี Role ยืนยันอายุ 18+ ค่ะ (ลูกค้า{who} ยังไม่มี)"


# ------------------------------------------------------------ Modal เวลา
class BillDetailModal(discord.ui.Modal):
    def __init__(self, wizard: "OpenBillWizard") -> None:
        super().__init__(title="🕘 คีย์บิลย้อนหลัง" if wizard.backfill else "รายละเอียดบิล")
        self.wizard = wizard
        if wizard.backfill:
            self.start_time = discord.ui.TextInput(
                label="เวลาเริ่มงานจริง (ย้อนหลัง)",
                placeholder="เช่น 21:30 หรือ 05/09 21:30",
                required=True,
                max_length=32,
            )
        else:
            self.start_time = discord.ui.TextInput(
                label="เวลาเริ่มงาน",
                placeholder="ตอนนี้ / +15 / 20:30 / 05/09 20:30",
                default="ตอนนี้",
                required=True,
                max_length=32,
            )
        self.note = discord.ui.TextInput(
            label="หมายเหตุ",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=400,
        )
        self.add_item(self.start_time)
        self.add_item(self.note)
        # บริการคิดต่อหน่วย (เช่น Drink Shot) ให้กรอกจำนวนเพิ่ม — Modal ใส่ช่องได้สูงสุด 5 ช่อง
        self.quantities: dict[str, discord.ui.TextInput] = {}
        for key in wizard.unit_service_keys()[:3]:
            svc = wizard.cfg.service(key) or {}
            field = discord.ui.TextInput(
                label=f"จำนวน {svc.get('name', key)} ({svc.get('unit_label', 'หน่วย')})"[:45],
                default="1",
                required=True,
                max_length=2,
            )
            self.quantities[key] = field
            self.add_item(field)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        quantities: dict[str, int] = {}
        for key, field in self.quantities.items():
            raw = str(field.value).strip()
            qty = int(raw) if raw.isdecimal() else 0
            if not 1 <= qty <= 50:
                await interaction.response.send_message(
                    f"⚠️ จำนวน **{self.wizard.cfg.service_name(key)}** ต้องเป็นตัวเลข 1-50 ค่ะ", ephemeral=True
                )
                return
            quantities[key] = qty
        await self.wizard.submit(interaction, str(self.start_time.value), str(self.note.value), quantities)


# ---------------------------------------------------------- Wizard เปิดบิล
class OpenBillWizard(discord.ui.View):
    """แผงเลือกข้อมูลเปิดบิลแบบขั้นตอนเดียว (ephemeral)

    - ลูกค้าหลายคน = บิลเดียว มีคนจ่าย 1 คน (กด 💳 คนจ่าย เพื่อเลือก) คิดค่าลูกค้าเพิ่มตามที่ตั้งในบริการ
    - พนักงานหลายคน = คิดค่าพนักงานเพิ่มตามที่ตั้งในบริการ และทุกคนต้องกดรับงานเอง
    - today = {staff_id: เวลาเข้างาน} ของคนที่กดเข้างานวันนี้
    - backfill = คีย์บิลย้อนหลัง (เลือกพนักงานได้ทุกคน ไม่ส่ง DM บันทึกเป็นชำระแล้ว)
    """

    def __init__(
        self,
        cog: "ReceptionCog",
        opener: discord.Member,
        today: dict[int, dt.datetime] | None = None,
        *,
        backfill: bool = False,
    ) -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.cfg = cog.cfg
        self.opener = opener
        self.backfill = backfill
        self.today = today or {}
        self.customers: list[discord.abc.User] = []
        self.payer_id: int | None = None
        self.staff_ids: list[int] = []
        self.service_keys: list[str] = []
        self.room_key: str | None = None

        services = self.cfg.bookable_services()[:25]
        max_cust = max([int(s.get("max_customers", 10)) for s in services] or [1])
        self.customer_select = discord.ui.UserSelect(
            placeholder="👤 เลือกลูกค้า" + (" (มาหลายคนเลือกได้)" if max_cust > 1 else ""),
            min_values=1,
            max_values=max(1, min(max_cust, 25)),
            row=0,
        )
        self.customer_select.callback = self._on_customer
        self.add_item(self.customer_select)

        # รายชื่อเฉพาะคนที่มี Role พนักงาน · บิลปกติ = คนที่กดเข้างานอยู่ · ย้อนหลัง = ทุกคน (คนที่เข้างานวันนี้ขึ้นก่อน)
        max_staff = max([int(s.get("max_staff", 10)) for s in services] or [1])
        guild = getattr(opener, "guild", None) or cog.bot.get_guild(self.cfg.guild_id)
        people = role_staff(self.cfg, guild, only_ids=None if backfill else list(self.today))
        people.sort(key=lambda m: m.id not in self.today)  # sort คงลำดับชื่อเดิมไว้ (stable)
        self.staff_picker = PagedSelect(
            self,
            [
                discord.SelectOption(
                    label=m.display_name[:100],
                    value=str(m.id),
                    description=self._staff_hint(m.id),
                    emoji="🟢" if m.id in self.today else "⚪",
                )
                for m in people
            ],
            placeholder=(
                f"💃 เลือกพนักงาน{'' if backfill else 'ที่เข้างานอยู่'}" + (" (เลือกได้หลายคน)" if max_staff > 1 else "")
            ),
            row=1,
            nav_row=4,
            on_select=self._on_staff,
            max_values=max_staff,
        )

        self.service_select = discord.ui.Select(
            placeholder="🛎️ เลือกบริการ (เลือกได้มากกว่า 1)",
            min_values=1,
            max_values=max(1, len(services)),
            row=2,
            options=self._service_options()
            or [discord.SelectOption(label="ยังไม่ได้ตั้งบริการใน config", value="none")],
        )
        self.service_select.callback = self._on_services
        self.add_item(self.service_select)

        self.room_select = discord.ui.Select(
            placeholder="🚪 เลือกห้อง (เฉพาะบริการที่ต้องใช้ห้อง)",
            min_values=1,
            max_values=1,
            row=3,
            options=self._room_options(),
        )
        self.room_select.callback = self._on_room
        self.add_item(self.room_select)

        if backfill:
            self.confirm.label = "กรอกวันเวลา & บันทึก"
            self.confirm.emoji = "🕘"

    # ------------------------------------------------------------ callbacks
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opener.id:
            await interaction.response.send_message("แผงนี้ของคนที่เปิดเท่านั้นค่ะ", ephemeral=True)
            return False
        return True

    @property
    def customer_ids(self) -> list[int]:
        return [c.id for c in self.customers]

    def _service_options(self) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=svc["name"][:100],
                value=svc["key"],
                emoji=svc.get("emoji"),
                description=_service_hint(svc),
                default=svc["key"] in self.service_keys,
            )
            for svc in self.cfg.bookable_services()[:25]
        ]

    def _room_options(self) -> list[discord.SelectOption]:
        rooms = self.cfg.rooms_for_services(self.service_keys)
        return [
            discord.SelectOption(label=room["name"][:100], value=room["key"], default=room["key"] == self.room_key)
            for room in rooms[:25]
        ] or [discord.SelectOption(label="ไม่มีห้องที่ใช้กับบริการนี้", value="none")]

    async def _on_customer(self, interaction: discord.Interaction) -> None:
        self.customers = [u for u in self.customer_select.values if not getattr(u, "bot", False)]
        if self.payer_id not in self.customer_ids:
            self.payer_id = self.customer_ids[0] if self.customers else None
        self.customer_select.default_values = [
            discord.SelectDefaultValue(id=c, type=discord.SelectDefaultValueType.user) for c in self.customer_ids
        ]
        await self._refresh(interaction)

    async def _on_staff(self, interaction: discord.Interaction) -> None:
        # รายชื่อกรองไว้แล้วตอนเปิดแผง — เช็กซ้ำเผื่อโดนถอด Role ระหว่างเปิดแผงค้างไว้
        guild = interaction.guild or self.cog.bot.get_guild(self.cfg.guild_id)
        picked = [int(v) for v in self.staff_picker.selected]
        bad = [sid for sid in picked if not has_staff_role(self.cfg, guild.get_member(sid) if guild else None)]
        if bad:
            self.staff_picker.selected = [str(sid) for sid in picked if sid not in bad]
            self.staff_picker.refresh()
        self.staff_ids = [sid for sid in picked if sid not in bad]
        await self._refresh(interaction)
        if bad:
            await interaction.followup.send(
                f"⚠️ {' '.join(f'<@{sid}>' for sid in bad)} ไม่มี Role พนักงานแล้ว เอาออกจากบิลให้แล้วค่ะ", ephemeral=True
            )

    async def _on_services(self, interaction: discord.Interaction) -> None:
        self.service_keys = [v for v in self.service_select.values if v != "none"]
        if self.room_key not in {r["key"] for r in self.cfg.rooms_for_services(self.service_keys)}:
            self.room_key = None
        if self.service_keys:
            self.service_select.options = self._service_options()
        self.room_select.options = self._room_options()
        await self._refresh(interaction)

    async def _on_room(self, interaction: discord.Interaction) -> None:
        value = self.room_select.values[0]
        self.room_key = None if value == "none" else value
        self.room_select.options = self._room_options()
        await self._refresh(interaction)

    def _sync_payer_button(self) -> None:
        payer = next((c for c in self.customers if c.id == self.payer_id), None)
        self.payer.disabled = len(self.customers) < 2
        self.payer.label = f"คนจ่าย: {payer.display_name}"[:80] if payer and len(self.customers) > 1 else "คนจ่าย"

    @discord.ui.button(label="คนจ่าย", emoji="💳", style=discord.ButtonStyle.secondary, row=4, disabled=True)
    async def payer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        """เปิดรายชื่อลูกค้าให้เลือกคนจ่าย (คนนี้ได้ QR และใช้ราคา/สิทธิ์ VIP ของคนนี้)"""
        if len(self.customers) < 2:
            await self._refresh(interaction)
            return
        picker = PayerPicker(self, await self._payer_options())
        await interaction.response.edit_message(embed=picker.embed(), view=picker)

    async def _payer_options(self) -> list[discord.SelectOption]:
        """ลูกค้าแต่ละคน + ระดับ VIP + ยอดที่ต้องจ่ายถ้าคนนี้เป็นคนจ่าย"""
        now_local = dt.datetime.now(self.cfg.tz)
        can_quote = self.service_keys and not validate_selection(
            self.cfg, self.service_keys, len(self.staff_ids), len(self.customers)
        )
        options = []
        for c in self.customers:
            tier = await active_tier(self.cog.db, c.id, now_local)
            info = self.cfg.vip_tier_name(tier) if tier else "ไม่มี VIP"
            if can_quote:
                quote = await self._quote(self.service_keys, tier, now_local, payer_id=c.id)
                info += f" · ยอดบิล {money(quote.total_price)}"
            options.append(
                discord.SelectOption(
                    label=c.display_name[:100],
                    value=str(c.id),
                    description=info[:100],
                    emoji="💳" if c.id == self.payer_id else "👤",
                    default=c.id == self.payer_id,
                )
            )
        return options

    @discord.ui.button(
        label="กรอกเวลา & ยืนยันเปิดบิล", emoji="🧾", style=discord.ButtonStyle.primary, row=4
    )
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        problem = self._validate()
        if problem:
            await interaction.response.send_message(f"⚠️ {problem}", ephemeral=True)
            return
        await interaction.response.send_modal(BillDetailModal(self))

    # -------------------------------------------------------------- helpers
    def _requires_room(self) -> bool:
        return any(
            (self.cfg.service(key) or {}).get("require_room") for key in self.service_keys
        )

    def unit_service_keys(self) -> list[str]:
        return [k for k in self.service_keys if (self.cfg.service(k) or {}).get("per_unit")]

    def _ordered_customers(self) -> list[int]:
        """คนจ่ายอยู่คนแรกเสมอ"""
        return [self.payer_id, *[c for c in self.customer_ids if c != self.payer_id]] if self.payer_id else []

    def _staff_hint(self, staff_id: int) -> str:
        clock_in = self.today.get(staff_id)
        return f"เข้างาน {fmt_time(clock_in, self.cfg.tz)} น." if clock_in else "ยังไม่กดเข้างานวันนี้"

    def _validate(self) -> str | None:
        if not self.customers:
            return "ยังไม่ได้เลือก **ลูกค้า** ค่ะ"
        if not self.staff_ids:
            return "ยังไม่ได้เลือก **พนักงาน** ค่ะ"
        if set(self.customer_ids) & set(self.staff_ids):
            return "ลูกค้ากับพนักงานเป็นคนเดียวกันไม่ได้ค่ะ"
        if not self.service_keys:
            return "ยังไม่ได้เลือก **บริการ** ค่ะ"
        if self._requires_room() and not self.room_key:
            return "บริการที่เลือกต้องระบุ **ห้อง** ด้วยค่ะ"
        problem = validate_selection(self.cfg, self.service_keys, len(self.staff_ids), len(self.customers))
        if problem or self.backfill:  # ย้อนหลัง = งานจบไปแล้ว ไม่ต้องเช็ก Role 18+
            return problem
        return next((p for c in self.customers if (p := adult_problem(self.cfg, c, self.service_keys))), None)

    async def _quote(
        self, service_keys: list[str], tier: str | None, now_local: dt.datetime, *, payer_id: int | None = None
    ):
        return await quote_services(
            self.cfg, self.cog.db, service_keys, customer_id=payer_id or self.payer_id, tier=tier, now_local=now_local,
            staff_count=max(len(self.staff_ids), 1), customer_count=max(len(self.customers), 1),
        )

    async def summary_embed(self) -> discord.Embed:
        need_room = self._requires_room()
        steps = [
            ("ลูกค้า", bool(self.customers)),
            ("พนักงาน", bool(self.staff_ids)),
            ("บริการ", bool(self.service_keys)),
            *([("ห้อง", bool(self.room_key))] if need_room else []),
        ]
        embed = discord.Embed(
            title="🕘 คีย์บิลย้อนหลัง" if self.backfill else "🧾 เปิดบิลใหม่",
            description=f"{_progress(steps)}\n┗ เลือกให้ครบ แล้วกด **{self.confirm.label}**"
            + (
                "\n⚠️ บิลจะบันทึกเป็น **ชำระแล้ว** ทันที ไม่ส่ง DM ลูกค้า/พนักงาน"
                if self.backfill
                else ""
            ),
            color=COLOR_OK if all(done for _, done in steps) else COLOR_MAIN,
        )
        customers = self._ordered_customers()
        many = len(customers) > 1
        embed.add_field(
            name="👤 ลูกค้า" + (f" ({len(customers)} คน)" if many else ""),
            value="\n".join(
                f"💳 <@{c}> (คนจ่าย)" if many and c == self.payer_id else f"<@{c}>" for c in customers
            ) + ("\n-# กด 💳 ด้านล่างเพื่อเลือกคนจ่าย" if many else "") or "*ยังไม่เลือก*",
            inline=True,
        )
        embed.add_field(
            name="💃 พนักงาน" + (f" ({len(self.staff_ids)} คน)" if len(self.staff_ids) > 1 else ""),
            value="\n".join(f"<@{s}>" for s in self.staff_ids) or "*ยังไม่เลือก*",
            inline=True,
        )
        embed.add_field(
            name="🚪 ห้อง",
            value=(
                self.cfg.room_name(self.room_key)
                if self.room_key and need_room
                else ("*ยังไม่เลือก*" if need_room or not self.service_keys else "ไม่ต้องใช้ห้อง")
            ),
            inline=True,
        )
        if not self.staff_ids and self.today and not self.backfill:
            lines, used = [], 0
            for sid in self.today:
                line = f"🟢 <@{sid}> · {self._staff_hint(sid)}"
                if used + len(line) > 950:
                    lines.append(f"… และอีก {len(self.today) - len(lines)} คน (ดูในช่องเลือกพนักงาน)")
                    break
                lines.append(line)
                used += len(line) + 1
            embed.add_field(name=f"🟢 เข้างานอยู่ตอนนี้ ({len(self.today)} คน)", value="\n".join(lines), inline=False)
        embed.add_field(
            name="🛎️ บริการ",
            value=self.cfg.service_names(self.service_keys) if self.service_keys else "*ยังไม่เลือก*",
            inline=False,
        )

        limit_problem = validate_selection(self.cfg, self.service_keys, len(self.staff_ids), len(self.customers))
        if self.service_keys and self.payer_id and not limit_problem:
            now_local = dt.datetime.now(self.cfg.tz)
            tier = await active_tier(self.cog.db, self.payer_id, now_local)
            quote = await self._quote(self.service_keys, tier, now_local)
            embed.add_field(
                name="💰 ราคาโดยประมาณ",
                value=(
                    f"{quote.breakdown}\n━━━━━━━━━━━━\n"
                    f"**รวม {money(quote.total_price)}**　⏱️ {quote.duration_minutes} นาที"
                    + (f"\n{self.cfg.vip_tier_name(tier)} · คิดราคา/สิทธิ์ตามระดับของคนจ่ายอัตโนมัติ" if tier else "")
                    + (
                        "\n-# บริการคิดต่อหน่วย: กรอกจำนวนในขั้นถัดไป (ราคานี้คิด 1 หน่วย)"
                        if self.unit_service_keys()
                        else ""
                    )
                )[:1024],
                inline=False,
            )
            if self.staff_ids:
                shares, shop = split_quote_multi(self.cfg, self.staff_ids, quote)
                embed.add_field(name="📥 รายรับ (In)", value=money(quote.total_price), inline=True)
                embed.add_field(name="📤 จ่ายพนักงาน (Out)", value=money(sum(shares.values())), inline=True)
                embed.add_field(name="🏪 ร้านได้สุทธิ", value=f"**{money(shop)}**", inline=True)
                if len(shares) > 1:
                    embed.add_field(
                        name="💸 พนักงานได้คนละ",
                        value="\n".join(f"<@{sid}> {money(v)}" for sid, v in shares.items())[:1024],
                        inline=False,
                    )
                if shop < 0:
                    embed.add_field(
                        name="⚠️ ร้านขาดทุนบิลนี้",
                        value="ส่วนพนักงานมากกว่ายอดที่ลูกค้าจ่าย (เช่น ใช้สิทธิ์ฟรี VIP หรือตั้งให้ทุกคนได้เต็ม)",
                        inline=False,
                    )

        if self.room_key and need_room and not self.backfill:
            using = await self.cog.room_busy_now(self.room_key)
            if using:
                embed.add_field(
                    name="⚠️ ห้องนี้มีบิลที่ยังไม่จบ",
                    value="\n".join(
                        f"บิล `#{j['id']}` {discord_ts(from_iso(j['start_time']))}–{discord_ts(from_iso(j['end_time']))}"
                        for j in using[:5]
                    )
                    + "\n-# เปิดบิลได้ แต่เช็กเวลาให้ไม่ชนกันนะคะ",
                    inline=False,
                )

        problem = limit_problem or (
            self._validate() if self.customers and self.staff_ids and self.service_keys else None
        )
        if problem:
            embed.add_field(name="⛔ ยังเปิดบิลไม่ได้", value=problem[:1024], inline=False)
        elif has_adult_service(self.cfg, self.service_keys):
            embed.set_footer(text="🔞 มีบริการ 18+ · พนักงานต้องตกลงกับลูกค้าก่อนกดรับงาน")
        return embed

    async def _refresh(self, interaction: discord.Interaction) -> None:
        self._sync_payer_button()
        await interaction.response.edit_message(embed=await self.summary_embed(), view=self)

    # --------------------------------------------------------------- submit
    async def submit(
        self, interaction: discord.Interaction, raw_time: str, note: str, quantities: dict[str, int] | None = None
    ) -> None:
        problem = self._validate()
        if problem:
            await interaction.response.send_message(f"⚠️ {problem}", ephemeral=True)
            return

        try:
            start = parse_start_time(raw_time, self.cfg.tz, past=self.backfill)
        except TimeParseError as exc:
            await interaction.response.send_message(f"⚠️ {exc}", ephemeral=True)
            return
        if self.backfill:
            now = now_utc()
            if start > now:
                await interaction.response.send_message(
                    "⚠️ คีย์ย้อนหลังต้องเป็นเวลาที่ผ่านมาแล้ว ใส่วันที่ด้วยก็ได้ เช่น `05/09 21:30`", ephemeral=True
                )
                return
            if start < now - dt.timedelta(days=BACKFILL_MAX_DAYS):
                await interaction.response.send_message(
                    f"⚠️ คีย์ย้อนหลังได้ไม่เกิน {BACKFILL_MAX_DAYS} วันค่ะ", ephemeral=True
                )
                return

        if self.is_finished():
            await interaction.response.send_message("บิลนี้เปิดไปแล้วค่ะ", ephemeral=True)
            return
        self.stop()  # กันยืนยันซ้ำ (เปิดฟอร์มใหม่ระหว่างที่บอทกำลังสร้างบิล)
        await interaction.response.defer()
        # บริการคิดต่อหน่วยเก็บเป็น key ซ้ำตามจำนวน (เช่น Drink Shot 3 ช็อต = key 3 ตัว)
        quantities = quantities or {}
        service_keys = [key for key in self.service_keys for _ in range(quantities.get(key, 1))]
        job_id = await self.cog.create_job(
            guild=interaction.guild,
            opener=interaction.user,
            customer_ids=self._ordered_customers(),
            staff_ids=self.staff_ids,
            service_keys=service_keys,
            room_key=self.room_key if self._requires_room() else None,
            note=note.strip(),
            start=start,
            backfill=self.backfill,
        )
        job = await self.cog.db.get_job(job_id)

        embed = job_embed(
            self.cfg,
            job,
            title="🕘 คีย์บิลย้อนหลังเรียบร้อย (ชำระแล้ว)" if self.backfill else "✅ เปิดบิลเรียบร้อย",
            color=COLOR_OK,
        )
        embed.add_field(name="📥 รายรับ", value=money(job["total_price"]), inline=True)
        embed.add_field(name="📤 จ่ายพนักงาน", value=money(job["staff_share"]), inline=True)
        embed.add_field(name="🏪 ร้านได้สุทธิ", value=money(job["shop_share"]), inline=True)
        if job.get("room"):
            clash = [
                j for j in await self.cog.db.room_jobs_overlapping(job["room"], job["start_time"], job["end_time"])
                if j["id"] != job["id"]
            ]
            if clash:
                embed.add_field(
                    name="⚠️ ห้องชนกับบิลอื่น",
                    value=", ".join(f"`#{j['id']}`" for j in clash)[:1024],
                    inline=False,
                )
        if not self.backfill:
            embed.set_footer(
                text="ส่งงานให้พนักงานกดรับทาง DM แล้ว"
                + (" · ลูกค้าจะได้ยอดชำระเมื่อทุกคนรับครบ" if len(self.staff_ids) > 1 else "")
            )
        await interaction.edit_original_response(embed=embed, view=None)


class PayerPicker(discord.ui.View):
    """หน้าเลือกคนจ่ายของบิลที่มีลูกค้าหลายคน — เลือกแล้วกลับไปหน้าเปิดบิลเดิม"""

    def __init__(self, wizard: OpenBillWizard, options: list[discord.SelectOption]) -> None:
        super().__init__(timeout=600)
        self.wizard = wizard
        self.payer_select = discord.ui.Select(placeholder="💳 เลือกคนจ่าย", options=options[:25], row=0)
        self.payer_select.callback = self._on_payer
        self.add_item(self.payer_select)

    def embed(self) -> discord.Embed:
        lines = [
            f"{'💳' if o.default else '👤'} <@{o.value}>{' **(คนจ่ายตอนนี้)**' if o.default else ''}\n┗ {o.description}"
            for o in self.payer_select.options
        ]
        embed = discord.Embed(
            title="💳 ใครเป็นคนจ่ายบิลนี้", description="\n".join(lines)[:4000], color=COLOR_INFO
        )
        embed.set_footer(text="คนจ่ายได้ยอดและส่งสลิปทาง DM · ราคาและสิทธิ์ VIP คิดตามคนจ่าย")
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await self.wizard.interaction_check(interaction)

    async def _on_payer(self, interaction: discord.Interaction) -> None:
        self.wizard.payer_id = int(self.payer_select.values[0])
        self.stop()
        await self.wizard._refresh(interaction)

    @discord.ui.button(label="กลับ", emoji="⬅️", style=discord.ButtonStyle.secondary, row=1)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.stop()
        await self.wizard._refresh(interaction)


# ---------------------------------------------------------- Wizard ต่อเวลา
class ExtendWizard(discord.ui.View):
    def __init__(self, cog: "ReceptionCog", opener: discord.Member, jobs: list[dict]) -> None:
        super().__init__(timeout=600)
        self.cog = cog
        self.cfg = cog.cfg
        self.opener = opener
        self.jobs = {job["id"]: job for job in jobs[:25]}
        self.job_id: int | None = None
        self.payer_id: int | None = None  # ค่าเริ่มต้น = คนจ่ายของบิลเดิม
        self.service_keys: list[str] = []

        self.job_select = discord.ui.Select(
            placeholder="🧾 เลือกบิลที่ต้องการต่อเวลา", row=0, options=self._job_options()
        )
        self.job_select.callback = self._on_job
        self.add_item(self.job_select)

        extends = self.cfg.extend_services()[:25]
        self.service_select = discord.ui.Select(
            placeholder="⏱️ เลือกแพ็กเกจต่อเวลา",
            min_values=1,
            max_values=max(1, len(extends)),
            row=1,
            options=self._service_options()
            or [discord.SelectOption(label="ยังไม่ได้ตั้งค่าแพ็กเกจต่อเวลา", value="none")],
        )
        self.service_select.callback = self._on_services
        self.add_item(self.service_select)

        # โผล่เฉพาะตอนเลือกบิลที่มีลูกค้าหลายคน
        self.payer_select = discord.ui.Select(placeholder="💳 เลือกคนจ่ายค่าต่อเวลา", row=2)
        self.payer_select.callback = self._on_payer

    def _job_options(self) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=f"บิล #{job['id']} · {self.cfg.service_names(job['services'])}"[:100],
                value=str(job["id"]),
                description=f"จบ {from_iso(job['end_time']).astimezone(self.cfg.tz):%d/%m %H:%M}",
                default=job["id"] == self.job_id,
            )
            for job in self.jobs.values()
        ]

    def _service_options(self) -> list[discord.SelectOption]:
        return [
            discord.SelectOption(
                label=svc["name"][:100],
                value=svc["key"],
                emoji=svc.get("emoji"),
                description=_service_hint(svc),
                default=svc["key"] in self.service_keys,
            )
            for svc in self.cfg.extend_services()[:25]
        ]

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opener.id:
            await interaction.response.send_message("แผงนี้ของคนที่เปิดเท่านั้นค่ะ", ephemeral=True)
            return False
        return True

    async def _on_job(self, interaction: discord.Interaction) -> None:
        self.job_id = int(self.job_select.values[0])
        self.job_select.options = self._job_options()
        self.payer_id = self.jobs[self.job_id]["customer_id"]
        await self._sync_payer_select(interaction)
        await self._refresh(interaction)

    async def _sync_payer_select(self, interaction: discord.Interaction) -> None:
        customers = job_customer_ids(self.jobs[self.job_id])
        self.remove_item(self.payer_select)
        if len(customers) < 2:
            return
        guild = interaction.guild or self.cog.bot.get_guild(self.cfg.guild_id)
        self.payer_select.options = [
            discord.SelectOption(
                label=(await display_name(self.cog.bot, guild, cid))[:100],
                value=str(cid),
                emoji="💳" if cid == self.payer_id else "👤",
                default=cid == self.payer_id,
            )
            for cid in customers[:25]
        ]
        self.add_item(self.payer_select)

    async def _on_payer(self, interaction: discord.Interaction) -> None:
        self.payer_id = int(self.payer_select.values[0])
        await self._sync_payer_select(interaction)
        await self._refresh(interaction)

    async def _on_services(self, interaction: discord.Interaction) -> None:
        self.service_keys = [v for v in self.service_select.values if v != "none"]
        if self.service_keys:
            self.service_select.options = self._service_options()
        await self._refresh(interaction)

    def _validate(self) -> str | None:
        if not self.job_id:
            return "ยังไม่ได้เลือกบิลค่ะ"
        if not self.service_keys:
            return "ยังไม่ได้เลือกแพ็กเกจต่อเวลาค่ะ"
        return None

    async def summary_embed(self) -> discord.Embed:
        steps = [("บิลเดิม", bool(self.job_id)), ("แพ็กเกจต่อเวลา", bool(self.service_keys))]
        embed = discord.Embed(
            title="⏱️ ต่อเวลา",
            description=f"{_progress(steps)}\n┗ เลือกบิลและแพ็กเกจ แล้วกด **ยืนยันต่อเวลา**",
            color=COLOR_OK if all(done for _, done in steps) else COLOR_MAIN,
        )
        if not self.job_id:
            embed.add_field(name="🧾 บิลเดิม", value="*ยังไม่เลือก*", inline=False)
            return embed
        job = self.jobs[self.job_id]
        embed.add_field(
            name=f"🧾 บิลเดิม `#{job['id']}`",
            value=(
                f"👤 {' '.join(f'<@{c}>' for c in job_customer_ids(job))}　💃 {job_staff_mentions(job)}\n"
                f"🛎️ {self.cfg.service_names(job['services'])}\n"
                f"🔴 จบปัจจุบัน {discord_ts(from_iso(job['end_time']))}"
            ),
            inline=False,
        )
        if len(job_customer_ids(job)) > 1:
            embed.add_field(name="💳 คนจ่ายค่าต่อเวลา", value=f"<@{self.payer_id}>", inline=False)
        if self.service_keys:
            now_local = dt.datetime.now(self.cfg.tz)
            tier = await active_tier(self.cog.db, self.payer_id, now_local)
            quote = await quote_services(
                self.cfg, self.cog.db, self.service_keys, customer_id=self.payer_id, tier=tier,
                now_local=now_local, staff_count=len(job_staff_ids(job)), customer_count=len(job_customer_ids(job)),
            )
            new_end = from_iso(job["end_time"]) + dt.timedelta(minutes=quote.duration_minutes)
            embed.add_field(
                name="💰 แพ็กเกจต่อเวลา",
                value=(
                    f"{quote.breakdown}\n━━━━━━━━━━━━\n"
                    f"**รวม {money(quote.total_price)}**　⏱️ +{quote.duration_minutes} นาที\n"
                    f"🔴 จบใหม่ {discord_ts(new_end)}"
                )[:1024],
                inline=False,
            )
        return embed

    async def _refresh(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(embed=await self.summary_embed(), view=self)

    @discord.ui.button(label="ยืนยันต่อเวลา", emoji="✅", style=discord.ButtonStyle.primary, row=3)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        problem = self._validate()
        if problem:
            await interaction.response.send_message(f"⚠️ {problem}", ephemeral=True)
            return

        self.stop()  # ปิดปุ่มก่อน await แรก — กดซ้ำเร็วๆ จะไม่เปิดบิลต่อเวลาซ้ำ
        await interaction.response.defer()
        extend_id = await self.cog.create_extend(
            interaction.guild, interaction.user, self.job_id, self.service_keys, payer_id=self.payer_id
        )
        if extend_id is None:
            await interaction.edit_original_response(
                embed=discord.Embed(
                    description=f"⚠️ บิล `#{self.job_id}` จบหรือถูกยกเลิกไปแล้ว ต่อเวลาไม่ได้ค่ะ เปิดบิลใหม่แทนนะคะ",
                    color=COLOR_DANGER,
                ),
                view=None,
            )
            return
        extend_job = await self.cog.db.get_job(extend_id)
        parent = await self.cog.db.get_job(self.job_id)

        embed = job_embed(self.cfg, extend_job, title="✅ เปิดบิลต่อเวลาแล้ว", color=COLOR_OK)
        embed.add_field(
            name="🔴 เวลาจบใหม่ของบิลเดิม",
            value=f"บิล `#{parent['id']}` → {discord_ts(from_iso(parent['end_time']))}",
            inline=False,
        )
        await interaction.edit_original_response(embed=embed, view=None)


# -------------------------------------------------------------- แผงควบคุม
class ReceptionPanel(discord.ui.View):
    """แผงรีเซปชั่น 3 แถว: เปิดบิล / จัดการบิล / ภาพรวมวันนี้ (custom_id เดิม แผงเก่ายังกดได้)"""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_reception(interaction.user, interaction.client.cfg):
            return True
        await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
        return False

    @staticmethod
    def _cog(interaction: discord.Interaction) -> "ReceptionCog":
        return interaction.client.get_cog("ReceptionCog")  # type: ignore[return-value]

    # แถว 1: เปิดบิล
    @discord.ui.button(label="เปิดบิลใหม่", emoji="🧾", style=discord.ButtonStyle.primary, custom_id="olp:panel:open_bill", row=0)
    async def open_bill(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._cog(interaction).open_bill_panel(interaction)

    @discord.ui.button(label="ต่อเวลา", emoji="⏱️", style=discord.ButtonStyle.primary, custom_id="olp:panel:extend", row=0)
    async def extend(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._cog(interaction).open_extend_panel(interaction)

    @discord.ui.button(label="คีย์บิลย้อนหลัง", emoji="🕘", style=discord.ButtonStyle.secondary, custom_id="olp:panel:backfill", row=0)
    async def backfill(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._cog(interaction).open_bill_panel(interaction, backfill=True)

    # แถว 2: จัดการบิลตามเลขที่
    @discord.ui.button(label="ดูบิล", emoji="🔍", style=discord.ButtonStyle.secondary, custom_id="olp:panel:bill_info", row=1)
    async def bill_info(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(BillActionModal("info"))

    @discord.ui.button(label="ยืนยันชำระเงิน", emoji="✅", style=discord.ButtonStyle.success, custom_id="olp:panel:bill_paid", row=1)
    async def bill_paid(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(BillActionModal("paid"))

    @discord.ui.button(label="ยกเลิกบิล", emoji="❌", style=discord.ButtonStyle.danger, custom_id="olp:panel:bill_cancel", row=1)
    async def bill_cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(BillActionModal("cancel"))

    # แถว 3: ภาพรวมวันนี้
    @discord.ui.button(label="งานที่กำลังดำเนินอยู่", emoji="📋", style=discord.ButtonStyle.secondary, custom_id="olp:panel:active", row=2)
    async def active(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._cog(interaction).show_active_jobs(interaction)

    @discord.ui.button(label="มาทำงานวันนี้", emoji="🟢", style=discord.ButtonStyle.secondary, custom_id="olp:panel:working_today", row=2)
    async def working_today(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = await interaction.client.get_cog("AttendanceCog").today_embed()
        await interaction.response.send_message(embed=embed, ephemeral=True)


class BillActionModal(discord.ui.Modal):
    """ดูบิล / ยืนยันชำระด้วยมือ / ยกเลิกบิล จากแผงรีเซปชั่น (เหมือน /bill info · /bill paid · /bill cancel)"""

    TITLES = {"paid": "✅ ยืนยันชำระเงินด้วยมือ", "cancel": "❌ ยกเลิกบิล", "info": "🔍 ดูบิล"}

    def __init__(self, action: str) -> None:
        super().__init__(title=self.TITLES[action])
        self.action = action
        self.job_id = discord.ui.TextInput(
            label="เลขที่บิล" + (" (เว้นว่าง = ดูบิลล่าสุด 10 ใบ)" if action == "info" else ""),
            placeholder="เช่น 12",
            max_length=10,
            required=action != "info",
        )
        self.add_item(self.job_id)
        self.reason: discord.ui.TextInput | None = None
        if action == "cancel":
            self.reason = discord.ui.TextInput(
                label="เหตุผล (ไม่บังคับ ส่งให้ลูกค้า/พนักงาน)", required=False, max_length=200
            )
            self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not is_reception(interaction.user, interaction.client.cfg):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        raw = str(self.job_id.value or "").strip().lstrip("#")
        if self.action == "info":
            await interaction.client.get_cog("ReceptionCog").send_bill_info(interaction, raw)
            return
        if not raw.isdecimal():
            await interaction.response.send_message("⚠️ เลขที่บิลต้องเป็นตัวเลขค่ะ", ephemeral=True)
            return
        reason = str(self.reason.value or "").strip() if self.reason else ""
        await interaction.client.get_cog("ReceptionCog").bill_action(
            interaction, self.action, int(raw), reason or None, source="แผงรีเซปชั่น"
        )


def reception_panel_embed(cfg, guild: discord.Guild | None) -> discord.Embed:
    return panel_embed(
        f"🎛️ {cfg.shop_name} · แผงรีเซปชั่น",
        "สำหรับ **แอดมิน** และ **Role รีเซปชั่น** · ผลลัพธ์ของปุ่มเห็นเฉพาะคนกด",
        [
            ("🧾 เปิดบิล", [
                ("🧾 เปิดบิลใหม่", "เลือกลูกค้า · พนักงาน · บริการ · ห้อง คิดราคาให้อัตโนมัติ"),
                ("⏱️ ต่อเวลา", "เปิดบิลต่อเวลา และขยายเวลาจบของบิลเดิม"),
                ("🕘 คีย์บิลย้อนหลัง", f"บอทล่ม/ลืมคีย์ (ไม่เกิน {BACKFILL_MAX_DAYS} วัน) บันทึกเป็นจ่ายแล้วทันที"),
            ]),
            ("💳 จัดการบิล (ใส่เลขบิล)", [
                ("🔍 ดูบิล", "ดูรายละเอียด · เว้นว่าง = บิลล่าสุด 10 ใบ"),
                ("✅ ยืนยันชำระเงิน", "ลูกค้าจ่ายแล้วแต่ไม่ได้ส่งสลิปผ่านบอท"),
                ("❌ ยกเลิกบิล", "ใส่เหตุผล แจ้งลูกค้า/พนักงานให้อัตโนมัติ"),
            ]),
            ("👀 ภาพรวมวันนี้", [
                ("📋 งานที่กำลังดำเนินอยู่", "ดูงานที่ยังไม่จบเวลา"),
                ("🟢 มาทำงานวันนี้", "ใครเข้างานแล้วบ้าง และเข้ากี่โมง"),
            ]),
            ("💡 ควรรู้", (
                "• เลือกพนักงานได้หลายคน **ทุกคนต้องกดรับงานเอง** ถึงส่งยอดให้ลูกค้า\n"
                "• ลูกค้าหลายคน = บิลเดียว กด 💳 เลือกคนจ่ายจากรายชื่อได้ (ตอนต่อเวลาก็เลือกได้)\n"
                "• Drink Shot กรอกจำนวนช็อตตอนยืนยัน\n"
                "• สลิปรอตรวจและตั๋วลูกค้าเด้งเข้าห้องให้เอง กดที่ข้อความนั้นได้เลย"
            )),
        ],
        footer="ตั้งห้องแยก 💬 ตั๋ว / 🧾 สลิป ได้ที่ ⚙️ ตั้งค่าร้าน → 🧭 ระบบบอท",
        guild=guild,
    )


# --------------------------------------------------------------------- cog
class ReceptionCog(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.cfg = bot.cfg
        self.db = bot.db

    # ------------------------------------------------------------- panels
    async def open_bill_panel(self, interaction: discord.Interaction, *, backfill: bool = False) -> None:
        if not self._admin_guard(interaction):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        attendance = self.bot.get_cog("AttendanceCog")
        wizard = OpenBillWizard(self, interaction.user, await attendance.clocked_in_today(on_duty_only=not backfill), backfill=backfill)
        if wizard.staff_picker.empty:
            await interaction.response.send_message(
                "⚠️ ไม่พบสมาชิกที่มี Role พนักงานค่ะ ตั้งที่ ⚙️ ตั้งค่าร้าน → 🧭 ระบบบอท ก่อนนะคะ"
                if backfill
                else (
                    "⚠️ คนที่กดเข้างานอยู่ตอนนี้ไม่มีใครมี Role พนักงานค่ะ เช็กที่ ⚙️ ตั้งค่าร้าน → 🧭 ระบบบอท"
                    if wizard.today
                    else "⚠️ ตอนนี้ยังไม่มีพนักงานกดเข้างานค่ะ ให้พนักงานกด 🟢 เข้างานที่ `/panel_staff` ก่อน แล้วค่อยเปิดบิล"
                ),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=await wizard.summary_embed(), view=wizard, ephemeral=True
        )

    async def open_extend_panel(self, interaction: discord.Interaction) -> None:
        if not self._admin_guard(interaction):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        now = now_utc()
        jobs = [
            job
            for job in await self.db.jobs_by_status(["ACCEPTED", "SLIP_PENDING", "PAID"])
            if job["job_type"] == "NORMAL" and from_iso(job["end_time"]) > now
        ]
        if not jobs:
            await interaction.response.send_message(
                "ตอนนี้ยังไม่มีบิลที่กำลังดำเนินอยู่ค่ะ", ephemeral=True
            )
            return
        wizard = ExtendWizard(self, interaction.user, jobs)
        await interaction.response.send_message(
            embed=await wizard.summary_embed(), view=wizard, ephemeral=True
        )

    async def show_active_jobs(self, interaction: discord.Interaction) -> None:
        if not self._admin_guard(interaction):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        now = now_utc()
        jobs = [
            job
            for job in await self.db.jobs_by_status(list(ACTIVE_STATUSES))
            if from_iso(job["end_time"]) > now
        ]
        if not jobs:
            await interaction.response.send_message("ยังไม่มีงานค้างอยู่ค่ะ", ephemeral=True)
            return

        counts: dict[str, int] = {}
        for job in jobs:
            counts[job["status"]] = counts.get(job["status"], 0) + 1
        embed = discord.Embed(
            title=f"📋 งานที่กำลังดำเนินอยู่ ({len(jobs)})",
            description="　".join(f"{STATUS_LABEL.get(k, k)} **{n}**" for k, n in counts.items()),
            color=COLOR_INFO,
        )
        for job in jobs[:20]:
            waiting = [s for s in job_staff_ids(job) if s not in (job.get("accepted_by") or [])]
            embed.add_field(
                name=f"🧾 #{job['id']} · {STATUS_LABEL.get(job['status'], job['status'])}",
                value=(
                    f"👤 <@{job['customer_id']}>　💃 {job_staff_mentions(job)}\n"
                    f"🛎️ {self.cfg.service_names(job['services'])} · 💰 {money(job['total_price'])}\n"
                    f"🚪 {self.cfg.room_name(job.get('room'))} · 🔴 จบ {discord_ts(from_iso(job['end_time']))}"
                    + (
                        "\n⏳ ยังไม่กดรับ: " + " ".join(f"<@{s}>" for s in waiting)
                        if job["status"] == "PENDING_STAFF" and waiting
                        else ""
                    )
                )[:1024],
                inline=False,
            )
            if len(embed) > 5600:  # Discord จำกัด 6000 ตัวอักษรต่อ embed
                embed.remove_field(-1)
                break
        shown = len(embed.fields)
        if len(jobs) > shown:
            embed.set_footer(text=f"แสดง {shown} จาก {len(jobs)} บิล")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def send_bill_info(self, interaction: discord.Interaction, raw: str) -> None:
        """ดูบิลตามเลขที่ หรือเว้นว่าง = รายการบิลล่าสุด 10 ใบ"""
        if raw:
            job = await self.db.get_job(int(raw)) if raw.isdecimal() else None
            if job is None:
                await interaction.response.send_message(
                    f"ไม่พบบิล `#{raw}` ค่ะ" if raw.isdecimal() else "⚠️ เลขที่บิลต้องเป็นตัวเลขค่ะ", ephemeral=True
                )
                return
            embed = job_embed(self.cfg, job, title=f"🧾 บิล #{job['id']}")
            embed.add_field(
                name="💸 ส่วนแบ่ง",
                value="\n".join(f"<@{sid}> {money(v)}" for sid, v in job_shares(job).items())[:950]
                + f"\n🏪 ร้าน {money(job['shop_share'])}",
                inline=False,
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return
        jobs = [
            await self.db.get_job(row["id"])
            for row in await self.db.fetchall("SELECT id FROM jobs ORDER BY id DESC LIMIT 10")
        ]
        if not jobs:
            await interaction.response.send_message("ยังไม่มีบิลในระบบค่ะ", ephemeral=True)
            return
        embed = discord.Embed(
            title=f"🧾 บิลล่าสุด {len(jobs)} ใบ",
            description="\n".join(
                f"`#{j['id']}` {STATUS_LABEL.get(j['status'], j['status'])} · <@{j['customer_id']}> · "
                f"{self.cfg.service_names(j['services'])[:60]} · {money(j['total_price'])}"
                for j in jobs
            )[:4000],
            color=COLOR_INFO,
        )
        embed.set_footer(text="กด 🔍 ดูบิล แล้วใส่เลขที่ เพื่อดูรายละเอียดเต็ม")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def bill_action(
        self, interaction: discord.Interaction, action: str, job_id: int, reason: str | None = None, *, source: str
    ) -> None:
        """ยืนยันชำระ (paid) / ยกเลิก (cancel) ตามเลขบิล — ใช้ร่วมกันทั้งปุ่มในแผงและคำสั่ง /bill"""
        await interaction.response.defer(ephemeral=True)  # ส่ง DM / ลงชีต อาจเกิน 3 วินาที
        payments = self.bot.get_cog("PaymentsCog")
        if action == "paid":
            ok, msg = await payments.mark_job_paid(job_id, interaction.user)
        else:
            ok, msg = await payments.cancel_job(job_id, interaction.user, reason)
        await interaction.followup.send(
            embed=discord.Embed(description=msg, color=COLOR_OK if ok else COLOR_DANGER), ephemeral=True
        )
        if ok:
            await payments.notify_admin_text(f"🧾 {interaction.user.mention} ({source}): {msg}", topic="slip")

    def _admin_guard(self, interaction: discord.Interaction) -> bool:
        """แอดมิน หรือ Role รีเซปชั่น"""
        return is_reception(interaction.user, self.cfg)

    # ---------------------------------------------------------- สร้างบิล
    async def create_job(
        self,
        *,
        guild: discord.Guild,
        opener: discord.abc.User,
        customer_ids: list[int],
        staff_ids: list[int],
        service_keys: list[str],
        room_key: str | None,
        note: str,
        start: dt.datetime,
        backfill: bool = False,
    ) -> int:
        """สร้างบิล 1 ใบ · customer_ids[0] = คนจ่าย · พนักงานทุกคนใน staff_ids ต้องกดรับงานเอง"""
        customer_id = customer_ids[0]
        staff_id = staff_ids[0]
        now_local = dt.datetime.now(self.cfg.tz)
        tier = await active_tier(self.db, customer_id, now_local)
        quote = await quote_services(
            self.cfg, self.db, service_keys, customer_id=customer_id, tier=tier, now_local=now_local,
            staff_count=len(staff_ids), customer_count=len(customer_ids),
        )
        shares, shop_share = split_quote_multi(self.cfg, staff_ids, quote)
        staff_share = round(sum(shares.values()), 2)
        end = start + dt.timedelta(minutes=quote.duration_minutes)
        cycle = cycle_month_key(now_local)
        now_iso = to_iso(now_utc())

        fields = dict(
            guild_id=guild.id,
            job_type="NORMAL",
            customer_id=customer_id,
            co_customers=json.dumps(customer_ids[1:]) if len(customer_ids) > 1 else None,
            staff_id=staff_id,
            staff_shares=json.dumps({str(k): v for k, v in shares.items()}) if len(shares) > 1 else None,
            services=service_keys,
            room=room_key,
            note=note or None,
            start_time=to_iso(start),
            end_time=to_iso(end),
            duration_minutes=quote.duration_minutes,
            vip_tier=tier,
            quota_services=quote.quota_services,
            quota_cycle=cycle if quote.quota_services else None,
            total_price=quote.total_price,
            staff_share=staff_share,
            shop_share=shop_share,
            status="PENDING_STAFF",
            opened_by=opener.id,
            created_at=now_iso,
        )
        if backfill:
            # บิลย้อนหลัง: จบงานและชำระแล้ว ไม่แจ้งเตือน/ไม่ส่งรีวิว
            # ถ้าวันที่จริงอยู่ในรอบที่ตัดยอดไปแล้ว → นับเข้ารอบปัจจุบัน (กันยอดหายจากสรุปที่ส่งไปแล้ว)
            in_cycle = start >= await period_start(self.db, self.cfg, now_local)
            fields.update(
                status="COMPLETED",
                accepted_at=to_iso(start),
                paid_at=to_iso(start) if in_cycle else now_iso,
                notified_start=1,
                notified_end=1,
                review_sent=1,
                backfilled=1,
            )
        job_id = await self.db.create_job(**fields)
        await reserve_quota_for_job(self.db, customer_id, quote, cycle)
        job = await self.db.get_job(job_id)
        payments = self.bot.get_cog("PaymentsCog")

        if backfill:
            await payments.log_job_to_sheet(job)
            moved = "" if fields["paid_at"] == to_iso(start) else " · ⚠️ วันที่อยู่ในรอบที่ตัดยอดไปแล้ว นับเข้ารอบนี้แทน"
            await payments.notify_admin_text(
                f"🕘 {opener.mention} คีย์บิลย้อนหลัง `#{job_id}` · {discord_ts(start)} · "
                f"{money(quote.total_price)} · พนักงาน {job_staff_mentions(job)}{moved}"
            )
            return job_id

        failed = []
        for sid in shares:
            embed = job_embed(self.cfg, job, title="🔔 มีงานใหม่เข้ามา", color=COLOR_WARN)
            embed.add_field(name="💜 ส่วนแบ่งของคุณ", value=money(shares[sid]), inline=True)
            if has_adult_service(self.cfg, service_keys):
                embed.add_field(
                    name="🔞 มีบริการ 18+",
                    value="กดรับงานเฉพาะเมื่อคุณตกลงกับลูกค้าเรียบร้อยแล้ว ถ้าไม่สะดวกกด **ปฏิเสธงาน** ได้เลย",
                    inline=False,
                )
            if len(shares) > 1:
                embed.add_field(
                    name=f"👥 บิลนี้มีพนักงาน {len(shares)} คน",
                    value=(
                        "**ทุกคนต้องกดรับงานเอง** ลูกค้าจะได้ยอดชำระเมื่อทุกคนรับครบ\n"
                        "ถ้ามีใครกดปฏิเสธ บิลจะถูกยกเลิกทั้งใบ (ไม่แจ้งว่าใครปฏิเสธ)"
                    ),
                    inline=False,
                )
            if await send_dm(self.bot, sid, embed=embed, view=accept_view(job_id)) is None:
                failed.append(sid)
        if failed:
            await payments.notify_admin_text(
                f"⚠️ ส่ง DM แจ้งงานบิล `#{job_id}` ถึงพนักงาน "
                + ", ".join(f"<@{sid}>" for sid in failed) + " ไม่สำเร็จ (ปิด DM อยู่)"
            )
        return job_id

    async def room_busy_now(self, room_key: str) -> list[dict]:
        """บิลที่ใช้ห้องนี้อยู่ตอนนี้ หรือจองไว้ในอีก 3 ชม."""
        now = now_utc()
        return await self.db.room_jobs_overlapping(room_key, to_iso(now), to_iso(now + dt.timedelta(hours=3)))

    async def create_extend(
        self,
        guild: discord.Guild,
        opener: discord.abc.User,
        parent_id: int,
        service_keys: list[str],
        *,
        payer_id: int | None = None,
    ) -> int | None:
        """เปิดบิลต่อเวลา — คืน None ถ้าบิลเดิมจบ/ถูกยกเลิกไปแล้วระหว่างที่เปิดหน้าต่อเวลาค้างไว้

        payer_id = ลูกค้าในบิลเดิมที่จะจ่ายค่าต่อเวลา (ไม่ระบุ = คนจ่ายเดิม)
        """
        parent = await self.db.get_job(parent_id)
        if parent is None or parent["status"] not in ("ACCEPTED", "SLIP_PENDING", "PAID"):
            return None
        customers = job_customer_ids(parent)
        payer = payer_id if payer_id in customers else parent["customer_id"]
        others = [c for c in customers if c != payer]
        now_local = dt.datetime.now(self.cfg.tz)
        tier = await active_tier(self.db, payer, now_local)
        quote = await quote_services(
            self.cfg,
            self.db,
            service_keys,
            customer_id=payer,
            tier=tier,
            now_local=now_local,
            staff_count=len(job_staff_ids(parent)),
            customer_count=len(customers),
        )
        shares, shop_share = split_quote_multi(self.cfg, job_staff_ids(parent), quote)
        staff_share = round(sum(shares.values()), 2)
        cycle = cycle_month_key(now_local)

        old_end = from_iso(parent["end_time"])
        new_end = old_end + dt.timedelta(minutes=quote.duration_minutes)

        extend_id = await self.db.create_job(
            guild_id=guild.id,
            job_type="EXTEND",
            parent_job_id=parent_id,
            customer_id=payer,
            staff_id=parent["staff_id"],
            staff_shares=json.dumps({str(k): v for k, v in shares.items()}) if len(shares) > 1 else None,
            co_customers=json.dumps(others) if others else None,
            services=service_keys,
            room=parent.get("room"),
            note=f"ต่อเวลาจากบิล #{parent_id}",
            start_time=parent["end_time"],
            end_time=to_iso(new_end),
            duration_minutes=quote.duration_minutes,
            vip_tier=tier,
            quota_services=quote.quota_services,
            quota_cycle=cycle if quote.quota_services else None,
            total_price=quote.total_price,
            staff_share=staff_share,
            shop_share=shop_share,
            status="ACCEPTED",
            opened_by=opener.id,
            created_at=to_iso(now_utc()),
            accepted_at=to_iso(now_utc()),
        )
        await reserve_quota_for_job(self.db, payer, quote, cycle)

        # ขยายเวลาจบของบิลเดิม และรีเซ็ตแจ้งเตือนก่อนจบงานให้คำนวณใหม่
        await self.db.update_job(
            parent_id,
            end_time=to_iso(new_end),
            duration_minutes=parent["duration_minutes"] + quote.duration_minutes,
            notified_end=0,
            review_sent=0,
        )

        payments = self.bot.get_cog("PaymentsCog")
        extend_job = await self.db.get_job(extend_id)
        await payments.start_job_payment(extend_job)
        for sid in shares:
            await send_dm(
                self.bot,
                sid,
                embed=dm_embed(
                    "⏱️ ลูกค้าต่อเวลา",
                    [
                        ("🧾", "บิล", f"`#{parent_id}`"),
                        ("➕", "ต่อเวลา", f"+{quote.duration_minutes} นาที ({self.cfg.service_names(service_keys)})"),
                        ("🔴", "จบใหม่", discord_ts(new_end)),
                    ],
                    color=COLOR_INFO,
                ),
            )
        return extend_id

    # ------------------------------------------------------- พนักงานรับงาน
    async def _staff_job(self, interaction: discord.Interaction, job_id: int) -> dict | None:
        """บิลที่คนกดเป็นพนักงานในทีมและยังรอรับงานอยู่ — ไม่ใช่จะตอบกลับให้แล้วคืน None"""
        job = await self.db.get_job(job_id)
        if job is None:
            text = "ไม่พบบิลนี้ค่ะ"
        elif interaction.user.id not in job_staff_ids(job):
            text = "ปุ่มนี้สำหรับพนักงานที่ถูกจ่ายงานค่ะ"
        elif job["status"] != "PENDING_STAFF":
            text = "บิลนี้ถูกดำเนินการไปแล้วค่ะ"
        else:
            return job
        await interaction.response.send_message(text, ephemeral=True)
        return None

    async def staff_accept(self, interaction: discord.Interaction, job_id: int) -> None:
        job = await self._staff_job(interaction, job_id)
        if job is None:
            return
        team = job_staff_ids(job)
        me = interaction.user.id

        await interaction.response.defer()
        # เพิ่มชื่อตัวเองด้วยคำสั่งเดียว (ไม่อ่าน-แล้ว-เขียนทับ) กันพนักงานกดพร้อมกันแล้วชื่อหาย
        if not await self.db.add_acceptance(job_id, me):
            await interaction.followup.send("บิลนี้ถูกดำเนินการไปแล้ว หรือคุณกดรับไปแล้วค่ะ", ephemeral=True)
            return
        job = await self.db.get_job(job_id)
        accepted = job.get("accepted_by") or []
        waiting = [sid for sid in team if sid not in accepted]
        payments = self.bot.get_cog("PaymentsCog")

        if waiting:
            embed = job_embed(self.cfg, job, title=f"✅ รับงานแล้ว รออีก {len(waiting)} คน", color=COLOR_INFO)
            embed.add_field(name="⏳ ยังไม่ได้กดรับ", value=" ".join(f"<@{s}>" for s in waiting), inline=False)
            await interaction.edit_original_response(embed=embed, view=None)
            await payments.notify_admin_text(
                f"✅ <@{me}> รับงานบิล `#{job_id}` ({len(team) - len(waiting)}/{len(team)}) · "
                f"รอ {' '.join(f'<@{s}>' for s in waiting)}"
            )
            return

        # คนที่ทำให้ครบทีมเท่านั้นที่เปลี่ยนเป็น ACCEPTED และส่ง QR (กันส่ง QR ซ้ำ 2 ใบ)
        first = await self.db.claim_job(job_id, ["PENDING_STAFF"], status="ACCEPTED", accepted_at=to_iso(now_utc()))
        job = await self.db.get_job(job_id)
        done = "✅ รับงานแล้ว" + (" · ครบทุกคน" if len(team) > 1 else "")
        await interaction.edit_original_response(
            embed=job_embed(self.cfg, job, title=done, color=COLOR_OK), view=None
        )
        if not first:
            return
        for sid in team:
            if sid != me:
                await send_dm(
                    self.bot,
                    sid,
                    embed=dm_embed(
                        "✅ ทีมรับงานครบแล้ว",
                        [("🧾", "บิล", f"`#{job_id}`")],
                        note="ส่งยอดให้ลูกค้าแล้ว รอลูกค้ายืนยันนะคะ",
                        color=COLOR_OK,
                    ),
                )
        await payments.start_job_payment(job)
        await payments.notify_admin_text(
            f"✅ พนักงานรับงานบิล `#{job_id}` ครบ ({len(team)}/{len(team)}) · "
            + ("ส่งยอดชำระให้ลูกค้าแล้ว" if job["total_price"] > 0 else "ส่งปุ่มรับทราบนัดให้ลูกค้าแล้ว (ยอด 0 บาท)")
        )

    async def staff_reject_prompt(self, interaction: discord.Interaction, job_id: int) -> None:
        if await self._staff_job(interaction, job_id) is not None:
            await interaction.response.send_modal(JobRejectReasonModal(job_id))

    async def staff_reject(self, interaction: discord.Interaction, job_id: int, reason: str) -> None:
        job = await self._staff_job(interaction, job_id)
        if job is None:
            return
        await interaction.response.defer()
        payments = self.bot.get_cog("PaymentsCog")
        if not await payments.reject_job_by_staff(job, interaction.user, reason):
            await interaction.followup.send("บิลนี้ถูกดำเนินการไปแล้วค่ะ", ephemeral=True)
            return

        job = await self.db.get_job(job_id)
        embed = job_embed(self.cfg, job, title="❌ ปฏิเสธงานแล้ว", color=COLOR_DANGER)
        if reason:
            embed.add_field(name="📝 เหตุผล", value=reason, inline=False)
        await interaction.edit_original_response(embed=embed, view=None)

    # ------------------------------------------------------ คำสั่ง slash
    panel_group = app_commands.Group(name="panel", description="โพสต์แผงควบคุมของบอท")

    async def post_reception_panel(self, interaction: discord.Interaction) -> None:
        if not self._admin_guard(interaction):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        removed = await purge_old_panels(interaction.channel, self.bot.user.id, "olp:panel:")
        await interaction.channel.send(embed=reception_panel_embed(self.cfg, interaction.guild), view=ReceptionPanel())
        note = f" (ลบแผงเก่าออก {removed} อัน)" if removed else ""
        await interaction.followup.send(f"โพสต์แผงรีเซปชั่นแล้วค่ะ{note}", ephemeral=True)

    @panel_group.command(name="reception", description="โพสต์แผงรีเซปชั่น (แอดมิน / Role รีเซปชั่น)")
    async def panel_reception(self, interaction: discord.Interaction) -> None:
        await self.post_reception_panel(interaction)

    @app_commands.command(name="panel_reception", description="โพสต์แผงรีเซปชั่น (แอดมิน / Role รีเซปชั่น)")
    async def panel_reception_flat(self, interaction: discord.Interaction) -> None:
        await self.post_reception_panel(interaction)

    bill_group = app_commands.Group(name="bill", description="จัดการบิล")

    @bill_group.command(name="info", description="ดูรายละเอียดบิลตามเลขที่")
    @app_commands.describe(job_id="เลขที่บิล")
    async def bill_info(self, interaction: discord.Interaction, job_id: int) -> None:
        if not self._admin_guard(interaction):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        await self.send_bill_info(interaction, str(job_id))

    @bill_group.command(name="cancel", description="ยกเลิกบิล (ไม่บันทึกลง Google Sheets)")
    @app_commands.describe(job_id="เลขที่บิล", reason="เหตุผล (ถ้ามี)")
    async def bill_cancel(
        self, interaction: discord.Interaction, job_id: int, reason: str | None = None
    ) -> None:
        if not self._admin_guard(interaction):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        await self.bill_action(interaction, "cancel", job_id, reason, source="/bill cancel")

    @bill_group.command(name="paid", description="ทำเครื่องหมายว่าชำระเงินแล้วด้วยมือ")
    @app_commands.describe(job_id="เลขที่บิล")
    async def bill_paid(self, interaction: discord.Interaction, job_id: int) -> None:
        if not self._admin_guard(interaction):
            await interaction.response.send_message(NOT_RECEPTION, ephemeral=True)
            return
        await self.bill_action(interaction, "paid", job_id, source="/bill paid")


async def setup(bot: commands.Bot) -> None:
    bot.add_dynamic_items(JobAcceptButton, JobRejectButton)
    bot.add_view(ReceptionPanel())
    await bot.add_cog(ReceptionCog(bot))
