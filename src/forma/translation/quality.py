from __future__ import annotations

import re
from collections import Counter

from lxml import etree

from forma.core.models import FormaError, Issue, plain_text
from forma.translation.quantities import (
    canonicalize_unit_exponents,
    quantity_bindings,
    standalone_unit,
    verified_unit_conflict,
)

# Units and adjacent formatting runs need not be separated by whitespace (25kW,
# 10мм, or 999</r0><r1>pump). Word boundaries silently hid changed values there.
# A group separator may be a space, NBSP, narrow NBSP or thin space. The
# same horizontal spaces can precede a decimal separator after OCR/Word edits
# ("1 ,5"), but a space after it remains a list boundary ("1, 5", "1 , 5").
# Tabs, line breaks and malformed groups must remain separate numeric values.
_GROUP_SPACE = r"[ \u00a0\u202f\u2009]"
NUMBERS = re.compile(
    rf"(?<!\d)[+-]?(?:\d{{1,3}}(?:{_GROUP_SPACE}\d{{3}})+|\d+)"
    rf"(?:{_GROUP_SPACE}*[.,]\d+)*(?:\s?%)?(?!\d)"
)
_URL = r"https?://[^\s<>]+"
_EMAIL = r"[\w.+-]+@[\w.-]+\.\w+"
_BRACED = r"\{\{[^{}]+\}\}|\{[\w.:-]+\}"
_FORMAT = r"%\([^)]+\)[a-z]"
_VARIABLE = r"\$\{[^{}]+\}"
_FILENAME = r"[\w.\-–]+\.(?:docx|xlsx|pdf|pptx|csv|txt)\b"
_POSSIBLE_FILENAME = re.compile(r"[\w.()\-– ]{1,249}\.(?:docx|xlsx|pdf|pptx|csv|txt)", re.IGNORECASE)
PROTECTED = re.compile("|".join((_URL, _EMAIL, _BRACED, _FORMAT, _VARIABLE, _FILENAME)))
_PROTECTED_SCAN = re.compile("|".join((
    _URL, r"(?<![\w.+-])" + _EMAIL, _BRACED, _VARIABLE, r"(?<![\w.\-–])" + _FILENAME,
)))
CODE_CANDIDATES = re.compile(r"\b[A-ZА-ЯІЇЄҐ0-9]+(?:[-_./,][A-ZА-ЯІЇЄҐ0-9]+)*\b")
# A rate such as "UAH/1000 m³" is not a part number. Require both the
# known numerator and the measured denominator, never just the slash.
_RATE = re.compile(
    rf"\b(UAH|USD|EUR|GBP|PLN|ГРН|грн)(?:/|{_GROUP_SPACE}+(?:per|за){_GROUP_SPACE}+)"
    rf"\d+(?:[.,]\d+)?"
    rf"(?={_GROUP_SPACE}+(?:[mм](?:³|\^?3)|[kMG]?Wh|[кМГ]?Вт[·⋅]?год|kg|кг)\b)"
)
_POWER_RATING_PAIR = re.compile(
    rf"(?:MW|GW)/\d+(?:[.,]\d+)?(?={_GROUP_SPACE}+[kMG]?(?:Wh|V)\b)"
)
_FRACTION = re.compile(r"(?<=\d)[.,]\d+$")
_ELECTRICAL_UNIT = re.compile(rf"{_GROUP_SPACE}*(?:[kMG]?[VW]|[кМГ]?В(?:т)?)\b")
# A misplaced space before a list comma can join the end of a model
# number to the next decimal rating ("4200 ,0,5s"). Only consider this
# alternate split when the second number has its own decimal and suffix.
_RATING_SEPARATOR = re.compile(rf"(?<=\d){_GROUP_SPACE}+,(?=\d+[.,]\d+[^\W\d_])")
QUANTITY_UNIT_MESSAGE = "У перекладі змінилися одиниці вимірювання або їхній зв’язок із числами."


