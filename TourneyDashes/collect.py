"""Собирает даши турниров: config.json + CSV из Google Sheets -> <out>/TourneyDashes/<id>/index.html.

Запуск: python TourneyDashes/collect.py site
Секреты приходят из SECRETS_JSON (весь набор секретов репо) или из обычных переменных окружения.
"""
import csv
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


def fetch_csv(src):
    if os.path.exists(src):  # локальный файл для проверки
        text = Path(src).read_text(encoding="utf-8")
    else:
        url = urlsplit(src)
        sheet = re.fullmatch(r"/spreadsheets/d/([\w-]+)/edit/?", url.path)
        if url.scheme == "https" and url.netloc == "docs.google.com" and sheet:
            gid = parse_qs(url.query).get("gid") or parse_qs(url.fragment).get("gid") or ["0"]
            src = f"https://docs.google.com/spreadsheets/d/{sheet[1]}/export?" + urlencode(
                {"format": "csv", "gid": gid[0]}
            )
        req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8")
    return list(csv.reader(io.StringIO(text)))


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
    name, count = match.group(1), int(match.group(2))
    return name, f"{count} {plural(count, 'слот', 'слота', 'слотов')}"


def format_phone(value):
    digits = re.sub(r"\D", "", value)
    if len(digits) != 11:
        return value
    if digits[0] in "78":
        digits = "7" + digits[1:]
    return f"+{digits[0]} {digits[1:4]} {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"


def parse_fixed_main(rows):
    """Фиксированные ячейки листа Main, по эталону 11.12.2026."""
    def value(row_number):
        if row_number > len(rows):
            return ""
        return re.sub(r"\s+", " ", cell(rows[row_number - 1], 4))

    qual, slots = qualifier(value(1))
    date = value(7)
    banks = re.sub(r"\s*по номеру.*$", "", value(16), flags=re.I)
    telegram = value(20)
    return {
        "qual": qual,
        "slots": slots,
        "logo": value(3),
        "address": value(5),
        "date": date,
        "when": " ".join(filter(None, (date, value(8)))),
        "price": re.sub(r"\s*₽", " ₽", value(10)),
        "format": value(12),
        "prizes": value(14),
        "banks": re.sub(r"\s*/\s*", " / ", banks),
        "phone": format_phone(value(17)),
        "recipient": value(18),
        "tg": telegram if re.match(r"https?://t\.me/", telegram) else "",
        "cash": value(22),
    }


def parse_legacy_main(rows):
    """Прежняя схема листа Main для архивных турниров."""
    qual, slots = qualifier(cell(rows[0], 4) if rows else "")

    # Инфа из столбца E — до строки «Регистрация» (счётчики считаем сами)
    lines = []
    for row in rows[1:]:
        v = cell(row, 4)
        if v.lower().startswith("регистрация"):
            break
        if v:
            lines.append(re.sub(r"\s+", " ", v))

    info = {"qual": qual, "slots": slots, "address": "", "price": "", "banks": "",
            "phone": "", "recipient": "", "tg": "", "cash": ""}
    sections = {}
    labels = {"лого", "где", "когда", "участие", "формат", "призы", "оплата"}
    if lines and lines[0].rstrip(":").casefold() in labels:
        label = ""
        for line in lines:
            key = line.rstrip(":").casefold()
            if key in labels:
                label = key
                sections.setdefault(label, [])
            elif label:
                sections[label].append(line)

        for key, field in (("лого", "logo"), ("где", "address"), ("когда", "when"),
                           ("формат", "format"), ("призы", "prizes")):
            info[field] = " ".join(sections.get(key, []))
        info["price"] = re.sub(r"\s*₽", " ₽", " ".join(sections.get("участие", [])))
        lines = sections.get("оплата", [])
    else:
        if lines:
            info["address"] = re.sub(r"^г\.\s*", "", lines[0])
        lines = lines[1:]

    for i, v in enumerate(lines):
        low = v.lower()
        if low.startswith("участие"):
            info["price"] = v[len("участие"):].strip().replace("₽", " ₽").replace("  ", " ")
        elif "по номеру" in low:
            info["banks"] = re.sub(r"\s*по номеру.*$", "", v, flags=re.I).replace("/", " / ")
        elif re.fullmatch(r"[\d\s+()\-]{10,}", v):
            info["phone"] = format_phone(v)
            if i + 1 < len(lines):
                info["recipient"] = lines[i + 1]
        elif re.match(r"https?://t\.me/", v):
            info["tg"] = v
        elif low.startswith("наличными"):
            info["cash"] = v

    return info


