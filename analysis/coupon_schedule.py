"""
Точный график купонов из MOEX ISS /bondization с кэшем и фолбэком.

Эндпоинт /securities/{SECID}/bondization.json возвращает три блока:
  * coupons   — график купонных выплат (даты, суммы, проценты, валюта)
  * amortizations — график амортизации номинала
  * offers    — график оферт (put/call)

В MOEX ISS нет отдельного эндпоинта истории купонов, поэтому раньше
даты восстанавливались aproximation-отсчётом от MATDATE. Теперь —
официальные данные эмитента/биржи.

Все сетевые запросы идут через services.http.request_with_logging,
результаты кэшируются на BONDIZATION_CACHE_TTL_DAYS дней.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

import app_config as config
from error_handler import log_network_error, log_parse_error
from logger import get_logger
from services.http import request_with_logging

logger = get_logger(__name__)

ISS = "https://iss.moex.com/iss"
PAGE = 100

# Источник данных для колонки «Источник купонов» в результате.
SOURCE_EXACT = 'точно'      # график из /bondization
SOURCE_APPROX = 'приближённо'  # фолбэк от NEXTCOUPON / COUPONPERIOD


@dataclass(frozen=True)
class Coupon:
    """Одна купонная выплата из графика /bondization."""

    start: date | None      # начало купонного периода (startdate)
    pay: date               # дата выплаты (coupondate)
    face: float             # номинал в этом периоде (facevalue / initialfacevalue)
    amount: float | None    # сумма на 1 бумагу в валюте номинала; None = флоатер, ещё не объявлен
    percent: float | None   # купон в % от номинала (valueprc)
    currency: str           # валюта номинала (faceunit)

    @property
    def known(self) -> bool:
        """True — сумма объявлена, False — флоатер, ставка ещё не fixéрована."""
        return self.amount is not None


def _parse_date(value: Any) -> date | None:
    """Парсит дату в формате ГГГГ-ММ-ДД (берёт первые 10 символов)."""
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _parse_float(value: Any) -> float | None:
    """Парсит число, возвращает None для пустых/некорректных значений."""
    try:
        if value is None or value == '':
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _cache_path(secid: str) -> Path:
    """Путь к файлу кэша для данного тикера."""
    base = config.BASE_DIR
    cache_dir = Path(base) / config.BONDIZATION_CACHE_DIR
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{secid.upper()}.json"


def _is_cache_fresh(path: Path) -> bool:
    """True, если файл кэша существует и не старше TTL."""
    if not path.exists():
        return False
    ttl_seconds = config.BONDIZATION_CACHE_TTL_DAYS * 86400
    return (time.time() - path.stat().st_mtime) < ttl_seconds


def _fetch_block(session: requests.Session, secid: str, block: str) -> list[dict]:
    """
    Загружает один блок (coupons / amortizations / offers) с пагинацией.

    MOEX ISS отдаёт данные страницами по PAGE строк; курсор пагинации
    находится в секции f"{block}.cursor" ответа.
    """
    url = f"{ISS}/securities/{secid}/bondization.json"
    rows: list[dict] = []
    start = 0

    while True:
        try:
            response = request_with_logging(
                'GET',
                url,
                context=f"bondization {block} для {secid} (start={start})",
                params={
                    'iss.meta': 'off',
                    'iss.only': block,
                    'limit': PAGE,
                    'start': start,
                },
                timeout=20,
            )
        except Exception as e:
            # request_with_logging должен ловить сетевые ошибки сам,
            # но на всякий случай страхуемся, чтобы не ронять весь прогон.
            log_network_error(
                e,
                url=url,
                context=f"bondization {block} для {secid} (start={start})",
            )
            break

        if response is None:
            # Сетевая ошибка уже залогирована внутри request_with_logging.
            break

        try:
            js = response.json()
        except ValueError as e:
            log_parse_error(
                e,
                data_source=url,
                data_preview=response.text[:500],
                context=f"Парсинг JSON блока {block} для {secid}",
            )
            break

        blk = js.get(block) or {}
        cols = blk.get('columns', [])
        data = blk.get('data', [])
        rows += [dict(zip(cols, row)) for row in data]

        cursor = js.get(f'{block}.cursor')
        if cursor and cursor.get('data'):
            cursor_cols = cursor.get('columns', [])
            cursor_row = dict(zip(cursor_cols, cursor['data'][0]))
            total = cursor_row.get('TOTAL', 0)
            index = cursor_row.get('INDEX', 0)
            pagesize = cursor_row.get('PAGESIZE', PAGE)
            nxt = index + pagesize
            if not data or nxt >= total:
                break
            start = nxt
        elif len(data) < PAGE:
            break
        else:
            start += len(data)

    return rows


def load_raw(
    secid: str, session: requests.Session | None = None
) -> dict[str, list[dict]]:
    """
    Загружает все блоки /bondization для тикера (с кэшем).

    Args:
        secid: Тикер или ISIN облигации.
        session: Сессия requests (переиспользуется, если передана).

    Returns:
        Словарь {'coupons': [...], 'amortizations': [...], 'offers': [...]}
        или пустые списки при ошибке загрузки.
    """
    path = _cache_path(secid)

    if _is_cache_fresh(path):
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, OSError) as e:
            logger.debug(f"Кэш bondization для {secid} битый, перезагружаю: {e}")

    s = session or requests.Session()
    data: dict[str, list[dict]] = {}
    for block in ('coupons', 'amortizations', 'offers'):
        try:
            data[block] = _fetch_block(s, secid, block)
        except Exception as e:
            log_network_error(
                e,
                url=f"{ISS}/securities/{secid}/bondization.json",
                context=f"Загрузка блока {block} для {secid}",
            )
            data[block] = []

    try:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    except OSError as e:
        logger.debug(f"Не удалось записать кэш bondization для {secid}: {e}")

    return data


def coupons(
    secid: str, session: requests.Session | None = None
) -> list[Coupon]:
    """
    Возвращает список всех купонных выплат по тикеру, отсортированный по дате.

    Для флоатеров будущие периоды имеют amount=None (ставка ещё не объявлена).

    Args:
        secid: Тикер или ISIN облигации.
        session: Сессия requests.

    Returns:
        Список Coupon, отсортированный по дате выплаты.
    """
    out: list[Coupon] = []
    raw = load_raw(secid, session).get('coupons', [])

    for row in raw:
        pay = _parse_date(row.get('coupondate'))
        if pay is None:
            continue

        currency = str(row.get('faceunit') or 'RUB').upper()
        face = _parse_float(row.get('facevalue')) or _parse_float(
            row.get('initialfacevalue')
        ) or 0.0

        percent = _parse_float(row.get('valueprc'))
        amount = _parse_float(row.get('value'))

        # Для валютных / замещающих бумаг сумма может быть в value_rub.
        if amount is None:
            amount = _parse_float(row.get('value_rub'))

        # Если сумма не объявлена, но процент и номинал есть — вычисляем.
        if amount is None and percent is not None and face:
            amount = round(face * percent / 100, 2)

        out.append(
            Coupon(
                start=_parse_date(row.get('startdate')),
                pay=pay,
                face=face,
                amount=amount,
                percent=percent,
                currency=currency,
            )
        )

    return sorted(out, key=lambda c: c.pay)


def coupons_between(
    secid: str, d_from: date, d_to: date, session=None
) -> list[Coupon]:
    """
    Купоны с датой выплаты в интервале (d_from; d_to].

    Args:
        secid: Тикер или ISIN облигации.
        d_from: Левая граница (не включается).
        d_to: Правая граница (включается).
        session: Сессия requests.

    Returns:
        Список Coupon в интервале.
    """
    return [
        c for c in coupons(secid, session) if d_from < c.pay <= d_to
    ]


def amortizations(
    secid: str, session: requests.Session | None = None
) -> list[tuple[date, float]]:
    """
    График амортизации номинала (дата, сумма погашения части номинала).

    У многих корпоративных облигаций nominal гасится частью в год — эти
    денежные потоки тоже участвуют в доходности и, при реинвестировании,
    должны учитываться наравне с купонами.

    Args:
        secid: Тикер или ISIN облигации.
        session: Сессия requests.

    Returns:
        Список (дата, сумма), отсортированный по дате.
    """
    result: list[tuple[date, float]] = []
    for row in load_raw(secid, session).get('amortizations', []):
        d = _parse_date(row.get('amortdate'))
        v = _parse_float(row.get('value'))
        if d and v is not None:
            result.append((d, v))
    return sorted(result, key=lambda x: x[0])


def fallback(
    next_coupon: date | None,
    period_days: int,
    coupon_value: float,
    face: float,
    d_from: date,
    d_to: date,
) -> list[Coupon]:
    """
    Фолбэк, когда /bondization недоступен.

    Якорь — NEXTCOUPON (ближайшая фактическая дата выплаты), а не MATDATE,
    потому что последний купонный период часто нерегулярный («огрызок»
    при размещении), и отсчёт назад от MATDATE уводит всю сетку.

    Args:
        next_coupon: Дата ближайшего купона (NEXTCOUPON из marketdata).
        period_days: Купонный период в днях (COUPONPERIOD).
        coupon_value: Сумма купона за период (COUPONVALUE).
        face: Номинал облигации.
        d_from: Левая граница периода владения.
        d_to: Правая граница периода владения.

    Returns:
        Список Coupon (приближённых дат).
    """
    if not next_coupon or not period_days:
        return []

    # Приводим к date: из API может прийти pd.Timestamp / datetime.
    next_coupon = _parse_date(next_coupon)
    d_from = _parse_date(d_from)
    d_to = _parse_date(d_to)
    if next_coupon is None or d_from is None or d_to is None:
        return []

    step = timedelta(days=period_days)
    pay = next_coupon

    # Выносим pay так, чтобы он попал в (d_from; d_to].
    while pay <= d_from:
        pay += step
    while pay - step > d_from:
        pay -= step

    out: list[Coupon] = []
    while pay <= d_to:
        out.append(
            Coupon(
                start=pay - step,
                pay=pay,
                face=face,
                amount=coupon_value if coupon_value else None,
                percent=None,
                currency='RUB',
            )
        )
        pay += step
    return out
