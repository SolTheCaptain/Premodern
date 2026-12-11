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
    name, count = match.group(1), int(match.group(2))
    return name, f"{count} {plural(count, 'слот', 'слота', 'слотов')}"


def format_phone(value):
    digits = re.sub(r"\D", "", value)
    if len(digits) != 11:
        return value
    if digits[0] in "78":
        digits = "7" + digits[1:]
    return f"+{digits[0]} {digits[1:4]} {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"


def format_price(value):
    amount = re.fullmatch(r"([0-9][0-9\s]*)\s*₽", value)
    if amount:
        rubles = int(re.sub(r"\s+", "", amount[1]))
        return f"{rubles:,} ₽".replace(",", "\u00a0")
    return re.sub(r"\s*₽", " ₽", value)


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
        "price": format_price(value(10)),
        "format": value(12),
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


def finalist_capacity(rows, event_id):
    """Финал: последнее число в столбце номеров Players!D2:D."""
    for row in reversed(rows[1:]):
        value = cell(row, 3)
        if re.fullmatch(r"[0-9]+", value) and int(value) > 0:
            return int(value)
    raise SystemExit(f"{event_id}: нет номера финалиста в Players!D2:D")


def parse_players(rows):
    """Main!F2:G — отсортированные участники и флаг оплаты."""
    players = []
    for row in rows[1:]:
        name = cell(row, 5)
        if name:
            players.append([name, cell(row, 6).upper() == "TRUE"])
    return players


def drive_download_url(src):
    url = urlsplit(src)
    if url.scheme != "https" or url.netloc != "drive.google.com":
        return ""
    match = re.fullmatch(r"/file/d/([\w-]+)(?:/view)?/?", url.path)
    file_id = match[1] if match else (parse_qs(url.query).get("id") or [""])[0]
    if not re.fullmatch(r"[\w-]+", file_id):
        return ""
    params = {"id": file_id, "export": "download"}
    key = parse_qs(url.query).get("resourcekey")
    if key:
        params["resourcekey"] = key[0]
    return "https://drive.usercontent.google.com/download?" + urlencode(params)


def download_image(url, out, stem, *, versioned=False):
    if not url:
        return ""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    limit = 10 * 1024 * 1024
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            extension = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
                         "image/gif": "gif"}.get(response.headers.get_content_type())
            if extension:
                image = response.read(limit + 1)
                if image and len(image) <= limit:
                    version = f"-{hashlib.sha256(image).hexdigest()[:16]}" if versioned else ""
                    path = f"art/{stem}{version}.{extension}"
                    (out / path).write_bytes(image)
                    return path
    except OSError:
        pass
    print(f"{stem}: изображение Google Drive недоступно или имеет неподдерживаемый формат")
    return ""


def prize_images(rows, out, event_id):
    urls = dict.fromkeys(drive_download_url(value.strip()) for row in rows for value in row)
    urls.pop("", None)
    return [image for i, url in enumerate(urls, 1)
            if (image := download_image(url, out, f"prizes-{event_id}-{i}", versioned=True))]


def build_mats(out, built):
    rows = fetch_csv(secret("$MATS_CSV_2026"))
    info = parse_fixed_main(rows)
    data = {key: info[key] for key in ("banks", "phone", "recipient", "tg")}
    if not all(data.values()) or cell(rows[0], 2) != "Оплата":
        raise ValueError("Проверьте структуру Main и реквизиты для ковров")
    data["players"] = [[name, cell(row, 2).upper() == "TRUE"]
                       for row in rows[1:] if (name := cell(row, 1))]
    data["built"] = built
    template = (HERE / "mats.html").read_text(encoding="utf-8")
    page = template.replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("<", "\\u003c"))
    target = out / "mats"
    target.mkdir(exist_ok=True)
    (target / "index.html").write_text(page, encoding="utf-8")


def team_data(rows, built):
    if len(rows) < 24 or rows[0][1:4] != ["Оплата", "Голова 1", "Голова 2"]:
        raise ValueError("Проверьте заголовки Main!B1:D1")
    info = parse_fixed_main(rows)
    teams = [[cell(row, 2), cell(row, 1).upper() == "TRUE", cell(row, 3)]
             for row in rows[1:] if cell(row, 2)]
    return {
        "title": cell(rows[0], 4), "event": "",
        "date": info["date"], "built": built, "teamRegistration": True,
        "cap": int(cell(rows[17], 4)), "players": teams,
        "info": {"address": info["address"], "map": cell(rows[2], 4),
                 "when": info["when"], "price": info["price"] + " за команду",
                 "format": info["format"], "cash": cell(rows[15], 4),
                 "rounds": cell(rows[13], 4), "prizes": cell(rows[21], 4),
                 "distribution": cell(rows[23], 4),
                 "judge": cell(rows[25], 4) if len(rows) >= 26 else ""},
    }


