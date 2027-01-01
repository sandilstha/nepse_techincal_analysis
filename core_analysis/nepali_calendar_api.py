"""Calendar API (/api/v1/calendar/): Nepali and English dates from nepali_calendar_days.

    GET /api/v1/calendar/                                what the calendar covers, and these addresses
    GET /api/v1/calendar/today/                          today in Nepal
    GET /api/v1/calendar/convert/?ad=2026-12-30          English to Nepali
    GET /api/v1/calendar/convert/?bs=2083-09-15          Nepali to English
    GET /api/v1/calendar/month/?bs=2083-09               one Nepali month, day by day   (or ?ad=2026-12)
    GET /api/v1/calendar/quarter/?bs=2083&q=2            fiscal year 2083/84, quarter 2 (or ?ad=2026&q=4)
    GET /api/v1/calendar/year/?bs=2083                   months and quarters of a year  (or ?ad=2026)
    GET /api/v1/calendar/days/?date_from=&date_to=       a list of days  (?holiday=1, ?search=dashain)

A wrong date is answered with status 400 and a sentence saying what is wrong.
"""
from __future__ import annotations

import re
from datetime import date

from django.db.models import Max, Min
from rest_framework import serializers, viewsets
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.filters import SearchFilter
from rest_framework.response import Response
from rest_framework.reverse import reverse
from rest_framework.views import APIView

from core_analysis.api_views import StandardPagination, _DateRangeFilterMixin
from core_analysis.models import NepaliCalendarDay as Day
from core_analysis.models import NepaliCalendarPeriod as Period
from core_analysis.services import nepali_calendar as nc
from core_analysis.services.doed_hydro import BS_MONTHS
from core_analysis.services.market_calendar import nepal_today


class DaySerializer(serializers.BaseSerializer):
    def to_representation(self, d):
        return {
            "ad": d.ad_date.isoformat(),
            "bs": f"{d.bs_year}-{d.bs_month:02d}-{d.bs_day:02d}",
            "ad_text": f"{d.ad_date.day} {d.ad_date:%B %Y}",
            "bs_text": f"{d.bs_day} {BS_MONTHS[d.bs_month]} {d.bs_year}",
            "bs_text_np": f"{nc.nepali_digits(d.bs_day)} {nc.BS_MONTHS_NP[d.bs_month]} {nc.nepali_digits(d.bs_year)}",
            "weekday": nc.WEEKDAYS[d.weekday],
            "weekday_np": nc.WEEKDAYS_NP[d.weekday],
            "ad_quarter": f"{d.ad_year} Q{d.ad_quarter}",
            "bs_quarter": f"{nc.fiscal_year(d.bs_fiscal_year)} Q{d.bs_quarter}",
            "tithi": d.tithi,
            "event": d.event or d.details,
            "details": d.details,
            "holiday": d.is_holiday,
            "marriage_date": d.is_marriage_date,
            "bratabandha_date": d.is_bratabandha_date,
        }


def _bs(d):
    return f"{d.bs_year}-{d.bs_month:02d}-{d.bs_day:02d}"


def _periods(periods):
    """Months or quarters as JSON, with the first and last day in both calendars."""
    periods = list(periods)
    days = Day.objects.in_bulk({d for p in periods for d in (p.starts, p.ends)})
    return [{"label": p.label, "year": p.year, "number": p.number, "days": p.days,
             "ad_from": p.starts.isoformat(), "ad_to": p.ends.isoformat(),
             "bs_from": _bs(days[p.starts]), "bs_to": _bs(days[p.ends])} for p in periods]


def _which(request, example):
    """("bs" or "ad", value): exactly one of the two must be given."""
    given = [(k, request.query_params[k].strip()) for k in ("bs", "ad") if request.query_params.get(k, "").strip()]
    if len(given) != 1:
        raise ValidationError({"detail": f"Give either bs or ad, for example {example}"})
    return given[0]


def _numbers(kind, value, pattern, wanted):
    m = re.fullmatch(pattern, value)
    if not m:
        raise ValidationError({kind: f"Expected {wanted}, not '{value[:40]}'."})
    return [int(x) for x in m.groups()]


def _found(obj, what):
    """404 with the covered range, so the caller knows whether to look elsewhere."""
    if obj is None:
        c = Day.objects.aggregate(a=Min("bs_year"), b=Max("bs_year"), c=Min("ad_date"), d=Max("ad_date"))
        raise NotFound(f"{what} is not in the calendar. It covers BS {c['a']} to {c['b']} ({c['c']} to {c['d']})."
                       if c["a"] else "The calendar is empty: run manage.py import_nepali_calendar.")
    return obj


class CalendarView(APIView):
    """Same answer for everyone and it hardly ever changes, so browsers may keep it for an hour."""
    max_age = 3600

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if response.status_code == 200:
            response["Cache-Control"] = f"public, max-age={self.max_age}"
        return response


class IndexView(CalendarView):
    def get(self, request):
        c = Day.objects.aggregate(a=Min("ad_date"), b=Max("ad_date"))
        first, last = (_found(Day.objects.filter(ad_date=c[k]).first(), "This") for k in "ab")
        tithi = Day.objects.exclude(tithi="").aggregate(a=Min("bs_year"), b=Max("bs_year"))
        at = lambda name, query="": reverse(f"nepali-calendar-{name}", request=request) + query
        return Response({
            "covers": {"bs_from": _bs(first), "bs_to": _bs(last), "ad_from": first.ad_date, "ad_to": last.ad_date},
            "tithi_and_events": {"bs_years_from": tithi["a"], "bs_years_to": tithi["b"]},
            "source": nc.SOURCE,
            "addresses": {
                "today": at("today"), "english_to_nepali": at("convert", "?ad=2026-12-30"),
                "nepali_to_english": at("convert", "?bs=2083-09-15"), "nepali_month": at("month", "?bs=2083-09"),
                "english_month": at("month", "?ad=2026-12"), "nepali_quarter": at("quarter", "?bs=2083&q=2"),
                "english_quarter": at("quarter", "?ad=2026&q=4"), "nepali_year": at("year", "?bs=2083"),
                "english_year": at("year", "?ad=2026"), "holidays": at("day-list", "?date_from=2026-04-14&holiday=1"),
            }})


