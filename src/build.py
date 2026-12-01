#!/usr/bin/env python3
"""Сборка дашборда: data/banks.json + шаблон -> docs/index.html.

HTML никогда не правится руками: всё, что видно на странице, приезжает
из data/banks.json через шаблон.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from jinja2 import Environment, FileSystemLoader, select_autoescape

sys.path.insert(0, str(Path(__file__).parent))
from schema import Bank, Dataset, Promo  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "banks.json"
TEMPLATE_DIR = ROOT / "templates"
OUT_FILE = ROOT / "docs" / "index.html"

# Московское время для отображения времени генерации независимо от TZ раннера.
MSK = timezone(timedelta(hours=3))

_RU_NUMBERS: Dict[str, int] = {
    "один": 1, "одного": 1,
    "два": 2, "двух": 2,
    "три": 3, "трёх": 3, "трех": 3,
    "четыре": 4, "четырёх": 4, "четырех": 4,
    "пять": 5, "пяти": 5,
    "шесть": 6, "шести": 6,
    "семь": 7, "семи": 7,
    "восемь": 8, "восьми": 8,
    "девять": 9, "девяти": 9,
    "десять": 10, "десяти": 10,
}

# --- форматирование -------------------------------------------------------

def pct(value: Optional[float]) -> str:
    """0.3 -> '0,3%', 0.0 -> '0%', None -> '—'."""
    if value is None:
        return "—"
    if value == int(value):
        return f"{int(value)}%"
    return f"{value}".replace(".", ",") + "%"


def ru_date(d: Optional[date]) -> str:
    return f"{d.day:02d}.{d.month:02d}.{d.year}" if d else "—"


def plural(n: int, one: str, few: str, many: str) -> str:
    if 11 <= n % 100 <= 14:
        return many
    last = n % 10
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many


# --- извлечение признаков из текста банка ---------------------------------

def _parse_num_token(token: str) -> Optional[int]:
    low = token.strip().lower()
    if low.isdigit():
        return int(low)
    return _RU_NUMBERS.get(low)


def _parse_rub(num_str: str, unit: Optional[str]) -> int:
    val = int(re.sub(r"\s+", "", num_str))
    u = (unit or "").lower()
    if "млн" in u:
        return val * 1_000_000
    if "тыс" in u:
        return val * 1_000
    return val


def _extract_limit_rub(text: str) -> Optional[int]:
    m = re.search(
        r"(?:до|менее|меньше)\s+(\d[\d\s]{0,9})\s*(тыс\.?|млн\.?|₽|руб)",
        text,
        re.IGNORECASE,
    )
    if not m:
        return None
    amount = _parse_rub(m.group(1), m.group(2))
    return amount if amount >= 10_000 else None


def get_terminal_details(b: Bank) -> dict:
    """Разбирает условия аренды терминала из extras, notes и акций банка."""
    promo_titles = [p.title for p in b.active_promos]
    rental_lines = [
        line for line in (b.extras + b.notes + promo_titles)
        if any(k in line.lower() for k in ("терминал", "касс", "аренд", "оборудован", "сервисн"))
    ]
    text = " ".join(rental_lines).lower()

    # Ищем фиксированную плату при недостижении оборота (например, БСПБ: < 300 тыс ₽ -> 1 тыс ₽).
    fee = 0
    free_above: Optional[int] = None
    for note in b.notes:
        low = note.lower()
        if "менее" in low or "меньше" in low or "до " in low:
            lim = _extract_limit_rub(note)
            m_fee = re.search(
                r"(?:комиссия|плата|стоимость)[^\d]{0,20}(\d[\d\s]{0,6})\s*(тыс\.?|₽|руб)",
                low,
            )
            if lim and m_fee and "оборот" in low:
                free_above = lim
                fee = _parse_rub(m_fee.group(1), m_fee.group(2))
                break

    if free_above and fee:
        lim_lbl = f"{free_above // 1000} тыс." if free_above % 1000 == 0 else str(free_above)
        fee_lbl = f"{fee:,}".replace(",", " ")
        return {
            "label": f"0 ₽ (от {lim_lbl} ₽/мес) / {fee_lbl} ₽",
            "is_free": True,
            "fee": fee,
            "free_above": free_above,
            "note": f"0 ₽ при обороте от {lim_lbl} ₽/мес, иначе {fee_lbl} ₽/мес",
        }

    if "первые 3 месяца не взимается" in text or "первые 3 месяца" in text and "0 ₽" in text:
        return {
            "label": "0 ₽ первые 3 мес.",
            "is_free": True,
            "fee": 0,
            "free_above": None,
            "note": "Сервисная плата 0 ₽ первые 3 месяца",
        }

    if "при достижении определенного" in text or "от 0 ₽" in text:
        return {
            "label": "от 0 ₽ (по обороту)",
            "is_free": True,
            "fee": 0,
            "free_above": None,
            "note": "0 ₽ при выполнении оборота (иначе до 1 000 ₽/мес)",
        }

    has_free_rental = any(
        any(w in line.lower() for w in ("аренд", "предоставлен", "сервисн"))
        and any(f in line.lower() for f in ("0 ₽", "бесплатн", "отсутств", "не взимается"))
        for line in rental_lines
    )
    if has_free_rental:
        return {
            "label": "0 ₽ (бесплатно)",
            "is_free": True,
            "fee": 0,
            "free_above": None,
            "note": "Бесплатная аренда",
        }

    if "бесплатная доставка" in text:
        return {
            "label": "По тарифу (доставка 0 ₽)",
            "is_free": False,
            "fee": 0,
            "free_above": None,
            "note": "Бесплатная доставка и настройка",
        }

    return {
        "label": "По условиям договора",
        "is_free": False,
        "fee": 0,
        "free_above": None,
        "note": "",
    }


def get_terminal_info(b: Bank) -> str:
    return get_terminal_details(b)["label"]


def get_settlement_details(b: Bank) -> Tuple[str, bool]:
    """Возвращает (подпись скорости зачисления, признак быстрого зачисления)."""
    text = " ".join(b.extras + ([b.base_rate_note] if b.base_rate_note else [])).lower()

    if "мгновенн" in text:
        return ("Мгновенно", True)

    m = re.search(
        r"до\s+(\d+|одного|двух|тр[её]х|четыр[её]х|пяти|шести)\s+раз",
        text,
    )
    if m:
        n = _parse_num_token(m.group(1))
        if n:
            return (f"До {n} раз в день", True)

    if any(k in text for k in ("день в день", "в течение дня", "в день операции")):
        return ("День в день", True)

    if "следующий" in text:
        return ("На следующий день", False)

    return ("По договору", False)


def get_settlement_speed(b: Bank) -> str:
    return get_settlement_details(b)[0]


def pick_headline(b: Bank) -> Optional[Promo]:
    """Выбирает главную акцию: сперва не-QR акцию с числовой ставкой."""
    active = b.active_promos
    if not active:
        return None
    rated = [p for p in active if p.rate is not None and not p.is_qr_payment]
    if rated:
        return min(rated, key=lambda p: p.rate)
    return active[0]


def _parse_existing_rate(b: Bank) -> Optional[float]:
    for note in b.notes:
        m = re.search(
            r"действующих\s+клиентов[^.\n]{0,40}?(\d+(?:[.,]\d+)?)\s*%",
            note,
            re.IGNORECASE,
        )
        if m:
            return float(m.group(1).replace(",", "."))
    return b.base_rate_from


def calc_profile(b: Bank, today: date) -> dict:
    """Параметры расчёта для клиентского калькулятора напрямую из данных банка."""
    term = get_terminal_details(b)
    best = b.best_rate
    existing_rate = _parse_existing_rate(b)
    if existing_rate is None:
        existing_rate = best

    headline = pick_headline(b)
    new_rate = best
    promo_limit: Optional[int] = None
    overflow_rate: Optional[float] = None
    new_note = ""
    existing_note = ""

    if headline:
        promo_text = " ".join(
            [headline.rate_note or ""] + (headline.conditions or [])
        )
        lim = _extract_limit_rub(promo_text)
        if lim and existing_rate is not None and new_rate is not None and existing_rate > new_rate:
            promo_limit = lim
            overflow_rate = existing_rate

        if headline.rate_note:
            new_note = headline.rate_note
        elif headline.title:
            new_note = headline.title

        if headline.valid_until:
            new_note += f" (до {ru_date(headline.valid_until)})"
    elif b.base_rate_note:
        new_note = b.base_rate_note

    if existing_rate is not None:
        if existing_rate != new_rate:
            existing_note = f"Базовая ставка для действующих клиентов от {pct(existing_rate)}"
        elif b.base_rate_note:
            existing_note = b.base_rate_note

    return {
        "is_individual": best is None and b.base_rate_from is None,
        "new_rate": new_rate,
        "existing_rate": existing_rate,
        "promo_limit": promo_limit,
        "overflow_rate": overflow_rate,
        "terminal_fee": term["fee"],
        "terminal_free_above": term["free_above"],
        "terminal_note": term["note"],
        "new_note": new_note,
        "existing_note": existing_note,
    }


# --- подготовка строк для шаблона ------------------------------------------

def annotate(banks: List[Bank], today: date) -> List[dict]:
    """Плоские записи для шаблона + флаги подсветки лучших значений."""
    rates = [b.best_rate for b in banks if b.best_rate is not None]
    best_rate = min(rates) if rates else None

    rows = []
    for b in banks:
        active = b.active_promos
        headline = pick_headline(b)
        deadlines = [p.valid_until for p in active if p.valid_until]
        nearest = min(deadlines) if deadlines else None
        term = get_terminal_details(b)
        payout_label, is_fast = get_settlement_details(b)

        rows.append({
            "bank": b,
            "headline": headline,
            "active": active,
            "ended": b.ended_promos,
            "deadline": nearest,
            "days_left": (nearest - today).days if nearest else None,
            "is_best_rate": b.best_rate is not None and b.best_rate == best_rate,
            "terminal_info": term["label"],
            "has_free_terminal": term["is_free"],
            "settlement_speed": payout_label,
            "is_fast_payout": is_fast,
            "has_promos": len(active) > 0,
        })
    return rows


def build_client_payload(banks: List[Bank], rows: List[dict], today: date) -> List[dict]:
    """Обогащённый JSON для калькулятора, поиска и экспорта на клиенте."""
    payload = []
    for r in rows:
        b: Bank = r["bank"]
        item = b.model_dump(mode="json")
        item["best_rate"] = b.best_rate
        item["terminal_info"] = r["terminal_info"]
        item["settlement_speed"] = r["settlement_speed"]
        item["headline_title"] = r["headline"].title if r["headline"] else None
        item["headline_deadline"] = r["deadline"].isoformat() if r["deadline"] else None
        item["active_promos_count"] = len(r["active"])
        item["calc"] = calc_profile(b, today)
        payload.append(item)
    return payload


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", type=Path, default=DATA_FILE)
    ap.add_argument("--out", type=Path, default=OUT_FILE)
    args = ap.parse_args()

    dataset = Dataset(**json.loads(args.data.read_text(encoding="utf-8")))
    now_msk = datetime.now(MSK)
    today = now_msk.date()
    rows = annotate(dataset.banks, today)

    active_promos_count = sum(len(r["active"]) for r in rows)
    rates = [b.best_rate for b in dataset.banks if b.best_rate is not None]
    min_rate = min(rates) if rates else None
    free_terminals_count = sum(1 for r in rows if r["has_free_terminal"])

    stats = {
        "min_rate": min_rate,
        "promos_count": active_promos_count,
        "free_terminals_count": free_terminals_count,
        "total_banks": len(dataset.banks),
    }

    env = Environment(
        loader=FileSystemLoader(TEMPLATE_DIR),
        autoescape=select_autoescape(["html"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["pct"] = pct
    env.filters["ru_date"] = ru_date
    # «6 банка» в шапке резало глаз — склоняем по числу.
    env.globals["plural"] = plural

    banks_payload = build_client_payload(dataset.banks, rows, today)

    html = env.get_template("index.html.j2").render(
        rows=rows,
        stats=stats,
        banks_json=json.dumps(banks_payload, ensure_ascii=False),
        generated_at=dataset.generated_at,
        published_at=now_msk,
        today=today,
        stale=[b for b in dataset.banks if b.status == "stale"],
    )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(html, encoding="utf-8")
    try:
        shown = args.out.resolve().relative_to(ROOT)
    except ValueError:  # --out указали вне каталога проекта
        shown = args.out
    print(f"✓ {shown} — {len(html) // 1024} КБ, {len(dataset.banks)} банков")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
