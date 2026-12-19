import threading
import time
import json
import re
import io
import os
import hashlib
import html
from urllib.parse import urljoin, quote
import requests
import telebot
telebot.apihelper.CONNECT_TIMEOUT = 30
telebot.apihelper.READ_TIMEOUT = 60
from datetime import datetime

PROXIES = None

BOT_TOKEN = os.getenv("BOT_TOKEN", "PUT_NEW_TOKEN_HERE")
bot = telebot.TeleBot(BOT_TOKEN)

BOT_USERNAME = None


def safe_answer(call_id, text=None, show_alert=False):
    """Отвечает на нажатие кнопки и не падает, если Telegram считает запрос устаревшим."""
    try:
        bot.answer_callback_query(call_id, text, show_alert=show_alert)
    except Exception as e:
        print(f"DEBUG - answer_callback_query не удался: {e}")


COOKIES = {
    "i18n_redirected": "ru",
    "filters:/admin/complaints:region": "%5B%22ru%22%5D",
    "filters:/admin/complaints:server": "%7B%22ru%22%3A%5B33%5D%7D",
}

COOKIE_FILE = os.path.expanduser(os.getenv("COOKIE_FILE", "~/grnd_sid.txt"))
_cookie_file_mtime = 0
_last_cookie_alert = 0


def refresh_cookies_from_file():
    """Подхватывает куки из COOKIE_FILE, если файл появился или изменился."""
    global _cookie_file_mtime
    try:
        mtime = os.path.getmtime(COOKIE_FILE)
        if mtime == _cookie_file_mtime:
            return
        with open(COOKIE_FILE, encoding='utf-8') as f:
            raw = f.read().strip()
    except OSError:
        return
    if not raw:
        return
    _cookie_file_mtime = mtime

    if raw.lower().startswith('cookie:'):
        raw = raw[7:].strip()
    if ';' in raw or raw.startswith(('grnd_sid=', 'i18n_redirected=', 'filters:')):
        for part in raw.split(';'):
            if '=' in part:
                key, value = part.strip().split('=', 1)
                if key:
                    COOKIES[key] = value
    else:
        COOKIES['grnd_sid'] = raw
    print("🔑 Куки обновлены из файла")


def alert_cookie_expired(reason):
    """Пишет админу, что куки устарел. Не чаще раза в 30 минут."""
    global _last_cookie_alert
    if time.time() - _last_cookie_alert < 1800:
        return
    _last_cookie_alert = time.time()
    try:
        bot.send_message(
            ADMIN_ID,
            f"🔑 Сайт не принимает куки ({reason}). "
            f"Положи новое значение grnd_sid в файл {COOKIE_FILE} — перезапускать бота не нужно."
        )
    except Exception as e:
        print(f"DEBUG - Не удалось сообщить про устаревшие куки: {e}")


HEADERS = {
    'accept': 'application/json, text/plain, */*',
    'user-agent': 'Mozilla/5.0 (Linux; Android 12; Xiaomi 12T) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Mobile Safari/537.36',
    'Referer': 'https://grnd.gg/admin/complaints',
    'Origin': 'https://grnd.gg',
    'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7',
    'Cache-Control': 'no-cache',
    'Accept-Encoding': 'gzip, deflate, br',
    'Sec-Fetch-Dest': 'empty',
    'Sec-Fetch-Mode': 'cors',
    'Sec-Fetch-Site': 'same-origin',
    'Sec-Ch-Ua': '"Chromium";v="139", "Not;A=Brand";v="99"',
    'Sec-Ch-Ua-Mobile': '?1',
    'Sec-Ch-Ua-Platform': '"Android"',
}

URL = "https://grnd.gg/api/admin/complaints"

DETAIL_URL_TEMPLATE = "https://grnd.gg/api/admin/complaints/ru/{id}"

ADMINS_URL = "https://grnd.gg/api/admin/admins"


CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL", "120"))

NO_IMAGES = os.getenv("NO_IMAGES", "") == "1"

HIDE_COMMENT = os.getenv("HIDE_COMMENT", "") == "1"

IMAGE_MODE = os.getenv("IMAGE_MODE", "url").lower()

PENDING_POST_INTERVAL = 3600

ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

GROUP_CHAT_ID = int(os.getenv("GROUP_CHAT_ID", "0"))

IS_RUNNING = False

SEEN_IDS = set()

OPEN_COMPLAINT_IDS = set()

COMMENT_SEEN = {}

WAITING_SEEN = {}

NO_COMMENT_SEEN = {}

LAST_COMMENT_STATUS = "ещё не проверял"
LAST_WAITING_STATUS = "ещё не проверял"
LAST_NO_COMMENT_STATUS = "ещё не проверял"

LAST_CHECK_TIME = None
LAST_CHECK_STATUS = "Проверок ещё не было"

PENDING_CLOSE = {}

PENDING_CONFIRM = {}

PUNISHMENT_LABELS = {
    'warn': 'Предупреждение',
    'mute': 'Блокировка чата',
    'jail': 'Jail',
    'ban': 'Блокировка аккаунта',
}

PUNISHMENT_LABELS_GEN = {
    'warn': 'Предупреждения',
    'mute': 'Блокировки чата',
    'jail': 'Jail',
    'ban': 'Блокировки аккаунта',
}

PUNISHMENT_DURATIONS = {
    'mute': [10, 15, 30, 60, 90, 120, 180],
    'jail': [30, 60],
    'ban': [3, 5, 7, 10, 20, 31],
}

OFF_COMMANDS = {
    'warn': '/Offwarn',
    'mute': '/offmute',
    'jail': '/Offjail',
    'ban': '/Offban',
}

ADMIN_TAG = "nickname"

COMPLAINT_LINKS = {}

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "complaint_state.json")
STATE_KEEP = 300
_STATE_LAST_SAVED = ""
_STATE_LOCK = threading.Lock()


def _id_key(cid):
    try:
        return int(cid)
    except (TypeError, ValueError):
        return 0


def load_state():
    """Читает COMPLAINT_LINKS и COMMENT_SEEN из файла (если он есть)."""
    global _STATE_LAST_SAVED
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = f.read()
        data = json.loads(raw)
        links = data.get("links") or {}
        seen = data.get("comment_seen") or {}
        if isinstance(links, dict):
            COMPLAINT_LINKS.update({str(k): v for k, v in links.items() if isinstance(v, dict)})
        if isinstance(seen, dict):
            COMMENT_SEEN.update({str(k): str(v) for k, v in seen.items()})
        _STATE_LAST_SAVED = raw
        print(f"💾 Состояние загружено: жалоб в памяти {len(COMPLAINT_LINKS)}")
    except FileNotFoundError:
        pass
    except Exception as e:
        print(f"DEBUG - Не удалось прочитать {STATE_FILE}: {e}")


def save_state():
    """Сохраняет состояние в файл, только если оно изменилось."""
    global _STATE_LAST_SAVED
    with _STATE_LOCK:
        try:
            keep = set(sorted(COMPLAINT_LINKS, key=_id_key, reverse=True)[:STATE_KEEP])
            for cid in list(COMPLAINT_LINKS):
                if cid not in keep:
                    COMPLAINT_LINKS.pop(cid, None)
            for cid in list(COMMENT_SEEN):
                if cid not in keep:
                    COMMENT_SEEN.pop(cid, None)
            raw = json.dumps({"links": COMPLAINT_LINKS, "comment_seen": COMMENT_SEEN},
                             ensure_ascii=False, sort_keys=True)
            if raw == _STATE_LAST_SAVED:
                return
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(raw)
            os.replace(tmp, STATE_FILE)
            _STATE_LAST_SAVED = raw
        except Exception as e:
            print(f"DEBUG - Не удалось сохранить {STATE_FILE}: {e}")


ADMIN_DIRECTORY = {}
ADMIN_DIRECTORY_FETCHED_AT = 0
ADMIN_DIRECTORY_TTL = 1800

COMMENT_TAB = os.getenv("COMMENT_TAB", "comment")
WAITING_TAB = os.getenv("WAITING_TAB", "waiting")
NO_COMMENT_TAB = os.getenv("NO_COMMENT_TAB", "no_comment")


def build_url(status='0'):
    """URL ровно как в браузере.
    status: '0' = новые (tab=new), '1' = получен комментарий (tab=comment), '2' = ожидает комментария (tab=waiting),
    '3' = срок вышел без комментария (tab=no_comment)."""
    if status == '0':
        tab = 'new'
    elif status == '1':
        tab = COMMENT_TAB
    elif status == '2':
        tab = WAITING_TAB
    elif status == '3':
        tab = NO_COMMENT_TAB
    else:
        tab = status
    return f"{URL}?tab={tab}&server=%7B%22ru%22:%5B33%5D%7D"


