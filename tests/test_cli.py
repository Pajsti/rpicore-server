"""The command line: every command fits the modules, settings have names, the menu edits and saves."""
import ast
import inspect
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

try:
    import psutil                                                   # noqa: F401
except ImportError:
    sys.modules["psutil"] = mock.MagicMock()

import click
import yaml
from click.testing import CliRunner

from rpicore.cli import configure, fields, ui
from rpicore.cli.client import CliError
from rpicore.cli.parser import SECRET_WORDS, Root, _next_words, cli
from rpicore.core.manager import _discover_module_class
from rpicore.modules.base import deep_merge

ROOT = Path(__file__).resolve().parents[1]
MODULES = [n for n in fields.FIELDS]
CLASSES = {n: _discover_module_class(n) for n in MODULES}
YAML = yaml.safe_load((ROOT / "config/default.yaml").read_text(encoding="utf-8"))["modules"]
MAC = "AA:BB:CC:DD:EE:FF"


def defaults(module: str) -> dict:
    return deep_merge(sys.modules[CLASSES[module].__module__].DEFAULTS, YAML.get(module) or {})


class FakeClient:
    """Answers like a server; a call that doesn't fit the module's method is an error of the test."""

    ANSWERS = {
        ("fishfeeder", "get_state"): {"feed_times": ["07:15"], "schedule_enabled": True, "next_feed": None},
        ("fishfeeder", "get_history"): [{"ts": 1.0, "source": "plán", "result": "ok"}],
        ("camera", "camera_controls"): {"controls": {}, "config": {"brightness": 0}, "error": None},
        ("camera", "speakers"): {"device": "", "automatic": "Repro", "speakers": [{"id": "alsa:1", "name": "Repro", "connected": True}]},
        ("camera", "live_state"): {}, ("camera", "set_controls"): {}, ("camera", "take_snapshot"): "/x/a.jpg",
        ("media", "list_radio"): [{"name": "Radio Paradise", "url": "http://x"}],
        ("media", "bt_pair"): {"ok": True, "steps": [{"step": "Pair", "ok": True}]}, ("media", "bt_scan"): [{"mac": MAC, "name": "Repro"}],
        ("media", "bt_status"): {}, ("media", "bt_connect"): True, ("media", "spotify_engines"): {}, ("media", "spotify_state"): {},
        ("media", "current_sink"): {}, ("media", "queue_list"): {"items": [{"pos": 0, "title": "A"}], "current": 0},
        ("utility", "climate_range"): {"points": [[1.0, 21.5, None, 1000.0]]},
        ("utility", "list_jobs"): [{"id": "j1", "name": "Záloha", "enabled": True}],
        ("automation", "list_rules"): [{"id": "r1", "name": "Klip", "triggers": ["event:camera.motion"], "actions": ["camera:clip"], "match": "all"}],
        ("automation", "list_switches"): [{"id": "s1", "name": "Dveře", "pin": 5}],
        ("automation", "rule_commands"): {"conditions": [], "actions": [{"cmd": "camera:clip", "name": "Uložit klip"}]},
        ("automation", "gpio_read"): 1,
        ("smarthome", "list_rules"): [{"id": "h1", "name": "Horko", "entity": "e", "operator": ">", "value": 1, "action": "a"}],
        ("smarthome", "get_overview"): {}, ("smarthome", "ha_get_all_states"): [], ("smarthome", "ha_get_state"): {"state": "on"},
        ("storage", "disk_usage"): {}, ("storage", "remove_smb_user"): {"shares_closed": ["a"]},
        ("network", "pihole_status"): {"installed": False}, ("network", "get_vpn_status"): {},
        ("network", "generate_vpn_peer"): {"config": "[Interface]\n", "warning": "pozor"},
        ("tunnel", "get_status_info"): {}, ("tailscale", "get_status_info"): {}, ("dev", "run_script"): {"stdout": "x\n", "exit_code": 0},
        ("dev", "kv_list"): {"a": 1},
    }

    def __init__(self, refuse=""):
        self.calls, self.saved, self.posts, self.actions, self.refuse = [], [], [], [], refuse
        self.cfg = {m: defaults(m) for m in MODULES}

    def status(self):
        return {"modules": {m: {"status": "running", "config": {}} for m in MODULES}, "available": MODULES, "stats": {}, "host": {},
                "media": {"state": "stop", "volume": 40}, "climate": {"ts": 1.0, "temperature": 21, "humidity": 40, "pressure": 1000},
                "wled_url": "", "pihole": False}

    def call(self, module, method, *args, timeout=None, **kw):
        inspect.signature(getattr(CLASSES[module], method)).bind(None, *args, **kw)
        self.calls.append((module, method, *args))
        return self.ANSWERS.get((module, method))

    def config(self, module, full=False):
        return deep_merge(self.cfg[module], {})

    def set_config(self, module, values):
        if self.refuse:
            raise CliError(self.refuse)
        self.saved.append((module, values))
        for key, v in values.items():
            at = self.cfg[module]
            *path, last = key.split(".")
            for p in path:
                at = at.setdefault(p, {})
            at[last] = v

    def module_action(self, module, action):
        self.actions.append((module, action))

    @staticmethod
    def _ok(r, what=""):
        return r

    def get(self, path, **kw):
        return {"files": [{"name": "a.mkv", "path": "/r/a.mkv", "mtime": 1.0}], "devices": [{"name": "PC", "mac": MAC, "broadcast": "192.168.1.255"}],
                "entries": [{"ip": "192.168.1.20", "label": "Telefon", "role": "read"}], "all_perms": ["read", "config"], "meta": {"mode": "acl"},
                "roles": {"admin": {"perms": ["read", "config"]}, "read": {"perms": ["read"]}, "default": {"perms": []}}}

    def post(self, path, body=None, **kw):
        self.posts.append((path, body))
        return {"ok": True}


