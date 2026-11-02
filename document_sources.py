"""Находит совпадения сохранённых реквизитов в неизменённом исходном тексте.

Это проверка совпадений, а не утверждение о том, какой фрагмент использовала LLM.
Смещения относятся к raw_text; дополнительного запроса к модели не требуется.
"""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

FIELD_SPECS = (
    ("number", "number", "Номер договора"),
    ("date", "contract_date", "Дата заключения"),
    ("customer", "customer", "Заказчик"),
    ("contractor", "contractor", "Исполнитель"),
    ("amount", "amount", "Сумма договора"),
)
MONTHS = ("января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря")
QUOTES = str.maketrans({c: '"' for c in '«»„“”'})
DASHES = str.maketrans({c: '-' for c in '‐‑‒–—−'})
ORDINALS = {
    1: 'первого', 2: 'второго', 3: 'третьего', 4: 'четвёртого',
    5: 'пятого', 6: 'шестого', 7: 'седьмого', 8: 'восьмого',
    9: 'девятого', 10: 'десятого', 11: 'одиннадцатого', 12: 'двенадцатого',
    13: 'тринадцатого', 14: 'четырнадцатого', 15: 'пятнадцатого',
    16: 'шестнадцатого', 17: 'семнадцатого', 18: 'восемнадцатого',
    19: 'девятнадцатого', 20: 'двадцатого', 30: 'тридцатого',
    40: 'сорокового', 50: 'пятидесятого', 60: 'шестидесятого',
    70: 'семидесятого', 80: 'восьмидесятого', 90: 'девяностого',
}
TENS = {20: 'двадцать', 30: 'тридцать', 40: 'сорок', 50: 'пятьдесят',
        60: 'шестьдесят', 70: 'семьдесят', 80: 'восемьдесят', 90: 'девяносто'}


def _ordinal(number):
    if number in ORDINALS:
        return ORDINALS[number]
    tens, ones = divmod(number, 10)
    return TENS[tens * 10] + ' ' + ORDINALS[ones]


def _word_pattern(words):
    return r'\s+'.join(re.escape(word.replace('ё', 'е')).replace('е', '[её]')
                       for word in words.split())


def _normalized(text):
    """Нормализует типографику, сохраняя карту к каждому исходному символу."""
    chars, positions = [], []
    for index, char in enumerate(text):
        if char == '\u00ad':
            continue
        value = char.translate(QUOTES).translate(DASHES).casefold()
        for normalized in value:
            normalized = ' ' if normalized.isspace() else normalized
            if normalized == ' ' and chars and chars[-1] == ' ':
                # Последний индекс нужен, чтобы выделение включало весь перенос.
                positions[-1] = (positions[-1][0], index + 1)
                continue
            chars.append(normalized)
            positions.append((index, index + 1))
    return ''.join(chars), positions


def _text_matches(normalized, positions, value):
    needle = _normalized(str(value))[0].strip()
    if not needle:
        return []
    matches = []
    for match in re.finditer(re.escape(needle), normalized):
        start, end = match.span()
        # Не выделяем номер 17 внутри 117, название внутри другого слова.
        if start and needle[0].isalnum() and normalized[start - 1].isalnum():
            continue
        if end < len(normalized) and needle[-1].isalnum() and normalized[end].isalnum():
            continue
        matches.append((positions[start][0], positions[end - 1][1]))
    return matches


