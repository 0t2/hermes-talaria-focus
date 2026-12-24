"""hermes talaria-focus status | restart on|off | test | uninstall"""
import fcntl
import os
import shutil
import sys
import time

from . import board, chats, text
from .worker import claim

PLUGIN = "talaria-focus"
CLOSED = "關著。要打開請執行 hermes -p default talaria-focus on"
OFF = "沒有在跑。剛裝好的話等一分鐘再試，不然請確認 hermes gateway 已啟動，而且 kanban.dispatch_in_gateway 沒有關掉"
AGAIN = f"hermes -p {{0}} plugins enable {PLUGIN} && hermes -p {{0}} {PLUGIN} uninstall"        # a broken-off removal has switched it off already


def arguments(parser):
    parts = parser.add_subparsers(dest="focus_command")
    parts.add_parser("status", help="看它有沒有在跑、讀到什麼")
    parts.add_parser("off", help="暫時關掉通知、寫回和自動接續")
    parts.add_parser("on", help="再打開")
    flip = parts.add_parser("restart", help="交接被擋時要不要自動接回去")
    flip.add_argument("value", choices=["on", "off"])
    parts.add_parser("test", help="送一則測試通知到最近用過的對話")
    parts.add_parser("uninstall", help="停掉並移除 Focus 和它留下的資料")


def run(focus, args):
    return dict(status=status, on=switch, off=switch, restart=restart, test=test, uninstall=uninstall).get(args.focus_command or "status")(focus, args) or 0


def running(focus):
    """The worker holds its lock as long as it lives, also through a long first pass."""
    lock = claim(focus.folder)
    if lock is not None:
        os.close(lock)
    return lock is None


def half(focus):
    """What to do about a broken-off removal, or "" when there is none."""
    line = AGAIN.format(focus.ctx.profile_name or "default")
    return f"移除到一半，不會再通知。請執行這一行移除完：{line}" if focus.stopped() else ""


def reading(focus, on, read, begun, now):
    if not focus.multica().ready():
        return "這台機器沒有登入 multica"
    if not read:
        return "還沒讀過"
    if not on or read < begun and now - begun < 180:                 # just started, and the first reading takes a while
        return "上次讀到 " + text.clock(read, now)
    return "讀得到" if now - read < 180 else f"讀不到，停在 {text.clock(read, now)}（連不上，或登入過期了）"


def there(chat):
    """The chat still exists, as far as anybody can tell."""
    try:
        return chat["profile"] in chats.profiles() and chats.rows(chat, 1) is not None
    except Exception:
        return True


def status(focus, args):
    auto = focus.ctx.get_config("auto_restart", True) if focus.main else focus.setting("auto_restart", True)
    with focus.ledger() as led:
        last, now, on, broken = led.get("pass"), time.time(), running(focus), half(focus)
        print("狀態　　：" + (broken or (CLOSED if not focus.on else "執行中" if on else OFF)))
        print("上次檢查：" + (text.clock(last, now) if last else "還沒有"))
        print("Multica ：" + reading(focus, on and focus.on and not broken, led.get("read"), led.get("begun") or 0, now))
        print("自動接續：" + ("開" if auto else "關"))
        count = sum(i["kind"] in ("ask", "look", "stopped") and i["state"] in ("told", "listed", "sent") for i in led.open_items())
        print(f"等你處理：{count} 件（看板「{board.NAME}」）")
        if led.get("error"):
            print("上次錯誤：" + led.get("error")["what"])


def restart(focus, args):
    on = args.value == "on"
    return store(focus, "auto_restart", on, f"restart {args.value}", f"自動接續已{'開啟' if on else '關閉'}，一分鐘內生效。")


def switch(focus, args):
    on = args.focus_command == "on"
    return store(focus, "active", on, args.focus_command, "Focus 已打開，幾秒內開始運作。關著時還在等你的事只列在看板。" if on else "Focus 已關閉，幾秒內停止通知、寫回和自動接續。")


def store(focus, name, value, words, said):
    if not focus.main:                                               # only the default profile's worker reads the settings
        print(f"這個設定由 default 決定，請執行 hermes -p default {PLUGIN} {words}", file=sys.stderr)
        return 1
    focus.ctx.set_config(name, value)
    print(said)


def test(focus, args):
    """Goes the same way as a real notice: the worker sees the request and wakes the chat."""
    if half(focus) or not focus.on or not running(focus):
        print("Focus " + (half(focus) or (CLOSED if not focus.on else OFF) + "。"))
        return 1
    with focus.ledger() as led:
        if not led.get("recent") or not there(led.get("recent")):
            print("還不知道要送到哪個對話。請先在任一對話說一句話，再執行一次。")
            return 1
        led.set("test", time.time())
    print("兩分鐘內，你最近用過的那個對話會收到一則測試通知。")


def uninstall(focus, args):
    """Every step may be repeated. When one breaks off, the same command does the rest."""
    from hermes_constants import get_default_hermes_root
    root = get_default_hermes_root()
    homes = {name: root if name == "default" else root / "profiles" / name for name in chats.profiles()}
    def installed():
        return [name for name, home in homes.items() if (home / "plugins" / PLUGIN).is_dir()]
    print("移除中，要十幾秒。中斷了的話，執行這一行就會接著移除：\n" + AGAIN.format((installed() or ["default"])[0]), flush=True)
    try:
        why = remove(focus.folder, homes, installed())
    except board.Refused as e:
        why = f"還沒有移除完：{e}。請再執行一次："
    if why:
        print(why + "\n" + AGAIN.format((installed() or ["default"])[0]), file=sys.stderr)
        return 1


def remove(folder, homes, names):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "stopping").touch()                                    # every running copy steps aside from now on
    for name in names:
        board.hermes("plugins", "disable", PLUGIN, profile=name)
    fd = os.open(folder / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    for _ in range(60):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            time.sleep(1)
    else:
        return "背景工作停不下來。請先執行 hermes gateway restart，再執行一次："
    if any(b["slug"] == board.BOARD for b in board.rows(board.hermes("kanban", "boards", "list", "--json"))):
        for sub in board.rows(board.kanban("notify-list", "--json")):
            board.kanban("notify-unsubscribe", "--platform", sub["platform"], "--chat-id", sub["chat_id"], sub["task_id"])
        board.hermes("kanban", "boards", "rm", board.BOARD, "--delete")
    for one in folder.glob("focus.db*"):
        one.unlink()
    for name in reversed(names):                                     # default last, so that the line shown above works until then
        try:
            board.hermes("plugins", "remove", PLUGIN, profile=name)
        except board.Refused:
            if (homes[name] / "plugins" / PLUGIN).is_dir():          # or else it only took too long
                raise
    for home in homes.values():
        (home / "cache" / "plugin-update-locks" / (PLUGIN + ".lock")).unlink(missing_ok=True)
        shutil.rmtree(home / "plugin-data" / folder.name, ignore_errors=True)
    shutil.rmtree(folder, ignore_errors=True)
    print("已移除：" + "、".join(names) + " 的外掛、看板「" + board.NAME + "」、訂閱和紀錄。寫進 Multica 的留言會留著。")
