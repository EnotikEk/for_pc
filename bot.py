import argparse
import ctypes
import errno
import getpass
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import string
import subprocess
import sys
import threading
import time
import zipfile
from collections import OrderedDict, deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen


ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
TOKEN_FILE = ROOT / "token.txt"
SYSTEM = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
LOGS = ROOT / "logs"
DEVICES = ROOT / "computers.json"
CONNECTION = ROOT / "connection.json"
ONLINE_SECONDS = 20
COMMAND_SECONDS = 12
LAN_NETWORKS = tuple(ipaddress.IPv4Network(network) for network in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
))
COMPUTERS = "🖥 Компьютеры"
ADD_COMPUTER = "➕ Добавить компьютер"
GIB = 1024 ** 3
TELEGRAM_HOST = "api.telegram.org"
TELEGRAM_URL = f"https://{TELEGRAM_HOST}"
MENU = {
    "📊 Статус": "status",
    "💽 Диски": "disks",
    "📋 Процессы": "processes",
    "▶️ Задачи": "tasks",
    "🕓 История": "history",
    "⚡ Питание": "power",
}
POWER = {
    "lock": ("Заблокировать экран", ()),
    "shutdown": ("Выключить через 60 секунд", ("/s", "/t", "60")),
    "restart": ("Перезагрузить через 60 секунд", ("/r", "/t", "60")),
    "abort": ("Отменить выключение или перезагрузку", ("/a",)),
}


class ApiError(Exception):
    pass


def network_error(exc):
    reason = exc.reason if isinstance(exc, URLError) else exc
    code = getattr(reason, "winerror", None) or getattr(reason, "errno", None)
    label = errno.errorcode.get(code, type(reason).__name__)
    return f"{label} {code}" if type(code) is int else label


class Telegram:
    def __init__(self, token):
        self.url = f"{TELEGRAM_URL}/bot{token}/"

    def call(self, method, **payload):
        request = Request(
            self.url + method,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=25) as response:
                result = json.load(response)
        except HTTPError as exc:
            raise ApiError(f"{method}: HTTP {exc.code}") from None
        except (URLError, OSError) as exc:
            hint = " Проверь сеть: python bot.py --check-network." if method == "getMe" else ""
            raise ApiError(f"{method}: ошибка связи с Telegram ({network_error(exc)}).{hint}") from None
        except ValueError:
            raise ApiError(f"{method}: не удалось прочитать ответ Telegram") from None
        if not result["ok"]:
            raise ApiError(f"{method}: запрос отклонён")
        return result["result"]


def controls(rows):
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": action} for label, action in row]
            for row in rows
        ]
    }


def platform_name():
    if sys.platform == "linux" and (
        os.environ.get("TERMUX_VERSION") or "com.termux/" in os.environ.get("PREFIX", "")
    ):
        return "android"
    return sys.platform


def disk_usage():
    platform = platform_name()
    if platform == "android":
        yield "Хранилище Termux", shutil.disk_usage(ROOT)
        return
    if platform == "linux":
        yield from linux_disk_usage()
        return
    kernel = ctypes.windll.kernel32
    mask = kernel.GetLogicalDrives()
    for index, letter in enumerate(string.ascii_uppercase):
        root = f"{letter}:\\"
        if mask & (1 << index) and kernel.GetDriveTypeW(root) == 3:
            try:
                yield root, shutil.disk_usage(root)
            except OSError:
                continue


def linux_disk_usage():
    seen = set()
    mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace")
    for line in mounts.splitlines():
        fields, separator, details = line.partition(" - ")
        if not separator:
            continue
        _, _, device, _, mount, *_ = fields.split()
        source = details.split()[1]
        if mount != "/" and (not source.startswith("/dev/") or device in seen):
            continue
        path = re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), mount)
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        seen.add(device)
        yield path, usage


class MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_ulong),
        ("load", ctypes.c_ulong),
        *[(name, ctypes.c_ulonglong) for name in (
            "total", "available", "total_page", "available_page",
            "total_virtual", "available_virtual", "available_extended",
        )],
    ]