def _date_matches(text, value):
    date = None
    for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d/%m/%Y', '%d-%m-%Y'):
        try:
            date = datetime.strptime(str(value).strip(), fmt)
            break
        except ValueError:
            pass
    if date is None:
        return []
    day, month, year = date.day, date.month, date.year
    patterns = [
        rf'(?<!\w)0?{day}\s*([./-])\s*0?{month}\s*\1\s*{year}(?!\w)',
        rf'(?<!\w){year}-0?{month}-0?{day}(?!\w)',
        rf'(?<!\w)[«"„“]?0?{day}[»"“”]?\s+{MONTHS[month - 1]}\s+{year}(?!\w)',
    ]
    # В договорах дата может быть целиком записана словами и перенесена на строку.
    year_words = None
    if 2001 <= year <= 2099:
        year_words = 'две тысячи ' + _ordinal(year - 2000)
    elif 1901 <= year <= 1999:
        year_words = 'тысяча девятьсот ' + _ordinal(year - 1900)
    elif year == 2000:
        year_words = 'двухтысячного'
    day_pattern = rf'(?:[«"„“]?0?{day}[»"“”]?|{_word_pattern(_ordinal(day))})'
    year_pattern = rf'(?:{year}|{_word_pattern(year_words)})' if year_words else str(year)
    patterns.append(rf'(?<!\w){day_pattern}\s+{MONTHS[month - 1]}\s+{year_pattern}(?!\w)')
    return sorted({m.span() for pattern in patterns for m in re.finditer(pattern, text, re.I)})


def _decimal(value):
    text = re.sub(r'\s+', '', str(value)).replace('\u00a0', '')
    # Убираем валюту только с края, не превращаем произвольные слова в число.
    text = re.sub(r'\s*(?:руб(?:лей|ля|ль)?\.?|₽|RUB|USD|EUR|[$€])$', '', text, flags=re.I)
    text = re.sub(r'^[$€]', '', text)
    if ',' in text and '.' in text:
        decimal = ',' if text.rfind(',') > text.rfind('.') else '.'
        text = text.replace('.' if decimal == ',' else ',', '').replace(',', '.')
    else:
        # 1,000 или 1.000 — разделитель тысяч; .0/.00 — дробная часть.
        separator = ',' if ',' in text else '.'
        if separator in text:
            parts = text.split(separator)
            if len(parts) > 2 or (len(parts[-1]) == 3 and len(parts[0]) <= 3):
                text = ''.join(parts)
            else:
                text = text.replace(',', '.')
    try:
        result = Decimal(text)
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def _amount_matches(text, value):
    target = _decimal(value)
    if target is None:
        return []
    # Границы не дают сопоставить сумму с частью даты, номера, ИНН или счёта.
    pattern = r'(?<![\w.,/№+\-])(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d{1,3}(?:[.,]\d{3})+|\d+)(?:[.,]\d{1,2})?(?![\w.,/\-])'
    return [m.span() for m in re.finditer(pattern, text) if _decimal(m.group()) == target]


def build_document_sources(contract):
    text = contract.get('raw_text') or ''
    normalized, positions = _normalized(text)
    fields = []
    spans = []
    for key, input_name, label in FIELD_SPECS:
        value = ((contract.get('contract_date_iso') or contract.get('contract_date'))
                 if key == 'date' else contract.get(key))
        ranges = []
        if value is not None and str(value).strip():
            if key == 'date':
                ranges = _date_matches(text, value)
            elif key == 'amount':
                ranges = _amount_matches(text, value)
            else:
                ranges = _text_matches(normalized, positions, value)
        matches = []
        for start, end in ranges:
            match = {'start': start, 'end': end, 'line': text.count('\n', 0, start) + 1}
            matches.append(match)
            spans.append((start, end, key))
        fields.append({'key': key, 'input_name': input_name, 'label': label,
                       'value': value if value is not None else '', 'matches': matches})

    # Разбиваем пересекающиеся совпадения без вложенных mark и без потери текста.
    events = {}
    for start, end, key in spans:
        events.setdefault(start, []).append((key, 1))
        events.setdefault(end, []).append((key, -1))
    boundaries = sorted({0, len(text), *events})
    active = {}
    segments = []
    for start, end in zip(boundaries, boundaries[1:]):
        for key, delta in events.get(start, []):
            active[key] = active.get(key, 0) + delta
        keys = [key for key, _, _ in FIELD_SPECS if active.get(key, 0) > 0]
        segments.append({'start': start, 'text': text[start:end], 'fields': keys})
    for field in fields:
        for match in field['matches']:
            match['target'] = f"source-{match['start']}"
    return {'fields': fields, 'segments': segments}