def format_waiting_remaining(deadline_str):
    """Считает оставшееся время до comment_deadline (ДД.ММ.ГГГГ, ЧЧ:ММ:СС)."""
    if not deadline_str:
        return "таймер уточняется"
    try:
        deadline_dt = datetime.strptime(str(deadline_str).strip(), "%d.%m.%Y, %H:%M:%S")
        diff_min = int((deadline_dt - datetime.now()).total_seconds() // 60)
        if diff_min <= 0:
            return "время вышло"
        hours, mins = divmod(diff_min, 60)
        if hours:
            return f"осталось ~{hours} ч {mins} мин ({diff_min} мин)"
        return f"осталось ~{diff_min} мин"
    except Exception:
        return f"до {deadline_str}"


def fetch_complaints(retry_count=10, delay=1, status='0'):
    if status == '1' and not COMMENT_TAB:
        return None
    if status == '2' and not WAITING_TAB:
        return None
    refresh_cookies_from_file()
    for attempt in range(retry_count + 1):
        try:
            response = requests.get(
                build_url(status),
                cookies=COOKIES,
                headers=HEADERS,
                proxies=PROXIES,
                timeout=30
            )

            print(f"DEBUG - Попытка {attempt}, status={status}, HTTP: {response.status_code}")

            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError:
                    alert_cookie_expired("ответ не JSON, похоже на страницу входа")
                    return None

            if response.status_code in (401, 403):
                alert_cookie_expired(f"HTTP {response.status_code}")
                print(f"DEBUG - Доступ закрыт, HTTP {response.status_code} (куки устарел?)")
                return None

            if response.status_code == 404:
                alert_cookie_expired("HTTP 404: кука устарела или сменился адрес API")
                print("DEBUG - HTTP 404 (кука устарела или сменился адрес API)")
                return None

            if response.status_code in (424, 500, 502, 503, 504):
                time.sleep(delay * attempt)
                continue

            print(f"DEBUG - Ошибка (Response: {response.text[:300]})")
            return None

        except Exception as e:
            print(f"DEBUG - Ошибка (Попытка {attempt}: {e})")
            time.sleep(delay * attempt)

    print("DEBUG - Все попытки исчерпаны")
    return None


def fetch_admins():
    """Запрашивает список админов сервера. Возвращает {ник: adminLevel} или None при ошибке."""
    try:
        response = requests.get(
            ADMINS_URL,
            params={'server': '{"ru":[33]}'},
            cookies=COOKIES,
            headers=HEADERS,
            proxies=PROXIES,
            timeout=10
        )
        if response.status_code != 200:
            print(f"DEBUG - Список админов: статус {response.status_code}")
            return None

        data = response.json()
        admins_list = data.get('data', [])
        return {a.get('name'): a.get('adminLevel') for a in admins_list if a.get('name')}

    except Exception as e:
        print(f"DEBUG - Ошибка при получении списка админов: {e}")
        return None


def get_admin_directory():
    global ADMIN_DIRECTORY, ADMIN_DIRECTORY_FETCHED_AT

    now = time.time()
    if not ADMIN_DIRECTORY or (now - ADMIN_DIRECTORY_FETCHED_AT) > ADMIN_DIRECTORY_TTL:
        fresh = fetch_admins()
        if fresh is not None:
            ADMIN_DIRECTORY = fresh
            ADMIN_DIRECTORY_FETCHED_AT = now

    return ADMIN_DIRECTORY


def admin_badge(name):
    if name in get_admin_directory():
        return " 🛡 <i>Админ</i>"
    return ""


def _comment_to_text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for k in ('text', 'comment', 'message', 'body', 'content'):
            v = value.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ''
    if isinstance(value, list):
        parts = [_comment_to_text(v) for v in value]
        return "\n".join(p for p in parts if p)
    return ''


_SKIP_KEY_PARTS = ('date', 'time', 'image', 'photo', 'file', 'attach', 'count', 'author', 'user', 'name', 'deadline')
_ISO_DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}')


def extract_comment(obj):
    if not isinstance(obj, dict):
        return ''
    parts = []
    for key, value in obj.items():
        key_l = str(key).lower()
        if 'comment' not in key_l:
            continue
        if any(bad in key_l for bad in _SKIP_KEY_PARTS) or key_l.endswith('at') or key_l.endswith('id'):
            continue
        text = _comment_to_text(value)
        if not text or text in ('[]', '{}', 'null', 'None') or _ISO_DATE_RE.match(text):
            continue
        parts.append(text)
    return "\n\n".join(parts)


_URL_RE = re.compile(r"https?://[^\s\"'<>\\\[\],]+")
VIDEO_FIELDS = ('videos', 'video', 'video_links', 'videoLinks', 'video_urls', 'videoUrls')


def extract_videos(detail):
    if not isinstance(detail, dict):
        return []
    keys = [k for k in VIDEO_FIELDS if k in detail]
    keys += [k for k in detail if 'video' in str(k).lower() and k not in keys]
    videos = []

    def collect(value):
        if isinstance(value, str):
            for url in _URL_RE.findall(value.replace('\\/', '/')):
                url = url.rstrip('.,);')
                if url not in videos:
                    videos.append(url)
        elif isinstance(value, (list, tuple)):
            for v in value:
                collect(v)
        elif isinstance(value, dict):
            for v in value.values():
                collect(v)

    for key in keys:
        collect(detail.get(key))
    return videos


def fetch_complaint_detail(complaint_id, retry_count=3):
    empty = {'images': [], 'rules': None, 'text': None, 'from_user_name': None, 'to_user_name': None,
             'createdAt': None, 'admin_name': None, 'answer_date': None, 'answer': None,
             'comment': '', 'raw_keys': [], 'videos': []}

    data = None
    for attempt in range(retry_count):
        try:
            response = requests.get(
                DETAIL_URL_TEMPLATE.format(id=complaint_id),
                cookies=COOKIES,
                headers=HEADERS,
                proxies=PROXIES,
                timeout=15
            )
            if response.status_code != 200:
                print(f"DEBUG - Детали жалобы #{complaint_id}: статус {response.status_code}")
                return empty

            data = response.json()
            break

        except Exception as e:
            print(f"DEBUG - Детали жалобы #{complaint_id}, попытка {attempt + 1}/{retry_count} не удалась: {e}")
            if attempt < retry_count - 1:
                time.sleep(2)

    if data is None:
        return empty

    try:
        if isinstance(data, list) and data:
            detail = data[0]
        elif isinstance(data, dict):
            detail = data
        else:
            return empty

        images_raw = detail.get('images')
        images_list = []
        if images_raw:
            if isinstance(images_raw, str):
                try:
                    images_list = json.loads(images_raw)
                except json.JSONDecodeError:
                    images_list = []
            else:
                images_list = images_raw

        images_list = images_list if isinstance(images_list, list) else []
        videos = extract_videos(detail)
        description = detail.get('text') or ''
        videos = [v for v in videos if v not in description]

        return {
            'images': images_list,
            'videos': videos,
            'rules': detail.get('rules'),
            'text': detail.get('text'),
            'from_user_name': detail.get('from_user_name'),
            'to_user_name': detail.get('to_user_name'),
            'createdAt': detail.get('createdAt'),
            'admin_name': detail.get('admin_name'),
            'answer_date': detail.get('answer_date'),
            'answer': detail.get('answer'),
            'comment': extract_comment(detail),
            'raw_keys': sorted(str(k) for k in detail.keys()),
        }

    except Exception as e:
        print(f"DEBUG - Ошибка при получении деталей жалобы #{complaint_id}: {e}")
        return empty


def check_already_closed(complaint_id):
    detail = fetch_complaint_detail(complaint_id)
    return bool(detail.get('answer_date')), detail


def close_complaint(complaint_id, answer_text, retry_count=3):
    last_error = None
    for attempt in range(retry_count):
        try:
            response = requests.put(
                URL,
                json={
                    "region": "ru",
                    "id": int(complaint_id),
                    "answer": answer_text,
                },
                cookies=COOKIES,
                headers={**HEADERS, 'Content-Type': 'application/json'},
                proxies=PROXIES,
                timeout=20
            )
            if response.status_code == 200:
                admin_name = None
                try:
                    admin_name = response.json().get('admin_name')
                except Exception:
                    pass
                if not admin_name:
                    try:
                        time.sleep(1)
                        admin_name = fetch_complaint_detail(complaint_id).get('admin_name')
                    except Exception:
                        pass
                return True, None, admin_name
            return False, f"статус {response.status_code}: {response.text[:200]}", None
        except Exception as e:
            last_error = str(e)
            print(f"DEBUG - close_complaint попытка {attempt + 1}/{retry_count} не удалась: {e}")
            if attempt < retry_count - 1:
                time.sleep(2)

    return False, last_error, None


def video_links_html(videos):
    if not videos:
        return "🎬 <b>Видео:</b> нет"
    if len(videos) == 1:
        return f"🎬 <b>Видео:</b> есть — <a href='{html.escape(videos[0], quote=True)}'>открыть</a>"
    links = " · ".join(f"<a href='{html.escape(url, quote=True)}'>{i + 1}</a>" for i, url in enumerate(videos))
    return f"🎬 <b>Видео:</b> есть — {links}"


def format_complaint_message(complaint, full_text=None, rules=None, images=None, videos=None):
    text_to_show = full_text or complaint.get('text') or 'Не указан'

    msg = "🆕 <b>НОВАЯ ЖАЛОБА!</b>\n\n"
    msg += f"<b>Номер:</b> <code>#{complaint.get('id')}</code>\n"
    msg += f"<b>Время:</b> {complaint.get('createdAt', 'Не указано')}\n"
    from_name = complaint.get('from_user_name', 'Неизвестно')
    to_name = complaint.get('to_user_name', 'Неизвестно')
    msg += f"<b>От:</b> <code>{from_name}</code>{admin_badge(from_name)}\n"
    msg += f"<b>На:</b> <code>{to_name}</code>{admin_badge(to_name)}\n"
    if rules:
        msg += f"<b>Код правила:</b> {rules}\n"
    msg += "\n"
    msg += f"<b>Описание жалобы:</b>\n{text_to_show[:700]}\n\n"
    msg += f"🔗 <a href='https://grnd.gg/admin/complaints/ru/{complaint.get('id')}'>Открыть жалобу</a>\n"

    if images:
        if len(images) == 1:
            msg += f"🖼 <a href='{images[0]}'>Ссылка на изображение</a>"
        else:
            links = " · ".join(f"<a href='{url}'>{i + 1}</a>" for i, url in enumerate(images))
            msg += f"🖼 Ссылки на изображения: {links}"

    msg = msg.rstrip("\n") + "\n" + video_links_html(videos)

    return msg.rstrip()


def _image_ext(data):
    if data[:3] == b'\xff\xd8\xff':
        return 'jpg'
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'webp'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'gif'
    if data[4:8] == b'ftyp':
        return 'heic'
    return 'jpg'