def run(line, client=None, **kw):
    import shlex
    client = client or FakeClient()
    r = CliRunner().invoke(cli, shlex.split(line), obj={"client": client}, **kw)
    return r, client


class Commands(unittest.TestCase):
    LINES = """
        feed | feed status | feed now -y | feed stop | feed times | feed times 07:15,19:00 | feed schedule off | feed history | feed test -y
        camera | camera home | camera away | camera toggle | camera clip | camera snapshot | camera record start | camera record stop
        camera motion on | camera speakers | camera speakers use auto | camera speakers use Repro | camera speakers test
        camera picture | camera picture brightness | camera picture brightness 20 | camera picture brightness 20 --try
        camera files | camera files list -s | camera files rm 1 -y | media | media play | media play / | media play Rock/a.mp3 | media pause
        media stop | media next | media prev | media vol | media vol 40 | media seek 1:30 | media repeat on | media random off | media autoplay on
        media browse | media browse Rock | media playlists | media playlists Ráno | media queue | media queue add a.mp3 | media queue play 1
        media queue rm 1 | media queue clear | media update | media radio | media radio play 1 | media radio play "radio p" | media radio add A http://a
        media radio rm 1 -y | media bt | media bt scan | media bt pair AA:BB:CC:DD:EE:FF | media bt connect | media bt disconnect | media cards
        media output | media output dac | media spotify | media spotify control next | media spotify control seek 90 | media spotify engine
        media spotify engine mix --mix-mode auto | climate | climate --json | climate history | climate history --all --csv
        rule | rule commands klip | rule add X --if event:camera.motion --then camera:clip --any | rule edit 1 --name Y | rule on 1 | rule off Klip | rule rm r1 -y
        button | button add X 5 --single camera:clip | button off 1 | button rm 1 -y | gpio 5 | gpio 5 on
        job | job add X 07:30 "echo 1" | job off 1 | job rm Záloha -y | home | home list | home state light.x | home on light.x | home off light.x
        home toggle light.x | home mqtt a/b 1 | home rule | home rule add X sensor.t ">" 28 ha:a/b/c | home rule rm 1 -y
        storage | storage disks | storage mount /dev/sda1 --auto | storage unmount /dev/sda1 | storage automount /dev/sda1 on | storage share
        storage share add a /mnt/a -u petr | storage share rm a -y | storage user | storage user rm petr -y
        network pihole | network pihole pause | network pihole enable | network pihole gravity | network pihole upstream 1.1.1.1
        network pihole allow a.cz | network pihole block a.cz --remove | network vpn | network vpn add telefon | network vpn rm telefon -y
        network wol | network wol wake PC | network wol wake AA:BB:CC:DD:EE:FF | network wol add PC AA:BB:CC:DD:EE:FF | network wol rm 1
        cast | cast scan | cast play TV | cast pause TV | cast stop TV | cast quit TV | cast camera TV | cast vol TV 30 | cast url TV http://a
        cast youtube TV https://youtu.be/abc | tunnel | tunnel quick 8000 -y | tunnel route | tunnel route add a / 80 | tunnel route rm a
        tunnel cloudflare list | tunnel cloudflare login | tunnel cloudflare create a | tunnel cloudflare dns a.cz | tunnel cloudflare delete a -y
        tailscale | tailscale funnel on -y | tailscale lan off | access | access set Telefon editor | access label 1 X | access rm 1 -y
        access mode password | access roles | access roles read --allow config:camera | access roles read --reset
        dev scripts | dev script a.py x | dev ps | dev start a "sleep 1" | dev stop a | dev output a | dev kv | dev kv a | dev kv a 1 | dev kv a --rm
        system fan | system fan on | system usb | system reboot -y | portal | portal wled 192.168.1.60 | portal update
        smarthome | automation | fishfeeder | googlecast | net wol | config camera | config camera motion | config camera --json
    """

    def test_every_command_fits_the_modules(self):
        for line in filter(None, (x.strip() for x in re.split(r" \| |\n", self.LINES))):
            with self.subTest(line):
                r, _ = run(line)
                self.assertEqual(r.exit_code, 0, f"{r.output}\n{r.exception!r}")

    def test_all_commands_are_tried(self):
        def walk(cmd, path):
            if isinstance(cmd, click.Group):
                for n, sub in cmd.commands.items():
                    yield from walk(sub, path + [n])
            else:
                yield " ".join(path)
        from rpicore.cli import commands
        ours = [p for g in ("feed camera media climate rule button gpio job home storage network cast tunnel tailscale access dev system portal").split()
                for p in walk(cli.commands[g], [g])]
        lines = [x.strip() for x in re.split(r" \| |\n", self.LINES)]
        missing = [p for p in ours if not any((x + " ").startswith(p + " ") for x in lines)]
        self.assertEqual(sorted(missing), sorted([
            "feed status"] * 0 + ["button list", "button on", "camera files get", "camera status", "cast list", "home status", "job list", "job on",
            "media bt status", "media radio list", "media status", "network pihole status", "rule list", "storage share list", "storage user add",
            "storage user list", "system poweroff", "tailscale exit", "tailscale status", "tunnel status", "access list",
            "dev login", "tunnel login"]))                         # they ask for a password, see below
        self.assertTrue(commands)

    def test_login_of_the_web_server_and_the_tunnel(self):
        for module in ("dev", "tunnel"):
            c = FakeClient()
            with mock.patch.object(c, "call", wraps=c.call) as call, mock.patch("rpicore.cli.commands._client", return_value=c):
                r = CliRunner().invoke(cli, [module, "login", "petr"], input="dlouhé heslo\ndlouhé heslo\n")
            self.assertEqual(r.exit_code, 0, r.output); self.assertNotIn("dlouhé", r.output)
            call.assert_called_once_with(module, "set_login", "petr", "dlouhé heslo")

    def test_right_values_are_sent(self):
        for line, want in (("media queue play 3", ("media", "queue_play", 2)), ("media seek 1:30", ("media", "seek", 90.0)),
                           ("media play /", ("media", "play_file", "")), ("media vol 140", ("media", "set_volume", 100)),
                           ("network pihole pause 10", ("network", "pihole_disable", 600)), ("job off 1", ("utility", "toggle_job", "j1", False)),
                           ("cast youtube TV https://www.youtube.com/watch?v=abc", ("googlecast", "cast_youtube", "TV", "abc")),
                           ("storage share add a /mnt/a --read-only", ("storage", "add_share", "a", "/mnt/a", False, False, None))):
            with self.subTest(line):
                self.assertIn(want, run(line)[1].calls)

    def test_dangerous_things_ask(self):
        for line in ("feed now", "feed test", "system reboot", "system poweroff", "camera files rm 1", "rule rm 1", "tunnel quick 80", "tailscale funnel on",
                     "access mode open", "storage user rm petr", "access rm 1"):
            with self.subTest(line):
                _, c = run(line, input="n\n")
                self.assertFalse([x for x in c.calls if not x[1].startswith(("list_", "get_"))] + c.posts)

    def test_passwords_are_typed_hidden(self):
        r, c = run("password --gateway", input="stare\nnoveheslo1\nnoveheslo1\n")
        self.assertEqual(c.posts, [("/api/password", {"old": "stare", "new": "noveheslo1", "target": "gateway"})])
        self.assertNotIn("noveheslo1", r.output)
        r, c = run("storage user add petr", input="tajne123\ntajne123\n")
        self.assertIn(("storage", "add_smb_user", "petr", "tajne123"), c.calls)
        self.assertNotIn("tajne123", r.output)

    def test_ambiguous_name(self):
        from rpicore.cli.commands import _find
        items = [{"name": "Radio 1"}, {"name": "Radio 2"}]
        self.assertEqual(_find(items, "2", "name"), items[1])
        self.assertEqual(_find(items, "radio 2", "name"), items[1])
        with self.assertRaises(CliError):
            _find(items, "radio", "name")

    def test_help_shows_everything_once(self):
        out = run("-h")[0].output
        for n, c in cli.commands.items():
            if not c.hidden:
                self.assertEqual(len(re.findall(rf"^  {n}  ", out, re.M)), 1, n)
        self.assertNotIn("Další:", out)
        self.assertTrue(all(v in cli.commands for v in Root.ALIASES.values()))

    def test_completion(self):
        self.assertIn("radio", _next_words(["media"]))
        self.assertEqual(_next_words(["feed", "schedule"]), ["on", "off"])
        self.assertIn("play", _next_words(["media", "radio"]))
        self.assertEqual(_next_words(["nesmysl"]), [])


