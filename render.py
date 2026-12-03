import asyncio
import datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import yaml
from jinja2 import Environment, FileSystemLoader
from PIL import Image
from playwright.async_api import async_playwright

BASE_DIR = Path(__file__).resolve().parent
DATA_FILE = BASE_DIR / "data" / "board_data.yaml"
TEMPLATE_DIR = BASE_DIR / "templates"
OUTPUT_DIR = BASE_DIR / "output"

WMO_WEATHER_MAP = {
    0: ("晴朗", "☀"),
    1: ("大部晴朗", "🌤"),
    2: ("多云", "⛅"),
    3: ("阴天", "☁"),
    45: ("有雾", "🌫"),
    48: ("雾凇", "🌫"),
    51: ("毛毛雨", "🌦"),
    53: ("小雨", "🌦"),
    55: ("密毛毛雨", "🌧"),
    61: ("小雨", "🌧"),
    63: ("中雨", "🌧"),
    65: ("大雨", "⛈"),
    80: ("阵雨", "🌦"),
    81: ("中阵雨", "🌧"),
    82: ("强阵雨", "⛈"),
    95: ("雷阵雨", "⛈"),
}


def load_data() -> dict:
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def fetch_weather(weather_cfg: dict) -> dict:
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": weather_cfg["latitude"],
        "longitude": weather_cfg["longitude"],
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "timezone": weather_cfg.get("timezone", "auto"),
        "forecast_days": 3,
    }
    try:
        resp = httpx.get(url, params=params, timeout=15.0)
        resp.raise_for_status()
        raw = resp.json()
        cur = raw["current"]
        daily = raw["daily"]
        desc, icon = WMO_WEATHER_MAP.get(cur["weather_code"], ("多云", "⛅"))

        forecast = []
        for i in range(1, min(3, len(daily["time"]))):
            f_desc, f_icon = WMO_WEATHER_MAP.get(daily["weather_code"][i], ("多云", "⛅"))
            forecast.append({
                "date": daily["time"][i][5:],
                "desc": f_desc,
                "icon": f_icon,
                "min": round(daily["temperature_2m_min"][i]),
                "max": round(daily["temperature_2m_max"][i]),
            })

        return {
            "city": weather_cfg["city_name"],
            "temp": round(cur["temperature_2m"]),
            "humidity": cur["relative_humidity_2m"],
            "wind": round(cur["wind_speed_10m"]),
            "desc": desc,
            "icon": icon,
            "today_min": round(daily["temperature_2m_min"][0]),
            "today_max": round(daily["temperature_2m_max"][0]),
            "rain_prob": daily["precipitation_probability_max"][0],
            "forecast": forecast,
        }
    except Exception:
        return {
            "city": weather_cfg["city_name"],
            "temp": "--",
            "humidity": "--",
            "wind": "--",
            "desc": "获取失败",
            "icon": "⚠",
            "today_min": "--",
            "today_max": "--",
            "rain_prob": "--",
            "forecast": [],
        }


def compute_countdowns(dates_cfg: list, tz_name: str) -> list:
    tz = ZoneInfo(tz_name)
    today = datetime.datetime.now(tz).date()
    results = []

    for item in dates_cfg:
        target = datetime.date.fromisoformat(str(item["date"]))
        if item.get("yearly", False):
            target = target.replace(year=today.year)
            if target < today:
                target = target.replace(year=today.year + 1)

        delta = (target - today).days
        if delta < 0:
            continue

        if delta == 0:
            label, urgent = "就是今天", True
        elif delta == 1:
            label, urgent = "明天", True
        else:
            label, urgent = f"还有 {delta} 天", delta <= 7

        results.append({
            "title": item["title"],
            "target_str": target.strftime("%m月%d日"),
            "days": delta,
            "label": label,
            "urgent": urgent,
        })

    results.sort(key=lambda x: x["days"])
    return results


async def render_pages():
    data = load_data()
    tz_name = data["weather"].get("timezone", "Pacific/Auckland")
    now = datetime.datetime.now(ZoneInfo(tz_name))

    weather = fetch_weather(data["weather"])
    countdowns = compute_countdowns(data.get("important_dates", []), tz_name)

    # 给每条待办和采购项分配稳定的索引 idx，方便触控回传定位
    todos = []
    for idx, t in enumerate(data.get("todos", [])):
        item = dict(t)
        item["idx"] = idx
        todos.append(item)

    shopping_list = []
    for idx, s in enumerate(data.get("shopping_list", [])):
        item = dict(s)
        item["idx"] = idx
        shopping_list.append(item)

    pinned_todos = [t for t in todos if t.get("pin", False) and not t.get("done", False)][:5]
    if not pinned_todos:
        pinned_todos = [t for t in todos if not t.get("done", False)][:5]

    base_css = (TEMPLATE_DIR / "base.css").read_text(encoding="utf-8")

    context = {
        "base_css": base_css,
        "now_date": now.strftime("%Y年%m月%d日"),
        "now_weekday": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][now.weekday()],
        "updated_at": now.strftime("%H:%M"),
        "weather": weather,
        "countdowns": countdowns[:4],
        "pinned_todos": pinned_todos,
        "all_todos": todos,
        "shopping_list": shopping_list,
        "recipe": data.get("recipe", {}),
    }

    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)))
    pages = [
        ("page1_home.html", "page1.png", 1, "主页概览"),
        ("page2_recipe.html", "page2.png", 2, "今日菜谱"),
        ("page3_lists.html", "page3.png", 3, "完整清单"),
    ]

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    width = data["screen"]["width"]
    height = data["screen"]["height"]

    layout_meta = {
        "screen": {"width": width, "height": height},
        "updated_at": now.isoformat(),
        "pages": {},
    }

    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)

        for tpl_name, out_name, page_num, page_title in pages:
            html_content = env.get_template(tpl_name).render(
                **context,
                page_num=page_num,
                total_pages=len(pages),
                page_title=page_title,
            )
            await page.set_content(html_content, wait_until="load")

            # 自动提取所有可点击热区的坐标（给 Kindle 触摸脚本使用）
            hotspots = []
            elements = await page.query_selector_all("[data-action]")
            for el in elements:
                box = await el.bounding_box()
                if box:
                    hotspots.append({
                        "action": await el.get_attribute("data-action"),
                        "index": int(await el.get_attribute("data-index") or -1),
                        "done": (await el.get_attribute("data-done")) == "true",
                        "rect": {
                            "x": round(box["x"]),
                            "y": round(box["y"]),
                            "w": round(box["width"]),
                            "h": round(box["height"]),
                        },
                    })

            layout_meta["pages"][str(page_num)] = {
                "image": out_name,
                "hotspots": hotspots,
            }

            raw_png = OUTPUT_DIR / f"_raw_{out_name}"
            await page.screenshot(path=str(raw_png))

            final_png = OUTPUT_DIR / out_name
            with Image.open(raw_png) as img:
                gray = img.convert("L")
                gray.save(final_png, format="PNG", optimize=True)

            raw_png.unlink(missing_ok=True)
            print(f"[OK] Rendered {final_png} (hotspots: {len(hotspots)})")

        await browser.close()

    meta_file = OUTPUT_DIR / "layout_meta.json"
    meta_file.write_text(json.dumps(layout_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[OK] Exported touch map -> {meta_file}")


if __name__ == "__main__":
    asyncio.run(render_pages())