def download_complaint_images(images):
    files = []
    try:
        for index, image_url in enumerate(images):
            image_url = urljoin("https://grnd.gg/", str(image_url))
            response = requests.get(
                image_url,
                cookies=COOKIES,
                headers=HEADERS,
                proxies=PROXIES,
                timeout=20,
            )
            response.raise_for_status()

            content_type = response.headers.get("Content-Type", "").lower()
            if not content_type.startswith("image/"):
                raise ValueError(
                    f"По ссылке #{index + 1} пришёл не файл изображения "
                    f"(Content-Type: {content_type or 'не указан'})"
                )

            image_data = response.content
            image_file = io.BytesIO(image_data)
            image_file.name = f"complaint_{index + 1}.{_image_ext(image_data)}"
            image_file.seek(0)
            files.append(image_file)
        return files
    except Exception:
        for image_file in files:
            image_file.close()
        raise


def send_images_by_url(chat_id, images, caption):
    urls = [urljoin("https://grnd.gg/", str(u)) for u in images]
    if len(urls) == 1:
        bot.send_photo(chat_id, urls[0], caption=caption, parse_mode="HTML")
        return
    for start in range(0, len(urls), 10):
        chunk = urls[start:start + 10]
        media = []
        for offset, url in enumerate(chunk):
            item_caption = caption if start == 0 and offset == 0 else None
            media.append(
                telebot.types.InputMediaPhoto(
                    url,
                    caption=item_caption,
                    parse_mode="HTML" if item_caption else None,
                )
            )
        bot.send_media_group(chat_id, media)


def send_complaint_images(chat_id, images, caption):
    if IMAGE_MODE != "upload":
        send_images_by_url(chat_id, images, caption)
        return

    files = download_complaint_images(images)
    try:
        done = 0
        try:
            if len(files) == 1:
                bot.send_photo(chat_id, files[0], caption=caption, parse_mode="HTML")
                return

            for start in range(0, len(files), 10):
                chunk = files[start:start + 10]
                media = []
                for offset, image_file in enumerate(chunk):
                    item_caption = caption if start == 0 and offset == 0 else None
                    media.append(
                        telebot.types.InputMediaPhoto(
                            image_file,
                            caption=item_caption,
                            parse_mode="HTML" if item_caption else None,
                        )
                    )
                bot.send_media_group(chat_id, media)
                done = start + len(chunk)
            return
        except telebot.apihelper.ApiTelegramException as e:
            if e.error_code == 429 or 'caption' in str(e).lower():
                raise
            print(f"DEBUG - Telegram не принял картинки как фото ({e}), пробую по одной / файлом")

        for index in range(done, len(files)):
            image_file = files[index]
            item_caption = caption if index == 0 else None
            parse_mode = "HTML" if item_caption else None
            image_file.seek(0)
            try:
                bot.send_photo(chat_id, image_file, caption=item_caption, parse_mode=parse_mode)
            except telebot.apihelper.ApiTelegramException as e:
                if e.error_code == 429 or 'caption' in str(e).lower():
                    raise
                print(f"DEBUG - Картинка #{index + 1} не принята как фото ({e}), шлю файлом")
                image_file.seek(0)
                bot.send_document(chat_id, image_file, caption=item_caption, parse_mode=parse_mode)
    finally:
        for image_file in files:
            image_file.close()


def send_complaint_context(chat_id, complaint_id, detail=None):
    if detail is None:
        detail = fetch_complaint_detail(complaint_id)

    ctx_from = detail.get('from_user_name', 'Неизвестно')
    ctx_to = detail.get('to_user_name', 'Неизвестно')
    context_text = (
        f"<b>Жалоба <code>#{complaint_id}</code></b>\n"
        f"<b>От:</b> <code>{ctx_from}</code>{admin_badge(ctx_from)}\n"
        f"<b>На:</b> <code>{ctx_to}</code>{admin_badge(ctx_to)}\n"
    )
    if detail.get('rules'):
        context_text += f"<b>Код правила:</b> {detail['rules']}\n"
    context_text += f"\n<b>Описание:</b>\n{detail.get('text') or 'Не указан'}"

    images = detail.get('images') or []
    if images:
        if len(images) == 1:
            context_text += f"\n\n🖼 <a href='{images[0]}'>Ссылка на изображение</a>"
        else:
            links = " · ".join(f"<a href='{url}'>{i + 1}</a>" for i, url in enumerate(images))
            context_text += f"\n\n🖼 Ссылки на изображения: {links}"

    context_text += ("\n" if images else "\n\n") + video_links_html(detail.get('videos'))

    if images:
        try:
            send_complaint_images(chat_id, images, context_text)
        except Exception as e:
            print(f"DEBUG - Не удалось скачать/отправить картинку в личку: {e}")
            bot.send_message(chat_id, context_text, parse_mode='HTML')
    else:
        bot.send_message(chat_id, context_text, parse_mode='HTML')

    return detail


def build_complaint_keyboard(complaint_id):
    keyboard = telebot.types.InlineKeyboardMarkup()
    keyboard.row(
        telebot.types.InlineKeyboardButton("✍️ Вынести вердикт", callback_data=f"write:{complaint_id}"),
        telebot.types.InlineKeyboardButton("⚖️ Наказание", callback_data=f"punish:{complaint_id}"),
    )
    keyboard.row(
        telebot.types.InlineKeyboardButton("❌ Отказ (шаблон)", callback_data=f"rejtpl:{complaint_id}"),
    )
    return keyboard


REJECT_TEMPLATES = {
    'no_video': {
        'label': 'Нет видео-доказательства',
        'text': 'Для жалоб по типу «{blank}» необходимо предоставить фрапс (видео). Загрузите видео на YouTube или другой разрешённый видеохостинг, согласно пункту 1.2.1 ППЖ.',
        'prompt': 'Напиши тип жалобы (например: оскорбление, скам и т.д.)',
    },
    'filing_rules': {
        'label': 'Нарушены правила подачи',
        'text': 'Жалоба не будет рассмотрена из-за нарушения правил подачи жалоб, пункт {blank}.',
        'prompt': 'Напиши номер пункта правил подачи жалоб',
    },
    'video_unavailable': {
        'label': 'Видео недоступно/в модерации',
        'text': (
            'Предоставленная ссылка на видео находится в модерации или недоступна / Google Диск закрыт '
            'и требует запроса доступа. Пожалуйста, отправьте доказательства с открытым доступом, чтобы их '
            'можно было просмотреть без дополнительных запросов разрешения. Также вы можете загрузить видео '
            'на YouTube или Rutube и прикрепить ссылку на него в новой жалобе.'
        ),
        'prompt': None,
    },
    'already_reviewed': {
        'label': 'Уже рассмотрена ранее',
        'text': 'По данному вопросу жалоба уже была рассмотрена ранее. Повторное рассмотрение не требуется.',
        'prompt': None,
    },
    'not_enough_evidence': {
        'label': 'Недостаточно доказательств',
        'text': 'Предоставленных доказательств недостаточно для подтверждения нарушения.',
        'prompt': None,
    },
    'expired': {
        'label': 'Истёк срок давности',
        'text': 'Жалоба подана с нарушением срока давности и не может быть рассмотрена, согласно пункту {blank} ППЖ.',
        'prompt': 'Напиши номер пункта правил (срок давности)',
    },
    'duplicate': {
        'label': 'Дубликат жалобы',
        'text': 'Жалоба является дубликатом ранее поданной жалобы {blank}. Повторное рассмотрение не требуется.',
        'prompt': 'Напиши номер жалобы-оригинала (например: #4100000)',
    },
    'punishment_correct': {
        'label': 'Игрок не нарушает',
        'text': 'Игрок не нарушает правила проекта.',
        'prompt': None,
    },
    'video_mismatch': {
        'label': 'Видео не отражает суть',
        'text': (
            'Предоставленное видео не отражает заявленное нарушение / не содержит момент нарушения. '
            'Жалоба отклонена.'
        ),
        'prompt': None,
    },
}


def build_reject_template_keyboard(complaint_id):
    keyboard = telebot.types.InlineKeyboardMarkup()
    buttons = [
        telebot.types.InlineKeyboardButton(tpl['label'], callback_data=f"rtpl:{complaint_id}:{key}")
        for key, tpl in REJECT_TEMPLATES.items()
    ]
    keyboard.add(*buttons)
    return keyboard


def build_punishment_type_keyboard(complaint_id):
    keyboard = telebot.types.InlineKeyboardMarkup()
    keyboard.row(
        telebot.types.InlineKeyboardButton("Warn", callback_data=f"ptype:{complaint_id}:warn"),
        telebot.types.InlineKeyboardButton("Mute", callback_data=f"ptype:{complaint_id}:mute"),
    )
    keyboard.row(
        telebot.types.InlineKeyboardButton("Jail", callback_data=f"ptype:{complaint_id}:jail"),
        telebot.types.InlineKeyboardButton("Ban", callback_data=f"ptype:{complaint_id}:ban"),
    )
    keyboard.row(
        telebot.types.InlineKeyboardButton("Warn+Jail", callback_data=f"ptype:{complaint_id}:warn_jail"),
        telebot.types.InlineKeyboardButton("Jail+Mute", callback_data=f"ptype:{complaint_id}:jail_mute"),
    )
    return keyboard


def build_duration_keyboard(complaint_id, ptype, unit_override=None, duration_list=None):
    keyboard = telebot.types.InlineKeyboardMarkup()
    unit = unit_override or ('д' if ptype == 'ban' else 'мин')
    durations = duration_list if duration_list is not None else PUNISHMENT_DURATIONS[ptype]
    buttons = [
        telebot.types.InlineKeyboardButton(f"{d} {unit}", callback_data=f"pdur:{complaint_id}:{ptype}:{d}")
        for d in durations
    ]
    keyboard.add(*buttons)
    return keyboard