class Fields(unittest.TestCase):
    def test_settings_have_names_and_exist(self):
        for m in MODULES:
            have = set(configure.flatten(defaults(m)))
            with self.subTest(m):
                self.assertEqual([k for k in fields.FIELDS[m] if k not in have and not k.endswith(("password_hash", "stream_token"))     # these two arise when it runs
                                  and not any(h.startswith(k + ".") for h in have)], [])
                self.assertEqual([k for k in have if fields.of(m, k).label == k.rpartition(".")[2] and not k.startswith("throttle.costs.")], [])

    def test_choices_fit_the_values(self):
        for m in MODULES:
            now = configure.flatten(defaults(m))
            for k, f in fields.FIELDS[m].items():
                if f.choices and not f.use:
                    self.assertIn(now[k], [v for v, _ in f.choices], f"{m}.{k}")

    def test_commands_in_hints_exist(self):
        for m in MODULES:
            for k, f in fields.FIELDS[m].items():
                for text in re.findall(r"rpicore ([a-z][a-z ]*)", f"{f.use} {f.hint}"):
                    cmd = cli
                    for word in text.split():
                        if isinstance(cmd, click.Group):
                            cmd = cmd.get_command(click.Context(cmd), word)
                            self.assertIsNotNone(cmd, f"{m}.{k}: {text}")