class TodayView(CalendarView):
    max_age = 60                                           # must turn over at midnight in Nepal

    def get(self, request):
        today = nepal_today()
        return Response(DaySerializer(_found(Day.objects.filter(pk=today).first(), str(today))).data)


class ConvertView(CalendarView):
    def get(self, request):
        kind, value = _which(request, "?ad=2026-12-30 or ?bs=2083-09-15")
        y, m, d = _numbers(kind, value, r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", "a date as YYYY-MM-DD")
        if kind == "ad":
            try:
                found = Day.objects.filter(pk=date(y, m, d)).first()
            except ValueError:
                raise ValidationError({"ad": f"There is no such day as {value}."})
        else:
            found = Day.objects.filter(bs_year=y, bs_month=m, bs_day=d).first()
            if not found:
                length = Period.objects.filter(kind=Period.BS_MONTH, year=y, number=m).first()
                if length or not 1 <= m <= 12:
                    raise ValidationError({"bs": f"There is no such day as {value}." + (
                        f" {length.label} has {length.days} days." if length else " Months run from 1 to 12.")})
        return Response(DaySerializer(_found(found, value)).data)


class _PeriodView(CalendarView):
    """One month or quarter: its first and last day, then every day in it."""

    def answer(self, kind, year, number, what, **extra):
        p = _found(Period.objects.filter(kind=kind, year=year, number=number).first(), what)
        days = DaySerializer(Day.objects.filter(ad_date__range=(p.starts, p.ends)), many=True).data
        months = {}
        if kind in (Period.BS_QUARTER, Period.AD_QUARTER):
            inner = Period.BS_MONTH if kind == Period.BS_QUARTER else Period.AD_MONTH
            months = {"months": _periods(Period.objects.filter(kind=inner, starts__gte=p.starts, ends__lte=p.ends))}
        return Response({**_periods([p])[0], **extra, "holidays": [d for d in days if d["holiday"]], **months, "dates": days})


class MonthView(_PeriodView):
    def get(self, request):
        kind, value = _which(request, "?bs=2083-09 or ?ad=2026-12")
        y, m = _numbers(kind, value, r"(\d{4})[-/.](\d{1,2})", "a month as YYYY-MM")
        if not 1 <= m <= 12:
            raise ValidationError({kind: "Months run from 1 to 12."})
        return self.answer(Period.BS_MONTH if kind == "bs" else Period.AD_MONTH, y, m, value)


class QuarterView(_PeriodView):
    def get(self, request):
        kind, value = _which(request, "?bs=2083&q=2 or ?ad=2026&q=4")
        if kind == "bs":                                   # 2083, 2083/84 and 2083-84 are the same fiscal year
            y = _numbers(kind, value, r"(\d{4})(?:[-/](?:\d{4}|\d{2}))?", "a fiscal year such as 2083 or 2083/84")[0]
            if len(value) > 4 and int(value[5:]) % 100 != (y + 1) % 100:
                raise ValidationError({"bs": f"Fiscal year {y} is {nc.fiscal_year(y)}, not {value}."})
        else:
            y = _numbers(kind, value, r"(\d{4})", "a year as YYYY")[0]
        q = request.query_params.get("q", "").strip().upper().removeprefix("Q")
        if q not in ("1", "2", "3", "4"):
            raise ValidationError({"q": "Give a quarter from 1 to 4, for example q=2."})
        extra = {"fiscal_year": nc.fiscal_year(y)} if kind == "bs" else {}
        return self.answer(Period.BS_QUARTER if kind == "bs" else Period.AD_QUARTER, y, int(q), f"{value} Q{q}", **extra)


class YearView(CalendarView):
    """Months of the year, and its quarters: for bs, those of the fiscal year that starts in it."""

    def get(self, request):
        kind, value = _which(request, "?bs=2083 or ?ad=2026")
        y = _numbers(kind, value, r"(\d{4})", "a year as YYYY")[0]
        month, quarter = (Period.BS_MONTH, Period.BS_QUARTER) if kind == "bs" else (Period.AD_MONTH, Period.AD_QUARTER)
        months = _periods(Period.objects.filter(kind=month, year=y))
        _found(months or None, value)
        quarters = _periods(Period.objects.filter(kind=quarter, year=y))
        head = {"calendar": kind, "year": y, "days": sum(m["days"] for m in months), "months": months}
        return Response({**head, "fiscal_year": nc.fiscal_year(y), "fiscal_quarters": quarters} if kind == "bs"
                        else {**head, "quarters": quarters})


class DayViewSet(_DateRangeFilterMixin, viewsets.ReadOnlyModelViewSet):
    """Days in order, 100 to a page (?page=, ?page_size= up to 1000)."""
    serializer_class = DaySerializer
    pagination_class = StandardPagination
    filter_backends = [SearchFilter]
    search_fields = ["event", "details"]
    date_field = "ad_date"
    lookup_value_regex = r"\d{4}-\d{2}-\d{2}"

    def get_queryset(self):
        qs = self.filter_date_range(Day.objects.all())
        if self.request.query_params.get("holiday") in ("1", "true"):
            qs = qs.filter(is_holiday=True)
        return qs

    def get_object(self):
        try:
            return super().get_object()
        except ValueError:                                 # 2026-02-31
            raise NotFound("There is no such day.")