def build_second_duration_keyboard(complaint_id, jail_duration):
    keyboard = telebot.types.InlineKeyboardMarkup()
    buttons = [
        telebot.types.InlineKeyboardButton(f"{d} мин", callback_data=f"pdur2:{complaint_id}:{jail_duration}:{d}")
        for d in PUNISHMENT_DURATIONS['mute']
    ]
    keyboard.add(*buttons)
    return keyboard


def send_with_retry(func, *args, max_retries=5, **kwargs):
    for attempt in range(max_retries):
        try:
            return func(*args, **kwargs)
        except telebot.apihelper.ApiTelegramException as e:
            if e.error_code == 429:
                wait = None
                try:
                    wait = e.result_json.get('parameters', {}).get('retry_after')
                except Exception:
                    pass
                if wait is None:
                    m = re.search(r'retry after (\d+)', str(e))
                    wait = int(m.group(1)) if m else 30
                print(f"DEBUG - 429 Too Many Requests, жду {wait + 1} сек... (попытка {attempt + 1}/{max_retries})")
                time.sleep(wait + 1)
            else:
                raise
    raise RuntimeError("Не удалось отправить сообщение после нескольких попыток (постоянные 429)")


def send_complaint(chat_id, complaint):
    complaint_id = complaint.get('id')
    detail = fetch_complaint_detail(complaint_id)
    images = detail['images']
    text = format_complaint_message(complaint, full_text=detail['text'], rules=detail['rules'],
                                    images=images, videos=detail.get('videos'))
    keyboard = build_complaint_keyboard(complaint_id)

    if images and not NO_IMAGES:
        try:
            send_complaint_images(chat_id, images, text)
        except Exception as e:
            print(f"DEBUG - Не удалось скачать/отправить картинку(и): {e}")
            bot.send_message(chat_id, text, parse_mode='HTML')
    else:
        bot.send_message(chat_id, text, parse_mode='HTML')

    action_msg = bot.send_message(
        chat_id, f"Действия для жалобы <code>#{complaint_id}</code>:",
        parse_mode='HTML', reply_markup=keyboard
    )

    COMPLAINT_LINKS[str(complaint_id)] = {
        'chat_id': chat_id,
        'action_message_id': action_msg.message_id,
        'from_user_name': complaint.get('from_user_name'),
        'to_user_name': complaint.get('to_user_name'),
    }
    save_state()

    return action_msg.message_id


def group_message_link(chat_id, message_id):
    chat_id_str = str(chat_id)
    if chat_id_str.startswith('-100'):
        internal_id = chat_id_str[4:]
        return f"https://t.me/c/{internal_id}/{message_id}"
    return None


def post_pending_list(announce_empty=True):
    data = fetch_complaints()
    if not data:
        return None

    complaints = list(data.get('complaints', []))
    seen_in_list = {str(c.get('id')) for c in complaints}

    commented_ids = set()
    commented = fetch_complaints(retry_count=2, status='1')
    if commented and isinstance(commented, dict):
        for c in commented.get('complaints', []):
            cid = str(c.get('id'))
            if cid not in seen_in_list:
                complaints.append(c)
                seen_in_list.add(cid)
            commented_ids.add(cid)

    waiting_map = {}
    waiting = fetch_complaints(retry_count=2, status='2')
    if waiting and isinstance(waiting, dict):
        for c in waiting.get('complaints', []):
            cid = str(c.get('id'))
            if cid not in seen_in_list:
                complaints.append(c)
                seen_in_list.add(cid)
            waiting_map[cid] = c.get('comment_deadline')

    no_comment_ids_set = set()
    no_comment_data = fetch_complaints(retry_count=2, status='3')
    if no_comment_data and isinstance(no_comment_data, dict):
        for c in no_comment_data.get('complaints', []):
            cid = str(c.get('id'))
            if cid not in seen_in_list:
                complaints.append(c)
                seen_in_list.add(cid)
            no_comment_ids_set.add(cid)

    if not complaints:
        if announce_empty:
            bot.send_message(GROUP_CHAT_ID, "✅ Висящих жалоб нет — все разобраны.")
        return 0

    complaints.sort(key=lambda c: int(c.get('id', 0)))

    header = f"📋 <b>Висящие жалобы ({len(complaints)}):</b>"
    if commented_ids:
        header += f"\n💬 — получен комментарий: {len(commented_ids)}"
    if waiting_map:
        header += f"\n⏳ — ожидает комментарий: {len(waiting_map)}"
    if no_comment_ids_set:
        header += f"\n🚫 — без комментария (срок вышел): {len(no_comment_ids_set)}"

    entries = []
    for c in complaints:
        cid = str(c.get('id'))
        from_name = c.get('from_user_name', '?')
        to_name = c.get('to_user_name', '?')
        link_info = COMPLAINT_LINKS.get(cid)
        link = group_message_link(link_info['chat_id'], link_info['action_message_id']) if link_info else None
        if not link:
            link = f"https://grnd.gg/admin/complaints/ru/{cid}"

        if cid in commented_ids:
            mark = "💬 "
            extra = ""
        elif cid in waiting_map:
            mark = "⏳ "
            extra = f" ({format_waiting_remaining(waiting_map[cid])})"
        elif cid in no_comment_ids_set:
            mark = "🚫 "
            extra = ""
        else:
            mark = ""
            extra = ""

        entry = f"• {mark}<code>#{cid}</code> — <code>{from_name}</code> → <code>{to_name}</code>{extra} — <a href='{link}'>перейти</a>"
        entries.append(entry)

    chunks, current = [], header
    for entry in entries:
        if len(current) + len(entry) + 2 > 3800:
            chunks.append(current)
            current = "📋 <b>Висящие жалобы (продолжение):</b>"
        current += "\n\n" + entry if current == header else "\n" + entry
    chunks.append(current)

    for chunk in chunks:
        send_with_retry(bot.send_message, GROUP_CHAT_ID, chunk, parse_mode='HTML', disable_web_page_preview=True)
    return len(complaints)


@bot.message_handler(commands=['pending'])
def handle_pending(message):
    if message.from_user.id != ADMIN_ID:
        return

    count = post_pending_list(announce_empty=True)
    if count is None:
        bot.send_message(message.chat.id, "❌ Не удалось получить данные с сайта.")
        return

    if message.chat.id != GROUP_CHAT_ID:
        bot.send_message(message.chat.id, "✅ Список отправлен в группу.")
    else:
        try:
            bot.delete_message(message.chat.id, message.message_id)
        except Exception as e:
            print(f"DEBUG - Не удалось удалить сообщение с командой /pending: {e}")


@bot.message_handler(commands=['start'])
def handle_start(message):
    global IS_RUNNING, SEEN_IDS, OPEN_COMPLAINT_IDS

    if message.from_user.id != ADMIN_ID:
        return

    IS_RUNNING = True
    send_with_retry(bot.send_message, message.chat.id, "✅ Бот запущен, проверяю текущие жалобы...")
    send_with_retry(bot.send_message, GROUP_CHAT_ID, "✅ Бот запущен, проверяю текущие жалобы...")

    data = fetch_complaints()
    if not data:
        send_with_retry(bot.send_message, message.chat.id, "❌ Не удалось получить данные с сайта (проверь куки/токен).")
        return

    complaints = data.get('complaints', [])
    if not complaints:
        send_with_retry(bot.send_message, GROUP_CHAT_ID, "ℹ️ Сейчас новых жалоб нет.")
        SEEN_IDS = set()
        OPEN_COMPLAINT_IDS = set()
        try:
            run_check()
        except Exception as e:
            print(f"DEBUG - Проверка комментариев после /start не удалась: {e}")
        try:
            post_pending_list(announce_empty=False)
        except Exception as e:
            print(f"DEBUG - Не удалось отправить список актуальных жалоб после /start: {e}")
        return

    SEEN_IDS = {str(c.get('id')) for c in complaints}
    OPEN_COMPLAINT_IDS = set(SEEN_IDS)

    to_send = [c for c in complaints if str(c.get('id')) not in COMPLAINT_LINKS]
    already = len(complaints) - len(to_send)
    note = f" (уже были в группе: {already})" if already else ""
    send_with_retry(bot.send_message, GROUP_CHAT_ID, f"📡 Найдено жалоб: {len(complaints)}{note}")

    for complaint in sorted(to_send, key=lambda c: int(c.get('id', 0))):
        send_with_retry(send_complaint, GROUP_CHAT_ID, complaint)
        time.sleep(2.5)

    try:
        run_check()
    except Exception as e:
        print(f"DEBUG - Проверка вкладок после /start не удалась: {e}")

    try:
        post_pending_list(announce_empty=False)
    except Exception as e:
        print(f"DEBUG - Не удалось отправить список актуальных жалоб после /start: {e}")


@bot.message_handler(commands=['status'])
def handle_status(message):
    if message.from_user.id != ADMIN_ID:
        return

    running_text = "✅ Запущен" if IS_RUNNING else "⏸ Не запущен (напиши /start)"
    check_time_text = LAST_CHECK_TIME or "ещё не проверял"

    reply = (
        f"<b>Статус бота:</b> {running_text}\n"
        f"<b>Последняя проверка:</b> {check_time_text}\n"
        f"<b>Результат:</b> {LAST_CHECK_STATUS}\n"
        f"<b>Комментарии:</b> {html.escape(str(LAST_COMMENT_STATUS))}\n"
        f"<b>Ожидают комментария:</b> {html.escape(str(LAST_WAITING_STATUS))}\n"
        f"<b>Без комментария (срок вышел):</b> {html.escape(str(LAST_NO_COMMENT_STATUS))}"
    )
    bot.send_message(message.chat.id, reply, parse_mode='HTML')