def pc_status():
    platform = platform_name()
    if platform in {"linux", "android"}:
        uptime, ram = "недоступно", "недоступна"
        try:
            uptime = timedelta(seconds=int(float(Path("/proc/uptime").read_text().split()[0])))
        except (OSError, ValueError, IndexError):
            pass
        try:
            memory = {key: int(value) for key, value in re.findall(
                r"^(MemTotal|MemAvailable|MemFree):\s+(\d+)", Path("/proc/meminfo").read_text(), re.M,
            )}
            total = memory["MemTotal"]
            available = memory.get("MemAvailable", memory.get("MemFree", 0))
            ram = f"{(total - available) / 1024 ** 2:.1f} из {total / 1024 ** 2:.1f} ГБ"
        except (OSError, KeyError):
            pass
        name = "Termux" if platform == "android" else socket.gethostname()
        return f"🟢 {name} на связи\nВремя работы: {uptime}\nОЗУ: {ram}"
    kernel = ctypes.windll.kernel32
    kernel.GetTickCount64.restype = ctypes.c_ulonglong
    uptime = timedelta(seconds=kernel.GetTickCount64() // 1000)
    memory = MemoryStatus()
    memory.length = ctypes.sizeof(memory)
    ram = "недоступна"
    if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
        ram = f"{(memory.total - memory.available) / GIB:.1f} из {memory.total / GIB:.1f} ГБ"
    return f"🟢 {socket.gethostname()} на связи\nВремя работы: {uptime}\nОЗУ: {ram}"


def run_system(program, args):
    if sys.platform != "win32":
        return subprocess.run([program, *args], capture_output=True, timeout=10, check=False)
    return subprocess.run(
        [str(SYSTEM / program), *args], capture_output=True, timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW, check=False,
    )


def read_termux_battery():
    try:
        result = run_system("termux-battery-status", [])
    except FileNotFoundError:
        raise ValueError("Установи пакет в Termux: pkg install termux-api.") from None
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Termux не смог получить заряд. Проверь команду termux-battery-status в терминале.") from None
    if result.returncode == 0:
        try:
            data = json.loads(result.stdout)
        except ValueError:
            data = None
        if isinstance(data, dict):
            percent = data.get("percentage")
            if type(percent) is not int or not 0 <= percent <= 100:
                level, scale = data.get("level"), data.get("scale")
                percent = None
                if type(level) is int and type(scale) is int and 0 <= level <= scale and scale > 0:
                    percent = round(100 * level / scale)
            if percent is not None:
                plugged = data.get("plugged")
                charging = (
                    data.get("status") in ("CHARGING", "FULL")
                    or isinstance(plugged, str) and plugged not in ("", "UNKNOWN", "UNPLUGGED")
                )
                return percent, charging
    raise ValueError("Termux не вернул процент заряда. Проверь команду termux-battery-status в терминале.")


def termux_battery_status():
    try:
        percent, _ = read_termux_battery()
    except ValueError as exc:
        return str(exc)
    return f"🔋 Заряд батареи: {percent}%"


def process_list():
    title = "15 процессов с наибольшим расходом ОЗУ"
    platform = platform_name()
    if platform in {"linux", "android"}:
        rows = []
        try:
            entries = list(Path("/proc").iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            try:
                status = (entry / "status").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            rss = re.search(r"^VmRSS:\s+(\d+)", status, re.M)
            if rss:
                name = status.partition("\n")[0].partition(":")[2].strip()
                rows.append((int(rss[1]), entry.name, name))
        rows.sort(reverse=True)
        if platform == "android":
            title = "Процессы, доступные Termux"
            if not rows:
                return "Android ограничивает доступ Termux к списку процессов."
        return "\n".join([title, *(
            f"{name} (PID {pid}) · {rss / 1024:.1f} МБ" for rss, pid, name in rows[:15]
        )])
    command = (
        "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
        "Get-Process | Sort-Object WorkingSet64 -Descending | "
        "Select-Object -First 15 -Property ProcessName,Id,WorkingSet64 | "
        "ConvertTo-Json -Compress"
    )
    result = run_system(r"WindowsPowerShell\v1.0\powershell.exe", [
        "-NoProfile", "-NonInteractive", "-Command", command,
    ])
    result.check_returncode()
    processes = json.loads(result.stdout.decode("utf-8-sig"))
    if isinstance(processes, dict):
        processes = [processes]
    lines = [
        f"{row['ProcessName']} (PID {row['Id']}) · {row['WorkingSet64'] / (1024 ** 2):.1f} МБ"
        for row in processes
    ]
    return "\n".join([title, *lines])


def save_config(config):
    temporary = CONFIG.with_suffix(".tmp")
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(CONFIG)


def load_config():
    if CONFIG.exists():
        config = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    else:
        config = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    if type(config.get("owner_id")) is not int or config["owner_id"] < 0:
        raise ValueError("owner_id должен быть целым числом от 0.")
    if type(config.get("low_disk_gib")) is not int or config["low_disk_gib"] < 0:
        raise ValueError("low_disk_gib должен быть целым числом от 0.")
    ids = set()
    for task in config["tasks"]:
        if not task_matches_platform(task):
            continue
        task_id = task["id"]
        path_type = Path if sys.platform == "win32" else PurePosixPath
        program = path_type(os.path.expandvars(task["program"]))
        if not re.fullmatch(r"[a-z0-9_-]{1,24}", task_id) or task_id in ids:
            raise ValueError("У каждой задачи должен быть уникальный id (a-z, 0-9, _, -).")
        if not program.is_absolute() or (sys.platform == "win32" and program.suffix.lower() != ".exe"):
            raise ValueError(f"Для задачи {task_id} укажи абсолютный путь к исполняемому файлу.")
        ids.add(task_id)
    return config


def task_matches_platform(task):
    platform = task.get("platform")
    if platform is None:
        platform = "linux" if task["program"].startswith("/") else "win32"
    return platform == platform_name()


def load_token(legacy_token):
    if TOKEN_FILE.exists():
        token = TOKEN_FILE.read_text(encoding="utf-8-sig").strip()
    else:
        token = legacy_token or getpass.getpass("Токен от @BotFather: ").strip()
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise ValueError("Проверь токен Telegram в token.txt.")
    return token


class Bot:
    def __init__(self, config, api):
        self.config = config
        self.api = api
        self.owner = config["owner_id"]
        self.pair_code = secrets.token_urlsafe(12) if not self.owner else None
        self.pair_deadline = time.monotonic() + 600
        self.tasks = {task["id"]: task for task in config["tasks"] if task_matches_platform(task)}
        self.running = {}
        self.history = deque(maxlen=10)
        self.notifications = deque()
        self.pending_power = None
        self.low_disks = set()
        self.next_disk_check = 0
        self.next_battery_check = 0
        self.battery_low_notified = False
        self.battery_high_notified = False

    def send(self, message, markup=None):
        payload = {"chat_id": self.owner, "text": message}
        if markup:
            payload["reply_markup"] = markup
        self.api.call("sendMessage", **payload)

    def menu(self):
        self.show_menu([*self.action_menu(), ADD_COMPUTER], "Управление компьютером")
        self.send("Выбери действие.", controls([
            *self.action_rows(),
            [(ADD_COMPUTER, "setup")],
        ]))

    def action_menu(self, *, local=True):
        return {
            label: action for label, action in MENU.items()
            if action != "power" or not local or platform_name() != "android"
        }

    def action_rows(self, prefix="view", *, local=True):
        buttons = [(label, f"{prefix}:{action}") for label, action in self.action_menu(local=local).items()]
        return [buttons[index:index + 2] for index in range(0, len(buttons), 2)]

    def connection_help(self):
        platform = platform_name()
        command = "python3 bot.py" if platform == "linux" else "python bot.py"
        network_tool = {"linux": "ip -4 addr", "win32": "ipconfig", "android": "настроек Wi‑Fi"}[platform]
        self.send(
            "Бот не нашёл адрес домашней сети. Подключи основной ПК к Wi‑Fi или Ethernet "
            "и перезапусти бота. Если у ПК несколько сетевых интерфейсов, "
            f"укажи нужный IPv4 из {network_tool}: {command} --listen 192.168.1.20."
        )

    def show_menu(self, labels, title):
        self.send(title, {
            "keyboard": [labels[i:i + 2] for i in range(0, len(labels), 2)],
            "resize_keyboard": True,
            "is_persistent": True,
        })

    def record(self, message):
        entry = f"{datetime.now():%d.%m %H:%M} · {message}"
        self.history.appendleft(entry)
        print(entry, flush=True)

    def start_task(self, task_id):
        if task_id in self.running:
            self.send("Эта задача уже выполняется.")
            return
        task = self.tasks[task_id]
        program = Path(os.path.expandvars(task["program"]))
        LOGS.mkdir(exist_ok=True)
        path = LOGS / f"{task_id}.log"
        try:
            with path.open("wb") as output:
                process = subprocess.Popen(
                    [str(program), *task.get("args", [])], cwd=program.parent,
                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                )
        except OSError:
            self.send(f"Не удалось запустить «{task['name']}». Проверь путь и права запуска.")
            return
        self.running[task_id] = process
        message = f"Запущено: {task['name']} (PID {process.pid})."
        self.record(message)
        self.send(message)

    def maintain(self):
        for task_id, process in list(self.running.items()):
            code = process.poll()
            if code is None:
                continue
            del self.running[task_id]
            status = "выполнено" if code == 0 else f"ошибка, код {code}"
            message = f"{self.tasks[task_id]['name']} · {status}. Лог: logs/{task_id}.log"
            self.record(message)
            self.notifications.append(message)
        now = time.monotonic()
        threshold = self.config["low_disk_gib"]
        if self.owner and threshold and now >= self.next_disk_check:
            self.next_disk_check = now + 60
            low = {disk: usage.free for disk, usage in disk_usage() if usage.free < threshold * GIB}
            for disk in low.keys() - self.low_disks:
                self.notifications.append(f"⚠️ Диск {disk} · осталось {low[disk] / GIB:.1f} ГБ.")
            self.low_disks = set(low)
        if self.owner and platform_name() == "android" and now >= self.next_battery_check:
            self.next_battery_check = now + 60
            self.check_battery()
        while self.notifications:
            self.send(self.notifications[0])
            self.notifications.popleft()

    def check_battery(self):
        try:
            percent, charging = read_termux_battery()
        except ValueError:
            return
        if percent <= 10 and not self.battery_low_notified:
            self.notifications.append(f"🪫 Телефон разряжается. Осталось {percent}%.")
        self.battery_low_notified = percent <= 10
        if percent < 80:
            self.battery_high_notified = False
        elif charging and not self.battery_high_notified:
            self.notifications.append(f"🔋 Телефон зарядился до {percent}%. Порог 80% достигнут.")
            self.battery_high_notified = True

    def power(self, action):
        if platform_name() == "android":
            self.send("Управление питанием телефона недоступно из Termux.")
            return
        label, args = POWER[action]
        if sys.platform == "linux":
            program, args = {
                "lock": ("loginctl", ("lock-session",)),
                "shutdown": ("shutdown", ("-P", "+1")),
                "restart": ("shutdown", ("-r", "+1")),
                "abort": ("shutdown", ("-c",)),
            }[action]
            try:
                success = run_system(program, args).returncode == 0
            except OSError:
                success = False
        elif action == "lock":
            success = bool(ctypes.windll.user32.LockWorkStation())
        else:
            success = run_system("shutdown.exe", args).returncode == 0
        message = f"Команда принята: {label}." if success else f"Система отклонила команду: {label}. Проверь системные права и доступность сеанса."
        self.record(message)
        self.send(message)

    def callback(self, action):
        prefix, _, value = action.partition(":")
        if action == "setup":
            self.connection_help()
        elif prefix == "view" and value in MENU.values():
            self.local_action(value)
        elif action == "battery:status" and platform_name() == "android":
            self.send(termux_battery_status())
        elif prefix == "task" and value in self.tasks:
            self.start_task(value)
        elif prefix == "power" and value in POWER:
            if platform_name() == "android":
                self.send("Управление питанием телефона недоступно из Termux.")
                return
            if value == "abort":
                self.pending_power = None
                self.power(value)
                return
            nonce = secrets.token_urlsafe(9)
            self.pending_power = (nonce, value, time.monotonic() + 45)
            note = "\nСохрани открытые файлы перед продолжением." if value != "lock" else ""
            self.send(f"{POWER[value][0]}?{note}\nПодтверждение действует 45 секунд.", controls([
                [("Подтвердить", f"yes:{nonce}"), ("Отмена", f"no:{nonce}")],
            ]))
        elif prefix in {"yes", "no"}:
            pending = self.pending_power
            if not pending or pending[0] != value or time.monotonic() > pending[2]:
                self.send("Подтверждение уже недействительно. Открой меню «Питание».")
                return
            self.pending_power = None
            if prefix == "yes":
                self.power(pending[1])
            else:
                self.send("Действие отменено.")

    def message(self, command):
        if command in {ADD_COMPUTER, "Добавить компьютер", "/addpc", "/computers"}:
            self.connection_help()
            return
        self.local_action(MENU.get(command, command.lstrip("/")))

    def local_action(self, command):
        if command == "status":
            self.send(f"{pc_status()}\nАктивных задач: {len(self.running)}")
        elif command == "disks":
            lines = [f"{disk} · свободно {usage.free / GIB:.1f} из {usage.total / GIB:.1f} ГБ"
                     for disk, usage in disk_usage()]
            self.send("\n".join(lines) or "Локальные диски недоступны.")
        elif command == "processes":
            self.send(process_list())
        elif command == "tasks":
            rows = [[(f"{task['name']}{' (выполняется)' if key in self.running else ''}", f"task:{key}")]
                    for key, task in self.tasks.items()]
            if platform_name() == "android":
                rows.insert(0, [("🔋 Заряд батареи", "battery:status")])
            if rows:
                self.send("Выбери задачу.", controls(rows))
            else:
                self.send("Задачи не настроены.")
        elif command == "history":
            self.send("\n".join(self.history) or "В этом сеансе ещё не было действий.")
        elif command == "power":
            if platform_name() == "android":
                self.send("Управление питанием телефона недоступно из Termux.")
                return
            self.send("Управление питанием", controls([
                [(label, f"power:{key}")] for key, (label, _) in POWER.items()
            ]))
        else:
            self.menu()

    def update(self, update):
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        sender = (callback or message).get("from", {}).get("id")
        chat = message.get("chat", {})
        if chat.get("type") != "private" or not sender or chat.get("id") != sender:
            return
        command = message.get("text", "").strip()
        if not self.owner and not callback and time.monotonic() < self.pair_deadline:
            if command.isascii() and secrets.compare_digest(command, f"/connect {self.pair_code}"):
                self.config["owner_id"] = sender
                save_config(self.config)
                self.owner = sender
                self.pair_code = None
                self.menu()
            return
        if sender != self.owner:
            return
        if callback:
            try:
                self.api.call("answerCallbackQuery", callback_query_id=callback["id"])
            except ApiError:
                return
            self.callback(callback.get("data", ""))
        elif time.time() - message.get("date", 0) <= 120:
            self.message(command)

    def run(self):
        offset = None
        while True:
            try:
                updates = self.api.call(
                    "getUpdates", offset=offset, timeout=5, allowed_updates=["message", "callback_query"],
                )
            except ApiError as exc:
                print(exc, flush=True)
                time.sleep(5)
                updates = []
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    self.update(update)
                except ApiError as exc:
                    print(exc, flush=True)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    print(f"Ошибка обработки: {type(exc).__name__}", flush=True)
                    if self.owner:
                        self.notifications.append("Не удалось выполнить действие на ПК.")
            try:
                self.maintain()
            except ApiError as exc:
                print(exc, flush=True)


def agent_package():
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for filename in ("bot.py", "config.example.json"):
            archive.write(ROOT / filename, arcname=filename)
        archive.writestr(
            "start-agent.cmd",
            '@echo off\r\npython "%~dp0bot.py" --agent\r\npause\r\n',
        )
    return data.getvalue()


def read_settings(path):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return {}


def write_settings(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


class Relay:
    def __init__(self, address, port, registry=None, *, public_url=None, legacy_owner=0):
        ip = ipaddress.IPv4Address(address)
        if ip.is_unspecified or not (ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")):
            raise ValueError("Укажи IPv4-адрес ПК в локальной сети или частной VPN.")
        self.registry = registry if registry is not None else DEVICES
        self.devices = read_settings(self.registry)
        for device in self.devices.values():
            device.setdefault("owner", legacy_owner)
        self.lock = threading.Lock()
        self.codes = {}
        self.seen = {}
        self.commands = {}
        self.events = deque()
        self.package = agent_package()
        self.server = ThreadingHTTPServer((address, port), RelayRequest)
        self.server.relay = self
        self.port = self.server.server_port
        self.address = public_url or f"http://{address}:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def new_code(self, owner):
        with self.lock:
            code = secrets.token_urlsafe(12)
            now = time.monotonic()
            self.codes = {key: entry for key, entry in self.codes.items()
                          if entry[0] > now and entry[1] != owner}
            self.codes[code] = (now + 600, owner)
            return code

    def pair(self, code, name):
        with self.lock:
            if not isinstance(code, str):
                return None
            expiry, owner = self.codes.get(code, (0, None))
            if expiry <= time.monotonic():
                return None
            if not isinstance(name, str) or not name.strip() or len(name) > 40 or not name.isprintable():
                return None
            if sum(device["owner"] == owner for device in self.devices.values()) >= 20:
                return None
            key = secrets.token_hex(4)
            while key in self.devices:
                key = secrets.token_hex(4)
            credential = secrets.token_urlsafe(32)
            devices = {**self.devices, key: {"name": name.strip(), "credential": credential, "owner": owner}}
            write_settings(self.registry, devices)
            self.devices = devices
            del self.codes[code]
            self.seen[key] = time.monotonic()
            self.events.append((key, name.strip(), {"text": "Компьютер подключён."}))
            return {"id": key, "credential": credential}

    def poll(self, key, credential, events):
        with self.lock:
            device = self.devices.get(key)
            if not device or not secrets.compare_digest(device["credential"], credential):
                return None
            now = time.monotonic()
            self.seen[key] = now
            if isinstance(events, list):
                queued = sum(event[0] == key for event in self.events)
                for event in events[:20]:
                    if len(self.events) >= 1000 or queued >= 40:
                        break
                    if isinstance(event, dict) and isinstance(event.get("text"), str):
                        self.events.append((key, device["name"], event))
                        queued += 1
            queued = self.commands.pop(key, ())
            return {"commands": [
                {**command, "ttl": expiry - now}
                for expiry, command in queued if expiry > now
            ]}

    def list_devices(self, owner):
        with self.lock:
            now = time.monotonic()
            return {
                key: (device["name"], now - self.seen.get(key, float("-inf")) < ONLINE_SECONDS)
                for key, device in self.devices.items()
                if device["owner"] == owner
            }

    def enqueue(self, owner, key, command):
        with self.lock:
            now = time.monotonic()
            device = self.devices.get(key)
            if not device or device["owner"] != owner or now - self.seen.get(key, float("-inf")) >= ONLINE_SECONDS:
                return False
            queue = self.commands.setdefault(key, deque())
            while queue and queue[0][0] <= now:
                queue.popleft()
            if len(queue) >= 12:
                return False
            queue.append((now + COMMAND_SECONDS, command))
            return True

    def remove(self, owner, key):
        with self.lock:
            if key not in self.devices or self.devices[key]["owner"] != owner:
                return
            devices = {item: value for item, value in self.devices.items() if item != key}
            write_settings(self.registry, devices)
            self.devices = devices
            self.seen.pop(key, None)
            self.commands.pop(key, None)
            self.events = deque(event for event in self.events if event[0] != key)

    def take_events(self, owner):
        with self.lock:
            events = []
            remaining = deque()
            for event in self.events:
                if self.devices[event[0]]["owner"] == owner:
                    events.append(event)
                else:
                    remaining.append(event)
            self.events = remaining
            return events

    def event_owners(self):
        with self.lock:
            return {self.devices[event[0]]["owner"] for event in self.events}


class RelayRequest(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        package = self.server.relay.package
        if self.path != "/agent.zip" or package is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", 'attachment; filename="pc-agent.zip"')
        self.send_header("Content-Length", str(len(package)))
        self.end_headers()
        self.wfile.write(package)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 131072:
                self.send_error(400)
                return
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError
            relay = self.server.relay
            if self.path == "/pair":
                result = relay.pair(payload.get("code"), payload.get("name"))
            elif self.path == "/poll":
                key = self.headers.get("X-Computer-ID", "")
                credential = self.headers.get("Authorization", "").removeprefix("Bearer ")
                result = relay.poll(key, credential, payload.get("events", [])) if credential.isascii() else None
            else:
                self.send_error(404)
                return
        except (ValueError, UnicodeError):
            self.send_error(400)
            return
        if result is None:
            self.send_error(403)
            return
        data = json.dumps(result).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def device_markup(markup, key):
    if not isinstance(markup, dict) or "inline_keyboard" not in markup:
        return None
    rows = []
    for row in markup["inline_keyboard"]:
        buttons = []
        for button in row:
            action = button["callback_data"]
            if action.partition(":")[0] in {"task", "power", "yes", "no", "battery"}:
                scoped = f"pc:{key}:{action}"
                if len(scoped.encode("utf-8")) <= 64:
                    buttons.append((button["text"], scoped))
        if buttons:
            rows.append(buttons)
    return controls(rows) if rows else None


class ComputerBot(Bot):
    def __init__(self, config, api, relay, *, local_enabled=True):
        super().__init__(config, api)
        self.relay = relay
        self.local_enabled = local_enabled
        self.selected = "local" if local_enabled else None
        self.outbox = deque(maxlen=100)

    def name(self, key):
        if key == "local":
            return "Termux" if platform_name() == "android" else socket.gethostname()
        return self.relay.list_devices(self.owner)[key][0]

    def menu(self):
        if self.selected is None:
            self.show_menu([COMPUTERS, ADD_COMPUTER], "Выбери или подключи компьютер.")
            self.computers()
            return
        local = self.selected == "local"
        self.show_menu([*self.action_menu(local=local), COMPUTERS, ADD_COMPUTER], f"Выбран компьютер: {self.name(self.selected)}")
        super().send(f"Управление ПК «{self.name(self.selected)}»", controls([
            *self.action_rows(f"pc:{self.selected}:view", local=local),
            [(COMPUTERS, "list"), (ADD_COMPUTER, "link")],
        ]))

    def send(self, message, markup=None):
        scoped = device_markup(markup, "local")
        if scoped:
            super().send(f"🖥 {self.name('local')}\n{message}", scoped)
        else:
            super().send(message, markup)

    def maintain(self):
        self.outbox.extend(self.relay.take_events(self.owner))
        while self.outbox:
            key, name, event = self.outbox[0]
            if key in self.relay.list_devices(self.owner):
                try:
                    markup = device_markup(event.get("markup"), key)
                except (KeyError, TypeError, AttributeError, UnicodeError):
                    markup = None
                super().send(f"🖥 {name}\n{event['text'][:3800]}", markup)
            self.outbox.popleft()
        if self.local_enabled:
            super().maintain()
        else:
            while self.notifications:
                self.send(self.notifications[0])
                self.notifications.popleft()

    def computers(self):
        devices = {"local": (self.name("local"), True)} if self.local_enabled else {}
        devices.update(self.relay.list_devices(self.owner))
        lines = []
        rows = []
        for key, (name, online) in devices.items():
            mark = "✅ " if key == self.selected else ""
            lines.append(f"{mark}{'🟢' if online else '⚫'} {name}")
            rows.append([(f"{mark}{name}", f"pick:{key}")])
        rows.append([(ADD_COMPUTER, "link")])
        if self.selected in devices and self.selected != "local":
            rows.append([("Отвязать выбранный ПК", f"unlink:{self.selected}")])
        super().send("Компьютеры\n" + "\n".join(lines), controls(rows))

    def dispatch(self, key, kind, value):
        if not self.relay.enqueue(self.owner, key, {"kind": kind, "value": value}):
            super().send("Команда не поставлена в очередь. Проверь статус ПК в меню «Компьютеры» и повтори.")

    def message(self, command):
        if command == "/start":
            self.menu()
            return
        if command in {ADD_COMPUTER, "Добавить компьютер", "/addpc"}:
            self.callback("link")
            return
        if command in {COMPUTERS, "/computers"}:
            self.computers()
            return
        action = MENU.get(command, command.lstrip("/"))
        if self.selected is None:
            self.menu()
        elif self.selected != "local" and action in MENU.values():
            self.dispatch(self.selected, "menu", action)
        else:
            super().message(command)

    def callback(self, action):
        kind, _, value = action.partition(":")
        if action == "list":
            self.computers()
        elif action == "link":
            if len(self.relay.list_devices(self.owner)) >= 20:
                super().send("Подключено 20 дополнительных ПК. Отвяжи один из них для нового подключения.")
                return
            code = self.relay.new_code(self.owner)
            connection = f"{self.relay.address}#{code}"
            rows = []
            download = f"{self.relay.address}/agent.zip"
            instruction = (
                "На втором ПК скачай и распакуй архив. На Windows запусти start-agent.cmd, "
                "на Linux — python3 bot.py --agent, в Termux — python bot.py --agent. "
                "Вставь строку подключения. Для запуска нужен Python."
            )
            if self.relay.address.startswith("https://"):
                rows.append([{"text": "Скачать агент", "url": download}])
            else:
                instruction += f"\nОткрой этот адрес в браузере на втором ПК из той же сети:\n{download}"
            if len(connection) <= 256:
                rows.append([{"text": "Скопировать строку", "copy_text": {"text": connection}}])
            super().send(
                f"{instruction}\n\n{connection}\n\nСтрока одноразовая и действует 10 минут.",
                {"inline_keyboard": rows} if rows else None,
            )
        elif kind == "pick" and ((self.local_enabled and value == "local") or value in self.relay.list_devices(self.owner)):
            self.selected = value
            self.menu()
        elif kind == "unlink" and value in self.relay.list_devices(self.owner):
            super().send(f"Отвязать «{self.name(value)}»?", controls([
                [("Отвязать", f"remove:{value}"), ("Назад", f"pick:{value}")],
            ]))
        elif kind == "remove" and value in self.relay.list_devices(self.owner):
            self.relay.remove(self.owner, value)
            if self.selected == value:
                self.selected = "local" if self.local_enabled else None
                self.menu()
            else:
                self.computers()
        elif kind == "pc":
            key, _, nested = value.partition(":")
            if key == "local" and self.local_enabled:
                super().callback(nested)
            elif key in self.relay.list_devices(self.owner):
                self.dispatch(key, "button", nested)
            else:
                super().send("Этот компьютер был отвязан.")
        else:
            super().send("Кнопка устарела. Открой соответствующее меню заново.")


class PublicBot(Bot):
    def __init__(self, config, api, relay):
        super().__init__(config, api)
        self.pair_code = None
        self.relay = relay
        self.sessions = OrderedDict()

    def session(self, owner):
        if owner not in self.sessions:
            if len(self.sessions) >= 1024:
                self.sessions.popitem(last=False)
            self.sessions[owner] = ComputerBot(
                {**self.config, "owner_id": owner}, self.api, self.relay, local_enabled=False,
            )
        self.sessions.move_to_end(owner)
        return self.sessions[owner]

    def update(self, update):
        callback = update.get("callback_query")
        message = callback.get("message", {}) if callback else update.get("message", {})
        sender = (callback or message).get("from", {}).get("id")
        chat = message.get("chat", {})
        if type(sender) is int and sender > 0 and chat.get("type") == "private" and chat.get("id") == sender:
            self.session(sender).update(update)

    def maintain(self):
        owners = self.relay.event_owners()
        for owner in owners:
            self.session(owner)
        for session in list(self.sessions.values()):
            if not session.outbox and session.owner not in owners:
                continue
            try:
                session.maintain()
            except ApiError as exc:
                if str(exc).endswith(("HTTP 400", "HTTP 403")):
                    session.outbox.popleft()
                print(exc, flush=True)


class Agent(Bot):
    def __init__(self, config):
        super().__init__({**config, "owner_id": 1}, None)
        self.events = deque(maxlen=120)

    def send(self, message, markup=None):
        self.events.append({"text": message, "markup": markup})

    def execute(self, command):
        try:
            if command["kind"] == "menu" and command["value"] in MENU.values():
                self.message(command["value"])
            elif command["kind"] == "button":
                self.callback(command["value"])
        except (OSError, ValueError, subprocess.SubprocessError):
            self.send("Не удалось выполнить действие на ПК.")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(ProxyHandler({}), NoRedirect())


def check_telegram_network():
    opener = build_opener(NoRedirect())
    status = None
    try:
        with opener.open(TELEGRAM_URL, timeout=6) as response:
            status = response.status
    except HTTPError as exc:
        status = exc.code
        exc.close()
    except (URLError, OSError) as exc:
        print(f"HTTPS: {network_error(exc)}")
    if status is not None:
        print(f"{TELEGRAM_HOST}: HTTPS HTTP {status}")
        return status < 400

    try:
        addresses = socket.getaddrinfo(TELEGRAM_HOST, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        print(f"DNS: {network_error(exc)}")
        return False
    for family, label in ((socket.AF_INET, "IPv4"), (socket.AF_INET6, "IPv6")):
        targets = list(dict.fromkeys(address for kind, _, _, _, address in addresses if kind == family))
        if not targets:
            print(f"{label}: DNS не вернул адрес")
            continue
        errors = []
        for target in targets[:2]:
            try:
                with socket.socket(family, socket.SOCK_STREAM) as conn:
                    conn.settimeout(4)
                    conn.connect(target)
            except OSError as exc:
                errors.append(network_error(exc))
            else:
                print(f"{label}: TCP 443 доступен")
                break
        else:
            print(f"{label}: {', '.join(dict.fromkeys(errors))}")
    return False


def agent_request(address, route, payload, connection=None):
    headers = {"Content-Type": "application/json"}
    if connection:
        headers["X-Computer-ID"] = connection["id"]
        headers["Authorization"] = f"Bearer {connection['credential']}"
    request = Request(address + route, data=json.dumps(payload).encode("utf-8"), headers=headers)
    with OPENER.open(request, timeout=5) as response:
        return json.load(response)


def server_address(address, *, public_only=False):
    url = urlsplit(address)
    if not url.hostname or url.username is not None or url.password is not None or url.path or url.query or url.fragment:
        raise ValueError("Укажи адрес сервера без пути, например https://pc.example.com.")
    if url.port is not None and not 0 < url.port <= 65535:
        raise ValueError("Проверь порт сервера.")
    if url.scheme == "https":
        return address
    if public_only or url.scheme != "http":
        raise ValueError("Для публичного сервера укажи адрес HTTPS.")
    ip = ipaddress.IPv4Address(url.hostname)
    if ip.is_unspecified or not (ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")):
        raise ValueError("Адрес должен быть из локальной сети или частной VPN.")
    return address


def run_agent(*, reconnect=False):
    if platform_name() not in {"win32", "linux", "android"}:
        raise ValueError("Агент рассчитан на Windows, Linux и Termux.")
    config = load_config()
    connection = {} if reconnect else read_settings(CONNECTION)
    if not connection:
        address, separator, code = getpass.getpass("Строка подключения из Telegram: ").strip().partition("#")
        if not separator or not code:
            raise ValueError("Вставь строку подключения из Telegram целиком.")
        address = server_address(address)
        default_name = "Termux" if platform_name() == "android" else socket.gethostname()
        name = input(f"Название устройства [{default_name}]: ").strip() or default_name
        connection = agent_request(address, "/pair", {"code": code, "name": name})
        connection["address"] = address
        write_settings(CONNECTION, connection)
    address = server_address(connection["address"])
    agent = Agent(config)
    print("Агент запущен. Для управления оставь это окно открытым.", flush=True)
    disconnected = False
    while True:
        agent.maintain()
        events = list(agent.events)[:20]
        try:
            response = agent_request(address, "/poll", {"events": events}, connection)
        except HTTPError as exc:
            if exc.code == 403:
                raise ValueError("Подключение отозвано. Получи новый код и запусти с --reconnect.") from None
            if not disconnected:
                print(f"Сервер недоступен (HTTP {exc.code}). Повторяю подключение.", flush=True)
            disconnected = True
        except (URLError, OSError):
            if not disconnected:
                print("Сервер недоступен. Повторяю подключение.", flush=True)
            disconnected = True
        else:
            if disconnected:
                print("Связь восстановлена.", flush=True)
            disconnected = False
            for _ in events:
                agent.events.popleft()
            received_at = time.monotonic()
            for command in response["commands"]:
                if time.monotonic() - received_at < command["ttl"]:
                    agent.execute(command)
        time.sleep(2)


def linux_lan_addresses():
    import fcntl
    import struct

    defaults = []
    try:
        routes = Path("/proc/net/route").read_text().splitlines()[1:]
        for line in routes:
            name, destination, _, flags, _, _, metric, *_ = line.split()
            if destination == "00000000" and int(flags, 16) & 3 == 3:
                defaults.append((int(metric), name))
    except OSError:
        pass
    interfaces = dict.fromkeys([name for _, name in sorted(defaults)] + [
        name for _, name in socket.if_nameindex()
    ])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for name in interfaces:
            try:
                request = struct.pack("256s", os.fsencode(name))
                result = fcntl.ioctl(sock, 0x8915, request)  # SIOCGIFADDR
            except OSError:
                continue
            yield socket.inet_ntoa(result[20:24])


def windows_lan_addresses():
    try:
        # Prefer an interface with an IPv4 gateway over on-link tunnel routes.
        routes = run_system("route.exe", ["print", "-4"]).stdout.decode("ascii", errors="ignore")
        defaults = []
        for line in routes.splitlines():
            parts = line.split()
            if len(parts) != 5 or parts[:2] != ["0.0.0.0", "0.0.0.0"]:
                continue
            _, _, gateway, address, metric = parts
            if gateway != "0.0.0.0" and re.fullmatch(r"(\d+\.){3}\d+", gateway) and metric.isdecimal():
                defaults.append((int(metric), address))
        yield from (address for _, address in sorted(defaults))
    except (OSError, subprocess.SubprocessError):
        pass


def local_lan_address():
    candidates = []
    try:
        platform = platform_name()
        if platform == "android":
            # Select a source address without sending a packet or reading Android's route table.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
                route.connect(("1.1.1.1", 443))
                candidates.append(route.getsockname()[0])
        elif platform == "linux":
            candidates.extend(linux_lan_addresses())
        else:
            candidates.extend(windows_lan_addresses())
    except OSError:
        pass
    try:
        candidates.extend(
            address[0] for _, _, _, _, address in socket.getaddrinfo(
                socket.gethostname(), None, family=socket.AF_INET, type=socket.SOCK_STREAM,
            )
        )
    except OSError:
        pass
    for address in candidates:
        ip = ipaddress.IPv4Address(address)
        if any(ip in network for network in LAN_NETWORKS):
            return address
    return None


def main():
    parser = argparse.ArgumentParser(description="ПК на связи")
    parser.add_argument("--listen", metavar="IP", help="Адрес для подключения дополнительных ПК")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--public-url", metavar="HTTPS_URL", help="Публичный режим через HTTPS reverse proxy")
    parser.add_argument("--agent", action="store_true", help="Подключить этот компьютер к боту")
    parser.add_argument("--reconnect", action="store_true", help="Перепривязать ПК в режиме --agent")
    parser.add_argument("--check-network", action="store_true", help="Проверить доступ к Telegram без токена")
    args = parser.parse_args()
    if args.check_network:
        raise SystemExit(0 if check_telegram_network() else 1)
    if args.agent:
        if args.listen or args.public_url:
            parser.error("--agent нельзя использовать одновременно с --listen или --public-url.")
        try:
            run_agent(reconnect=args.reconnect)
        except HTTPError as exc:
            raise ValueError(f"Не удалось подключиться (HTTP {exc.code}). Проверь код и название ПК.") from None
        return
    if args.reconnect:
        parser.error("--reconnect используется вместе с --agent.")
    if platform_name() not in {"win32", "linux", "android"}:
        parser.error("Поддерживаются Windows, Linux и Termux.")
    config = load_config()
    public_url = args.public_url or (config.get("public_url") if not args.listen else None)
    if public_url:
        public_url = server_address(public_url.rstrip("/"), public_only=True)
    local_enabled = not public_url
    if public_url and args.listen not in {None, "127.0.0.1"}:
        parser.error("В публичном режиме reverse proxy должен обращаться к 127.0.0.1.")
    if public_url and os.name == "posix":
        os.umask(0o077)
    if public_url:
        config["public_url"] = public_url
    listen = args.listen or (local_lan_address() if local_enabled else None)
    token = load_token(config.pop("token", None))
    api = Telegram(token)
    identity = api.call("getMe")
    if not TOKEN_FILE.exists():
        temporary = TOKEN_FILE.with_suffix(".tmp")
        temporary.write_text(token + "\n", encoding="utf-8")
        temporary.replace(TOKEN_FILE)
    save_config(config)
    if listen or public_url:
        relay = Relay(
            listen or "127.0.0.1", args.port,
            public_url=public_url, legacy_owner=config["owner_id"],
        )
        if public_url:
            bot = PublicBot(config, api, relay)
        else:
            bot = ComputerBot(config, api, relay, local_enabled=local_enabled)
        print(f"Адрес для дополнительных ПК: {relay.address}", flush=True)
        try:
            api.call("setMyCommands", scope={"type": "all_private_chats"}, commands=[
                {"command": "start", "description": "Главное меню"},
                {"command": "addpc", "description": "Добавить компьютер"},
                {"command": "computers", "description": "Список компьютеров"},
            ])
        except ApiError as exc:
            print(f"Не удалось обновить меню команд Telegram: {exc}", flush=True)
    else:
        bot = Bot(config, api)
    print(f"Бот @{identity['username']} запущен.", flush=True)
    if bot.pair_code:
        print(f"Отправь боту в личном чате в течение 10 минут:\n/connect {bot.pair_code}", flush=True)
    elif local_enabled:
        bot.notifications.append(pc_status())
    bot.run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nБот остановлен.")
    except (ApiError, ValueError, KeyError, OSError) as exc:
        print(f"Ошибка запуска: {exc}", file=sys.stderr)
        sys.exit(1)
