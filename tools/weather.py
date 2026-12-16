import logging
from dataclasses import dataclass
from math import isfinite
import unicodedata

import requests
from langchain.tools import tool

from tools.chat_support import ToolOutcome, tool_result

logger = logging.getLogger(__name__)

# مهلة الانتظار لطلبات الشبكة (بالثواني) حتى لا يعلق التطبيق إلى أجل غير مسمى
REQUEST_TIMEOUT = 10

# ترميز حالات الطقس (WMO weather codes) التي يعيدها Open-Meteo في current_weather.weathercode
WEATHER_CODE_DESCRIPTIONS = {
    0: "صحو",
    1: "صحو غالباً",
    2: "غائم جزئياً",
    3: "غائم",
    45: "ضباب",
    48: "ضباب متجمد",
    51: "رذاذ خفيف",
    53: "رذاذ",
    55: "رذاذ كثيف",
    56: "رذاذ متجمد خفيف",
    57: "رذاذ متجمد",
    61: "مطر خفيف",
    63: "مطر",
    65: "مطر غزير",
    66: "مطر متجمد خفيف",
    67: "مطر متجمد",
    71: "ثلج خفيف",
    73: "ثلج",
    75: "ثلج كثيف",
    77: "حبيبات ثلجية",
    80: "زخات مطر خفيفة",
    81: "زخات مطر",
    82: "زخات مطر عنيفة",
    85: "زخات ثلج خفيفة",
    86: "زخات ثلج",
    95: "عاصفة رعدية",
    96: "عاصفة رعدية مع برد خفيف",
    99: "عاصفة رعدية مع برد",
}

_ENGLISH_CODES = {
    0: "clear", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "rime fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    56: "light freezing drizzle", 57: "freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
    66: "light freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
    77: "snow grains", 80: "light rain showers", 81: "rain showers", 82: "heavy rain showers",
    85: "light snow showers", 86: "heavy snow showers", 95: "thunderstorm",
    96: "thunderstorm with light hail", 99: "thunderstorm with heavy hail",
}
_MESSAGES = {
    "weather_location_missing": ("Specify a city for the weather lookup.", "حدّد مدينة للاستعلام عن الطقس."),
    "weather_location_unknown": ("The weather service could not verify that location.", "لم تتحقّق خدمة الطقس من الموقع."),
    "weather_timeout": ("The weather service timed out.", "انتهت مهلة الاتصال بخدمة الطقس."),
    "weather_network": ("Could not reach the weather service.", "تعذّر الاتصال بخدمة الطقس."),
    "weather_access": ("The weather provider did not allow access. Check the service configuration.", "رفض مزوّد الطقس الوصول. تحقّق من إعداد الخدمة."),
    "weather_rate_limit": ("The weather service rate limit was reached. Try again later.", "بلغت خدمة الطقس حد الطلبات. حاول لاحقًا."),
    "weather_provider": ("The weather provider returned an error. Try again later.", "أعادت خدمة الطقس خطأً. حاول لاحقًا."),
    "weather_invalid_data": ("The weather service returned incomplete or invalid data.", "أعادت خدمة الطقس بيانات ناقصة أو غير صالحة."),
}


def weather_message(code, arabic=False):
    return _MESSAGES[code][arabic] if code in _MESSAGES else None


@dataclass(frozen=True)
class WeatherReading:
    city: str
    temperature: float
    windspeed: float
    code: int

    def text(self, arabic=False):
        if arabic:
            description = WEATHER_CODE_DESCRIPTIONS.get(self.code, "غير محدد")
            return f"الطقس في {self.city}: {self.temperature:g}°C، {description}، الرياح {self.windspeed:g} كم/س."
        description = _ENGLISH_CODES.get(self.code, "conditions unavailable")
        return f"Weather in {self.city}: {self.temperature:g}°C, {description}, wind {self.windspeed:g} km/h."


def _number(value):
    return type(value) in {int, float} and isfinite(value)


@tool(response_format="content_and_artifact")
def get_weather(city: str) -> tuple[str, ToolOutcome | WeatherReading]:
    """Get current weather and temperature for a city."""
    city = city.strip()
    arabic = any(unicodedata.bidirectional(char) == "AL" for char in city)

    def failed(code):
        return tool_result(weather_message(code, arabic), ok=False, error_code=code)

    if not city:
        return failed("weather_location_missing")
    normalized = "".join(char for char in city.casefold() if unicodedata.category(char) != "Mn")
    gaza = normalized in {"gaza", "gaza city", "gaza strip", "غزة", "مدينة غزة", "قطاع غزة"}
    try:
        # 1. تحويل اسم المدينة إلى إحداثيات (Geo-coding)
        # نمرر الاسم عبر params ليقوم requests بالترميز الصحيح (مسافات/عربي/ترميز URL)
        geo_res = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": "Gaza" if gaza else city, "count": 5 if gaza else 1, "language": "en", "format": "json",
                    **({"countryCode": "PS"} if gaza else {})},
            timeout=REQUEST_TIMEOUT,
        )
        geo_res.raise_for_status()
        geo_data = geo_res.json()

        if not isinstance(geo_data, dict) or geo_data.get("error"):
            return failed("weather_invalid_data")
        results = geo_data.get("results", [])
        if not isinstance(results, list):
            return failed("weather_invalid_data")
        if not results:
            return failed("weather_location_unknown")
        if gaza:
            results = [item for item in results if isinstance(item, dict) and item.get("country_code") == "PS"]
            if not results:
                return failed("weather_location_unknown")
        first = results[0] if isinstance(results[0], dict) else {}
        lat = first.get("latitude")
        lon = first.get("longitude")
        if not _number(lat) or not _number(lon) or not -90 <= lat <= 90 or not -180 <= lon <= 180:
            return failed("weather_invalid_data")

        # 2. جلب بيانات الطقس باستخدام الإحداثيات
        weather_res = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={"latitude": lat, "longitude": lon, "current_weather": "true"},
            timeout=REQUEST_TIMEOUT,
        )
        weather_res.raise_for_status()
        weather_data = weather_res.json()

        current = weather_data.get("current_weather") if isinstance(weather_data, dict) else None
        if not isinstance(current, dict):
            return failed("weather_invalid_data")

        temp = current.get("temperature")
        windspeed = current.get("windspeed")
        code = current.get("weathercode")
        if not _number(temp) or not _number(windspeed) or windspeed < 0 or type(code) is not int:
            return failed("weather_invalid_data")
        reading = WeatherReading(city, temp, windspeed, code)
        return reading.text(arabic), reading

    except requests.exceptions.Timeout:
        return failed("weather_timeout")
    except requests.exceptions.ConnectionError:
        return failed("weather_network")
    except requests.exceptions.HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        logger.warning("Weather service returned an HTTP error status=%s", status)
        if status == 429:
            return failed("weather_rate_limit")
        if status in {401, 403}:
            return failed("weather_access")
        return failed("weather_provider")
    except (ValueError, OverflowError):
        return failed("weather_invalid_data")
    except requests.exceptions.RequestException:
        return failed("weather_network")
