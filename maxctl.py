import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import ssl
import subprocess
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request


STATE = Path("/var/lib/codex-to-max")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def openers(config):
    context = ssl.create_default_context(cafile=str(config / "max-ca.pem"))
    return (build_opener(ProxyHandler({}), HTTPSHandler(context=context), NoRedirect()),
            build_opener(ProxyHandler({}), NoRedirect()))


def api(client, token, endpoint, data=None):
    request = Request("https://platform-api2.max.ru" + endpoint,
                      data=None if data is None else json.dumps(data).encode(),
                      headers={"Authorization": token, "Content-Type": "application/json"})
    with client.open(request, timeout=15) as result:
        return json.load(result)


def assert_transport(subs, webhook_url):
    if not webhook_url and subs:
        raise ValueError("У бота уже настроен webhook. Для режима опроса нужен бот без webhook.")
    if webhook_url:
        parsed = urlsplit(webhook_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.port not in (443, None)
                or parsed.path != "/codex-to-max/webhook" or parsed.username or parsed.query or parsed.fragment):
            raise ValueError("Ожидается публичный адрес https://ДОМЕН/codex-to-max/webhook.")


def preflight(config, webhook_url=None):
    token = (config / "max-token").read_text().strip()
    client, public = openers(config)
    profile = api(client, token, "/me")
    if not profile.get("is_bot"):
        raise ValueError("Токен MAX не относится к боту.")
    subs = api(client, token, "/subscriptions").get("subscriptions", [])
    assert_transport(subs, webhook_url)
    return client, public, token, profile, subs


def register(config, url):
    client, public, token, _, previous = preflight(config, url)
    secret = (config / "webhook-secret").read_text().strip()
    request = Request(url, data=b'{"update_type":"health_check"}',
                      headers={"Content-Type": "application/json", "X-Max-Bot-Api-Secret": secret})
    with public.open(request, timeout=12) as result:
        if result.status != 200:
            raise ValueError("Публичный HTTPS-обработчик не вернул 200.")
    result = api(client, token, "/subscriptions", {"url": url, "secret": secret,
                 "update_types": ["message_created"]})
    if not result.get("success"):
        raise ValueError("MAX не принял webhook.")
    expected = {subscription["url"] for subscription in previous} | {url}
    actual = {subscription["url"] for subscription in api(client, token, "/subscriptions")["subscriptions"]}
    if not expected <= actual:
        raise ValueError("Не удалось подтвердить новый и ранее зарегистрированные webhook.")
    print("Webhook зарегистрирован в MAX.")


def pairing_code(config, restart):
    database = STATE / "chat.sqlite"
    if database.exists():
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
            row = db.execute("SELECT 1 FROM owner").fetchone()
        if row:
            print("Личный чат MAX уже привязан.")
            return
    code = secrets.token_urlsafe(12)
    path = config / "pair-sha256"
    temporary = path.with_name(path.name + "." + secrets.token_hex(5))
    with os.fdopen(os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        stream.write(hashlib.sha256(code.encode()).hexdigest() + "\n")
    os.replace(temporary, path)
    if restart:
        subprocess.run(["systemctl", "restart", "codex-to-max"], check=True)
    print(f"Отправь боту в MAX /pair {code}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Manage MAX credentials and pairing for Codex to MAX")
    parser.add_argument("--config-dir", type=Path, default=Path("/etc/codex-to-max"))
    parser.add_argument("command", choices=("check", "register", "pair", "prepare-pair"))
    parser.add_argument("url", nargs="?")
    args = parser.parse_args()
    try:
        if args.command == "check":
            _, _, _, profile, _ = preflight(args.config_dir, args.url)
            name = profile.get("username") or ""
            print(f"Бот MAX: https://max.ru/{name}" if re.fullmatch(r"[a-zA-Z0-9_]+", name) else "Токен бота MAX проверен.")
        elif args.command == "register":
            if not args.url:
                raise ValueError("Укажи URL вебхука.")
            register(args.config_dir, args.url)
        else:
            pairing_code(args.config_dir, restart=args.command == "pair")
    except HTTPError as error:
        raise SystemExit(f"Запрос MAX или webhook вернул HTTP {error.code}.") from None
    except (OSError, sqlite3.Error) as error:
        raise SystemExit(f"Операция с MAX не завершилась ({type(error).__name__}).") from None
    except ValueError as error:
        raise SystemExit(str(error)) from None
