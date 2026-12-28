"""Rupee amounts with lakh/crore commas: {{ 10085212.88|npr }} -> 1,00,85,212.88"""
from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def npr(value, places=2):
    try:
        text = f"{Decimal(str(value)):.{int(places)}f}"
    except (InvalidOperation, ValueError, TypeError):
        return ""
    sign, text = ("-", text[1:]) if text.startswith("-") else ("", text)
    whole, dot, decimals = text.partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return sign + ",".join(groups + [tail]) + dot + decimals