@bot.message_handler(commands=['fields'])
def handle_fields(message):
    if message.from_user.id != ADMIN_ID:
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].lstrip('#').isdigit():
        bot.send_message(message.chat.id, "Напиши номер жалобы: /fields 4208636")
        return
    complaint_id = parts[1].lstrip('#')
    try:
        response = requests.get(DETAIL_URL_TEMPLATE.format(id=complaint_id), cookies=COOKIES,
                                headers=HEADERS, proxies=PROXIES, timeout=20)
        data = response.json()
    except Exception as e:
        bot.send_message(message.chat.id, f"Не удалось получить жалобу #{complaint_id}: {e}")
        return
    detail = data[0] if isinstance(data, list) and data else data
    if not isinstance(detail, dict):
        bot.send_message(message.chat.id, f"Неожиданный ответ сайта: {type(detail).__name__}")
        return

    lines = [f"Поля жалобы #{complaint_id}:"]
    for key, value in detail.items():
        preview = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        preview = " ".join(str(preview).split())[:90]
        lines.append(f"• {key} ({type(value).__name__}): {preview}")
    videos = extract_videos(detail)
    lines.append(f"\nНайдено видео: {len(videos)}")
    for url in videos:
        lines.append(f"видео: {url}")
    bot.send_message(message.chat.id, "\n".join(lines)[:4000])


@bot.message_handler(commands=['comments'])
def handle_comments(message):
    if message.from_user.id != ADMIN_ID:
        return

    lines = []
    first_with_items = None
    for st, label in (('0', 'new'), ('1', COMMENT_TAB), ('2', WAITING_TAB), ('3', NO_COMMENT_TAB)):
        try:
            r = requests.get(build_url(st), cookies=COOKIES, headers=HEADERS,
                             proxies=PROXIES, timeout=30)
            if r.status_code != 200:
                lines.append(f"tab={label}: HTTP {r.status_code}")
                continue
            data = r.json()
            items = data.get('complaints') if isinstance(data, dict) else None
            if items is None:
                keys = list(data.keys()) if isinstance(data, dict) else type(data).__name__
                lines.append(f"tab={label}: нет поля complaints, есть: {keys}")
                continue
            ids = ", ".join("#" + str(c.get('id')) for c in items[:6])
            lines.append(f"tab={label}: {len(items)} шт. {ids}")
            if items and st == '1' and first_with_items is None:
                first_with_items = (label, items[0])
        except Exception as e:
            lines.append(f"tab={label}: ошибка {e}")

    if first_with_items:
        label, item = first_with_items
        lines.append(f"\nполя жалобы в списке (tab={label}): {sorted(item.keys())}")
        d = fetch_complaint_detail(item.get('id'))
        lines.append(f"детали #{item.get('id')}: поля {d.get('raw_keys')}")
        lines.append("комментарий: " + (d.get('comment')[:200] if d.get('comment') else "не найден"))

    bot.send_message(message.chat.id, "\n".join(lines)[:4000])


@bot.message_handler(commands=['check'])
def handle_check(message):
    if message.from_user.id != ADMIN_ID:
        return

    if not IS_RUNNING:
        bot.send_message(message.chat.id, "⏸ Бот не запущен. Напиши /start.")
        return

    bot.send_message(message.chat.id, "🔄 Проверяю...")
    run_check()
    bot.send_message(message.chat.id, f"✅ Готово. {LAST_CHECK_STATUS}")


@bot.message_handler(commands=['stop'])
def handle_stop(message):
    global IS_RUNNING

    if message.from_user.id != ADMIN_ID:
        return

    IS_RUNNING = False
    bot.send_message(message.chat.id, "⏸ Мониторинг остановлен. Напиши /start, чтобы возобновить.")


@bot.callback_query_handler(func=lambda call: call.data.startswith(('write:', 'punish:', 'rejtpl:')))
def handle_complaint_buttons(call):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "⛔ У тебя нет доступа к этому действию.", show_alert=True)
        return

    action, complaint_id = call.data.split(':', 1)
    safe_answer(call.id)
    PENDING_CLOSE.pop(call.from_user.id, None)
    PENDING_CONFIRM.pop(call.from_user.id, None)

    already_closed, detail = check_already_closed(complaint_id)
    if already_closed:
        who = detail.get('admin_name') or 'неизвестным админом'
        when = detail.get('answer_date') or ''
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"Действия для жалобы <code>#{complaint_id}</code>:\n\n⚠️ Жалоба уже закрыта администратором {html.escape(str(who))} ({html.escape(str(when))}).\n\n<b>Ответ:</b>\n{html.escape(str(detail.get('answer') or 'не указан'))}",
            parse_mode='HTML',
            reply_markup=None
        )
        return

    if action == 'write':
        PENDING_CLOSE[call.from_user.id] = {
            'mode': 'verdict',
            'complaint_id': complaint_id,
            'chat_id': call.message.chat.id,
            'action_message_id': call.message.message_id,
        }

        detail = fetch_complaint_detail(complaint_id)
        send_complaint_context(call.from_user.id, complaint_id, detail=detail)

        bot.send_message(
            call.from_user.id,
            f"✍️ Напиши текст вердикта для жалобы #{complaint_id} следующим сообщением."
        )

    elif action == 'punish':
        PENDING_CLOSE[f"ctx:{complaint_id}"] = {
            'chat_id': call.message.chat.id,
            'action_message_id': call.message.message_id,
        }
        bot.send_message(
            call.from_user.id,
            f"⚖️ Жалоба #{complaint_id} — выбери тип наказания:",
            reply_markup=build_punishment_type_keyboard(complaint_id)
        )

    elif action == 'rejtpl':
        PENDING_CLOSE[f"ctx:{complaint_id}"] = {
            'chat_id': call.message.chat.id,
            'action_message_id': call.message.message_id,
        }
        bot.send_message(
            call.from_user.id,
            f"❌ Жалоба #{complaint_id} — выбери шаблон отказа:",
            reply_markup=build_reject_template_keyboard(complaint_id)
        )


@bot.callback_query_handler(func=lambda call: call.data.startswith('rtpl:'))
def handle_reject_template(call):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "⛔ У тебя нет доступа.", show_alert=True)
        return

    _, complaint_id, key = call.data.split(':')
    tpl = REJECT_TEMPLATES[key]
    bot.answer_callback_query(call.id)

    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception as e:
        print(f"DEBUG - Не удалось удалить сообщение выбора шаблона: {e}")

    ctx = PENDING_CLOSE.get(f"ctx:{complaint_id}", {'chat_id': GROUP_CHAT_ID, 'action_message_id': None})

    already_closed, detail = check_already_closed(complaint_id)
    if already_closed:
        who = detail.get('admin_name') or 'неизвестным админом'
        bot.send_message(call.from_user.id, f"⚠️ Жалоба #{complaint_id} уже закрыта администратором {who}.")
        if ctx.get('action_message_id'):
            bot.edit_message_text(
                chat_id=ctx['chat_id'],
                message_id=ctx['action_message_id'],
                text=f"Действия для жалобы #{complaint_id}:\n\n⚠️ Жалоба уже закрыта администратором {who}.",
                reply_markup=None
            )
        return

    if tpl['prompt'] is None:
        verdict_text = f"Приветствую. {tpl['text']}"
        if not verdict_text.endswith('Закрыто.'):
            verdict_text += " Закрыто."

        success, error, admin_name = close_complaint(complaint_id, verdict_text)
        if success:
            who = admin_name or ADMIN_TAG
            bot.send_message(call.from_user.id, f"✅ Жалоба #{complaint_id} отклонена ({tpl['label']}).")
            if ctx.get('action_message_id'):
                bot.edit_message_text(
                    chat_id=ctx['chat_id'],
                    message_id=ctx['action_message_id'],
                    text=f"Действия для жалобы #{complaint_id}:\n\n✅ Жалоба закрыта администратором {who} с ответом:\n\n{verdict_text}",
                    reply_markup=None
                )
            OPEN_COMPLAINT_IDS.discard(str(complaint_id))
            WAITING_SEEN.pop(str(complaint_id), None)
            NO_COMMENT_SEEN.pop(str(complaint_id), None)
        else:
            bot.send_message(call.from_user.id, f"⚠️ Не удалось закрыть жалобу #{complaint_id}: {error}")
    else:
        PENDING_CLOSE[call.from_user.id] = {
            'mode': 'reject_blank',
            'complaint_id': complaint_id,
            'template_key': key,
            'chat_id': ctx['chat_id'],
            'action_message_id': ctx['action_message_id'],
        }
        bot.send_message(call.from_user.id, f"✍️ {tpl['prompt']}")


def report_already_closed(chat_id, pending, complaint_id, detail):
    who = detail.get('admin_name') or 'неизвестным админом'
    bot.send_message(chat_id, f"⚠️ Жалоба #{complaint_id} уже закрыта администратором {who}, отменяю.")
    if pending.get('action_message_id'):
        try:
            bot.edit_message_text(
                chat_id=pending['chat_id'],
                message_id=pending['action_message_id'],
                text=f"Действия для жалобы <code>#{complaint_id}</code>:\n\n⚠️ Жалоба уже закрыта администратором {html.escape(str(who))}.\n\n<b>Ответ:</b>\n{html.escape(str(detail.get('answer') or 'не указан'))}",
                parse_mode='HTML',
                reply_markup=None
            )
        except Exception as e:
            print(f"DEBUG - Не удалось обновить сообщение: {e}")