def _protected_spans(text):
    """Keep legacy leftmost matches without retrying at every character."""
    closing = -1

    def format_after(position):
        nonlocal closing
        while (start := text.find("%(", position)) >= 0:
            if closing < start + 2:
                closing = text.find(")", start + 2)
            if closing < 0:
                return None
            if closing > start + 2 and closing + 1 < len(text) and "a" <= text[closing + 1] <= "z":
                return start, closing + 2
            # Every opening before this same ')' has the same invalid suffix.
            position = closing + 1
        return None

    cursor = 0
    ordinary, formatted = _PROTECTED_SCAN.search(text), format_after(0)
    while cursor < len(text):
        if ordinary is not None and ordinary.start() < cursor:
            ordinary = _PROTECTED_SCAN.search(text, cursor)
        if formatted is not None and formatted[0] < cursor:
            formatted = format_after(cursor)
        # A preceding %(name)s can end inside an email/filename character run.
        # The legacy regex starts afresh at that boundary, regardless of its
        # preceding character. Never send an unmatched '%(' back to that regex.
        direct = None if text.startswith("%(", cursor) else PROTECTED.match(text, cursor)
        if direct is not None:
            start, end = direct.span()
        elif formatted is not None and (ordinary is None or formatted[0] < ordinary.start()):
            start, end = formatted
        elif ordinary is not None:
            start, end = ordinary.span()
        else:
            break
        yield start, end, text[start:end]
        cursor = end


def immutable_spans(text: str) -> list[tuple[int, int, str]]:
    spans = list(_protected_spans(text))
    protected_count, protected_index = len(spans), 0
    for match in CODE_CANDIDATES.finditer(text):
        value = match.group()
        if _RATE.match(text, match.start()):
            continue
        if _POWER_RATING_PAIR.match(text, match.start()) and re.search(
            rf"\d{_GROUP_SPACE}+$", text[max(0, match.start() - 8):match.start()]
        ):
            continue
        if not (any(c.isdigit() for c in value) and any(c.isalpha() for c in value)):
            continue
        if not value[0].isalpha() and not re.search(r"\d+[A-ZА-ЯІЇЄҐ]+\d", value):
            continue
        while protected_index < protected_count and spans[protected_index][1] <= match.start():
            protected_index += 1
        if protected_index == protected_count or spans[protected_index][0] > match.start():
            # A decimal attached to a code can end before the fractional
            # digits when there is no space before the unit. Keep the same
            # identifier boundary after translation inserts that space. The
            # full decimal is still verified independently by numbers_match.
            fraction = _FRACTION.search(value)
            if fraction and _ELECTRICAL_UNIT.match(text, match.end()):
                value = value[:fraction.start()]
            spans.append((match.start(), match.start() + len(value), value))
    return sorted(spans)


def _markup(value: str) -> etree._Element:
    if "<!" in value or "<?" in value:
        raise FormaError("Відповідь містить недопустиму розмітку.")
    try:
        return etree.fromstring(
            f"<root>{value}</root>".encode(),
            etree.XMLParser(resolve_entities=False, no_network=True),
        )
    except etree.XMLSyntaxError as exc:
        raise FormaError("Модель повернула пошкоджені позначки форматування.") from exc


def parse_translation(source: str, translated: str) -> dict[str, str]:
    if not isinstance(translated, str) or len(translated) > max(20000, len(source) * 12):
        raise FormaError("Некоректний розмір відповіді моделі.")
    original, result = _markup(source), _markup(translated)
    expected = [n.tag for n in original]
    actual = [n.tag for n in result]
    if expected != actual or len(actual) != len(set(actual)):
        raise FormaError("Модель змінила порядок або кількість позначок форматування.")
    if (result.text or "").strip():
        raise FormaError("Модель повернула текст поза фрагментами документа.")
    values = {}
    for node in result:
        if node.attrib or len(node) or (node.tail or "").strip():
            raise FormaError("Модель змінила структуру форматування фрагмента.")
        if not re.fullmatch(r"[rk]\d+", node.tag):
            raise FormaError("Модель додала невідому позначку форматування.")
        if node.tag.startswith("k") and (node.text or ""):
            raise FormaError("Модель змінила службовий елемент документа.")
        values[node.tag] = node.text or ""
    if plain_text(source).strip() and not plain_text(translated).strip():
        raise FormaError("Модель повернула порожній переклад.")
    return values


def protected_values(text: str) -> Counter:
    return Counter(value for _, _, value in immutable_spans(text))


