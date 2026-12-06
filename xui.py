import argparse
import concurrent.futures
import http.client
import json
import re
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit


PANEL = 2053
PORT = 17890
REMARK = "Codex to MAX"
PREFIX = "codex-max-"
XUI = Path("/usr/local/x-ui/x-ui")
DB = Path("/etc/x-ui/x-ui.db")
TARGETS = {
    "https://auth.openai.com/.well-known/openid-configuration": "200",
    "https://api.openai.com/v1/models": "401",
}


class PanelError(RuntimeError):
    pass


def validate_subscription(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise PanelError("Укажи публичный HTTPS-адрес подписки.")
    return url


def api(token, base, path, fields=None, as_json=False):
    conn = http.client.HTTPConnection("127.0.0.1", PANEL, timeout=40)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json",
               "X-Requested-With": "XMLHttpRequest"}
    body = None
    if fields is not None:
        headers["Content-Type"] = "application/json" if as_json else "application/x-www-form-urlencoded"
        body = json.dumps(fields).encode() if as_json else urlencode(fields)
    try:
        conn.request("GET" if fields is None else "POST", base + path, body=body, headers=headers)
        response = conn.getresponse()
        try:
            data = json.loads(response.read())
        except ValueError:
            data = {}
        if response.status != 200 or not isinstance(data, dict) or data.get("success") is not True:
            raise PanelError(f"Ошибка API 3x-ui ({response.status}) на {path}.")
        return data.get("obj")
    finally:
        conn.close()


@contextmanager
def panel_admin():
    name = "codex-to-max-setup-" + secrets.token_hex(8)
    with sqlite3.connect(DB, timeout=10) as db:
        settings = dict(db.execute("SELECT key,value FROM settings WHERE key IN ('webBasePath','webPort','webListen')"))
    path = str(settings.get("webBasePath", "")).strip("/")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{12,128}", path) or str(settings.get("webPort")) != str(PANEL) or settings.get("webListen") != "127.0.0.1":
        raise PanelError("Панель должна принадлежать этой установке и слушать 127.0.0.1:2053.")
    base = f"/{path}/panel/"
    try:
        process = subprocess.run([XUI, "setting", "-getApiToken", "-tokenName", name, "-tokenScope", "admin"],
                                 capture_output=True, text=True, timeout=20)
        match = re.search(r"^apiToken:\s+(\S+)\s*$", process.stdout, re.MULTILINE)
        if process.returncode or not match:
            raise PanelError("Не удалось получить временный ключ 3x-ui.")
        yield lambda path, fields=None, as_json=False: api(match[1], base, path, fields, as_json)
    finally:
        with sqlite3.connect(DB, timeout=15) as db:
            db.execute("DELETE FROM api_tokens WHERE name=?", (name,))


def import_subscription(call, url):
    for agent in ("Hiddify", "3x-ui-outbound-sub/1.0"):
        try:
            nodes = call("api/xray/outbound-subs/parse", {"url": url, "userAgent": agent})
            if nodes:
                break
        except PanelError:
            continue
    else:
        raise PanelError("3x-ui не смогла прочитать подписку. Нужен HTTPS-адрес подписки с поддерживаемыми Xray ссылками.")

    fields = {"url": url, "remark": REMARK, "tagPrefix": PREFIX, "userAgent": agent,
              "enabled": "true", "prepend": "false", "allowPrivate": "false",
              "allowInsecure": "false", "updateInterval": 600}
    endpoint = "api/xray/outbound-subs"
    saved = call(endpoint)
    ours = [row for row in (saved or []) if row.get("remark") == REMARK and row.get("tagPrefix") == PREFIX]
    if len(ours) > 1:
        raise PanelError("Найдено несколько подписок с именем Codex to MAX.")
    if ours:
        identifier = ours[0]["id"]
        call(f"{endpoint}/{identifier}", fields)
    else:
        result = call(endpoint, fields)
        identifier = result["id"]
    imported = call(f"{endpoint}/{identifier}/refresh", {})
    if not isinstance(imported, list) or not imported:
        raise PanelError("Подписка сохранилась, но в ней нет подходящих исходящих узлов.")
    print(f"3x-ui: импортировано узлов подписки — {len(imported)}.", flush=True)
    return imported


def proxy_check(port):
    for url, expected in TARGETS.items():
        process = subprocess.run(["curl", "--silent", "--show-error", "--noproxy", "", "--proxy",
                                  f"http://127.0.0.1:{port}", "--connect-timeout", "7", "--max-time", "10",
                                  "--output", "/dev/null", "--write-out", "%{http_code}", url],
                                 capture_output=True, text=True, timeout=12)
        if process.returncode or process.stdout != expected:
            return False
    return True