class Values(unittest.TestCase):
    def test_parse(self):
        p = configure.parse
        self.assertEqual(p("640x480", [1280, 720]), [640, 480])
        self.assertEqual(p("07:15, 19:00", ["07:01"]), ["07:15", "19:00"])
        self.assertEqual(p("17, 27", []), [17, 27])
        self.assertEqual(p("0,5", 1), 0.5)
        self.assertEqual((p("7", 1), type(p("7", 1.5))), (7, int))
        self.assertEqual(p(" 07 ", "x"), "07")
        for bad in ("abc", "nan", "inf", ""):
            with self.assertRaises(ValueError):
                p(bad, 3)


class Menu(unittest.TestCase):
    """The real menu, only the keys come from a list."""

    def edit(self, module, keys, client=None, typed=()):
        client = client or FakeClient()
        press, typed = iter(keys), iter(typed)
        with mock.patch.object(ui, "_key", lambda: next(press)), mock.patch.object(ui, "ask", lambda *a, **k: next(typed)), \
                mock.patch.object(ui.click, "echo", lambda *a, **k: None):
            saved = configure.Editor(client, module, True, SECRET_WORDS).run()
        self.assertIsNone(next(press, None), "not all keys were used")
        return saved, client

    def rows(self, module, prefix=""):
        return [k for _, k in configure.Editor(FakeClient(), module, True, SECRET_WORDS).page(prefix)]

    def test_switch_number_and_section_are_saved_together(self):
        top = self.rows("camera")
        motion = self.rows("camera", "motion.")
        keys = (["down"] * top.index("retention_days") + ["enter"] + ["down"] * (top.index("motion") - top.index("retention_days")) + ["enter"]
                + ["down"] * motion.index("motion.enabled") + ["enter", "esc", "esc", "enter", "esc"])
        saved, c = self.edit("camera", keys, typed=["14"])
        self.assertTrue(saved)
        self.assertEqual(c.saved, [("camera", {"retention_days": 14, "motion.enabled": True})])
        self.assertEqual(c.actions, [])

    def test_nothing_changed_saves_nothing(self):
        saved, c = self.edit("camera", ["enter", "enter", "esc"])           # auto_start on and off again
        self.assertFalse(saved)
        self.assertEqual(c.saved, [])

    def test_choice_wrong_number_and_drop(self):
        top = self.rows("fishfeeder")
        keys = ["down"] * top.index("cycles") + ["enter", "esc", "down", "down", "enter"]
        saved, c = self.edit("fishfeeder", keys, typed=["abc", "3"])         # asked again after a wrong value, then thrown away
        self.assertFalse(saved)
        self.assertEqual(c.saved, [])

    def test_refused_by_the_server_stays_open(self):
        c = FakeClient(refuse="Moc")
        saved, _ = self.edit("camera", ["enter", "s", "esc", "down", "down", "enter"], c)
        self.assertFalse(saved)

    def test_restart_is_offered(self):
        rows = self.rows("dev", "http.")
        keys = ["end", "up", "enter"] if self.rows("dev")[-2] == "http" else []
        keys += ["down"] * rows.index("http.enabled") + ["enter", "s", "down", "enter", "esc", "esc"]
        _, c = self.edit("dev", keys)
        self.assertEqual(c.saved, [("dev", {"http.enabled": False})])
        self.assertEqual(c.actions, [("dev", "restart")])

    def test_secret_is_never_shown(self):
        c = FakeClient()
        c.cfg["network"]["hotspot"]["password"] = "velmitajne"
        e = configure.Editor(c, "network", True, SECRET_WORDS)
        self.assertTrue(e.secret("hotspot.password"))
        self.assertNotIn("velmitajne", str([e.row("field", k) for k in e.keys]))

    def test_typing(self):
        def ask(*keys, **kw):
            press = iter(keys)
            with mock.patch.object(ui, "_key", lambda: next(press)), mock.patch.object(ui.click, "echo", lambda s="", **k: self.pages.append(s)):
                return ui.ask("Titulek", "Hodnota", ["nápověda"], **kw)
        self.pages = []
        self.assertEqual(ask("1", "2", "back", "3", "enter"), "13")
        self.assertEqual(ask("enter"), "")
        self.assertIsNone(ask("x", "esc"))
        self.assertEqual(ask("vložený text\n", "up", "enter"), "vložený text")
        self.assertEqual(ask("a", "\x15", "b", "enter"), "b")
        self.pages = []
        self.assertEqual(ask("tajne", "enter", secret=True), "tajne")
        self.assertNotIn("tajne", "".join(self.pages))

    def test_draws_in_any_window(self):
        rows = [ui.Row("Nastavení " + "x" * n, "hodnota" * (n % 7), "nápověda " * 5) for n in range(60)]
        for size in ((20, 5), (40, 10), (80, 24), (200, 60)):
            out = []
            with mock.patch.object(ui.shutil, "get_terminal_size", lambda *_: __import__("os").terminal_size(size)), \
                    mock.patch.object(ui.click, "echo", lambda s="", **k: out.append(s)):
                for at in (0, 30, 59):
                    ui._draw("Titulek", rows, list(range(60)), at, "abc", "nápověda", "poznámka")
            for page in out:
                lines = click.unstyle(page).replace("\x1b[H", "").replace("\x1b[K", "").replace("\x1b[J", "").split("\n")
                self.assertTrue(all(len(x) <= max(30, size[0]) for x in lines), (size, max(map(len, lines))))
                if size[1] >= 10:
                    self.assertLessEqual(len(lines), size[1])

    def test_without_terminal_only_prints(self):
        r, c = run("config")
        self.assertEqual(r.exit_code, 1)
        self.assertIn("camera", r.output)
        r, _ = run("config camera")
        self.assertIn("motion.enabled", r.output)


