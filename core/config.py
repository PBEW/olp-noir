"""โหลด/เข้าถึงค่าตั้งค่าของบอทจากไฟล์ config.json"""
from __future__ import annotations

import json
import shutil
from collections import Counter
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


class ConfigError(RuntimeError):
    pass


def _ids(raw: Any) -> list[int]:
    """ID เดียว หรือ list ของ ID → list ตัวเลข (ค่าที่ยังไม่กรอก เช่น "XXXXXXXXX" หรือ 0 ถือว่าไม่ได้ตั้ง)"""
    values = raw if isinstance(raw, list) else [raw]
    return [int(v) for v in values if str(v or 0).strip().isdigit() and int(v)]


# ข้อมูลประจำบริการที่เพิ่มมาทีหลัง — config.json เดิมที่ยังไม่มี จะดึงจาก config.example.json (บริการ key เดียวกัน)
SERVICE_META = ("category", "adult_only", "group_consent", "description", "per_unit", "unit_label")


class Config:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.exists():
            example = self.path.with_name("config.example.json")
            if example.exists():
                shutil.copy(example, self.path)
            else:
                raise ConfigError(f"ไม่พบไฟล์ config: {self.path}")
        self.reload()

    # ------------------------------------------------------------------ base
    def reload(self) -> None:
        with self.path.open(encoding="utf-8") as fp:
            self.data: dict[str, Any] = json.load(fp)
        self._fill_service_meta()

    def _fill_service_meta(self) -> None:
        """เติมประเภทงาน/18+/คำอธิบายให้บริการใน config.json เดิม (เฉพาะช่องที่ไม่มี ไม่ทับค่าที่ร้านตั้งเอง)"""
        example = self.path.with_name("config.example.json")
        if not example.exists() or example == self.path:
            return
        try:
            known = {s["key"]: s for s in json.loads(example.read_text(encoding="utf-8")).get("services", [])}
        except (ValueError, KeyError):
            return
        for svc in self.data.get("services", []) or []:
            for name in SERVICE_META:
                if name not in svc and name in known.get(svc.get("key"), {}):
                    svc[name] = known[svc["key"]][name]

    def save(self) -> None:
        # เขียนไฟล์ชั่วคราวก่อนแล้วค่อยแทนที่ — กันไฟล์เสียถ้าบอทดับกลางการบันทึก
        tmp = self.path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as fp:
            json.dump(self.data, fp, ensure_ascii=False, indent=2)
        tmp.replace(self.path)

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    # --------------------------------------------------------------- general
    @property
    def guild_id(self) -> int:
        return int(self.get("guild_id", 0) or 0)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.get("timezone", "Asia/Bangkok"))

    def channel_id(self, name: str) -> int:
        raw = str(self.get(f"channels.{name}", 0) or 0).strip()
        return int(raw) if raw.isdigit() else 0  # ค่าที่ยังไม่ได้กรอก เช่น "XXXXXXXXX" ถือว่าไม่ได้ตั้งค่า

    @property
    def admin_role_id(self) -> int:
        return next(iter(_ids(self.get("roles.admin", 0))), 0)

    @property
    def staff_role_ids(self) -> list[int]:
        """roles.staff ใส่ได้ทั้งตัวเลขเดียว หรือ list หลาย Role (เช่น แยกกลุ่มโฮสต์)"""
        return _ids(self.get("roles.staff", 0))

    @property
    def staff_role_id(self) -> int:
        ids = self.staff_role_ids
        return ids[0] if ids else 0

    @property
    def reception_role_ids(self) -> list[int]:
        """roles.reception = Role รีเซปชั่น ใช้แผงรีเซปชั่น / ตรวจสลิป / รับเรื่องลูกค้า ได้โดยไม่ต้องเป็นแอดมิน"""
        return _ids(self.get("roles.reception", 0))

    @property
    def adult_role_ids(self) -> list[int]:
        """roles.adult_verified = Role ยืนยันอายุ 18+ ที่ลูกค้าต้องมีก่อนเปิดบิลบริการ adult_only (ไม่ตั้ง = ไม่ตรวจ)"""
        return _ids(self.get("roles.adult_verified", 0))

    @property
    def shop_name(self) -> str:
        return str(self.get("shop_name", "OLP-Noir"))

    @property
    def vip_commission_percent(self) -> float:
        """% ค่าคอมที่พนักงานได้เมื่อลูกค้าเลือกพนักงานคนนั้นตอนซื้อ VIP (vip.commission_percent)"""
        return float(self.get("vip.commission_percent", 20))

    @property
    def slip_review_minutes(self) -> int:
        return int(self.get("bill_timeout.slip_review_minutes", 10))

    @property
    def staff_accept_minutes(self) -> int:
        """พนักงานยังไม่กดรับงานเกินกี่นาที → เตือนพนักงาน + รีเซปชั่น (0 = ปิด)"""
        return int(self.get("bill_timeout.staff_accept_minutes", 15))

    @property
    def payment_remind_minutes(self) -> int:
        """ลูกค้ายังไม่จ่ายเกินกี่นาที → DM เตือน (0 = ปิด)"""
        return int(self.get("bill_timeout.payment_remind_minutes", 15))

    @property
    def payment_cancel_minutes(self) -> int:
        """ลูกค้ายังไม่จ่ายเกินกี่นาที → ยกเลิกบิลให้อัตโนมัติ (0 = ปิด)"""
        return int(self.get("bill_timeout.payment_cancel_minutes", 45))

    @property
    def on_duty_role_id(self) -> int:
        return next(iter(_ids(self.get("roles.on_duty", 0))), 0)

    # ------------------------------------------------------------ attendance
    @property
    def attendance_cutoff_hour(self) -> int:
        return int(self.get("attendance.cutoff_hour", 1))

    @property
    def attendance_cutoff_minute(self) -> int:
        return int(self.get("attendance.cutoff_minute", 0))

    # -------------------------------------------------------------- services
    @property
    def services(self) -> list[dict]:
        return list(self.get("services", []) or [])

    def bookable_services(self) -> list[dict]:
        return [s for s in self.services if not s.get("extend_only")]

    def extend_services(self) -> list[dict]:
        return [s for s in self.services if s.get("extend_only")]

    def service(self, key: str) -> dict | None:
        return next((s for s in self.services if s["key"] == key), None)

    def service_name(self, key: str) -> str:
        svc = self.service(key)
        return svc["name"] if svc else key

    def service_names(self, keys: list[str]) -> str:
        """ชื่อบริการคั่นด้วยจุลภาค — key ที่ซ้ำกัน (บริการคิดต่อหน่วย) แสดงเป็น "ชื่อ ×N" """
        return ", ".join(
            self.service_name(k) + (f" ×{n}" if n > 1 else "") for k, n in Counter(keys).items()
        ) or "-"

    def service_pricing_entry(self, service: dict, tier_key: str | None) -> float | dict:
        """ค่า pricing ดิบของบริการตามระดับ VIP (ตัวเลข = ราคาคงที่, dict = มีเงื่อนไขโควต้า)"""
        pricing = service.get("pricing", {})
        key = tier_key or "normal"
        return pricing.get(key, pricing.get("normal", 0))

    @property
    def rooms(self) -> list[dict]:
        return list(self.get("rooms", []) or [])

    def rooms_for_services(self, keys: list[str]) -> list[dict]:
        """ห้องที่ใช้ได้กับบริการที่เลือก (ห้องที่ไม่ได้ระบุ services ใช้ได้ทุกบริการ)"""
        need = {k for k in keys if (self.service(k) or {}).get("require_room")}
        return [r for r in self.rooms if not r.get("services") or need <= set(r["services"])]

    def room_name(self, key: str | None) -> str:
        if not key:
            return "-"
        room = next((r for r in self.rooms if r["key"] == key), None)
        return room["name"] if room else key

    # ------------------------------------------------------------------- VIP
    @property
    def vip_tiers(self) -> list[dict]:
        """เรียงจากระดับต่ำไปสูงตาม rank เสมอ"""
        tiers = [{**t, "role_id": next(iter(_ids(t.get("role_id"))), 0)} for t in self.get("vip_tiers", []) or []]
        return sorted(tiers, key=lambda t: t.get("rank", 0))

    def vip_tier(self, key: str | None) -> dict | None:
        if not key:
            return None
        return next((t for t in self.vip_tiers if t["key"] == key), None)

    def vip_tier_rank(self, key: str | None) -> int:
        tier = self.vip_tier(key)
        return int(tier["rank"]) if tier else 0

    def vip_tier_name(self, key: str | None) -> str:
        tier = self.vip_tier(key)
        return tier["name"] if tier else "ลูกค้าทั่วไป"

    def purchasable_vip_tiers(self) -> list[dict]:
        return [t for t in self.vip_tiers if t.get("purchasable", True)]

    @property
    def vip_role_ids(self) -> list[int]:
        return [int(t["role_id"]) for t in self.vip_tiers if int(t.get("role_id") or 0)]

    @property
    def vip_packages(self) -> list[dict]:
        return list(self.get("vip_packages", []) or [])

    def vip_package(self, key: str) -> dict | None:
        return next((p for p in self.vip_packages if p["key"] == key), None)

    def vip_packages_for_tier(self, tier_key: str) -> list[dict]:
        return [p for p in self.vip_packages if p["tier"] == tier_key]

    def discount(self, code: str) -> dict | None:
        codes = self.get("discount_codes", {}) or {}
        return codes.get(code.strip().upper())

    # ---------------------------------------------------------------- shares
    def staff_percent(self, staff_id: int) -> float:
        table = self.get("revenue_share.staff_percent", {}) or {}
        if str(staff_id) in table:
            return float(table[str(staff_id)])
        return float(self.get("revenue_share.default_staff_percent", 60))

    # --------------------------------------------------------------- numbers
    @property
    def loop_seconds(self) -> int:
        return int(self.get("notify.loop_seconds", 35))

    @property
    def before_start_minutes(self) -> int:
        return int(self.get("notify.before_start_minutes", 5))

    @property
    def before_end_minutes(self) -> int:
        return int(self.get("notify.before_end_minutes", 5))

    @property
    def ticket_timeout_minutes(self) -> int:
        return int(self.get("ticket.timeout_minutes", 10))

    @property
    def review_window_hours(self) -> int:
        return int(self.get("review.window_hours", 24))

    @property
    def review_color(self) -> int:
        raw = str(self.get("review.embed_color", "#FF6FA5")).lstrip("#")
        try:
            return int(raw, 16)
        except ValueError:
            return 0xFF6FA5

    @property
    def cutoff_weekday(self) -> int:
        """0 = จันทร์ ... 5 = เสาร์ (ตาม datetime.weekday())"""
        return int(self.get("cutoff.weekday", 5))

    @property
    def cutoff_hour(self) -> int:
        return int(self.get("cutoff.hour", 8))

    @property
    def cutoff_minute(self) -> int:
        return int(self.get("cutoff.minute", 0))