def select_nodes(nodes):
    representatives = {}
    for node in nodes:
        settings = node.get("settings") or {}
        entries = settings.get("vnext") or settings.get("servers") or []
        address = settings.get("address") or (entries[0].get("address") if entries else None)
        network = (node.get("streamSettings") or {}).get("network")
        node_tag = node.get("tag")
        if node_tag:
            representatives.setdefault((address or node_tag, node.get("protocol"), network), node)
    options = list(representatives.values())
    pool_size = min(12, len(options))
    return [options[i * len(options) // pool_size] for i in range(pool_size)]


def choose_exit(nodes):
    candidates = select_nodes(nodes)
    if not candidates:
        raise PanelError("В подписке нет исходящих узлов для проверки.")
    binaries = [path for path in (XUI.parent / "bin").glob("xray-linux-*") if path.is_file()]
    if len(binaries) != 1:
        raise PanelError("Не найден однозначный бинарный файл Xray.")
    sockets = [socket.socket() for _ in candidates]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        ports = [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()
    inbounds = [{"tag": f"probe-{i}", "listen": "127.0.0.1", "port": port, "protocol": "http"}
                for i, port in enumerate(ports)]
    rules = [{"type": "field", "inboundTag": [inbound["tag"]], "outboundTag": node["tag"]}
             for inbound, node in zip(inbounds, candidates)]
    with tempfile.TemporaryDirectory(prefix="codex-to-max-proxy-") as temporary:
        path = Path(temporary) / "probe.json"
        path.write_text(json.dumps({"log": {"loglevel": "none"}, "inbounds": inbounds,
                                    "outbounds": candidates, "routing": {"rules": rules}}), encoding="utf-8")
        with subprocess.Popen([binaries[0], "run", "-c", path], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as process:
            try:
                with socket.create_connection(("127.0.0.1", ports[0]), timeout=2):
                    pass
            except OSError:
                # Xray needs a moment to initialise its listeners.
                for _ in range(20):
                    if process.poll() is not None:
                        raise PanelError("Тестовый Xray не запустился с импортированными узлами.")
                    try:
                        with socket.create_connection(("127.0.0.1", ports[0]), timeout=.2):
                            break
                    except OSError:
                        time.sleep(.15)
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=len(candidates)) as workers:
                    results = list(workers.map(proxy_check, ports))
            finally:
                if process.poll() is None:
                    process.terminate()
    for node, success in zip(candidates, results):
        if success:
            return node["tag"]
    raise PanelError("Проверенные узлы не открыли авторизацию и API OpenAI. Попробуй другую подписку.")


def configure_inbound(call, exit_tag):
    endpoint = "api/inbounds"
    entries = call(f"{endpoint}/list/slim") or []
    same_port = [entry for entry in entries if entry.get("port") == PORT]
    for entry in same_port:
        if (entry.get("remark"), entry.get("listen"), entry.get("protocol")) != (REMARK, "127.0.0.1", "http"):
            raise PanelError(f"Порт {PORT} уже занят другой записью 3x-ui.")
    if len(same_port) > 1:
        raise PanelError(f"Найдено несколько входящих подключений на порту {PORT}.")
    if same_port:
        inbound = same_port[0]
    else:
        with socket.socket() as test_socket:
            test_socket.bind(("127.0.0.1", PORT))
        inbound = call(f"{endpoint}/add", {"remark": REMARK, "port": PORT, "listen": "127.0.0.1",
                                             "protocol": "http", "enable": False, "expiryTime": 0,
                                             "settings": {}, "streamSettings": {}, "sniffing": {"enabled": False}}, True)
    tag = inbound["tag"]
    response = call("api/xray/", {})
    response = json.loads(response) if isinstance(response, str) else response
    config = response["xraySetting"]
    config = json.loads(config) if isinstance(config, str) else config
    routing = config.setdefault("routing", {})
    if routing.get("script"):
        raise PanelError("Настройщик ожидает маршрутизацию Xray на основе правил.")
    rules = routing.setdefault("rules", [])
    remaining = [rule for rule in rules if rule.get("inboundTag") != [tag]]
    remaining.append({"type": "field", "inboundTag": [tag], "outboundTag": exit_tag})
    routing["rules"] = remaining
    form = {"xraySetting": json.dumps(config, ensure_ascii=False), "outboundTestUrl": response.get("outboundTestUrl", "")}
    call("api/xray/update", form)
    if not inbound.get("enable"):
        call(f"{endpoint}/setEnable/{inbound['id']}", {"enable": True}, True)
        call("api/xray/update", form)
    for attempt in range(3):
        if proxy_check(PORT):
            print(f"3x-ui: входящий HTTP-прокси 127.0.0.1:{PORT} работает через узел подписки.")
            return
        if attempt < 2:
            time.sleep(2)
    raise PanelError("Входящее подключение сохранено, но трафик Codex через него не прошёл контрольную проверку.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Set up the local Codex route in 3x-ui")
    parser.add_argument("subscription_file", type=Path)
    args = parser.parse_args()
    try:
        subscription_url = validate_subscription(args.subscription_file.read_text().strip())
        with panel_admin() as client:
            configure_inbound(client, choose_exit(import_subscription(client, subscription_url)))
    except PanelError as error:
        raise SystemExit(str(error)) from None
    except (OSError, sqlite3.Error, subprocess.SubprocessError, KeyError, ValueError) as error:
        raise SystemExit(f"Не удалось завершить настройку 3x-ui ({type(error).__name__}).") from None