def _unchanged_notation(text: str) -> bool:
    """Recognize compact notation that does not by itself need translation.

    This affects only the unchanged-text warning. It neither grants permission to
    change identifiers/numbers nor treats arbitrary uppercase words or names as safe.
    """
    text = text.strip()
    unquoted = text
    if len(text) >= 2 and (text[0], text[-1]) in {("«", "»"), ('"', '"'), ("'", "'"), ("`", "`")}:
        unquoted = text[1:-1].strip()
        if "\n" not in unquoted and re.fullmatch(
            r"[^<>]{1,260}\.(?:docx|xlsx|pdf|pptx|csv|txt)", unquoted, re.IGNORECASE
        ):
            return True
        if len(unquoted) <= 80 and re.fullmatch(r"[^\W\d_]+[-_]\d+(?:[-_/]\d+)*", unquoted):
            return True

    # Keep superscript exponents out of words (Python's \w includes e.g. ³).
    words = re.findall(r"[^\W\d_]+", "".join(c if c.isalpha() else " " for c in text))
    if not words:
        return True
    # International financial/engineering notation seen unchanged in real reports.
    # Other words/acronyms (including untranslated Cyrillic glossary keys) still warn.
    abbreviations = {"CAPEX", "OPEX", "NPV", "IRR", "SCADA", "PF", "DPF", "THD"}
    cyrillic_units = {"кВт", "МВт", "год", "м", "кВ", "Вт", "кВА", "квар"}
    units = {"kW", "MW", "kWh", "MWh", "kVA"} | cyrillic_units
    formula = any(operator in text for operator in "=×÷Σ∑")
    if cyrillic_units.intersection(words) and not formula:
        # Standalone units may need localization (кВт → kW, год → h).
        # Also prevent the model-code heuristic below from hiding '25 м / 30 м'.
        return False

    def math_atom(word):
        return word in abbreviations | units | {"sin", "cos", "tan", "log", "ln", "Σ"} or bool(
            re.fullmatch(r"[A-Za-zΑ-Ωα-ω](?:[ij]|[а-яієїґ]{1,5})?", word.lstrip("Σ∑Δ"))
        )

    if all(math_atom(word) for word in words) and (len(words) <= 3 or formula):
        return True

    # Spaced model/serial strings are not always covered by immutable_spans:
    # '250 QVD 570-54', 'Д 6300/27-3', 'Bosch GLM 80, № …'. Requiring numeric
    # components and compact code-like words avoids suppressing ordinary headings.
    if len(text) > 100:
        return False
    numbers = re.findall(r"\d+", text)
    if not numbers:
        return False
    serial = "№" in text or "#" in text
    compact = all(
        len(word) <= 1
        or (
            word.isupper()
            and (len(word) <= 3 or (len(word) <= 5 and not re.search(r"[AEIOUYАЕЄИІЇОУЮЯ]", word)))
        )
        or (len(word) <= 4 and word[:-1].isupper() and word[-1].islower())
        or (serial and (word.istitle() or (len(word) <= 5 and word.isupper())))
        for word in words
    )
    single_model = (
        len(words) == 1 and words[0].isupper() and not re.search(r"[AEIOUYАЕЄИІЇОУЮЯ]", words[0])
    )
    return compact and (len(numbers) >= 2 or single_model)


def numeric_values(text: str) -> Counter:
    # Different decimal separators are allowed, while the digits must be retained.
    normalized = text.replace("−", "-")
    normalized = canonicalize_unit_exponents(normalized, NUMBERS, immutable_spans(normalized))
    return Counter(re.sub(r"\s", "", n).replace(",", ".") for n in NUMBERS.findall(normalized))


def _comparison_numbers(source: str, translated: str) -> tuple[Counter, Counter]:
    before, after = numeric_values(source), numeric_values(translated)
    if before != after and _RATING_SEPARATOR.search(source):
        alternate = numeric_values(_RATING_SEPARATOR.sub(", ", source))
        if alternate == after:
            return alternate, after
    ordinals = {
        1: ("first", "one"),
        2: ("second", "two"),
        3: ("third", "three"),
        4: ("fourth", "four"),
        5: ("fifth", "five"),
        6: ("sixth", "six"),
        7: ("seventh", "seven"),
        8: ("eighth", "eight"),
        9: ("ninth", "nine"),
        10: ("tenth", "ten"),
        11: ("eleventh", "eleven"),
        12: ("twelfth", "twelve"),
    }
    for number, count in Counter(
        re.findall(r"\b(\d+)-(?:му|го|ї|й|ій|ий|е|а|ою)\b", source)
    ).items():
        missing = max(0, before[number] - after[number])
        words = ordinals.get(int(number), ())
        equivalents = sum(
            len(re.findall(rf"\b{word}\b", translated, re.IGNORECASE)) for word in words
        )
        equivalents += len(re.findall(rf"\b{number}(?:st|nd|rd|th)\b", translated, re.IGNORECASE))
        after[number] += min(count, missing, equivalents)
    for hour in re.findall(r"\b(\d{1,2})-ї\s+годин", source):
        if re.search(rf"\b{hour}:00\b", translated) and after["00"] > before["00"]:
            after["00"] -= 1
    return +before, +after