def finalize_close(user_id, complaint_id, verdict_text, ctx, label=None, off_cmds=None):
    success, error, admin_name = close_complaint(complaint_id, verdict_text)
    if not success:
        bot.send_message(user_id, f"⚠️ Не удалось закрыть жалобу #{complaint_id}: {error}")
        return False

    OPEN_COMPLAINT_IDS.discard(str(complaint_id))
    WAITING_SEEN.pop(str(complaint_id), None)
    NO_COMMENT_SEEN.pop(str(complaint_id), None)
    who = admin_name or ADMIN_TAG
    bot.send_message(user_id, f"✅ Жалоба #{complaint_id} закрыта." + (f" ({label})" if label else ""))
    if ctx.get('action_message_id'):
        try:
            bot.edit_message_text(
                chat_id=ctx['chat_id'],
                message_id=ctx['action_message_id'],
                text=f"Действия для жалобы #{complaint_id}:\n\n✅ Жалоба закрыта администратором {who} с ответом:\n\n{verdict_text}",
                reply_markup=None
            )
        except Exception as e:
            print(f"DEBUG - Не удалось обновить сообщение: {e}")
    else:
        bot.send_message(ctx['chat_id'], f"✅ Жалоба #{complaint_id} закрыта:\n\n{verdict_text}")

    for cmd in (off_cmds or []):
        bot.send_message(user_id, f"<code>{html.escape(cmd)}</code>", parse_mode='HTML')
    return True


def ask_confirm(user_id, complaint_id, verdict_text, pending, label=None, off_cmds=None):
    PENDING_CONFIRM[user_id] = {
        'complaint_id': str(complaint_id),
        'verdict_text': verdict_text,
        'ctx': {'chat_id': pending['chat_id'], 'action_message_id': pending.get('action_message_id')},
        'label': label,
        'off_cmds': off_cmds,
    }
    keyboard = telebot.types.InlineKeyboardMarkup()
    keyboard.row(
        telebot.types.InlineKeyboardButton("✅ Отправить", callback_data=f"cfm:ok:{complaint_id}"),
        telebot.types.InlineKeyboardButton("✖ Отмена", callback_data=f"cfm:no:{complaint_id}"),
    )
    bot.send_message(user_id, f"📝 Проверь ответ для жалобы #{complaint_id}:\n\n{verdict_text}", reply_markup=keyboard)


@bot.callback_query_handler(func=lambda call: call.data.startswith('cfm:'))
def handle_confirm(call):
    if call.from_user.id != ADMIN_ID:
        safe_answer(call.id, "⛔ У тебя нет доступа.", show_alert=True)
        return

    _, decision, complaint_id = call.data.split(':')
    safe_answer(call.id)

    try:
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=None)
    except Exception as e:
        print(f"DEBUG - Не удалось убрать кнопки подтверждения: {e}")

    data = PENDING_CONFIRM.get(call.from_user.id)
    if not data or data['complaint_id'] != complaint_id:
        bot.send_message(call.from_user.id, "⚠️ Это подтверждение устарело, начни заново кнопками в группе.")
        return
    PENDING_CONFIRM.pop(call.from_user.id, None)

    if decision == 'no':
        bot.send_message(call.from_user.id, f"✖ Отменено. Жалоба #{complaint_id} осталась открытой, кнопки в группе работают.")
        return

    already_closed, detail = check_already_closed(complaint_id)
    if already_closed:
        OPEN_COMPLAINT_IDS.discard(str(complaint_id))
        report_already_closed(call.from_user.id, data['ctx'], complaint_id, detail)
        return

    finalize_close(call.from_user.id, complaint_id, data['verdict_text'], data['ctx'], data.get('label'), data.get('off_cmds'))


@bot.message_handler(func=lambda m: m.from_user.id in PENDING_CLOSE and isinstance(PENDING_CLOSE.get(m.from_user.id), dict) and PENDING_CLOSE[m.from_user.id].get('mode') == 'reject_blank' and m.chat.type == 'private' and not (m.text or '').startswith('/'))
def handle_reject_blank_text(message):
    pending = PENDING_CLOSE.pop(message.from_user.id)
    complaint_id = pending['complaint_id']
    tpl = REJECT_TEMPLATES[pending['template_key']]

    already_closed, detail = check_already_closed(complaint_id)
    if already_closed:
        OPEN_COMPLAINT_IDS.discard(str(complaint_id))
        report_already_closed(message.chat.id, pending, complaint_id, detail)
        return

    body = tpl['text'].format(blank=message.text.strip())
    verdict_text = f"Приветствую. {body}"
    if not verdict_text.endswith('Закрыто.'):
        verdict_text += " Закрыто."

    ask_confirm(message.from_user.id, complaint_id, verdict_text, pending, label=f"отказ: {tpl['label']}")


@bot.callback_query_handler(func=lambda call: call.data.startswith('ptype:'))
def handle_ptype(call):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "⛔ У тебя нет доступа.", show_alert=True)
        return

    _, complaint_id, ptype = call.data.split(':')
    bot.answer_callback_query(call.id)

    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception as e:
        print(f"DEBUG - Не удалось удалить сообщение выбора типа наказания: {e}")

    ctx = PENDING_CLOSE.get(f"ctx:{complaint_id}", {'chat_id': GROUP_CHAT_ID, 'action_message_id': None})

    def start_point_stage(parts):
        PENDING_CLOSE[call.from_user.id] = {
            'mode': 'point',
            'complaint_id': complaint_id,
            'parts': parts,
            'chat_id': ctx['chat_id'],
            'action_message_id': ctx['action_message_id'],
        }
        send_complaint_context(call.from_user.id, complaint_id)
        bot.send_message(
            call.from_user.id,
            f"✍️ Напиши номер пункта правил для жалобы #{complaint_id} (например: 2.1 ОП)."
        )

    if ptype == 'warn':
        start_point_stage([('warn', None)])
    elif ptype == 'warn_jail':
        bot.send_message(
            call.from_user.id,
            "⏱ Выбери срок Jail:",
            reply_markup=build_duration_keyboard(complaint_id, 'warn_jail', duration_list=PUNISHMENT_DURATIONS['jail'])
        )
    elif ptype == 'jail_mute':
        bot.send_message(
            call.from_user.id,
            "⏱ Выбери срок Jail:",
            reply_markup=build_duration_keyboard(complaint_id, 'jail_mute', duration_list=PUNISHMENT_DURATIONS['jail'])
        )
    else:
        bot.send_message(
            call.from_user.id,
            f"⏱ Выбери срок ({PUNISHMENT_LABELS[ptype]}):",
            reply_markup=build_duration_keyboard(complaint_id, ptype)
        )


@bot.callback_query_handler(func=lambda call: call.data.startswith('pdur:'))
def handle_pdur(call):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "⛔ У тебя нет доступа.", show_alert=True)
        return

    _, complaint_id, ptype, duration = call.data.split(':')
    duration = int(duration)
    bot.answer_callback_query(call.id)

    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception as e:
        print(f"DEBUG - Не удалось удалить сообщение выбора срока: {e}")

    ctx = PENDING_CLOSE.get(f"ctx:{complaint_id}", {'chat_id': GROUP_CHAT_ID, 'action_message_id': None})

    if ptype == 'jail_mute':
        bot.send_message(
            call.from_user.id,
            "⏱ Теперь выбери срок Mute:",
            reply_markup=build_second_duration_keyboard(complaint_id, duration)
        )
        return

    if ptype == 'warn_jail':
        parts = [('warn', None), ('jail', duration)]
    else:
        parts = [(ptype, duration)]

    PENDING_CLOSE[call.from_user.id] = {
        'mode': 'point',
        'complaint_id': complaint_id,
        'parts': parts,
        'chat_id': ctx['chat_id'],
        'action_message_id': ctx['action_message_id'],
    }
    send_complaint_context(call.from_user.id, complaint_id)
    bot.send_message(
        call.from_user.id,
        f"✍️ Напиши номер пункта правил для жалобы #{complaint_id} (например: 2.1 ОП)."
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith('pdur2:'))
def handle_pdur2(call):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "⛔ У тебя нет доступа.", show_alert=True)
        return

    _, complaint_id, jail_duration, mute_duration = call.data.split(':')
    bot.answer_callback_query(call.id)

    try:
        bot.delete_message(call.message.chat.id, call.message.message_id)
    except Exception as e:
        print(f"DEBUG - Не удалось удалить сообщение выбора срока мута: {e}")

    ctx = PENDING_CLOSE.get(f"ctx:{complaint_id}", {'chat_id': GROUP_CHAT_ID, 'action_message_id': None})

    PENDING_CLOSE[call.from_user.id] = {
        'mode': 'point',
        'complaint_id': complaint_id,
        'parts': [('jail', int(jail_duration)), ('mute', int(mute_duration))],
        'chat_id': ctx['chat_id'],
        'action_message_id': ctx['action_message_id'],
    }
    send_complaint_context(call.from_user.id, complaint_id)
    bot.send_message(
        call.from_user.id,
        f"✍️ Напиши номер пункта правил для жалобы #{complaint_id} (например: 2.1 ОП)."
    )


def plural_ru(n, one, few, many):
    n = abs(int(n))
    if 11 <= n % 100 <= 14:
        return many
    if n % 10 == 1:
        return one
    if 2 <= n % 10 <= 4:
        return few
    return many


def format_duration(ptype, duration):
    if ptype == 'ban':
        return f"{duration} {plural_ru(duration, 'день', 'дня', 'дней')}"
    return f"{duration} {plural_ru(duration, 'минуту', 'минуты', 'минут')}"


def format_punishments(parts):
    durs = [(pt, d) for pt, d in parts if d]
    shared = (
        len(parts) > 1
        and len(durs) == len(parts)
        and len({format_duration(pt, d) for pt, d in parts}) == 1
    )
    if shared:
        labels = " и ".join(PUNISHMENT_LABELS_GEN[pt] for pt, _ in parts)
        return f"{labels} на {format_duration(*parts[0])}"

    chunks = []
    for pt, d in parts:
        label = PUNISHMENT_LABELS_GEN[pt]
        chunks.append(f"{label} на {format_duration(pt, d)}" if d else label)
    return " и ".join(chunks)


