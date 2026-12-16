"""Conservative input signals. A signal never authorizes an application write."""

import re
import unicodedata


_OPERATION = re.compile(
    r"(?iu)^(?:(?:please|kindly|then|can you|could you|would you|will you|i need you to|"
    r"i want you to|لو سمحت|من فضلك|يرجى|هل يمكنك|اريد منك|اريد ان)\s+)*"
    r"(create|add|save|record|schedule|book|reschedule|move|put|update|change|edit|rename|"
    r"delete|remove|send|prepare|انشئ|انشاء|اضف|احفظ|سجل|جدول|حدد|انقل|ضع|حدث|عدل|غير|"
    r"احذف|ازل|ارسل|جهز|حضر|اعد)\b"
)
_OPERATION_TARGET = re.compile(
    r"(?iu)\b(?:notes?|events?|appointments?|meetings?|reminders?|calendar|contacts?|drafts?|"
    r"e-?mails?|(?:ال)?(?:ملاحظ(?:ة|ات)|احداث|حدثا?|مواعيد|موعدا?|اجتماعا?|تقويم|مفكرة|تذكيرا?|"
    r"جهات? اتصال|مسود(?:ة|ات)|بريدا?|ايميل))\b"
)
_CLAUSE = re.compile(
    r"[;؛\n]+|(?i:\s+(?:and(?: then)?|then|ثم|وبعدها)\s+)"
    r"|\s+و(?=(?:انشئ|اضف|احفظ|سجل|جدول|حدث|عدل|غير|احذف|ارسل|جهز)\b)"
)
_GENERIC_REQUESTS = {
    "do it", "go ahead", "make the change", "make those changes", "proceed", "apply it",
    "نفذ", "نفذها", "نفذ ذلك", "نفذ التغيير", "تابع", "اعملها", "عدلها", "احفظها", "احذفه",
}


def operation_intent(user_text):
    """Recognize common action requests for outcome display, including compound requests."""
    text = unicodedata.normalize("NFKC", user_text).casefold()
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.translate(str.maketrans("أإآٱـ", "اااا "))
    for clause in _CLAUSE.split(text):
        clause = " ".join(clause.split()).strip(" .!?؟،,:")
        if clause in _GENERIC_REQUESTS:
            return "ambiguous"
        if match := _OPERATION.match(clause):
            target = clause[match.end():].strip()
            if _OPERATION_TARGET.search(clause) or match[1] in {"schedule", "reschedule", "جدول"} and target:
                return "operation"
            if target in {"", "it", "this", "that", "them", "the record", "هذا", "ذلك", "السجل"}:
                return "ambiguous"
    return "conversation"


_WEATHER_REQUEST = re.compile(
    r"(?i)(?:(?:please\s+)?(?:(?:check|show me|tell me|look up)\s+(?:the\s+)?"
    r"|(?:what is|what's|how is|how's)\s+the\s+)?(?:current\s+)?weather(?:\s+like)?"
    r"(?:\s+(?:in|for|at)\s+(?P<english>.+))?"
    r"|(?:(?:ما(?: هو| هي)?|كيف|أخبرني عن|تحقق من|اعرض)\s+)?(?:حالة\s+)?(?:الطقس|الجو)"
    r"(?:\s+في\s+(?P<arabic>.+))?)"
)
_WEATHER_FOLLOWUP = re.compile(r"(?i)(?:(?:and in|what about in|how about in)\s+|وفي\s+|وماذا عن الطقس في\s+)(.+)")
_WEATHER_LOCATION = re.compile(r"(?i)(?:in|في)\s+(.+)")
_CITY_NON_LOCATION = {
    "and", "or", "then", "also", "please", "today", "tomorrow", "attachment", "document",
    "here", "there", "it", "now", "city", "و", "أو", "ثم", "هناك", "هنا", "المدينة", "غدا", "اليوم",
    "المرفق", "الملف", "المستند",
}


def _single_line(text):
    if any(not char.isprintable() for char in text):
        return ""
    return " ".join(unicodedata.normalize("NFC", text).split()).rstrip(".!?؟")


def _city_name(text):
    city = re.sub(r"(?i)\s+(?:today|right now|اليوم|الآن)$", "", text).strip()
    words = city.split()
    if not 1 <= len(city) <= 80 or not 1 <= len(words) <= 7:
        return None
    if any(word.casefold() in _CITY_NON_LOCATION for word in words):
        return None
    if not all(char in " -'’." or unicodedata.category(char)[0] in "LM" for char in city):
        return None
    return city if any(char.isalpha() for char in city) else None


def weather_request(user_text, previous_user_text=""):
    """Return a weather-topic flag and a city quoted from this turn only."""
    text = _single_line(user_text)
    if match := _WEATHER_REQUEST.fullmatch(text):
        return True, _city_name(match["english"] or match["arabic"] or "")
    previous = _WEATHER_REQUEST.fullmatch(_single_line(previous_user_text))
    if previous:
        if match := _WEATHER_FOLLOWUP.fullmatch(text):
            return True, _city_name(match[1])
        if not (previous["english"] or previous["arabic"]) and (match := _WEATHER_LOCATION.fullmatch(text)):
            return True, _city_name(match[1])
    return False, None


def same_weather_city(argument, authorized_city):
    return isinstance(argument, str) and _single_line(argument).casefold() == authorized_city.casefold()
