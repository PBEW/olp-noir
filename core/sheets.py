"""บันทึกบัญชีลง Google Sheets (ทำงานแบบ optional — ปิดได้ใน config)

ชีตบัญชีรายเดือน (บัญชี_YYYY-MM): บิล + โดเนท + ขาย VIP รวมในตารางเดียว A:P (คอลัมน์ B = รอบตัดยอดรายสัปดาห์)
  + กล่องสรุปด้านขวา Q:S (ยอดทั้งเดือน และยอดที่ต้องโอนพนักงานแยกตามรอบ)
ชีต Attendance: บันทึกเข้างานรายวัน
ชีต เบิกเงิน: เงินร้านที่แอดมินเบิกไปใช้ (หักจากรายได้ร้านในกล่องสรุปของเดือนนั้น)
ชีต บัญชีพนักงาน: บัญชีรับเงินที่พนักงานใส่เอง (กล่องสรุปดึงไปแสดงข้างยอดที่ต้องโอน)
ทุกชีตจัดรูปแบบให้อ่านง่าย (หัวตารางสีดำ-ทอง, แยกสีคอลัมน์เงิน, ไฮไลต์บิลต่อเวลา, ปุ่มตัวกรอง)
สั่งจัดรูปแบบใหม่ได้ด้วย /sheets_format
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
from pathlib import Path

from .config import Config

log = logging.getLogger("olp.sheets")

# ลำดับคอลัมน์ต้องตรงกับแถวที่ PaymentsCog.log_job_to_sheet เขียน (A..P)
HEADERS = [
    "เลขที่",                   # A  (12 = บิล · D#3 = โดเนท · V#5 = ขาย VIP)
    "รอบ",                      # B  (รอบตัดยอดรายสัปดาห์ เช่น 03/10–09/10)
    "วันที่",                    # C
    "เวลา",                     # D
    "ลูกค้า",                    # E
    "ID ลูกค้า",                 # F (ซ่อน)
    "พนักงาน / ผู้รับ",          # G
    "ID พนักงาน",               # H (ซ่อน)
    "รายการ",                   # I
    "ห้อง",                      # J
    "💰 ยอด (In)",              # K
    "💃 ส่วนแบ่งพนักงาน (Out)",   # L
    "🏠 รายได้ร้าน",              # M
    "ประเภท",                   # N  (ปกติ / ต่อเวลา / โดเนท / VIP)
    "ระดับ VIP",                 # O
    "หมายเหตุ",                 # P
]

WITHDRAW_SHEET = "เบิกเงิน"
WITHDRAW_HEADERS = [
    "เลขที่",            # A  (W#12)
    "วันที่",            # B
    "เวลา",             # C
    "รายการ",           # D
    "💸 จำนวนเงิน",      # E
    "ผู้เบิก",            # F
    "ID ผู้เบิก",         # G (ซ่อน)
    "หมายเหตุ",         # H
    "แท็บเดือน",         # I  (ชื่อแท็บบัญชี ใช้หักในกล่องสรุป)
    "รอบ",              # J
]

PAYOUT_SHEET = "บัญชีพนักงาน"
PAYOUT_HEADERS = ["พนักงาน", "ID พนักงาน", "ธนาคาร / ช่องทาง", "เลขบัญชี / พร้อมเพย์", "ชื่อบัญชี", "อัปเดตล่าสุด"]


def summary_block(title: str) -> list[list[str]]:
    """กล่องสรุปด้านขวา (คอลัมน์ Q:T) ของแท็บบัญชีเดือน title"""
    payout = (
        "=ARRAYFORMULA(IF(R10:R=\"\",,IFERROR(VLOOKUP(R10:R,{"
        f"'{PAYOUT_SHEET}'!A2:A,'{PAYOUT_SHEET}'!C2:C&\" \"&'{PAYOUT_SHEET}'!D2:D&\" · \"&'{PAYOUT_SHEET}'!E2:E"
        "},2,FALSE),\"⚠️ ยังไม่ได้ใส่บัญชี\")))"
    )
    return [
        ["📊 สรุปเดือนนี้", "", "", ""],
        ["💰 ยอดรวม (In)", "=SUM(K2:K)", "", ""],
        ["💃 จ่ายพนักงาน (Out)", "=SUM(L2:L)", "", ""],
        ["🏠 รายได้เข้าร้าน", "=SUM(M2:M)", "", ""],
        ["💸 เบิกเงินร้าน", f"=SUMIF('{WITHDRAW_SHEET}'!I:I,\"{title}\",'{WITHDRAW_SHEET}'!E:E)", "", ""],
        ["💵 คงเหลือร้าน", "=R4-R5", "", ""],
        # ใช้ ">0" ไม่ใช่ "<>0" เพราะ "<>0" จะนับช่องว่างด้วย ทำให้จำนวนเกินจริง
        ["🧾 จำนวนรายการ (มียอด)", "=COUNTIF(K2:K,\">0\")", "", ""],
        ["💸 ยอดที่ต้องโอนพนักงาน (แยกตามรอบ)", "", "", ""],
        ["รอบ", "พนักงาน", "ยอดโอน", "💳 บัญชีรับเงิน"],
        [
            "=IFERROR(QUERY(A2:P,\"select B, G, sum(L) where L > 0 group by B, G order by B, G label sum(L) ''\",0),\"\")",
            "",
            "",
            payout,
        ],
    ]


MONTH_PREFIX = "บัญชี_"
LEGACY_PREFIX = "Cycle_"


def month_title(local: dt.datetime) -> str:
    """ชื่อแท็บบัญชีของเดือนนั้น"""
    return f"{MONTH_PREFIX}{local:%Y-%m}"


ATTENDANCE_SHEET = "Attendance"
ATTENDANCE_HEADERS = [
    "เลขที่",                    # A
    "วันที่",                    # B
    "เข้างาน",                   # C
    "ออกงาน (ตัดอัตโนมัติ)",      # D
    "พนักงาน",                  # E
    "ID พนักงาน",               # F (ซ่อน)
    "ชั่วโมง",                   # G
    "หมายเหตุ",                 # H
]

# ---------------------------------------------------------------- สี (ธีม OLP-Noir: ดำ-ทอง)
NOIR = "#212121"
NOIR_SOFT = "#424242"
GOLD = "#B8860B"
GOLD_LIGHT = "#FFF8E1"
GREEN, GREEN_LIGHT = "#2E7D32", "#E8F5E9"
ORANGE, ORANGE_LIGHT = "#EF6C00", "#FFF3E0"
BLUE, BLUE_LIGHT = "#1565C0", "#E3F2FD"
PINK, PINK_LIGHT = "#AD1457", "#FCE4EC"
YELLOW_LIGHT = "#FFF9C4"
GRAY_LINE = "#BDBDBD"
WHITE = "#FFFFFF"
MONEY = '#,##0.00" ฿"'


def _rgb(hex_color: str) -> dict:
    h = hex_color.lstrip("#")
    return {"red": int(h[0:2], 16) / 255, "green": int(h[2:4], 16) / 255, "blue": int(h[4:6], 16) / 255}


def _range(sheet_id: int, r1: int, r2: int | None, c1: int, c2: int) -> dict:
    """ช่วงเซลล์แบบ 0-based (r2=None = ถึงแถวสุดท้าย)"""
    rng = {"sheetId": sheet_id, "startRowIndex": r1, "startColumnIndex": c1, "endColumnIndex": c2}
    if r2 is not None:
        rng["endRowIndex"] = r2
    return rng


def _cell(sheet_id, r1, r2, c1, c2, fmt: dict) -> dict:
    fields = ",".join(f"userEnteredFormat.{k}" for k in fmt)
    return {"repeatCell": {"range": _range(sheet_id, r1, r2, c1, c2), "cell": {"userEnteredFormat": fmt}, "fields": fields}}


def _header_fmt(bg: str, *, size: int = 10, fg: str = WHITE) -> dict:
    return {
        "backgroundColor": _rgb(bg),
        "textFormat": {"bold": True, "foregroundColor": _rgb(fg), "fontSize": size},
        "horizontalAlignment": "CENTER",
        "verticalAlignment": "MIDDLE",
        "wrapStrategy": "WRAP",
    }


def _money(bg: str, *, bold: bool = False) -> dict:
    return {
        "backgroundColor": _rgb(bg),
        "numberFormat": {"type": "NUMBER", "pattern": MONEY},
        "textFormat": {"bold": bold},
    }


def _dimension(sheet_id: int, dim: str, index: int, props: dict) -> dict:
    return {
        "updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": dim, "startIndex": index, "endIndex": index + 1},
            "properties": props,
            "fields": ",".join(props),
        }
    }


def _width(sheet_id: int, col: int, px: int) -> dict:
    return _dimension(sheet_id, "COLUMNS", col, {"pixelSize": px})


def _hide(sheet_id: int, col: int) -> dict:
    return _dimension(sheet_id, "COLUMNS", col, {"hiddenByUser": True})


def _row_height(sheet_id: int, row: int, px: int) -> dict:
    return _dimension(sheet_id, "ROWS", row, {"pixelSize": px})


def _freeze(sheet_id: int) -> dict:
    return {"updateSheetProperties": {
        "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
        "fields": "gridProperties.frozenRowCount",
    }}


def _row_rule(sheet_id: int, formula: str, bg: str, index: int, columns: int) -> dict:
    """ไฮไลต์ทั้งแถวของตารางเมื่อสูตรเป็นจริง"""
    return {
        "addConditionalFormatRule": {
            "index": index,
            "rule": {
                "ranges": [_range(sheet_id, 1, None, 0, columns)],
                "booleanRule": {
                    "condition": {"type": "CUSTOM_FORMULA", "values": [{"userEnteredValue": formula}]},
                    "format": {"backgroundColor": _rgb(bg)},
                },
            },
        }
    }


def _box(sheet_id, r1, r2, c1, c2) -> dict:
    line = {"style": "SOLID_MEDIUM", "color": _rgb(GOLD)}
    return {
        "updateBorders": {
            "range": _range(sheet_id, r1, r2, c1, c2),
            "top": line, "bottom": line, "left": line, "right": line,
            "innerHorizontal": {"style": "SOLID", "color": _rgb(GRAY_LINE)},
        }
    }


def _filter(sheet_id: int, columns: int) -> dict:
    return {"setBasicFilter": {"filter": {"range": _range(sheet_id, 0, None, 0, columns)}}}


def cycle_style_requests(sheet_id: int) -> list[dict]:
    """คำสั่งจัดรูปแบบชีตรอบบิล"""
    K, L, M, N = 10, 11, 12, 13
    Q, R, S, T = 16, 17, 18, 19
    reqs: list[dict] = [
        _freeze(sheet_id),
        _row_height(sheet_id, 0, 40),
        # หัวตาราง: ดำ ตัวขาว — คอลัมน์เงินแยกสี เขียว (เข้า) / ส้ม (จ่ายพนักงาน) / น้ำเงิน (ร้าน)
        _cell(sheet_id, 0, 1, 0, 16, _header_fmt(NOIR)),
        _cell(sheet_id, 0, 1, K, K + 1, _header_fmt(GREEN)),
        _cell(sheet_id, 0, 1, L, L + 1, _header_fmt(ORANGE)),
        _cell(sheet_id, 0, 1, M, M + 1, _header_fmt(BLUE)),
        # เนื้อตาราง
        _cell(sheet_id, 1, None, 0, 16, {"verticalAlignment": "MIDDLE"}),
        _cell(sheet_id, 1, None, 0, 1, {"horizontalAlignment": "CENTER", "textFormat": {"bold": True}}),
        _cell(sheet_id, 1, None, 1, 4, {"horizontalAlignment": "CENTER"}),
        _cell(sheet_id, 1, None, 6, 7, {"textFormat": {"bold": True}}),  # ชื่อพนักงาน
        _cell(sheet_id, 1, None, 8, 9, {"wrapStrategy": "WRAP"}),        # บริการ
        _cell(sheet_id, 1, None, K, K + 1, _money(GREEN_LIGHT)),
        _cell(sheet_id, 1, None, L, L + 1, _money(ORANGE_LIGHT)),
        _cell(sheet_id, 1, None, M, M + 1, _money(BLUE_LIGHT, bold=True)),
        _cell(sheet_id, 1, None, N, N + 2, {"horizontalAlignment": "CENTER"}),
        # กล่องสรุป (ล้างรูปแบบเดิมก่อน เผื่อเป็นชีตที่สร้างจากเวอร์ชันเก่าซึ่งกล่องสั้นกว่านี้)
        {"repeatCell": {
            "range": _range(sheet_id, 0, None, Q, T + 1), "cell": {}, "fields": "userEnteredFormat",
        }},
        {"mergeCells": {"range": _range(sheet_id, 0, 1, Q, T + 1), "mergeType": "MERGE_ALL"}},
        _cell(sheet_id, 0, 1, Q, T + 1, _header_fmt(GOLD, size=12)),
        _cell(sheet_id, 1, 7, Q, Q + 1, {"backgroundColor": _rgb(GOLD_LIGHT), "textFormat": {"bold": True}}),
        _cell(sheet_id, 1, 6, R, R + 1, {
            "numberFormat": {"type": "NUMBER", "pattern": MONEY},
            "textFormat": {"bold": True, "fontSize": 11},
            "horizontalAlignment": "RIGHT",
        }),
        _cell(sheet_id, 1, 2, R, R + 1, {"backgroundColor": _rgb(GREEN_LIGHT), "textFormat": {"bold": True, "fontSize": 11, "foregroundColor": _rgb(GREEN)}}),
        _cell(sheet_id, 2, 3, R, R + 1, {"backgroundColor": _rgb(ORANGE_LIGHT), "textFormat": {"bold": True, "fontSize": 11, "foregroundColor": _rgb(ORANGE)}}),
        _cell(sheet_id, 3, 4, R, R + 1, {"backgroundColor": _rgb(BLUE_LIGHT), "textFormat": {"bold": True, "fontSize": 11, "foregroundColor": _rgb(BLUE)}}),
        _cell(sheet_id, 4, 5, R, R + 1, {"backgroundColor": _rgb(PINK_LIGHT), "textFormat": {"bold": True, "fontSize": 11, "foregroundColor": _rgb(PINK)}}),
        _cell(sheet_id, 5, 6, R, R + 1, {"backgroundColor": _rgb(BLUE_LIGHT), "textFormat": {"bold": True, "fontSize": 13, "foregroundColor": _rgb(BLUE)}}),
        _cell(sheet_id, 6, 7, R, R + 1, {
            "numberFormat": {"type": "NUMBER", "pattern": "#,##0 \"รายการ\""},
            "textFormat": {"bold": True, "fontSize": 11},
            "horizontalAlignment": "RIGHT",
        }),
        _box(sheet_id, 0, 7, Q, T + 1),
        {"mergeCells": {"range": _range(sheet_id, 7, 8, Q, T + 1), "mergeType": "MERGE_ALL"}},
        _cell(sheet_id, 7, 8, Q, T + 1, _header_fmt(ORANGE, size=11)),
        _cell(sheet_id, 8, 9, Q, T + 1, _header_fmt(NOIR_SOFT)),
        _cell(sheet_id, 9, None, Q, Q + 1, {"horizontalAlignment": "CENTER"}),
        _cell(sheet_id, 9, None, R, R + 1, {"textFormat": {"bold": True}}),
        _cell(sheet_id, 9, None, S, S + 1, {**_money(ORANGE_LIGHT, bold=True)}),
        _cell(sheet_id, 9, None, T, T + 1, {"wrapStrategy": "CLIP"}),
        # ไฮไลต์ทั้งแถว: ต่อเวลา = เหลือง · โดเนท = ชมพู · ขาย VIP = ทองอ่อน
        _row_rule(sheet_id, '=$N2="ต่อเวลา"', YELLOW_LIGHT, 0, 16),
        _row_rule(sheet_id, '=$N2="โดเนท"', PINK_LIGHT, 1, 16),
        _row_rule(sheet_id, '=$N2="VIP"', GOLD_LIGHT, 2, 16),
        # ปุ่มตัวกรอง/เรียงลำดับบนหัวตาราง
        _filter(sheet_id, 16),
    ]
    widths = {0: 70, 1: 110, 2: 90, 3: 95, 4: 150, 6: 150, 8: 230, 9: 130, K: 120, L: 140, M: 120, N: 80, 14: 110, 15: 220, Q: 170, R: 170, S: 140, T: 280}
    reqs += [_width(sheet_id, col, px) for col, px in widths.items()]
    reqs += [_hide(sheet_id, col) for col in (5, 7)]  # ID ลูกค้า, ID พนักงาน
    return reqs


def attendance_style_requests(sheet_id: int) -> list[dict]:
    reqs: list[dict] = [
        _freeze(sheet_id),
        _row_height(sheet_id, 0, 36),
        _cell(sheet_id, 0, 1, 0, 8, _header_fmt(NOIR)),
        _cell(sheet_id, 0, 1, 6, 7, _header_fmt(GREEN)),
        _cell(sheet_id, 1, None, 0, 4, {"horizontalAlignment": "CENTER"}),
        _cell(sheet_id, 1, None, 4, 5, {"textFormat": {"bold": True}}),
        _cell(sheet_id, 1, None, 6, 7, {
            "numberFormat": {"type": "NUMBER", "pattern": '0.00 "ชม."'},
            "backgroundColor": _rgb(GREEN_LIGHT),
            "textFormat": {"bold": True},
            "horizontalAlignment": "CENTER",
        }),
        _filter(sheet_id, 8),
    ]
    widths = {0: 70, 1: 100, 2: 140, 3: 160, 4: 170, 6: 100, 7: 240}
    reqs += [_width(sheet_id, col, px) for col, px in widths.items()]
    reqs.append(_hide(sheet_id, 5))
    return reqs


def withdraw_style_requests(sheet_id: int) -> list[dict]:
    reqs: list[dict] = [
        _freeze(sheet_id),
        _row_height(sheet_id, 0, 36),
        _cell(sheet_id, 0, 1, 0, 10, _header_fmt(NOIR)),
        _cell(sheet_id, 0, 1, 4, 5, _header_fmt(PINK)),
        _cell(sheet_id, 1, None, 0, 3, {"horizontalAlignment": "CENTER"}),
        _cell(sheet_id, 1, None, 3, 4, {"wrapStrategy": "WRAP"}),
        _cell(sheet_id, 1, None, 4, 5, _money(PINK_LIGHT, bold=True)),
        _cell(sheet_id, 1, None, 8, 10, {"horizontalAlignment": "CENTER"}),
        _filter(sheet_id, 10),
    ]
    widths = {0: 70, 1: 100, 2: 70, 3: 240, 4: 120, 5: 150, 7: 240, 8: 130, 9: 110}
    reqs += [_width(sheet_id, col, px) for col, px in widths.items()]
    reqs.append(_hide(sheet_id, 6))
    return reqs


def payout_style_requests(sheet_id: int) -> list[dict]:
    reqs: list[dict] = [
        _freeze(sheet_id),
        _row_height(sheet_id, 0, 36),
        _cell(sheet_id, 0, 1, 0, 6, _header_fmt(NOIR)),
        _cell(sheet_id, 1, None, 0, 1, {"textFormat": {"bold": True}}),
        # เลขบัญชีเป็นข้อความเสมอ (กันเลข 0 นำหน้าหาย)
        _cell(sheet_id, 1, None, 3, 4, {
            "numberFormat": {"type": "TEXT"},
            "backgroundColor": _rgb(ORANGE_LIGHT),
            "textFormat": {"bold": True, "fontSize": 11},
        }),
    ]
    widths = {0: 160, 2: 150, 3: 190, 4: 200, 5: 140}
    reqs += [_width(sheet_id, col, px) for col, px in widths.items()]
    reqs.append(_hide(sheet_id, 1))
    return reqs


class SheetsClient:
    """ห่อ gspread ให้เรียกใช้แบบ async ได้ (gspread เป็น sync ล้วน)"""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._client = None
        self._spreadsheet = None
        self._lock = asyncio.Lock()
        self._styled: set[str] = set()  # ชีตที่จัดรูปแบบแล้วในการรันครั้งนี้

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("google_sheets.enabled", False))

    @property
    def ready(self) -> bool:
        return self._spreadsheet is not None

    # ------------------------------------------------------------- startup
    async def start(self) -> None:
        if not self.enabled:
            log.info("ปิดการใช้งาน Google Sheets (google_sheets.enabled = false)")
            return
        try:
            await asyncio.to_thread(self._connect)
            log.info("เชื่อมต่อ Google Sheets สำเร็จ")
        except Exception:  # noqa: BLE001 - ไม่ให้บอทล่มเพราะ Sheets
            log.exception("เชื่อมต่อ Google Sheets ไม่สำเร็จ — บอทจะทำงานต่อโดยไม่บันทึกชีต")

    def _connect(self) -> None:
        import gspread
        from google.oauth2.service_account import Credentials

        creds_file = Path(self.cfg.get("google_sheets.credentials_file", "credentials.json"))
        if not creds_file.exists():
            raise FileNotFoundError(f"ไม่พบไฟล์ credential: {creds_file}")

        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        creds = Credentials.from_service_account_file(str(creds_file), scopes=scopes)
        self._client = gspread.authorize(creds)
        # ไม่ให้คำขอที่ค้างทำให้บอทหยุดรอ (gspread ค่าเริ่มต้นรอได้ไม่มีกำหนด) — เกินเวลา = ล้มแล้วลองใหม่ภายหลัง
        if hasattr(self._client, "set_timeout"):
            self._client.set_timeout(30)
        self._spreadsheet = self._client.open_by_key(self.cfg.get("google_sheets.spreadsheet_id"))

    # ------------------------------------------------------------- helpers
    @staticmethod
    def cycle_name(day: dt.date) -> str:
        return f"Cycle_{day.isoformat()}"

    def _worksheet(self, title: str, *, rows: int, cols: int):
        """คืนชีต (สร้างใหม่ถ้ายังไม่มี) และบอกว่าเพิ่งสร้างหรือไม่"""
        import gspread

        assert self._spreadsheet is not None
        try:
            return self._spreadsheet.worksheet(title), False
        except gspread.WorksheetNotFound:
            return self._spreadsheet.add_worksheet(title=title, rows=rows, cols=cols), True

    def _clear_old_styles(self, sheet_id: int) -> list[dict]:
        """คำสั่งลบกฎไฮไลต์และแถบสีสลับเดิมของชีต (กันซ้ำ/ทับสีใหม่เวลาจัดรูปแบบใหม่)"""
        assert self._spreadsheet is not None
        meta = self._spreadsheet.fetch_sheet_metadata(
            {"fields": "sheets(properties.sheetId,conditionalFormats,bandedRanges.bandedRangeId)"}
        )
        sheet = next((s for s in meta.get("sheets", []) if s["properties"]["sheetId"] == sheet_id), {})
        count = len(sheet.get("conditionalFormats", []))
        reqs = [{"deleteConditionalFormatRule": {"sheetId": sheet_id, "index": 0}} for _ in range(count)]
        reqs += [{"deleteBanding": {"bandedRangeId": b["bandedRangeId"]}} for b in sheet.get("bandedRanges", [])]
        return reqs

    def _style(self, ws, kind: str) -> None:
        """เขียนหัวตาราง + จัดรูปแบบทั้งชีต (ข้อมูลเดิมไม่หาย)"""
        assert self._spreadsheet is not None
        if kind == "cycle":
            # กล่องสรุปอ้างถึง 2 แท็บนี้ ต้องมีอยู่ก่อนเขียนสูตร ไม่งั้นสูตรขึ้น #REF!
            self._withdraw_ws()
            self._payout_ws()
            # ยกเลิกการผสานเซลล์เดิมก่อนเขียน (กล่องเวอร์ชันเก่าผสานคนละแถวกัน)
            self._spreadsheet.batch_update({"requests": [{"unmergeCells": {"range": _range(ws.id, 0, 10, 16, 20)}}]})
            ws.update(values=[HEADERS], range_name="A1")
            ws.update(values=summary_block(ws.title), range_name="Q1", value_input_option="USER_ENTERED")
            requests = cycle_style_requests(ws.id)
        elif kind == "withdraw":
            ws.update(values=[WITHDRAW_HEADERS], range_name="A1")
            requests = withdraw_style_requests(ws.id)
        elif kind == "payout":
            ws.update(values=[PAYOUT_HEADERS], range_name="A1")
            requests = payout_style_requests(ws.id)
        else:
            ws.update(values=[ATTENDANCE_HEADERS], range_name="A1")
            requests = attendance_style_requests(ws.id)
        self._spreadsheet.batch_update({"requests": self._clear_old_styles(ws.id) + requests})
        self._styled.add(ws.title)

    def _ensure_styled(self, ws, kind: str) -> None:
        """จัดรูปแบบครั้งแรกที่ใช้ชีตในการรันนี้ (ชีตเก่าที่สร้างก่อนอัปเดตก็ได้รูปแบบใหม่ด้วย)"""
        if ws.title in self._styled:
            return
        try:
            self._style(ws, kind)
        except Exception:  # noqa: BLE001 - จัดรูปแบบไม่ได้ก็ไม่เป็นไร ข้อมูลสำคัญกว่า
            log.exception("จัดรูปแบบชีต %s ไม่สำเร็จ", ws.title)
            self._styled.add(ws.title)

    def _month_ws(self, title: str):
        ws, _ = self._worksheet(title, rows=1000, cols=26)
        self._ensure_styled(ws, "cycle")
        return ws

    def _attendance_ws(self):
        ws, _ = self._worksheet(ATTENDANCE_SHEET, rows=1000, cols=8)
        self._ensure_styled(ws, "attendance")
        return ws

    def _withdraw_ws(self):
        ws, _ = self._worksheet(WITHDRAW_SHEET, rows=500, cols=len(WITHDRAW_HEADERS))
        self._ensure_styled(ws, "withdraw")
        return ws

    def _payout_ws(self):
        ws, _ = self._worksheet(PAYOUT_SHEET, rows=200, cols=len(PAYOUT_HEADERS))
        self._ensure_styled(ws, "payout")
        return ws

    @staticmethod
    def _append_below(ws, row: list, last_col: str) -> None:
        """เขียนต่อจากแถวสุดท้ายของคอลัมน์ A — ไม่ใช้ append_row เพราะ Google จะนับกล่องสรุปด้านขวา
        เป็นส่วนของตารางแล้วแทรกแถวว่าง"""
        line = len(ws.col_values(1)) + 1
        if line > ws.row_count:
            ws.add_rows(500)
        ws.update(values=[row], range_name=f"A{line}:{last_col}{line}", value_input_option="USER_ENTERED")

    @staticmethod
    def _upsert(ws, row: list, last_col: str) -> None:
        """ถ้าเลขที่ (คอลัมน์ A) เคยลงแล้วให้แก้แถวเดิม ไม่เพิ่มแถวซ้ำ (เช่น แอดมินแก้เวลาเข้างาน)"""
        ids = ws.col_values(1)
        key = str(row[0])
        if key in ids[1:]:
            line = ids.index(key, 1) + 1
            ws.update(values=[row], range_name=f"A{line}:{last_col}{line}", value_input_option="USER_ENTERED")
        else:
            SheetsClient._append_below(ws, row, last_col)

    async def _run(self, what: str, fn, *args) -> bool:
        if not self.ready:
            return False
        async with self._lock:
            try:
                await asyncio.to_thread(fn, *args)
                return True
            except Exception:  # noqa: BLE001
                log.exception("%s ไม่สำเร็จ", what)
                return False

    # -------------------------------------------------------------- public
    async def append_job_row(self, sheet_title: str, row: list) -> bool:
        """ลงรายการในแท็บบัญชีรายเดือน (บิล / โดเนท / ขาย VIP) — ใช้ upsert กันลงซ้ำตามเลขที่"""
        return await self._run(
            "บันทึกรายการลง Google Sheets", lambda: self._upsert(self._month_ws(sheet_title), row, "P")
        )

    async def append_attendance_row(self, row: list) -> bool:
        return await self._run("บันทึกเวลาเข้างานลง Google Sheets", lambda: self._upsert(self._attendance_ws(), row, "H"))

    async def ensure_month_sheet(self, title: str) -> bool:
        return await self._run(f"สร้างแท็บบัญชี ({title})", lambda: self._month_ws(title))

    # ----------------------------------------------- เบิกเงิน / บัญชีพนักงาน
    async def append_withdraw_row(self, row: list) -> bool:
        """row ตาม WITHDRAW_HEADERS"""
        return await self._run("บันทึกการเบิกเงินลง Google Sheets", lambda: self._upsert(self._withdraw_ws(), row, "J"))

    async def delete_withdraw_row(self, key: str) -> int | None:
        """ลบรายการเบิกตามเลขที่ — คืนจำนวนแถวที่ลบ หรือ None ถ้าลบไม่สำเร็จ/ยังไม่ได้เชื่อม Sheets"""
        if not self.ready:
            return None
        async with self._lock:
            try:
                return await asyncio.to_thread(
                    lambda: self._delete_key(self._withdraw_ws(), key, len(WITHDRAW_HEADERS))
                )
            except Exception:  # noqa: BLE001
                log.exception("ลบรายการเบิก %s ใน Google Sheets ไม่สำเร็จ", key)
                return None

    async def upsert_payout_row(self, row: list[str]) -> bool:
        """เขียน/อัปเดตบัญชีรับเงินของพนักงาน 1 คน (row ตาม PAYOUT_HEADERS, คอลัมน์ B = ID)"""
        return await self._run("บันทึกบัญชีพนักงานลง Google Sheets", self._upsert_payout_sync, row)

    def _upsert_payout_sync(self, row: list[str]) -> None:
        ws = self._payout_ws()
        ids = ws.col_values(2)  # RAW: ID กับเลขบัญชีเก็บเป็นข้อความ ไม่ให้ Google ปัดเลขหรือตัด 0 นำหน้า
        line = ids.index(row[1]) + 1 if row[1] in ids else len(ids) + 1
        if line > ws.row_count:
            ws.add_rows(100)
        ws.update(values=[row], range_name=f"A{line}:F{line}", value_input_option="RAW")

    # ------------------------------------------------------ ลบแถวตามเลขที่
    async def delete_rows(self, key: str, prefer_title: str | None = None) -> int | None:
        """ลบแถวที่คอลัมน์ A = key ออกจากแท็บบัญชี (ใช้ตอนยกเลิกบิล)
        คืนจำนวนแถวที่ลบ (0 = ไม่พบ) หรือ None ถ้าลบไม่สำเร็จ/ยังไม่ได้เชื่อม Sheets"""
        if not self.ready:
            return None
        async with self._lock:
            try:
                return await asyncio.to_thread(self._delete_rows_sync, str(key), prefer_title)
            except Exception:  # noqa: BLE001
                log.exception("ลบแถว %s ใน Google Sheets ไม่สำเร็จ", key)
                return None

    def _delete_rows_sync(self, key: str, prefer_title: str | None) -> int:
        assert self._spreadsheet is not None
        sheets = [
            ws for ws in self._spreadsheet.worksheets()
            if ws.title.startswith(MONTH_PREFIX) or ws.title.startswith(LEGACY_PREFIX)
        ]
        sheets.sort(key=lambda ws: ws.title, reverse=True)       # ใหม่ก่อน
        sheets.sort(key=lambda ws: ws.title != prefer_title)     # แท็บที่ควรอยู่ขึ้นก่อนสุด
        for ws in sheets:
            removed = self._delete_key(ws, key, len(HEADERS))
            if removed:
                return removed
        return 0

    def _delete_key(self, ws, key: str, width: int) -> int:
        """ลบแถวที่คอลัมน์ A = key (เฉพาะ width คอลัมน์แรก แล้วเลื่อนขึ้น ไม่แตะกล่องสรุปด้านขวา)"""
        assert self._spreadsheet is not None
        lines = [i for i, value in enumerate(ws.col_values(1)) if i > 0 and str(value).strip() == key]
        if lines:
            self._spreadsheet.batch_update({"requests": [
                {"deleteRange": {
                    "range": _range(ws.id, i, i + 1, 0, width),
                    "shiftDimension": "ROWS",
                }}
                for i in sorted(lines, reverse=True)  # ลบจากล่างขึ้นบน เลขแถวจะได้ไม่เลื่อน
            ]})
        return len(lines)

    async def restyle(self, title: str) -> list[str]:
        """จัดรูปแบบแท็บบัญชีเดือนนี้ + Attendance + เบิกเงิน + บัญชีพนักงาน ใหม่ทั้งหมด — ข้อมูลเดิมไม่หาย"""
        if not self.ready:
            return []
        async with self._lock:
            return await asyncio.to_thread(self._restyle_sync, title)

    def _restyle_sync(self, title: str) -> list[str]:
        done = []
        for name, kind, rows, cols in (
            (WITHDRAW_SHEET, "withdraw", 500, len(WITHDRAW_HEADERS)),
            (PAYOUT_SHEET, "payout", 200, len(PAYOUT_HEADERS)),
            (title, "cycle", 1000, 26),
            (ATTENDANCE_SHEET, "attendance", 1000, 8),
        ):
            ws, _ = self._worksheet(name, rows=rows, cols=cols)
            self._style(ws, kind)
            done.append(name)
        return done

    async def spreadsheet_url(self) -> str | None:
        if not self.ready:
            return None
        return f"https://docs.google.com/spreadsheets/d/{self.cfg.get('google_sheets.spreadsheet_id')}"
