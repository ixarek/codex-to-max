import argparse
import hashlib
import http.client
import io
import ipaddress
import hmac
import json
import logging
import os
import queue
import re
from pathlib import Path
import sqlite3
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree as element_tree
import zipfile
from urllib.request import build_opener, HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request

STATE = Path("/var/lib/codex-to-max")
CREDENTIALS = Path(os.environ["CREDENTIALS_DIRECTORY"])
TOKEN = (CREDENTIALS / "max-token").read_text().strip()
SECRET = (CREDENTIALS / "webhook-secret").read_text().strip()
PAIR_HASH = (CREDENTIALS / "pair-sha256").read_text().strip()
CTX = ssl.create_default_context(cafile="/etc/codex-to-max/max-ca.pem")
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


API = build_opener(ProxyHandler({}), HTTPSHandler(context=CTX), NoRedirect())
PROXY = "http://127.0.0.1:17890"
LOG = logging.getLogger("codex-to-max")
WAKE = threading.Event()


@contextmanager
def database():
    connection = sqlite3.connect(STATE / "chat.sqlite", timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize():
    with database() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), user_id INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS codex_preferences (name TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS codex_threads (number INTEGER PRIMARY KEY, thread_id TEXT NOT NULL UNIQUE);
            CREATE TABLE IF NOT EXISTS jobs (
                mid TEXT PRIMARY KEY, user_id INTEGER NOT NULL, kind TEXT NOT NULL, prompt TEXT NOT NULL,
                answer TEXT, sent INTEGER NOT NULL DEFAULT 0, complete INTEGER NOT NULL DEFAULT 0
            );
        """)
        if "media" not in {column[1] for column in db.execute("PRAGMA table_info(jobs)")}:
            db.execute("ALTER TABLE jobs ADD COLUMN media TEXT NOT NULL DEFAULT '[]'")


class AppServerError(RuntimeError):
    pass


class CodexAppServer:
    def __init__(self, cwd, environment):
        self.events = queue.Queue()
        self.request_id = 0
        self.loaded = set()
        self.process = subprocess.Popen(
            [
                "/opt/codex-to-max/codex", "app-server", "--stdio",
                "--disable", "shell_tool", "--disable", "unified_exec",
                "--disable", "apps", "--disable", "skill_mcp_dependency_install",
                "-c", 'approval_policy="never"', "-c", 'sandbox_mode="read-only"',
                "-c", 'web_search="disabled"',
            ],
            cwd=cwd, env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
        )
        threading.Thread(target=self._read, daemon=True).start()
        try:
            self.call("initialize", {
                "clientInfo": {"name": "max_gateway", "version": "2.0.0"},
                "capabilities": {"experimentalApi": True},
            })
            self._send({"method": "initialized"})
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.process.stdin.close()

    def _read(self):
        try:
            with self.process.stdout:
                for line in self.process.stdout:
                    try:
                        self.events.put(json.loads(line))
                    except ValueError:
                        continue
        finally:
            self.events.put(None)

    def _send(self, value):
        self.process.stdin.write(json.dumps(value, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def _next(self, deadline):
        try:
            event = self.events.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty as exc:
            raise TimeoutError("Codex RPC did not respond") from exc
        if event is None:
            raise AppServerError("Codex App Server stopped")
        if "method" in event and "id" in event:
            self._send({"id": event["id"], "error": {"code": -32601, "message": "Client callback is unavailable"}})
        if event.get("method") == "thread/closed":
            self.loaded.discard(event.get("params", {}).get("threadId"))
        return event

    def call(self, method, params, capture=None):
        self.request_id += 1
        identifier = self.request_id
        self._send({"id": identifier, "method": method, "params": params})
        deadline = time.monotonic() + 20
        while True:
            event = self._next(deadline)
            if "method" not in event and event.get("id") == identifier:
                if "error" in event:
                    raise AppServerError(f"{method} error {event['error'].get('code')}")
                return event["result"]
            if capture is not None and "id" not in event:
                capture.append(event)

    def models(self):
        choices = {}
        cursor = None
        while True:
            result = self.call("model/list", {"limit": 50, "includeHidden": False, "cursor": cursor})
            for model in result.get("data", []):
                choices[model["model"]] = model
            cursor = result.get("nextCursor")
            if not cursor:
                return choices

    def start_thread(self, cwd, model=None, ephemeral=False):
        params = {
            "cwd": str(cwd), "approvalPolicy": "never", "sandbox": "read-only",
            "ephemeral": ephemeral, "serviceName": "max_gateway",
        }
        if model:
            params["model"] = model
        thread_id = self.call("thread/start", params)["thread"]["id"]
        self.loaded.add(thread_id)
        return thread_id

    def resume_thread(self, thread_id, cwd):
        if thread_id in self.loaded:
            return
        self.call("thread/resume", {
            "threadId": thread_id, "cwd": str(cwd), "approvalPolicy": "never",
            "sandbox": "read-only", "excludeTurns": True,
        })
        self.loaded.add(thread_id)

    def turn(self, thread_id, inputs, model=None, effort=None, message_id=None):
        params = {"threadId": thread_id, "input": inputs}
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort
        if message_id:
            params["clientUserMessageId"] = message_id
        before = []
        turn_id = self.call("turn/start", params, capture=before)["turn"]["id"]
        return self._finish(thread_id, turn_id, before)

    def compact(self, thread_id):
        before = []
        self.call("thread/compact/start", {"threadId": thread_id}, capture=before)
        self._finish(thread_id, None, before, compaction=True)

    def _finish(self, thread_id, turn_id, early, compaction=False):
        deadline = time.monotonic() + 165
        final = None
        fallback = None
        pending = iter(early)
        while True:
            event = next(pending, None)
            if event is None:
                event = self._next(deadline)
            data = event.get("params", {})
            if data.get("threadId") != thread_id:
                continue
            method = event.get("method")
            if method == "item/completed" and not compaction and data.get("turnId") == turn_id:
                item = data.get("item", {})
                if item.get("type") == "agentMessage":
                    if item.get("phase") == "final_answer":
                        final = item.get("text")
                    elif item.get("phase") is None:
                        fallback = item.get("text")
            if method == "turn/completed":
                turn = data.get("turn", {})
                if turn_id is not None and turn.get("id") != turn_id:
                    continue
                if turn.get("status") != "completed":
                    raise AppServerError(f"Turn finished with {turn.get('status')}")
                if compaction:
                    return None
                if final or fallback:
                    return final or fallback
                raise AppServerError("No final Codex answer")


MAX_MEDIA_BYTES = 8 * 1024 * 1024
MAX_TEXT_CHARS = 55_000
IMAGE_MODELS = {"image", "localImage"}
MEDIA_CTX = ssl.create_default_context()
MEDIA_CTX.load_verify_locations(cafile="/etc/codex-to-max/max-ca.pem")


def upload_items(body):
    items = body.get("attachments")
    if not isinstance(items, list):
        return []
    media = []
    for item in items[:4]:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind in ("inline_keyboard", "share"):
            continue
        payload = item.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        url = payload.get("url")
        name = payload.get("filename")
        size = payload.get("size")
        media.append({
            "kind": kind if isinstance(kind, str) else "",
            "url": url if isinstance(url, str) and len(url) <= 8192 else "",
            "name": Path(name[:180]).name if isinstance(name, str) else "",
            "size": size if type(size) is int else None,
        })
    return media


def public_https(url):
    address = urlsplit(url)
    try:
        host = address.hostname
        port = address.port or 443
    except ValueError as exc:
        raise ValueError("Некорректный адрес вложения.") from exc
    if address.scheme != "https" or not host or port != 443 or address.username is not None:
        raise ValueError("Вложение требует ссылки HTTPS.")
    candidates = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    destinations = list(dict.fromkeys(match[4][0] for match in candidates))
    if not destinations or any(not ipaddress.ip_address(ip).is_global for ip in destinations):
        raise ValueError("Вложение с непубличного адреса недоступно.")
    return address, host, sorted(destinations, key=lambda ip: ":" in ip)


def download_media(url):
    for _ in range(4):
        address, host, destinations = public_https(url)
        path = urlunsplit(("", "", address.path or "/", address.query, ""))
        moved = False
        for ip in destinations[:3]:
            conn = http.client.HTTPSConnection(host, timeout=9, context=MEDIA_CTX)
            # Connect to the checked IP while retaining the original TLS host and SNI.
            conn._create_connection = lambda _, timeout, source_address, ip=ip: socket.create_connection(
                (ip, 443), timeout, source_address)
            try:
                conn.request("GET", path, headers={"Accept-Encoding": "identity", "Connection": "close"})
                response = conn.getresponse()
                if response.status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                    url = urljoin(url, response.getheader("Location"))
                    moved = True
                    break
                if response.status != 200:
                    raise ValueError("Ссылка на вложение недоступна. Пришли файл ещё раз.")
                if response.getheader("Content-Encoding", "identity") != "identity":
                    raise ValueError("Формат передачи вложения не поддерживается.")
                length = response.getheader("Content-Length")
                if length and int(length) > MAX_MEDIA_BYTES:
                    raise ValueError("Размер одного вложения превышает 8 МБ.")
                content = response.read(MAX_MEDIA_BYTES + 1)
                if len(content) > MAX_MEDIA_BYTES:
                    raise ValueError("Размер одного вложения превышает 8 МБ.")
                return content
            except (OSError, http.client.HTTPException):
                continue
            finally:
                conn.close()
        if not moved:
            raise OSError("Media download failed")
    raise ValueError("Слишком много перенаправлений при скачивании вложения.")


def image_suffix(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    return None


def extract_document(data, filename):
    suffix = Path(filename).suffix.lower()
    if data.startswith(b"%PDF-"):
        result = subprocess.run(
            ["/usr/bin/pdftotext", "-layout", "-nopgbrk", "-f", "1", "-l", "20", "-", "-"],
            input=data, capture_output=True, timeout=15, check=False,
        )
        if result.returncode:
            raise ValueError("Не удалось прочитать PDF. Файл может быть защищён паролем.")
        text = result.stdout.decode("utf-8", errors="replace").strip()
        if not text:
            raise ValueError("В PDF не найден текст. Для скана пришли страницу картинкой.")
        return text
    if suffix == ".docx":
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            part = archive.getinfo("word/document.xml")
            if part.file_size > 2 * 1024 * 1024:
                raise ValueError("Текстовая часть DOCX слишком велика.")
            with archive.open(part) as source:
                document = source.read(2 * 1024 * 1024 + 1)
        if b"<!DOCTYPE" in document.upper():
            raise ValueError("Структура DOCX не поддерживается.")
        root = element_tree.fromstring(document)
        namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        text = "\n".join("".join(node.text or "" for node in p.iter(namespace + "t"))
                         for p in root.iter(namespace + "p")).strip()
        if not text:
            raise ValueError("В DOCX не найден основной текст.")
        return text
    encodings = ["utf-8-sig"]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings.insert(0, "utf-16")
    if suffix in (".txt", ".csv", ".tsv", ".md", ".log", ".ini", ".sql", ".py", ".scl", ".awl"):
        encodings.append("cp1251")
    for encoding in encodings:
        try:
            text = data.decode(encoding).strip()
        except UnicodeDecodeError:
            continue
        if text and all(c.isprintable() or c in "\r\n\t\f" for c in text[:65536]):
            return text
    raise ValueError("Поддерживаются текстовые файлы, PDF с текстовым слоем и DOCX.")


def input_items(prompt, attachments, directory, has_vision):
    items = [{"type": "text", "text": prompt}] if prompt.strip() else []
    notices = []
    budget = MAX_TEXT_CHARS
    for index, item in enumerate(attachments):
        kind, url, name, size = (item[key] for key in ("kind", "url", "name", "size"))
        label = " ".join((name or f"Вложение {index+1}").split())[:120]
        try:
            if kind not in ("image", "file"):
                raise ValueError("Поддерживаются картинки и файлы.")
            if not url:
                raise ValueError("MAX не передал ссылку на вложение. Попробуй прикрепить его повторно.")
            if size is not None and size > MAX_MEDIA_BYTES:
                raise ValueError("Размер одного вложения превышает 8 МБ.")
            data = download_media(url)
            suffix = image_suffix(data)
            if suffix:
                if not has_vision:
                    raise ValueError("Текущая модель не принимает картинки. Можно выбрать другую через /model.")
                path = directory / (str(index) + suffix)
                path.write_bytes(data)
                items.append({"type": "localImage", "path": str(path)})
                continue
            if kind == "image":
                raise ValueError("Поддерживаются изображения PNG, JPG и WebP.")
            if budget <= 0:
                raise ValueError("Достигнут лимит текста из вложений в одном сообщении.")
            text = extract_document(data, name)
            excerpt = text[:budget]
            items.append({"type": "text", "text": f"Файл {label}\n{excerpt}"})
            if len(excerpt) < len(text):
                notices.append(f"{label} обработан частично из-за лимита текста.")
            budget -= len(excerpt)
        except ValueError as error:
            notices.append(f"{label}\n{error}")
        except (OSError, subprocess.SubprocessError, zipfile.BadZipFile, KeyError, element_tree.ParseError):
            notices.append(f"{label}\nВложение не удалось прочитать.")
    if not prompt.strip() and items:
        items.insert(0, {"type": "text", "text": "Кратко опиши приложенные материалы."})
    return items, notices


def buttons_for(job, answer):
    text = job["prompt"].strip()
    if job["kind"] == "paired" or text in ("/menu", "/help"):
        rows = (("/model", "/effort"), ("/new", "/resume"), ("/status", "/compact"))
    elif text in ("/model", "/models") and answer.startswith("Доступные модели Codex"):
        lines = answer.splitlines()[1:]
        names = [first for line in lines if line and re.fullmatch(r"[a-z][a-z0-9._-]{1,39}", first := line.split()[0])]
        rows = tuple((f"/model {name}",) for name in names)
    else:
        return None
    return {"type": "inline_keyboard", "payload": {
        "buttons": [[{"type": "message", "text": value} for value in row] for row in rows]}}


def api_get(path, parameters=None, timeout=12):
    url = "https://platform-api2.max.ru" + path
    if parameters:
        url += "?" + urlencode(parameters)
    request = Request(url, headers={"Authorization": TOKEN, "Accept": "application/json"})
    with API.open(request, timeout=timeout) as response:
        return json.load(response)


def polling():
    if api_get("/subscriptions").get("subscriptions"):
        raise SystemExit("MAX already has a webhook for this bot. Polling stopped.")
    marker = get_pref("max_poll_marker")
    failures = 0
    while True:
        parameters = {"limit": 50, "timeout": 30, "types": "message_created"}
        if marker is not None:
            parameters["marker"] = marker
        try:
            batch = api_get("/updates", parameters, timeout=38)
            events = batch.get("updates", [])
            if not isinstance(events, list):
                raise ValueError("Invalid events from MAX")
            for event in events:
                if isinstance(event, dict):
                    enqueue(event)
            current = batch.get("marker")
            if current is not None and current != marker:
                save_prefs(max_poll_marker=str(current))
                marker = str(current)
            failures = 0
            if not events and current is None:
                time.sleep(2)
        except HTTPError as exc:
            if exc.code in (401, 403, 409):
                raise SystemExit(f"MAX polling cannot continue: HTTP {exc.code}") from None
            failures += 1
            LOG.warning("MAX polling retry: HTTP %s", exc.code)
            time.sleep(min(2 ** min(failures, 6), 60))
        except (URLError, OSError, sqlite3.Error, ValueError) as exc:
            failures += 1
            LOG.warning("MAX polling retry: %s", type(exc).__name__)
            time.sleep(min(2 ** min(failures, 6), 60))


def send(user_id, text, keyboard=None):
    url = "https://platform-api2.max.ru/messages?" + urlencode({
        "user_id": user_id, "disable_link_preview": "true",
    })
    message = {"text": text}
    if keyboard:
        message["attachments"] = [keyboard]
    request = Request(url, data=json.dumps(message, ensure_ascii=False).encode(), headers={
        "Authorization": TOKEN, "Content-Type": "application/json",
    })
    with API.open(request, timeout=12) as result:
        response = json.load(result)
        if not isinstance(response, dict) or not response.get("message"):
            raise RuntimeError("Missing MAX send receipt")


def enqueue(event):
    if event.get("update_type") != "message_created":
        return
    message = event.get("message")
    if not isinstance(message, dict):
        return
    sender, recipient, body = (message.get(k) for k in ("sender", "recipient", "body"))
    if not all(isinstance(part, dict) for part in (sender, recipient, body)):
        return
    user_id = sender.get("user_id")
    mid = body.get("mid")
    raw_text = body.get("text")
    text = raw_text if isinstance(raw_text, str) else ""
    media = upload_items(body)
    if (recipient.get("chat_type") != "dialog" or sender.get("is_bot") is True
            or type(user_id) is not int or not 0 < user_id < 2**63
            or not isinstance(mid, str) or not 0 < len(mid) <= 256
            or (not text.strip() and not media)):
        return
    text = text[:4000]
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        owner = db.execute("SELECT user_id FROM owner WHERE singleton=1").fetchone()
        if owner is None:
            prefix, _, code = text.strip().partition(" ")
            if prefix != "/pair" or not hmac.compare_digest(
                    hashlib.sha256(code.strip().encode()).hexdigest(), PAIR_HASH):
                return
            db.execute("INSERT INTO owner VALUES(1,?)", (user_id,))
            kind, text = "paired", ""
            LOG.info("MAX owner paired")
        elif user_id != owner["user_id"] or text.strip().startswith("/pair"):
            return
        else:
            kind = "reset" if text.strip() == "/new" else "chat"
        db.execute("INSERT OR IGNORE INTO jobs(mid,user_id,kind,prompt,media) VALUES(?,?,?,?,?)",
                   (mid, user_id, kind, text, json.dumps(media, ensure_ascii=False) if kind == "chat" else "[]"))
    WAKE.set()


HELP = """Команды MAX для Codex
/model — показать модели
/model <ID> [уровень] — переключить модель
/model auto — выбрать модель аккаунта по умолчанию
/effort [уровень] — посмотреть или сменить уровень рассуждений
/new — начать новый чат
/resume [номер] — показать чаты или продолжить выбранный
/compact — сократить контекст текущего чата
/status — показать модель и номер чата
/menu или /help — показать кнопки и команды"""

APP = None


def app_client():
    global APP
    if APP is None:
        no_proxy = "localhost,127.0.0.1,::1"
        env = {
            "HOME": os.environ["HOME"], "USER": "codex-max", "LANG": "C.UTF-8",
            "PATH": "/usr/bin:/bin",
            "HTTP_PROXY": PROXY, "HTTPS_PROXY": PROXY, "http_proxy": PROXY,
            "https_proxy": PROXY, "WS_PROXY": PROXY, "WSS_PROXY": PROXY,
            "NO_PROXY": no_proxy, "no_proxy": no_proxy,
        }
        APP = CodexAppServer(STATE, env)
    return APP


def get_pref(name):
    with database() as db:
        row = db.execute("SELECT value FROM codex_preferences WHERE name=?", (name,)).fetchone()
        return row["value"] if row else None


def save_prefs(**values):
    with database() as db:
        db.executemany("INSERT INTO codex_preferences VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                       values.items())


def saved_threads():
    with database() as db:
        rows = db.execute("SELECT number,thread_id FROM codex_threads ORDER BY number DESC").fetchall()
        return {r["number"]: r["thread_id"] for r in rows}


def get_models():
    choices = app_client().models()
    if not choices:
        raise AppServerError("No account models returned by Codex")
    return choices


def default_model(choices):
    return next((name for name, spec in choices.items() if spec.get("isDefault")), next(iter(choices)))


def model_and_effort(choices):
    model = get_pref("model")
    if model not in choices:
        model = default_model(choices)
    efforts = [e["reasoningEffort"] for e in choices[model].get("supportedReasoningEfforts", [])]
    effort = get_pref("effort")
    if effort not in efforts:
        effort = choices[model].get("defaultReasoningEffort")
    return model, effort, efforts


def active_number(thread_id):
    return next((number for number, stored in saved_threads().items() if stored == thread_id), None)


def command(text):
    verb, _, args = text.partition(" ")
    args = args.strip()
    if verb in ("/help", "/menu"):
        return HELP
    if verb == "/new":
        save_prefs(thread=None, legacy_migrated="1")
        return "Следующее сообщение начнёт новый чат Codex."
    if verb == "/resume":
        threads = saved_threads()
        if not args:
            current = get_pref("thread")
            lines = [f"№{number}" + (" • текущий" if thread_id == current else "")
                     for number, thread_id in list(threads.items())[:15]]
            return ("Чаты Codex\n" + "\n".join(lines) + "\n\nПродолжить чат: /resume <номер>"
                    if lines else "У этого шлюза ещё нет сохранённых чатов Codex.")
        number = int(args) if args.isascii() and args.isdecimal() and len(args) <= 12 else None
        thread_id = threads.get(number)
        if thread_id is None:
            return "Такого чата нет в этом шлюзе. Список чатов покажет /resume."
        app_client().resume_thread(thread_id, STATE)
        save_prefs(thread=thread_id)
        return f"Продолжаю чат Codex №{number}."
    if verb == "/compact":
        thread_id = get_pref("thread")
        if not thread_id:
            return "Текущий чат ещё не начат."
        server = app_client()
        server.resume_thread(thread_id, STATE)
        server.compact(thread_id)
        return "Codex сократил контекст текущего чата."
    if verb not in ("/models", "/model", "/effort", "/status"):
        return "Команды этого шлюза перечислены в /help."
    choices = get_models()
    selected, effort, efforts = model_and_effort(choices)
    if verb == "/status":
        number = active_number(get_pref("thread"))
        return f"Модель {selected}\nУровень рассуждений {effort or 'по умолчанию'}\nЧат {number or 'ещё не начат'}"
    if verb in ("/model", "/models"):
        if not args or verb == "/models":
            names = [name + (" • текущая" if name == selected else "") for name in choices]
            return "Доступные модели Codex\n" + "\n".join(names) + "\n\nПереключить модель: /model <ID>"
        args_parts = args.split()
        if len(args_parts) > 2:
            return "Формат команды: /model <ID> [уровень]."
        requested = args_parts[0]
        target = default_model(choices) if requested == "auto" else requested
        if target not in choices:
            return "Этой модели нет в списке аккаунта. Доступные ID покажет /model."
        new_effort = args_parts[1] if len(args_parts) == 2 else None
        allowed = [e["reasoningEffort"] for e in choices[target].get("supportedReasoningEfforts", [])]
        if new_effort is not None and new_effort not in allowed:
            return "Для этой модели доступны уровни " + ", ".join(allowed) + "."
        save_prefs(model=None if requested == "auto" else target, effort=new_effort)
        return f"Следующий запрос пойдёт к {target}" + (f" с уровнем {new_effort}." if new_effort else ".")
    if not args:
        return f"Текущий уровень {effort or 'по умолчанию'}\nДоступны: " + ", ".join(efforts + ["auto"])
    if args != "auto" and args not in efforts:
        return "Выбери уровень из списка /effort."
    save_prefs(effort=None if args == "auto" else args)
    return f"Уровень изменён на {args}."


def import_legacy(server, thread_id, job):
    if get_pref("legacy_migrated"):
        return
    with database() as db:
        rows = db.execute("""
            SELECT prompt, answer FROM jobs
            WHERE complete=1 AND kind='chat' AND sent>0 AND rowid < ? AND answer IS NOT NULL
              AND rowid > COALESCE((SELECT max(rowid) FROM jobs WHERE kind='reset' AND rowid < ?), 0)
            ORDER BY rowid DESC LIMIT 8
        """, (job["rowid"], job["rowid"])).fetchall()
    history = []
    for row in reversed(rows):
        if row["answer"].startswith("Codex сейчас не ответил."):
            continue
        history.extend([
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": row["prompt"]}]},
            {"type": "message", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": row["answer"]}]},
        ])
    if history:
        server.call("thread/inject_items", {"threadId": thread_id, "items": history})


def native_reply(job):
    choices = get_models()
    model, effort, _ = model_and_effort(choices)
    server = app_client()
    thread_id = get_pref("thread")
    created = thread_id is None
    if created:
        thread_id = server.start_thread(STATE, model)
        import_legacy(server, thread_id, job)
    else:
        server.resume_thread(thread_id, STATE)
    media = json.loads(job["media"])
    if media:
        with tempfile.TemporaryDirectory(prefix="max-attachment-") as directory:
            inputs, notices = input_items(job["prompt"], media, Path(directory),
                                          bool(IMAGE_MODELS.intersection(choices[model].get("inputModalities", []))))
            if not inputs:
                return "\n\n".join(notices)
            answer = server.turn(thread_id, inputs, model, effort, job["mid"])
            if notices:
                answer = "\n\n".join([answer, *notices])
    else:
        inputs = [{"type": "text", "text": job["prompt"]}]
        answer = server.turn(thread_id, inputs, model, effort, job["mid"])
    if created:
        with database() as db:
            db.execute("INSERT INTO codex_threads(thread_id) VALUES (?)", (thread_id,))
            db.executemany("INSERT INTO codex_preferences VALUES (?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                           (("thread", thread_id), ("legacy_migrated", "1")))
    return answer[:10500]


def prepare_reply(job):
    global APP
    if job["kind"] == "paired":
        return "Чат с Codex подключён. Напиши сообщение или отправь /help."
    text = job["prompt"].strip()
    try:
        if job["kind"] == "reset":
            return command("/new")
        if job["media"] == "[]" and text.startswith("/") and re.match(r"^/[a-zA-Z]+(?:\s|$)", text):
            return command(text)
        return native_reply(job)
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        LOG.warning("Codex gateway request failed: %s", str(exc) if isinstance(exc, AppServerError) else type(exc).__name__)
        if APP:
            APP.close()
            APP = None
        return "Codex не завершил запрос. Повтори сообщение или команду."


def worker():
    failed = 0
    while True:
        try:
            with database() as db:
                job = db.execute("SELECT rowid, * FROM jobs WHERE complete=0 ORDER BY rowid LIMIT 1").fetchone()
            if job is None:
                WAKE.wait(2)
                WAKE.clear()
                continue
            answer = job["answer"]
            if answer is None:
                answer = prepare_reply(job)
                with database() as db:
                    db.execute("UPDATE jobs SET answer=?, media='[]' WHERE mid=?", (answer, job["mid"]))
            chunks = [answer[pos:pos+1900] for pos in range(0, len(answer), 1900)]
            for index in range(job["sent"], len(chunks)):
                send(job["user_id"], chunks[index], buttons_for(job, answer) if index == 0 else None)
                with database() as db:
                    db.execute("UPDATE jobs SET sent=? WHERE mid=?", (index+1, job["mid"]))
            with database() as db:
                db.execute("UPDATE jobs SET complete=1 WHERE mid=?", (job["mid"],))
                db.execute("DELETE FROM jobs WHERE complete=1 AND rowid NOT IN (SELECT rowid FROM jobs WHERE complete=1 ORDER BY rowid DESC LIMIT 200)")
            failed = 0
        except HTTPError as exc:
            LOG.warning("MAX delivery HTTP %s", exc.code)
            if exc.code in (400, 403, 404):
                with database() as db:
                    db.execute("UPDATE jobs SET complete=1 WHERE mid=?", (job["mid"],))
                failed = 0
            else:
                failed += 1
                time.sleep(min(2 ** min(failed, 6), 60))
        except (URLError, OSError, sqlite3.Error, RuntimeError) as exc:
            LOG.warning("Worker retry: %s", type(exc).__name__)
            failed += 1
            time.sleep(min(2 ** min(failed, 6), 60))


class Webhook(BaseHTTPRequestHandler):
    def log_message(self, *_):
        return

    def reply(self, number):
        self.send_response(number)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.reply(200 if self.path == "/healthz" else 404)

    def do_POST(self):
        self.connection.settimeout(8)
        if self.path != "/webhook":
            return self.reply(404)
        supplied = self.headers.get("X-Max-Bot-Api-Secret", "")
        if not hmac.compare_digest(supplied.encode(), SECRET.encode()):
            return self.reply(403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 65536:
                return self.reply(413)
            event = json.loads(self.rfile.read(length))
            if not isinstance(event, dict):
                return self.reply(400)
            enqueue(event)
        except (ValueError, OSError):
            return self.reply(400)
        except sqlite3.Error:
            LOG.warning("Could not save an incoming update")
            return self.reply(503)
        self.reply(200)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Private Codex gateway for MAX")
    parser.add_argument("--transport", choices=("polling", "webhook"), default="polling")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    initialize()
    threading.Thread(target=worker, daemon=True).start()
    if args.transport == "webhook":
        LOG.info("MAX webhook ready on 127.0.0.1:18764")
        ThreadingHTTPServer(("127.0.0.1", 18764), Webhook).serve_forever()
    else:
        LOG.info("Starting MAX polling")
        polling()