def build_punishment_answer(detail, parts, point_text, fallback_to_name=None):
    to_name = detail.get('to_user_name') or fallback_to_name or 'игрок'
    parts_text = format_punishments(parts)

    return (
        f"Приветствую. "
        f"Игрок {to_name} получит наказание в виде {parts_text}, по п. {point_text}. "
        f"Закрыто."
    )


def build_off_command(to_name, ptype, duration, point_text, complaint_id):
    cmd = OFF_COMMANDS[ptype]
    if duration:
        return f"{cmd} {to_name} {duration} {point_text} | #{complaint_id} by {ADMIN_TAG}"
    return f"{cmd} {to_name} {point_text} | #{complaint_id} by {ADMIN_TAG}"


def build_off_commands(to_name, parts, point_text, complaint_id):
    return [build_off_command(to_name, pt, d, point_text, complaint_id) for pt, d in parts]


@bot.message_handler(func=lambda m: m.from_user.id in PENDING_CLOSE and PENDING_CLOSE[m.from_user.id].get('mode') == 'point' and m.chat.type == 'private' and not (m.text or '').startswith('/'))
def handle_point_text(message):
    pending = PENDING_CLOSE.pop(message.from_user.id)
    PENDING_CLOSE.pop(f"ctx:{pending['complaint_id']}", None)
    complaint_id = pending['complaint_id']
    point_text = message.text.strip()

    already_closed, detail = check_already_closed(complaint_id)
    if already_closed:
        OPEN_COMPLAINT_IDS.discard(str(complaint_id))
        report_already_closed(message.chat.id, pending, complaint_id, detail)
        return

    fallback_to_name = COMPLAINT_LINKS.get(str(complaint_id), {}).get('to_user_name')
    parts = pending['parts']
    verdict_text = build_punishment_answer(detail, parts, point_text, fallback_to_name=fallback_to_name)

    to_name = detail.get('to_user_name') or fallback_to_name or 'игрок'
    off_cmds = build_off_commands(to_name, parts, point_text, complaint_id)

    ask_confirm(message.from_user.id, complaint_id, verdict_text, pending, label="с наказанием", off_cmds=off_cmds)


@bot.message_handler(func=lambda m: m.from_user.id in PENDING_CLOSE and isinstance(PENDING_CLOSE.get(m.from_user.id), dict) and PENDING_CLOSE[m.from_user.id].get('mode') == 'verdict' and m.chat.type == 'private' and not (m.text or '').startswith('/'))
def handle_verdict_text(message):
    pending = PENDING_CLOSE.pop(message.from_user.id)
    complaint_id = pending['complaint_id']

    already_closed, detail = check_already_closed(complaint_id)
    if already_closed:
        OPEN_COMPLAINT_IDS.discard(str(complaint_id))
        report_already_closed(message.chat.id, pending, complaint_id, detail)
        return

    verdict_text = f"Приветствую. {message.text.strip()}"
    if not verdict_text.endswith('Закрыто.'):
        verdict_text += " Закрыто."

    ask_confirm(message.from_user.id, complaint_id, verdict_text, pending)


def send_waiting_notice(chat_id, complaint):
    """Жалоба находится во вкладке 'Ожидает комментария': обновляем таймер в сообщении 'Действия'."""
    complaint_id = str(complaint.get('id'))
    to_name = complaint.get('to_user_name') or 'Неизвестно'
    remaining = format_waiting_remaining(complaint.get('comment_deadline'))
    state_sig = f"{to_name}|{remaining}"

    link = COMPLAINT_LINKS.get(complaint_id)
    if not link:
        send_complaint(chat_id, complaint)
        link = COMPLAINT_LINKS.get(complaint_id)

    if WAITING_SEEN.get(complaint_id) == state_sig and link and link.get('action_message_id'):
        return False

    text = (
        f"Действия для жалобы <code>#{complaint_id}</code>:\n\n"
        f"⏳ <b>Ожидает комментарий</b> от <code>{html.escape(str(to_name))}</code> — {html.escape(remaining)}\n"
        f"🔗 <a href='https://grnd.gg/admin/complaints/ru/{complaint_id}'>Открыть жалобу</a>"
    )
    keyboard = build_complaint_keyboard(complaint_id)

    done = False
    if link and link.get('action_message_id'):
        try:
            bot.edit_message_text(
                chat_id=link['chat_id'], message_id=link['action_message_id'],
                text=text, parse_mode='HTML', disable_web_page_preview=True,
                reply_markup=keyboard
            )
            done = True
        except telebot.apihelper.ApiTelegramException as e:
            if e.error_code == 429:
                raise
            if 'message is not modified' in str(e):
                done = True
            else:
                print(f"DEBUG - Не удалось обновить таймер #{complaint_id}: {e}")
    if not done:
        sent = bot.send_message(
            chat_id, text, parse_mode='HTML',
            disable_web_page_preview=True, reply_markup=keyboard
        )
        info = COMPLAINT_LINKS.setdefault(complaint_id, {'chat_id': chat_id})
        info['chat_id'] = chat_id
        info['action_message_id'] = sent.message_id
        save_state()

    WAITING_SEEN[complaint_id] = state_sig
    SEEN_IDS.add(complaint_id)
    OPEN_COMPLAINT_IDS.add(complaint_id)
    return True


def send_no_comment_notice(chat_id, complaint):
    """Срок на комментарий истёк, а комментария от ответчика так и не было."""
    complaint_id = str(complaint.get('id'))
    if NO_COMMENT_SEEN.get(complaint_id):
        return False
    NO_COMMENT_SEEN[complaint_id] = True

    to_name = complaint.get('to_user_name') or 'Неизвестно'
    link = COMPLAINT_LINKS.get(complaint_id)
    if not link:
        send_complaint(chat_id, complaint)
        link = COMPLAINT_LINKS.get(complaint_id)

    text = (
        f"Действия для жалобы <code>#{complaint_id}</code>:\n\n"
        f"🚫 <b>Комментарий не предоставлен</b> от <code>{html.escape(str(to_name))}</code> — срок вышел\n"
        f"🔗 <a href='https://grnd.gg/admin/complaints/ru/{complaint_id}'>Открыть жалобу</a>"
    )
    keyboard = build_complaint_keyboard(complaint_id)

    done = False
    if link and link.get('action_message_id'):
        try:
            bot.edit_message_text(
                chat_id=link['chat_id'], message_id=link['action_message_id'],
                text=text, parse_mode='HTML', disable_web_page_preview=True,
                reply_markup=keyboard
            )
            done = True
        except Exception as e:
            print(f"DEBUG - Не удалось обновить сообщение 'нет комментария' #{complaint_id}: {e}")
    if not done:
        msg = bot.send_message(chat_id, text, parse_mode='HTML', disable_web_page_preview=True, reply_markup=keyboard)
        COMPLAINT_LINKS[complaint_id] = {'chat_id': chat_id, 'action_message_id': msg.message_id}
    return True


def send_comment_notice(chat_id, complaint):
    """Жалоба получила комментарий от того, на кого её подали."""
    complaint_id = str(complaint.get('id'))
    WAITING_SEEN.pop(complaint_id, None)
    NO_COMMENT_SEEN.pop(complaint_id, None)
    detail = fetch_complaint_detail(complaint_id)
    comment = detail.get('comment') or extract_comment(complaint)
    fingerprint = hashlib.sha256(comment.encode('utf-8')).hexdigest()

    if COMMENT_SEEN.get(complaint_id) == fingerprint:
        return False

    link = COMPLAINT_LINKS.get(complaint_id)
    if not link:
        send_complaint(chat_id, complaint)
        link = COMPLAINT_LINKS.get(complaint_id)

    to_name = detail.get('to_user_name') or complaint.get('to_user_name') or 'Неизвестно'

    shown = "" if HIDE_COMMENT or not comment else html.escape(" ".join(comment.split()))[:700]
    if shown:
        comment_block = (
            f"💬 <b>Получен комментарий</b> от <code>{html.escape(str(to_name))}</code> (на кого подана жалоба):\n"
            f"<i>{shown}</i>\n"
        )
    else:
        comment_block = f"💬 <b>Получен комментарий</b> от <code>{html.escape(str(to_name))}</code> (на кого подана жалоба)\n"
    text = (
        f"Действия для жалобы <code>#{complaint_id}</code>:\n\n"
        f"{comment_block}"
        f"🔗 <a href='https://grnd.gg/admin/complaints/ru/{complaint_id}'>Открыть жалобу</a>"
    )
    keyboard = build_complaint_keyboard(complaint_id)

    done = False
    if link and link.get('action_message_id'):
        try:
            bot.edit_message_text(
                chat_id=link['chat_id'], message_id=link['action_message_id'],
                text=text, parse_mode='HTML', disable_web_page_preview=True,
                reply_markup=keyboard
            )
            done = True
        except telebot.apihelper.ApiTelegramException as e:
            if e.error_code == 429:
                raise
            if 'message is not modified' in str(e):
                done = True
            else:
                print(f"DEBUG - Не удалось изменить сообщение жалобы #{complaint_id}: {e}")
    if not done:
        sent = bot.send_message(chat_id, text, parse_mode='HTML',
                                disable_web_page_preview=True, reply_markup=keyboard)
        info = COMPLAINT_LINKS.setdefault(complaint_id, {'chat_id': chat_id})
        info['chat_id'] = chat_id
        info['action_message_id'] = sent.message_id

    COMMENT_SEEN[complaint_id] = fingerprint
    save_state()
    SEEN_IDS.add(complaint_id)
    OPEN_COMPLAINT_IDS.add(complaint_id)
    return True