def load_team_data(t, built):
    def previous():
        url = f"https://solthecaptain.github.io/Premodern/TourneyDashes/{t['id']}/teams.json"
        with urllib.request.urlopen(url, timeout=15) as response:
            data = json.load(response)
        if not data.get("teamRegistration") or not isinstance(data.get("players"), list):
            raise ValueError("Повреждены данные команд")
        return data

    if os.getenv("REUSE_TEAM_DATA") == "1":
        try:
            return previous()
        except (OSError, ValueError):
            pass  # При первой публикации файла ещё нет.
    try:
        return team_data(fetch_csv(t["csv"]), built)
    except (OSError, ValueError, csv.Error):
        print("::warning::Не удалось обновить 2HG из Main. Используем предыдущую публикацию.")
        return previous()


def render_tournament(out, t, template, data):
    page = template.replace("/*DATA*/null", json.dumps(data, ensure_ascii=False).replace("<", "\\u003c"))
    page_title = " ".join(filter(None, (data["title"], data["event"], data["date"]))) or "Турнир"
    page = page.replace("<title>Турнир</title>", f"<title>{html.escape(page_title)}</title>")
    d = out / t["id"]
    d.mkdir(parents=True, exist_ok=True)
    (d / "index.html").write_text(page, encoding="utf-8")
    if t.get("team_registration"):
        (d / "teams.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "site") / "TourneyDashes"
    out.mkdir(parents=True, exist_ok=True)
    shutil.copy(HERE / "cinzel.woff2", out / "cinzel.woff2")
    shutil.copytree(HERE / "art", out / "art", dirs_exist_ok=True)
    template = (HERE / "template.html").read_text(encoding="utf-8")
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    built = datetime.now(MSK).strftime("%d.%m %H:%M")

    for t in cfg["tourneys"]:
        if t.get("team_registration"):
            data = load_team_data(t, built)
            render_tournament(out, t, template, data)
            continue
        source = secret(t["csv"])
        rows = fetch_csv(source)
        finalists = None
        if t.get("legacy_main"):
            info = parse_legacy_main(rows)
            title, event, date, cap = t["title"], t.get("event", ""), t["date"], t["cap"]
        else:
            info = parse_fixed_main(rows)
            title, event, date = info.pop("qual"), "", info.pop("date")
            players_gid = t.get("players_gid")
            if players_gid is None:
                cap = len(rows) - 1
                if cap < 1:
                    raise SystemExit(f"{t['id']}: в Main нет строк регистрации")
            else:
                finalists = fetch_csv(source, players_gid)
                cap = finalist_capacity(finalists, t["id"])
        players = parse_players(rows)
        art = t.get("art", "")
        if info.get("logo"):
            art = download_image(drive_download_url(info["logo"]), out, f"logo-{t['id']}") or art
        data = {"title": title, "event": event, "date": date, "cap": cap, "art": art,
                "built": built, "info": info, "players": players}
        if finalists is not None:
            data["qualifiers"] = [name for row in finalists[1:] if (name := cell(row, 2))]
        if not t.get("legacy_main"):
            try:
                prizes = fetch_prizes(source, t.get("prizes_gid"))
            except OSError as error:
                print(f"{t['id']}: вкладку Prizes не удалось прочитать ({error})")
            else:
                data["prizes"] = prize_images(prizes, out, t["id"])
        render_tournament(out, t, template, data)

        n = len(players)
        summary = f"{n} {plural(n, 'игрок', 'игрока', 'игроков')}, оплатили {sum(p[1] for p in players)}, лимит {cap}"
        if not t.get("legacy_main"):
            summary += f", фото призов: {len(data.get('prizes', []))}"
        print(f"{t['id']}: {summary}")

    try:
        build_mats(out, built)
    except (Exception, SystemExit) as error:
        print(f"::warning::Даш ковров временно недоступен ({type(error).__name__})")
        target = out / "mats"
        target.mkdir(exist_ok=True)
        (target / "index.html").write_text(
            '<!doctype html><meta charset="utf-8"><title>Заказ ковров</title>'
            '<h1>Заказ ковров</h1><p>Не удалось обновить список. Попробуйте позже.</p>',
            encoding="utf-8")


if __name__ == "__main__":
    main()

# КОНЕЦ ФАЙЛА collect.py
