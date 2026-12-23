"""
Расчёт доходности облигаций с учётом погашений, налогов, сценариев ставки
и реинвестирования купонов.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pandas as pd

import app_config as config
from analysis import coupon_schedule as cs
from analysis.taxes import calculate_tax
from logger import get_logger

logger = get_logger(__name__)

DAYS_PER_YEAR = 365
MIN_COUPON_PCT = 1.0


def calculate_price_change(
    duration_days: float, rate_change_pct: float
) -> float:
    """
    Рассчитывает ожидаемое изменение цены облигации на основе дюрации.

    Формула: ΔЦены (%) ≈ -Дюрация (лет) × ΔСтавки (п.п.) × коэффициент

    Коэффициент учитывает выпуклость: связь цены и ставки нелинейна, при
    падении ставки цена растёт слабее, чем падает при росте. Для
    оптимистичного сценария (ставка ниже) берётся PRICE_RISE_COEF, для
    пессимистичного — PRICE_DROP_COEF.

    Пример: Дюрация = 3 года, ставка выросла на 2%
            → цена упадёт на ~6%
            Ставка упала на 2% → цена вырастет на ~4.2%, а не на 6%

    Args:
        duration_days: Дюрация в днях.
        rate_change_pct: Изменение ставки в процентных пунктах.

    Returns:
        Ожидаемое изменение цены в %.
    """
    if pd.isna(duration_days) or duration_days <= 0:
        return 0.0

    coef = (
        config.PRICE_RISE_COEF
        if rate_change_pct < 0
        else config.PRICE_DROP_COEF
    )
    duration_years = duration_days / DAYS_PER_YEAR
    return -duration_years * rate_change_pct * coef


def _finalize(
    net_profit_rub: float,
    purchase_price_rub: float,
    effective_days: int,
    status: str,
    extra: dict | None = None,
) -> dict:
    """Переводит прибыль в доходность за период и годовую.

    Оба сценария (погашение и продажа) заканчиваются одинаково: считаем
    доходность за период, пересчитываем её в годовую и собираем словарь.

    Args:
        net_profit_rub: Чистая прибыль за период в рублях.
        purchase_price_rub: Цена покупки в рублях.
        effective_days: Фактический период владения в днях.
        status: Подпись сценария для вывода.
        extra: Дополнительные поля результата.

    Returns:
        Словарь с результатами расчёта.
    """
    horizon_return_pct = (net_profit_rub / purchase_price_rub) * 100
    annualized_return = (
        (1 + horizon_return_pct / 100) ** (DAYS_PER_YEAR / effective_days) - 1
    ) * 100

    result = {
        'net_profit_rub': net_profit_rub,
        'horizon_return_pct': horizon_return_pct,
        'annualized_return': annualized_return,
        'status': status,
        'effective_days': effective_days,
    }
    if extra:
        result.update(extra)
    return result


def _coupon_income_rub(
    facevalue: float, coupon_pct: float, days: int
) -> float:
    """Сумма купонных выплат за период в рублях."""
    return facevalue * (coupon_pct / 100) * (days / DAYS_PER_YEAR)


def calculate_maturity_scenario(
    facevalue: float,
    purchase_price_rub: float,
    coupon_pct: float,
    actual_holding_days: int,
    is_ofz: bool,
    reinvest_coupons: bool = False,
    current_price_pct: float | None = None,
    coupon_period_days: float | None = None,
    buy_date=None,
    mat_date=None,
    secid: str | None = None,
    session=None,
    bond: dict | None = None,
) -> dict:
    """
    Расчёт доходности при погашении облигации внутри периода владения.

    При погашении эмитент возвращает номинал, изменение цены не применяется.

    Если ``reinvest_coupons=True``, промежуточные купоны реинвестируются в
    покупку дополнительных облигаций той же серии по цене
    ``current_price_pct``. Даты и суммы купонов берутся из точного графика
    MOEX ISS /bondization.json (если доступен), иначе — фолбэк от
    NEXTCOUPON + COUPONPERIOD.

    Args:
        facevalue: Номинал облигации.
        purchase_price_rub: Цена покупки в рублях.
        coupon_pct: Ставка купона в %.
        actual_holding_days: Фактический период владения в днях.
        is_ofz: Является ли бумага ОФЗ.
        reinvest_coupons: Реинвестировать купоны в дополнительные облигации.
        current_price_pct: Текущая цена в % от номинала (нужна для цены
            докупки при реинвестировании).
        coupon_period_days: Купонный период в днях (COUPONPERIOD).
        buy_date: Дата покупки.
        mat_date: Дата погашения.
        secid: Тикер облигации (для загрузки точного графика купонов).
        session: Сессия requests для запроса к Мосбирже.

    Returns:
        Словарь с результатами расчёта.
    """
    if not reinvest_coupons:
        total_coupons_rub = _coupon_income_rub(
            facevalue, coupon_pct, actual_holding_days
        )
        body_profit_rub = facevalue - purchase_price_rub

        total_tax = calculate_tax(is_ofz, total_coupons_rub, body_profit_rub)

        return _finalize(
            net_profit_rub=(total_coupons_rub - total_tax) + body_profit_rub,
            purchase_price_rub=purchase_price_rub,
            effective_days=actual_holding_days,
            status='Погашение',
        )

    # --- путь с реинвестированием -------------------------------------
    if current_price_pct is None or pd.isna(current_price_pct):
        current_price_pct = purchase_price_rub / facevalue * 100.0

    return _calculate_reinvestment(
        facevalue=facevalue,
        purchase_price_rub=purchase_price_rub,
        coupon_pct=coupon_pct,
        current_price_pct=current_price_pct,
        buy_date=buy_date,
        end_date=mat_date,
        bond=bond,
        is_ofz=is_ofz,
        duration_days=0.0,
        rate_change_pct=0.0,
        sale_mode=False,
        status_label='Погашение',
        secid=secid,
        session=session,
    )


def calculate_sale_scenario(
    facevalue: float,
    purchase_price_rub: float,
    current_price_pct: float,
    coupon_pct: float,
    holding_days: int,
    is_ofz: bool,
    duration_days: float,
    rate_change_pct: float,
    reinvest_coupons: bool = False,
    coupon_period_days: float | None = None,
    buy_date=None,
    mat_date=None,
    secid: str | None = None,
    session=None,
    bond: dict | None = None,
) -> dict:
    """
    Расчёт доходности при продаже облигации на бирже.

    Цена продажи рассчитывается с учётом изменения ставки (через дюрацию).

    Если ``reinvest_coupons=True``, промежуточные купоны реинвестируются в
    покупку дополнительных облигаций той же серии по цене ``current_price_pct``.
    Даты и суммы купонов берутся из точного графика MOEX ISS /bondization.json
    (если доступен), иначе — фолбэк от NEXTCOUPON + COUPONPERIOD.

    Args:
        facevalue: Номинал облигации.
        purchase_price_rub: Цена покупки в рублях.
        current_price_pct: Текущая цена в % от номинала.
        coupon_pct: Ставка купона в %.
        holding_days: Период владения в днях.
        is_ofz: Является ли бумага ОФЗ.
        duration_days: Дюрация в днях.
        rate_change_pct: Изменение ставки в п.п. (по сценарию).
        reinvest_coupons: Реинвестировать купоны в дополнительные облигации.
        coupon_period_days: Купонный период в днях (COUPONPERIOD).
        buy_date: Дата покупки.
        mat_date: Дата погашения (для восстановления дат купонов).
        secid: Тикер облигации (для загрузки точного графика купонов).
        session: Сессия requests для запроса к Мосбирже.

    Returns:
        Словарь с результатами расчёта.
    """
    if not reinvest_coupons:
        price_change_for_scenario = calculate_price_change(
            duration_days, rate_change_pct
        )

        sale_price_rub = (
            facevalue * (current_price_pct + price_change_for_scenario) / 100
        )
        body_profit_rub = sale_price_rub - purchase_price_rub

        total_coupons_rub = _coupon_income_rub(facevalue, coupon_pct, holding_days)

        total_tax = calculate_tax(is_ofz, total_coupons_rub, body_profit_rub)

        return _finalize(
            net_profit_rub=(total_coupons_rub - total_tax) + body_profit_rub,
            purchase_price_rub=purchase_price_rub,
            effective_days=holding_days,
            status='Продажа',
            extra={'price_change_pct': price_change_for_scenario},
        )

    # --- путь с реинвестированием -------------------------------------
    # Конец периода владения: дата покупки + срок владения.
    end_date = pd.Timestamp(buy_date) + pd.Timedelta(days=holding_days)

    return _calculate_reinvestment(
        facevalue=facevalue,
        purchase_price_rub=purchase_price_rub,
        coupon_pct=coupon_pct,
        current_price_pct=current_price_pct,
        buy_date=buy_date,
        end_date=end_date,
        bond=bond,
        is_ofz=is_ofz,
        duration_days=duration_days,
        rate_change_pct=rate_change_pct,
        sale_mode=True,
        status_label='Продажа',
        secid=secid,
        session=session,
    )


def floater_coupon_base(
    coupon_pct: float,
    coupon_estimate: float,
    floater_rate: float,
) -> float:
    """Базовая ставка купона флоатера — до сдвига на сценарий.

    Источники по убыванию надёжности:

    1. COUPONPERCENT — купон, посчитанный эмитентом на дату последнего
       расчёта. Это уже «ставка + премия», то есть ровно то, что нужно.
    2. COUPON_ESTIMATE — та же величина, восстановленная из суммы
       выплаты за купонный период. Актуально для бумаг, где биржа
       публикует сумму выплаты, но не публикует процент. Тоже учитывает
       премию эмитента.
    3. Ключевая ставка ЦБ — последний откат. Премии эмитента не знает,
       поэтому для флоатеров с премией систематически занижает купон.

    Args:
        coupon_pct: COUPONPERCENT из API (NaN, если не опубликован).
        coupon_estimate: Купон, восстановленный из COUPONVALUE.
        floater_rate: Текущая ставка ЦБ.

    Returns:
        Базовая годовая ставка купона в %.
    """
    for candidate in (coupon_pct, coupon_estimate):
        if pd.notna(candidate) and candidate >= MIN_COUPON_PCT:
            return float(candidate)
    return floater_rate


def process_coupon(
    coupon_pct: float,
    coupon_class: str,
    floater_rate: float,
    rate_change: float = 0.0,
    coupon_estimate: float = float('nan'),
) -> float | None:
    """
    Обрабатывает купон в зависимости от типа бумаги.

    Купон флоатера привязан к ставке, поэтому он двигается вместе со
    сценарием: если ставка к моменту продажи меняется на rate_change,
    купон меняется на те же п.п. Иначе в пессимистичном сценарии флоатер
    терял бы и на падении цены, и на купоне, хотя по сути его доходность
    защищена именно привязкой к ставке.

    Для остальных типов купон берётся из API без изменений.

    Args:
        coupon_pct: Купон из API (может быть NaN или 0).
        coupon_class: Класс купона ('floater', 'variable', 'fixed', 'unknown').
        floater_rate: Текущая ставка ЦБ для флоатеров.
        rate_change: Изменение ставки по сценарию, п.п.
        coupon_estimate: Купон, восстановленный из суммы купонной выплаты.

    Returns:
        Обработанный купон в % или None, если бумагу нужно пропустить.
    """
    if pd.isna(coupon_pct):
        coupon_pct = 0.0

    if coupon_class == 'floater':
        base = floater_coupon_base(
            coupon_pct, coupon_estimate, floater_rate
        )
        # Ставка не может уйти в ноль: у флоатеров есть спред к RUONIA,
        # но в сценарии -2 п.п. короткая RUONIA-премия упирается в пол.
        return max(MIN_COUPON_PCT, base + rate_change)

    # Фиксированный, переменный или неизвестный: берём купон из API.
    # Если биржа не отдала COUPONPERCENT (NaN/0), но COUPON_ESTIMATE
    # восстановлен из COUPONVALUE — используем его.
    if coupon_pct < MIN_COUPON_PCT:
        if pd.notna(coupon_estimate) and coupon_estimate >= MIN_COUPON_PCT:
            return coupon_estimate
        return None

    return coupon_pct


def _coupon_events_in_period(
    secid: str | None,
    bond: dict,
    buy_date,
    end_date,
    session=None,
) -> tuple[list, str]:
    """
    Купонные события внутри интервала (buy_date; end_date].

    Сначала пробуем точный график из MOEX ISS /bondization.json. Если
    недоступен — фолбэк от NEXTCOUPON + COUPONPERIOD (ближайшая фактическая
    дата выплаты, а не отсчёт назад от MATDATE, который systématically
    ошибается на нерегулярном последнем периоде).

    Args:
        secid: Тикер облигации.
        bond: Строка данных облигации (для фолбэка: NEXTCOUPON,
            COUPONPERIOD, COUPONVALUE, FACEVALUE).
        buy_date: Дата покупки.
        end_date: Конец периода владения.
        session: Сессия requests.

    Returns:
        Кортеж (список событий Coupon, источник: 'точно' | 'приближённо').
    """
    if secid:
        try:
            buy_d = _parse_date(buy_date)
            end_d = _parse_date(end_date)
            events = cs.coupons_between(secid, buy_d, end_d, session)
            if events:
                return events, cs.SOURCE_EXACT
        except Exception as e:
            logger.warning(
                "bondization недоступен для %s, использую фолбэк: %s", secid, e
            )

    # --- фолбэк: NEXTCOUPON + COUPONPERIOD -----------------------------
    next_coupon = _parse_date(bond.get('NEXTCOUPON'))
    period_days = bond.get('COUPONPERIOD')
    try:
        period_days = int(period_days) if period_days is not None else 0
    except (TypeError, ValueError):
        period_days = 0

    coupon_value = bond.get('COUPONVALUE')
    try:
        coupon_value = float(coupon_value) if coupon_value is not None else 0.0
    except (TypeError, ValueError):
        coupon_value = 0.0

    face = bond.get('FACEVALUE')
    try:
        face = float(face) if face is not None else 1000.0
    except (TypeError, ValueError):
        face = 1000.0

    events = cs.fallback(
        next_coupon, period_days, coupon_value, face, buy_date, end_date
    )
    return events, cs.SOURCE_APPROX


def _parse_date(value) -> date | None:
    """Парсит дату в формате ГГГГ-ММ-ДД (берёт первые 10 символов)."""
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _calculate_reinvestment(
    facevalue: float,
    purchase_price_rub: float,
    coupon_pct: float,
    current_price_pct: float,
    buy_date,
    end_date,
    bond: dict,
    is_ofz: bool,
    duration_days: float,
    rate_change_pct: float,
    sale_mode: bool,
    status_label: str,
    secid: str | None = None,
    session=None,
) -> dict:
    """
    Расчёт доходности с реинвестированием промежуточных купонов.

    Купоны, выплаченные в течение периода, реинвестируются в покупку
    дополнительных облигаций той же серии по цене ``current_price_pct``,
    что увеличивает номинал портфеля к концу периода.

    Модельénement-driven: доход между купонными датами не начисляется
    (купон выплачивается только в дату выплаты), в дату купона поступает
    полная сумма и реинвестируется.

    Налог считается на общую сумму начисленных купонов и на прибыль с тела
    (финальная стоимость портфеля за вычетом первоначальных вложений и
    сумм, вложенных в тело через реинвестирование).

    Args:
        facevalue: Номинал одной облигации.
        purchase_price_rub: Цена покупки исходной облигации.
        coupon_pct: Ставка купона в % (резерв, если точная сумма неизвестна).
        current_price_pct: Цена в % от номинала (цена докупки).
        buy_date: Дата покупки.
        end_date: Конец периода владения.
        bond: Строка данных облигации (для фолбэка: MATDATE, NEXTCOUPON,
            COUPONPERIOD, COUPONVALUE, FACEVALUE).
        is_ofz: Является ли бумага ОФЗ.
        duration_days: Дюрация в днях (для режима продажи).
        rate_change_pct: Изменение ставки в п.п. (для режима продажи).
        sale_mode: True — продажа, False — погашение.
        status_label: Подпись статуса для вывода.
        secid: Тикер облигации (для загрузки точного графика купонов).
        session: Сессия requests для запроса к Мосбирже.

    Returns:
        Словарь с результатами расчёта.
    """
    events, source = _coupon_events_in_period(
        secid, bond, buy_date, end_date, session
    )

    # Приводим к date: из API может прийти pd.Timestamp.
    buy_date = _parse_date(buy_date)
    end_date = _parse_date(end_date)

    # Купонные события внутри периода, отсортированные по дате.
    buy_d = _parse_date(buy_date)
    end_d = _parse_date(end_date)
    coupon_events = sorted(
        [e for e in events if buy_d < _parse_date(e.pay) <= end_d],
        key=lambda c: _parse_date(c.pay),
    )

    # Точки пересчёта: покупка + даты купонов + конец периода.
    points = [buy_d] + [_parse_date(e.pay) for e in coupon_events] + [end_d]

    nominal_held = float(facevalue)  # рублей номинала в портфеле
    total_coupons = 0.0
    reinvested_total = 0.0
    price_per_nominal = current_price_pct / 100.0

    for i in range(len(points) - 1):
        start_pt = points[i]
        end_pt = points[i + 1]
        days = (end_pt - start_pt).days
        if days <= 0:
            continue

        # Если конец отрезка — дата купона (не конец периода), начисляем купон.
        is_coupon_date = any(e.pay == end_pt for e in coupon_events)
        is_final_point = end_pt == end_date

        if is_coupon_date and not is_final_point:
            event = next(e for e in coupon_events if e.pay == end_pt)
            units = nominal_held / facevalue if facevalue else 0.0

            if event.known and event.currency == 'RUB':
                # Точная сумма из графика /bondization.
                coupon_rub = event.amount * units
            else:
                # Флоатер или не-RUB валюта: считаем по ставке за период.
                coupon_rub = nominal_held * (coupon_pct / 100.0) * (
                    days / DAYS_PER_YEAR
                )

            total_coupons += coupon_rub

            # Реинвестируем в дополнительные облигации той же серии.
            if price_per_nominal > 0:
                reinvested_total += coupon_rub
                additional_nominal = coupon_rub / price_per_nominal
                nominal_held += additional_nominal

    # Финальная стоимость всего портфеля (исходные + докупленные облигации).
    if sale_mode:
        price_change = calculate_price_change(duration_days, rate_change_pct)
        sale_price_pct = current_price_pct + price_change
        final_value = nominal_held * sale_price_pct / 100.0
    else:
        # Погашение: номинал возвращается 1 : 1.
        final_value = nominal_held

    # Прибыль с тела: рост стоимости портфеля за вычетом первоначальных
    # вложений и средств, вложенных в тело через реинвестирование.
    body_profit = final_value - purchase_price_rub - reinvested_total
    effective_days = (end_date - buy_date).days

    total_tax = calculate_tax(is_ofz, total_coupons, body_profit)
    net_profit = (total_coupons - total_tax) + body_profit

    extra = {'coupon_source': source}
    if sale_mode:
        extra['price_change_pct'] = calculate_price_change(
            duration_days, rate_change_pct
        )

    return _finalize(
        net_profit_rub=net_profit,
        purchase_price_rub=purchase_price_rub,
        effective_days=effective_days,
        status=status_label,
        extra=extra,
    )