class Modules(unittest.TestCase):
    def test_one_broken_module_does_not_stop_the_others(self):
        c = FakeClient()

        def action(module, what):
            if module == "googlecast":
                raise CliError("Chybí knihovna")
            c.actions.append((module, what))
        c.module_action = action
        r, _ = run("start dev googlecast tunnel", c)
        self.assertEqual((r.exit_code, c.actions), (1, [("dev", "start"), ("tunnel", "start")]))
        self.assertIn("googlecast: Chybí knihovna", r.output)


class SetOne(unittest.TestCase):
    def test_after_saving(self):
        _, c = run("config utility climate.interval 60")
        self.assertEqual((c.saved, c.calls), ([("utility", {"climate.interval": 60})], [("utility", "climate_apply")]))
        r, c = run("config media spotify.name Doma")
        self.assertIn("restart media", r.output)
        r, c = run("config camera motion.sensitivity 40")
        self.assertNotIn("restart", r.output)
        r, _ = run("config network hotspot.password velmitajne1")
        self.assertNotIn("velmitajne1", r.output)

    def test_only_python_310(self):
        for f in (ROOT / "rpicore/cli").glob("*.py"):
            ast.parse(f.read_text(encoding="utf-8"), feature_version=(3, 10))


if __name__ == "__main__":
    unittest.main()
