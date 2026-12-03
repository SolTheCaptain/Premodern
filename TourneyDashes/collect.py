"""Собирает даши турниров: config.json + CSV из Google Sheets -> <out>/TourneyDashes/<id>/index.html.

Запуск: python TourneyDashes/collect.py site
Секреты приходят из SECRETS_JSON (весь набор секретов репо) или из обычных переменных окружения.
"""
import csv
import hashlib
import html
import io
import json
import os
import re
import shutil
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
MSK = timezone(timedelta(hours=3))
SECRETS = json.loads(os.environ.get("SECRETS_JSON") or "{}")


def secret(value):
    """"$NAME" -> значение секрета NAME."""
    if isinstance(value, str) and value.startswith("$"):
        name = value[1:]
        got = SECRETS.get(name) or os.environ.get(name)
        if not got:
            raise SystemExit(f"Нет секрета {name}")
        return got
    return value


def csv_url(src, sheet_gid=None):
    url = urlsplit(src)
    if url.scheme != "https" or url.netloc != "docs.google.com":
        if sheet_gid is not None:
            raise SystemExit("Для Players нужна ссылка на Google Sheets")
        return src

    query = parse_qs(url.query)
    sheet = re.fullmatch(r"/spreadsheets/d/([\w-]+)/edit/?", url.path)
    if sheet:
        gids = query.get("gid") or parse_qs(url.fragment).get("gid") or ["0"]
        params = {"format": "csv", "gid": gids[0] if sheet_gid is None else sheet_gid}
        return f"https://docs.google.com/spreadsheets/d/{sheet[1]}/export?" + urlencode(params)

    if sheet_gid is None:
        return src
    if not re.fullmatch(r"/spreadsheets/d/(?:e/)?[\w-]+/(?:pub|export)/?", url.path):
        raise SystemExit("Не удалось выбрать лист Players по ссылке Google Sheets")
    query.pop("range", None)
    query["gid"] = [str(sheet_gid)]
    query["single"] = ["true"]
    return url._replace(query=urlencode(query, doseq=True), fragment="").geturl()


def fetch_csv(src, sheet_gid=None):
    if sheet_gid is None and os.path.exists(src):  # локальный файл для проверки
        text = Path(src).read_text(encoding="utf-8-sig")
    else:
        req = urllib.request.Request(csv_url(src, sheet_gid), headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text)))


def fetch_prizes(src, gid):
    if gid is not None:
        return fetch_csv(src, gid)
    url = urlsplit(src)
    sheet = re.fullmatch(r"/spreadsheets/d/([\w-]+)/(?:edit|export|pub)/?", url.path)
    if url.scheme != "https" or url.netloc != "docs.google.com" or not sheet:
        return []
    params = urlencode({"sheet": "Prizes", "headers": 0, "tqx": "out:csv"})
    return fetch_csv(f"https://docs.google.com/spreadsheets/d/{sheet[1]}/gviz/tq?{params}")


def cell(row, i):
    return row[i].strip() if i < len(row) else ""


def plural(n, one, few, many):
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def qualifier(value):
    match = re.match(r"(.*?)\s*\((\d+)\s*slots?\)\s*$", value, re.I)
    if not match:
        return value, ""