def numbers_match(source: str, translated: str) -> bool:
    before, after = _comparison_numbers(source, translated)
    return before == after


def number_differences(source: str, translated: str) -> dict[str, list[str]]:
    """JSON-safe numeric evidence for plain text, using the actual check rules.

    Keep repetitions, signs, decimal precision and percentages significant.
    Ordinal/hour equivalents are the same ones accepted by ``numbers_match``.
    """
    before, after = _comparison_numbers(source, translated)
    return {
        "source": list(before.elements()),
        "translation": list(after.elements()),
        "missing": list((before - after).elements()),
        "unexpected": list((after - before).elements()),
    }


def _word_repetitions(text: str, *, candidate: bool) -> int:
    for start, end, _ in reversed(immutable_spans(text)):
        text = text[:start] + "|" * (end - start) + text[end:]
    pattern = r"(?<!\w)(?P<word>[^\W\d_]+)[ \t‐‑–-]+(?P<again>(?P=word))(?!\w)"
    count = 0
    for match in re.finditer(pattern, text, re.IGNORECASE):
        word, again = match.group("word", "again")
        if candidate and (len(word) < 5 or word.isupper() or (word.istitle() and again.istitle())):
            # Short grammatical words, unit symbols, acronyms and proper names
            # frequently repeat legitimately. Prefer missing a case to noisy warnings.
            continue
        count += 1
    return count


def _long_repetitions(text: str, *, minimum_chars: int = 80, anchor_size: int = 8) -> int:
    """Count adjacent exact copies, bounded to 256 tokens per repeated fragment."""
    tokens = re.findall(r"\w+|[^\w\s]", text.casefold())
    anchors, count, consumed = {}, 0, 0
    for index in range(max(0, len(tokens) - anchor_size + 1)):
        if index < consumed:
            continue
        anchor = tuple(tokens[index : index + anchor_size])
        previous = anchors.get(anchor)
        anchors[anchor] = index
        if previous is None:
            continue
        width = index - previous
        if not anchor_size <= width <= 256:
            continue
        fragment = tokens[previous:index]
        if sum(map(len, fragment)) < minimum_chars or tokens[index : index + width] != fragment:
            continue
        end = index
        while tokens[end : end + width] == fragment:
            count += 1
            end += width
        consumed, anchors = end, {}
    return count


def introduced_repetition(source: str, translated: str) -> bool:
    """A conservative editorial warning, never an instruction to remove source text.

    Count source repetitions as well, including shorter words in another language.
    Existing repetition is not evidence of a translation error. Numbers and punctuation
    remain part of long-fragment matching so similar measurements are not duplicates.
    """
    if source.strip() == translated.strip():
        return False
    # A source-language phrase may be shorter than its translated equivalent.
    return _word_repetitions(translated, candidate=True) > _word_repetitions(
        source, candidate=False
    ) or _long_repetitions(translated) > _long_repetitions(source, minimum_chars=30, anchor_size=3)


def quantity_units_conflict(source: str, translated: str) -> bool:
    """Only verified known-unit conflicts in plain text; unknown units are inconclusive."""
    quantities, unit_labels, rates = [], [], []
    for text in (source, translated):
        normalized = text.replace("−", "-")
        protected = immutable_spans(normalized)
        rates.append(Counter(
            "UAH" if match[1].lower() == "грн" else match[1]
            for match in _RATE.finditer(normalized)
            if not any(start <= match.start() < end for start, end, _ in protected)
        ))
        quantities.append(quantity_bindings(normalized, NUMBERS, protected))
        unit_labels.append(standalone_unit(normalized, NUMBERS, protected))
    if all(rates) and rates[0] != rates[1]:
        return True
    return bool(all(unit_labels) and unit_labels[0] != unit_labels[1]) or verified_unit_conflict(
        *quantities, numeric_values(source), numeric_values(translated)
    )