def parse_capacity(rows, event_id):
    """Лимит мест — последнее положительное целое число в Main!A2:A."""
    for row in reversed(rows[1:]):
        value = cell(row, 0)
        if re.fullmatch(r"[0-9]+", value) and int(value) > 0:
            return int(value)
    raise SystemExit(f"{event_id}: нет номера места в Main!A2:A")


def parse_players(rows):
    """Main!F2:G — отсортированные участники и флаг оплаты."""
    players = []
    for row in rows[1:]:
        name = cell(row, 5)
        if name:
            players.append([name, cell(row, 6).upper() == "TRUE"])
    return players


def download_logo(src, out, event_id):
    """Fetch a shared Drive image at build time and serve a local copy."""
    url = urlsplit(src)
    if url.scheme != "https" or url.netloc != "drive.google.com":
        return ""
    match = re.fullmatch(r"/file/d/([\w-]+)/view/?", url.path)
    file_id = match[1] if match else (parse_qs(url.query).get("id") or [""])[0]
    if not re.fullmatch(r"[\w-]+", file_id):
        return ""
    params = {"id": file_id, "export": "download"}
    key = parse_qs(url.query).get("resourcekey")
    if key:
        params["resourcekey"] = key[0]
    req = urllib.request.Request(
        "https://drive.usercontent.google.com/download?" + urlencode(params),
        headers={"User-Agent": "Mozilla/5.0"},
    )
    limit = 10 * 1024 * 1024
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
                         "image/gif": "gif"}.get(response.headers.get_content_type())
            if extension:
                image = response.read(limit + 1)
                if image and len(image) <= limit:
                    path = f"art/logo-{event_id}.{extension}"
                    (out / path).write_bytes(image)
                    return path
    except OSError:
        pass
    print(f"{event_id}: логотип Google Drive недоступен или имеет неподдерживаемый формат")
    return ""


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "site") / "TourneyDashes"
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy(HERE / "cinzel.woff2", out / "cinzel.woff2")
    shutil.copytree(HERE / "art", out / "art", dirs_exist_ok=True)
    template = (HERE / "template.html").read_text(encoding="utf-8")
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    built = datetime.now(MSK).strftime("%d.%m %H:%M")

    for t in cfg["tourneys"]:
        rows = fetch_csv(secret(t["csv"]))
        if t.get("legacy_main"):
            info = parse_legacy_main(rows)
            title, event, date, cap = t["title"], t.get("event", ""), t["date"], t["cap"]
        else:
            info = parse_fixed_main(rows)
            title, event, date = info.pop("qual"), "", info.pop("date")
            cap = parse_capacity(rows, t["id"])
        players = parse_players(rows)
        art = t.get("art", "")
        if info.get("logo"):
            art = download_logo(info["logo"], out, t["id"]) or art
        data = {"title": title, "event": event, "date": date, "cap": cap, "art": art,
                "built": built, "info": info, "players": players}
        page = template.replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("<", "\\u003c"))
        page_title = " ".join(filter(None, (title, date))) or "Турнир"
        page = page.replace("<title>Турнир</title>", f"<title>{html.escape(page_title)}</title>")
        d = out / t["id"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "index.html").write_text(page, encoding="utf-8")
        n = len(players)
        print(f"{t['id']}: {n} {plural(n, 'игрок', 'игрока', 'игроков')}, оплатили {sum(p[1] for p in players)}, лимит {cap}")


if __name__ == "__main__":
    main()

# КОНЕЦ ФАЙЛА collect.py
