"""
Пакетный импорт отчётов «Касса»: ZIP-архив с десятками PDF → список дней.

Модуль НЕ зависит от Telegram: принимает байты ZIP, возвращает разобранные дни
и список проблем. Сценарий в боте (подтверждение, выбор филиала, запись в архив)
живёт в handlers/pdf_import.py.

Защита от плохих архивов:
  * не больше MAX_FILES PDF в одном архиве;
  * один PDF не больше MAX_PDF_BYTES после распаковки;
  * весь архив не больше MAX_TOTAL_BYTES после распаковки (защита от zip-бомб:
    размер проверяется по факту чтения, а не только по заголовку);
  * вложенные папки, __MACOSX, скрытые файлы и не-PDF молча пропускаются;
  * архивы с паролем и «ломаные» архивы дают понятную ошибку.
"""
import re
import zipfile
from io import BytesIO

from pdf_importer import parse_kassa_pdf, PdfImportError

MAX_ZIP_BYTES = 20 * 1024 * 1024      # лимит Telegram на скачивание файла ботом
MAX_FILES = 100
MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024


class ZipImportError(ValueError):
    """Архив целиком непригоден (не zip, с паролем, слишком большой и т.п.)."""


def _fix_name(info: zipfile.ZipInfo) -> str:
    """Windows-проводник кладёт русские имена в cp866 без флага UTF-8 — Python
    читает их как cp437 и получается мусор. Пробуем вернуть нормальное имя."""
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        fixed = name.encode("cp437").decode("cp866")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return name
    return fixed if re.search(r"[А-Яа-яЁё]", fixed) else name


def _is_candidate(name: str) -> bool:
    base = name.rsplit("/", 1)[-1]
    if name.endswith("/") or not base:
        return False
    if name.startswith("__MACOSX/") or "/__MACOSX/" in name:
        return False
    if base.startswith(".") or base.startswith("~$"):
        return False
    return base.lower().endswith(".pdf")


def extract_pdfs(zip_bytes: bytes) -> tuple[list[tuple[str, bytes]], list[str]]:
    """Возвращает ([(имя_файла, байты_pdf), ...], [заметки о пропущенном])."""
    if len(zip_bytes) > MAX_ZIP_BYTES:
        raise ZipImportError(f"Архив больше {MAX_ZIP_BYTES // (1024 * 1024)} МБ.")
    try:
        zf = zipfile.ZipFile(BytesIO(zip_bytes))
    except zipfile.BadZipFile:
        raise ZipImportError("Это не ZIP-архив или он повреждён.")

    notes: list[str] = []
    out: list[tuple[str, bytes]] = []
    total = 0
    with zf:
        infos = [i for i in zf.infolist() if _is_candidate(_fix_name(i))]
        skipped_other = sum(1 for i in zf.infolist()
                            if not i.is_dir() and not _is_candidate(_fix_name(i)))
        if skipped_other:
            notes.append(f"Пропущено посторонних и служебных файлов (не PDF): {skipped_other}")
        if not infos:
            raise ZipImportError("В архиве нет ни одного PDF.")
        if len(infos) > MAX_FILES:
            raise ZipImportError(
                f"В архиве {len(infos)} PDF, а за раз можно не больше {MAX_FILES}. "
                f"Раздели архив на части.")
        # порядок — по имени, чтобы результат не зависел от порядка записи в zip
        infos.sort(key=_fix_name)
        for info in infos:
            name = _fix_name(info).rsplit("/", 1)[-1]
            if info.flag_bits & 0x1:
                raise ZipImportError("Архив защищён паролем — пришли его без пароля.")
            if info.file_size > MAX_PDF_BYTES:
                notes.append(f"{name}: файл слишком большой, пропущен")
                continue
            try:
                with zf.open(info) as f:
                    data = f.read(MAX_PDF_BYTES + 1)
            except Exception as e:
                notes.append(f"{name}: не удалось распаковать ({e})")
                continue
            if len(data) > MAX_PDF_BYTES:
                notes.append(f"{name}: файл слишком большой, пропущен")
                continue
            total += len(data)
            if total > MAX_TOTAL_BYTES:
                raise ZipImportError("Содержимое архива слишком большое после распаковки.")
            out.append((name, data))
    return out, notes


def parse_zip(zip_bytes: bytes, progress=None) -> dict:
    """Разбирает все PDF из архива.

    Возвращает:
      {"items":  [{"file": имя, "day": day-dict}, ...],   # успешно разобранные
       "errors": [(имя, текст ошибки), ...],               # не разобранные
       "notes":  [строки про пропущенное]}
    progress(i, total) — необязательный колбэк для индикации прогресса.
    """
    pdfs, notes = extract_pdfs(zip_bytes)
    items, errors = [], []
    for i, (name, data) in enumerate(pdfs, 1):
        try:
            day = parse_kassa_pdf(data)
            items.append({"file": name, "day": day})
        except PdfImportError as e:
            errors.append((name, str(e)))
        except Exception as e:  # битый PDF не должен ронять весь пакет
            errors.append((name, f"не получилось разобрать: {e}"))
        if progress:
            progress(i, len(pdfs))
    return {"items": items, "errors": errors, "notes": notes}


def dedupe(items: list[dict]) -> tuple[list[dict], list[str]]:
    """Если в архиве два PDF на один и тот же (филиал, дата) — оставляем
    последний по имени файла и предупреждаем. Вызывать ПОСЛЕ назначения
    day['branch']."""
    seen: dict[tuple, dict] = {}
    warns: list[str] = []
    for it in items:
        key = (it["day"].get("branch"), it["day"]["date"])
        if key in seen:
            warns.append(f"{it['day']['date']} · {key[0]}: «{seen[key]['file']}» заменён "
                         f"на «{it['file']}» (две копии одного дня в архиве)")
        seen[key] = it
    return list(seen.values()), warns