def mark_closed_elsewhere(complaint_id, now_str):
    link_info = COMPLAINT_LINKS.get(str(complaint_id))
    detail = fetch_complaint_detail(complaint_id)

    if not detail.get('answer_date'):
        print(f"[{now_str}] 💬 Жалоба #{complaint_id} пропала из новых, но не закрыта — продолжаю следить")
        return False

    if not link_info:
        return True

    who = detail.get('admin_name') or 'другим админом'
    answer = detail.get('answer') or 'не указан'

    print(f"[{now_str}] ✅ Жалоба #{complaint_id} закрыта кем-то ещё ({who})")
    try:
        bot.edit_message_text(
            chat_id=link_info['chat_id'],
            message_id=link_info['action_message_id'],
            text=f"Действия для жалобы #{complaint_id}:\n\n✅ Жалоба закрыта администратором {who} с ответом:\n\n{answer}",
            reply_markup=None
        )
    except Exception as e:
        print(f"DEBUG - Не удалось обновить сообщение для #{complaint_id}: {e}")

    return True


def run_check(now_str=None):
    global SEEN_IDS, OPEN_COMPLAINT_IDS, LAST_CHECK_TIME, LAST_CHECK_STATUS, LAST_COMMENT_STATUS, LAST_WAITING_STATUS, LAST_NO_COMMENT_STATUS

    if now_str is None:
        now_str = datetime.now().strftime('%H:%M:%S')

    data = fetch_complaints()
    LAST_CHECK_TIME = now_str

    if not data:
        print(f"[{now_str}] ❌ Не удалось получить данные с API.")
        LAST_CHECK_STATUS = "❌ Ошибка получения данных (кука, сайт или прокси: смотри DEBUG выше)"
        return

    complaints = data.get('complaints', [])
    fresh_ids = {str(c.get('id')) for c in complaints}

    new_ones = [c for c in complaints if str(c.get('id')) not in SEEN_IDS]
    if new_ones:
        new_ones.sort(key=lambda c: int(c.get('id', 0)))
        for complaint in new_ones:
            complaint_id = str(complaint.get('id'))
            print(f"[{now_str}] 🆕 Новая жалоба #{complaint_id}")
            send_with_retry(send_complaint, GROUP_CHAT_ID, complaint)
            SEEN_IDS.add(complaint_id)
            OPEN_COMPLAINT_IDS.add(complaint_id)
            time.sleep(2.5)

    comment_notices = 0
    commented = fetch_complaints(retry_count=2, status='1')
    comment_ids = set()
    if not commented and not COMMENT_TAB:
        LAST_COMMENT_STATUS = "⏸ опрос комментариев отключён (COMMENT_TAB не задан)"
    elif not commented:
        LAST_COMMENT_STATUS = f"❌ запрос tab={COMMENT_TAB} не удался (смотри DEBUG в Termux)"
    elif not isinstance(commented, dict) or 'complaints' not in commented:
        keys = list(commented.keys()) if isinstance(commented, dict) else type(commented).__name__
        LAST_COMMENT_STATUS = f"⚠️ в ответе tab={COMMENT_TAB} нет поля complaints, есть: {keys}"
    else:
        commented_list = commented.get('complaints', [])
        LAST_COMMENT_STATUS = f"tab={COMMENT_TAB}: жалоб {len(commented_list)}"
        comment_ids = {str(c.get('id')) for c in commented_list}
        for complaint in sorted(commented_list, key=lambda c: int(c.get('id', 0))):
            try:
                if send_with_retry(send_comment_notice, GROUP_CHAT_ID, complaint):
                    comment_notices += 1
                    print(f"[{now_str}] 💬 Комментарий к жалобе #{complaint.get('id')}")
                    time.sleep(2.5)
            except Exception as e:
                print(f"DEBUG - Не удалось отправить комментарий к жалобе #{complaint.get('id')}: {e}")

    waiting_updates = 0
    waiting = fetch_complaints(retry_count=2, status='2')
    waiting_ids = set()
    if not waiting and not WAITING_TAB:
        LAST_WAITING_STATUS = "⏸ опрос ожидания отключён (WAITING_TAB не задан)"
    elif not waiting:
        LAST_WAITING_STATUS = f"❌ запрос tab={WAITING_TAB} не удался (смотри DEBUG в Termux)"
    elif not isinstance(waiting, dict) or 'complaints' not in waiting:
        keys = list(waiting.keys()) if isinstance(waiting, dict) else type(waiting).__name__
        LAST_WAITING_STATUS = f"⚠️ в ответе tab={WAITING_TAB} нет поля complaints, есть: {keys}"
    else:
        waiting_list = waiting.get('complaints', [])
        LAST_WAITING_STATUS = f"tab={WAITING_TAB}: жалоб {len(waiting_list)}"
        waiting_ids = {str(c.get('id')) for c in waiting_list}
        for complaint in sorted(waiting_list, key=lambda c: int(c.get('id', 0))):
            try:
                if send_with_retry(send_waiting_notice, GROUP_CHAT_ID, complaint):
                    waiting_updates += 1
                    print(f"[{now_str}] ⏳ Обновлён таймер ожидания #{complaint.get('id')}")
                    time.sleep(2.5)
            except Exception as e:
                print(f"DEBUG - Не удалось обновить таймер жалобы #{complaint.get('id')}: {e}")

    no_comment_notices = 0
    no_comment_data = fetch_complaints(retry_count=2, status='3')
    no_comment_ids = set()
    if not no_comment_data and not NO_COMMENT_TAB:
        LAST_NO_COMMENT_STATUS = "⏸ опрос отключён (NO_COMMENT_TAB не задан)"
    elif not no_comment_data:
        LAST_NO_COMMENT_STATUS = f"❌ запрос tab={NO_COMMENT_TAB} не удался (смотри DEBUG в Termux)"
    elif not isinstance(no_comment_data, dict) or 'complaints' not in no_comment_data:
        keys = list(no_comment_data.keys()) if isinstance(no_comment_data, dict) else type(no_comment_data).__name__
        LAST_NO_COMMENT_STATUS = f"⚠️ в ответе tab={NO_COMMENT_TAB} нет поля complaints, есть: {keys}"
    else:
        no_comment_list = no_comment_data.get('complaints', [])
        LAST_NO_COMMENT_STATUS = f"tab={NO_COMMENT_TAB}: жалоб {len(no_comment_list)}"
        no_comment_ids = {str(c.get('id')) for c in no_comment_list}
        for complaint in sorted(no_comment_list, key=lambda c: int(c.get('id', 0))):
            try:
                if send_with_retry(send_no_comment_notice, GROUP_CHAT_ID, complaint):
                    no_comment_notices += 1
                    print(f"[{now_str}] 🚫 Без комментария #{complaint.get('id')}")
                    time.sleep(2.5)
            except Exception as e:
                print(f"DEBUG - Не удалось отправить уведомление 'нет комментария' #{complaint.get('id')}: {e}")

    candidates = OPEN_COMPLAINT_IDS - fresh_ids - comment_ids - waiting_ids - no_comment_ids
    actually_closed = 0
    for complaint_id in candidates:
        if mark_closed_elsewhere(complaint_id, now_str):
            OPEN_COMPLAINT_IDS.discard(complaint_id)
            WAITING_SEEN.pop(str(complaint_id), None)
            NO_COMMENT_SEEN.pop(str(complaint_id), None)
            actually_closed += 1
        time.sleep(0.3)

    if new_ones or comment_notices or waiting_updates or no_comment_notices:
        LAST_CHECK_STATUS = (
            f"Новых жалоб: {len(new_ones)}, комментариев: {comment_notices}, "
            f"обновлений ожидания: {waiting_updates}, без комментария: {no_comment_notices}"
        )
    elif actually_closed:
        LAST_CHECK_STATUS = f"Новых жалоб нет, закрыто без бота: {actually_closed}"
    else:
        print(f"[{now_str}] ℹ️ Новых жалоб нет.")
        LAST_CHECK_STATUS = "Новых жалоб нет"
    save_state()


def background_checker():
    last_pending_post = time.time()

    while True:
        now_str = datetime.now().strftime('%H:%M:%S')

        if IS_RUNNING:
            try:
                run_check(now_str)
            except Exception as e:
                print(f"DEBUG - run_check упал: {e}")

            if time.time() - last_pending_post >= PENDING_POST_INTERVAL:
                print(f"[{now_str}] 📋 Почасовой автопостинг списка висящих жалоб")
                try:
                    post_pending_list(announce_empty=False)
                except Exception as e:
                    print(f"DEBUG - Автопостинг списка жалоб не удался: {e}")
                last_pending_post = time.time()
        else:
            print(f"[{now_str}] ⏳ Жду команду /start от админа...")

        time.sleep(CHECK_INTERVAL)


def setup_bot_commands():
    global BOT_USERNAME
    try:
        bot.set_my_commands([
            telebot.types.BotCommand("start", "Запустить бота и проверить текущие жалобы"),
            telebot.types.BotCommand("status", "Статус бота и время последней проверки"),
            telebot.types.BotCommand("pending", "Список всех висящих жалоб одним сообщением"),
            telebot.types.BotCommand("check", "Принудительная проверка новых жалоб"),
            telebot.types.BotCommand("comments", "Диагностика: вкладки Получен/Ожидает комментарий"),
            telebot.types.BotCommand("fields", "Диагностика: поля жалобы (/fields номер)"),
            telebot.types.BotCommand("stop", "Остановить мониторинг"),
        ])
    except Exception as e:
        print(f"DEBUG - Не удалось установить команды: {e}")

    try:
        BOT_USERNAME = bot.get_me().username
    except Exception as e:
        print(f"DEBUG - Не удалось получить username бота: {e}")


if __name__ == '__main__':
    if BOT_TOKEN == "PUT_NEW_TOKEN_HERE":
        raise RuntimeError("Не задан BOT_TOKEN. Введи токен бота в переменную окружения.")
    print("🌐 Запуск прямое подключение")
    
    load_state()
    setup_bot_commands()

    thread = threading.Thread(target=background_checker)
    thread.daemon = True
    thread.start()

    print("Бот запущен в фоновом режиме, жду /start в Telegram...")
    bot.infinity_polling(none_stop=True)