def check_segment(source: str, translated: str, segment_id: str = "") -> list[Issue]:
    try:
        parse_translation(source, translated)
    except FormaError as exc:
        return [Issue("formatting", str(exc), segment_id, "error")]
    before, after = plain_text(source), plain_text(translated)
    issues = []
    if not numbers_match(before, after):
        issues.append(
            Issue("numbers", "У перекладі змінилися числа або відсотки.", segment_id, "error")
        )
    if quantity_units_conflict(before, after):
        issues.append(Issue("quantity_units", QUANTITY_UNIT_MESSAGE, segment_id, "error"))
    if protected_values(before) != protected_values(after):
        issues.append(
            Issue("protected_values", "Змінилися адреси, коди або змінні.", segment_id, "error")
        )
    elif (
        segment_id.startswith("xlsx-") and before.strip() != after.strip()
        and " " in before.strip() and _POSSIBLE_FILENAME.fullmatch(before.strip())
    ):
        # A cell can hold either a complete filename with spaces or an
        # instruction ending in a filename. Only the author can disambiguate.
        issues.append(Issue(
            "possible_filename",
            "Текст схожий на ім’я файлу з пробілами. Перевірте, чи слід залишити оригінальну назву.",
            segment_id,
        ))
    unprotected = before
    for start, end, _ in reversed(immutable_spans(before)):
        unprotected = unprotected[:start] + unprotected[end:]
    translated_prose = after
    for start, end, _ in reversed(immutable_spans(after)):
        translated_prose = translated_prose[:start] + translated_prose[end:]
    # Numbers or a retained URL are not a usable replacement for a sentence.
    # Keep compact labels ("No. 5" -> "№ 5"), symbols and notation out of this
    # deliberately narrow structural guard; it is not a semantic quality score.
    if (
        sum(c.isalpha() for c in unprotected) >= 30
        and not any(c.isalpha() for c in translated_prose)
        and not _unchanged_notation(before)
    ):
        issues.append(
            Issue(
                "missing_text",
                "У перекладі зник текст: залишилися лише числа, символи або захищені значення.",
                segment_id,
                "error",
            )
        )
    if (
        before.strip() == after.strip()
        and any(c.isalpha() for c in unprotected)
        and not _unchanged_notation(before)
    ):
        issues.append(
            Issue(
                "unchanged",
                "Текст залишився без змін; перевірте, чи потрібен переклад.",
                segment_id,
            )
        )
    if introduced_repetition(before, after):
        issues.append(
            Issue(
                "repeated_text",
                "У перекладі з’явився повтор слова або фрагмента. Перевірте, чи це не помилка редактури.",
                segment_id,
            )
        )
    if len(after) > max(90, len(before) * 2.5):
        issues.append(
            Issue(
                "expansion", "Переклад значно довший: перевірте переноси та розміщення.", segment_id
            )
        )
    elif len(before) > 80 and len(after) < len(before) * 0.3:
        issues.append(
            Issue(
                "short_translation", "Переклад значно коротший: можлива втрата змісту.", segment_id
            )
        )
    return issues


def check_language(
    source: str, translated: str, source_language: str, target_language: str, segment_id: str = ""
) -> list[Issue]:
    """Conservative script check, not language identification or a quality score.

    Only explicit Latin/Cyrillic language pairs are checked. Bibliographies, official
    names and foreign quotations can legitimately remain: script evidence only warns.
    """
    latin = {
        "en",
        "de",
        "fr",
        "es",
        "it",
        "pt",
        "pl",
        "cs",
        "sk",
        "nl",
        "sv",
        "da",
        "fi",
        "ro",
        "tr",
    }
    cyrillic = {"uk", "ru", "bg", "be", "mk"}
    source_lang, target_lang = (
        source_language.lower().split("-")[0],
        target_language.lower().split("-")[0],
    )
    if source_lang in cyrillic and target_lang in latin:
        pattern = r"[А-Яа-яІіЇїЄєҐґЁё]{2,}"
    elif source_lang in latin and target_lang in cyrillic:
        pattern = r"[A-Za-zÀ-ž]{2,}"
    else:
        return []
    before, after = plain_text(source), plain_text(translated)
    prose = after
    for start, end, _ in reversed(immutable_spans(after)):
        prose = prose[:start] + prose[end:]
    words = re.findall(pattern, prose)
    if len(words) < 8 or sum(map(len, words)) < 45:
        return []
    unchanged = before.strip() == after.strip()
    return [
        Issue(
            "untranslated_prose" if unchanged else "remaining_source_text",
            "Абзац залишився мовою оригіналу."
            if unchanged
            else "Частина тексту може залишатися мовою оригіналу; перевірте цей фрагмент.",
            segment_id,
            "warning",
        )
    ]
