"""Rules of the automation with more conditions and more actions. Run: python -m unittest discover tests"""
import json, re, threading, time, unittest
from pathlib import Path
from unittest import mock

from tests.test_review_core import wait_for                         # noqa: E402  (first: sets the test home and the fake pins)
from tests.test_review_fixes import FakeGpio                        # noqa: E402
from tests.test_walkthrough import I18N, Checks, manager            # noqa: E402
from rpicore.core.eventbus import EventBus                          # noqa: E402
from rpicore.modules.automation import commands as C, module as A   # noqa: E402
from rpicore.modules.base import ModuleStatus                       # noqa: E402

FRIDAY = "2027-01-08"


class Rules(Checks):
    """Rules without the loop: tick() is one pass of it at a given time."""
    def setUp(self):
        super().setUp()
        self.gpio, self.fired, self.now = FakeGpio(), [], [0.0]
        for p in (mock.patch.object(A, "GPIO", self.gpio, create=True), mock.patch.object(A, "HAS_GPIO", True),
                  mock.patch.object(A.time, "time", lambda: self.now[0])):
            p.start(); self.addCleanup(p.stop)
        self.at(f"{FRIDAY} 12:00")

    def at(self, when):
        self.now[0] = time.mktime(time.strptime(when, "%Y-%m-%d %H:%M" + (":%S" if when.count(":") == 2 else "")))

    def module(self, *rules, bus=None, **cfg):
        self.bus = bus or EventBus()
        self.mode, self.asked = ["away"], []
        def setting(d):
            if d["module"] == "camera": self.asked.append(1); d["value"] = self.mode[0]
        self.bus.on("_core.get_setting", setting)
        self.bus.tap(lambda e, d: self.fired.append(e) if e.startswith("do.") else None)
        rules = [{"id": f"r{i}", "name": f"r{i}", "action": f"event:emit:do.{i}", **r} for i, r in enumerate(rules)]
        m = A.AutomationModule({"rules": rules, **cfg}, self.bus)
        m.log, m._persist, m._status = mock.Mock(), mock.Mock(), ModuleStatus.RUNNING
        m.load(); self.m = m
        for r in m._rules.values(): m._since[r.id] = self.now[0]        # what start() does, without its threads
        return m

    def ran(self):
        """Numbers of the rules that ran since the last time."""
        wait_for(lambda: not self.m._running)
        out, self.fired[:] = [e[3:] for e in self.fired], []
        return "".join(sorted(out))

    def tick(self, when=None, seconds=0):
        if when: self.at(when if "-" in when else f"{FRIDAY} {when}")
        self.now[0] += seconds
        for rule in self.m._rules.values():
            if rule.enabled and rule.id not in self.m._broken:
                self.m._check_rule(rule, self.now[0], time.localtime(self.now[0]))
        return self.ran()

    def event(self, name, when=None, **data):
        if when: self.at(when if "-" in when else f"{FRIDAY} {when}")
        self.bus.emit(name, data)
        return self.ran()

    # ── conditions ──

    def test_event_only_when_the_rest_holds(self):
        self.module({"triggers": ["event:camera.motion", "between:22:00-6:00", "camera:away"]})
        self.assertEqual([self.event("camera.motion", t) for t in ("21:59", "22:00", "23:59", "0:00", "5:59", "6:00", "12:00")],
                         ["", "0", "0", "0", "0", "", ""])
        self.mode[0] = "home"; self.bus.emit("camera.mode_changed", {"mode": "home"})
        self.assertEqual(self.event("camera.motion", "23:00"), "")
        self.assertEqual(self.tick("23:01"), "")                                # the rest alone doesn't run it

    def test_night_belongs_to_the_day_it_began(self):
        self.module({"triggers": ["event:x", "day:fri", "between:22:00-6:00"]}, {"triggers": ["event:x", "day:fri"]})
        self.assertEqual([self.event("x", t) for t in (f"{FRIDAY} 2:00", f"{FRIDAY} 23:00", "2027-01-09 2:00", "2027-01-09 23:00")],
                         ["1", "01", "0", ""])

    def test_time_on_working_days(self):
        self.module({"triggers": ["time:7:00", "day:mon-fri"]}, {"triggers": ["day:sat,sun", "time:7:00"]})
        got = {d: "".join(self.tick(f"2027-01-{d:02} {t}") for t in ("6:59:59", "7:00:00", "7:00:30", "7:00:59", "7:01:00")) for d in range(8, 13)}
        self.assertEqual(got, {8: "0", 9: "1", 10: "1", 11: "0", 12: "0"})       # Friday to Tuesday, once each

    def test_one_is_enough(self):
        self.gpio.drive[22] = 0
        self.module({"triggers": ["event:a", "event:b", "gpio:22:HIGH", "time:13:00"], "match": "any"})
        self.assertEqual([self.tick("12:00"), self.event("a"), self.event("b"), self.event("c")], ["", "0", "0", ""])
        self.gpio.drive[22] = 1
        self.assertEqual([self.tick("12:30"), self.tick("12:31"), self.tick("13:00"), self.tick("13:00:20")], ["0", "", "0", ""])

    def test_what_lasts_runs_once_when_it_begins(self):
        self.gpio.drive[22] = 1
        self.module({"triggers": ["gpio:22:HIGH", "between:8:00-10:00"]}, {"trigger": "between:8:00-10:00"},
                    {"triggers": ["camera:home", "gpio:22:HIGH"], "match": "any"})
        self.assertEqual([self.tick(t) for t in ("9:00", "9:01")], ["", ""])     # it was so from the start
        self.assertEqual([self.tick(t) for t in ("10:00", f"2027-01-09 7:59", "2027-01-09 8:00", "2027-01-09 8:01")], ["", "", "01", ""])
        self.gpio.drive[22] = 0; self.assertEqual(self.tick("2027-01-09 8:02"), "")
        self.gpio.drive[22] = 1; self.assertEqual(self.tick("2027-01-09 8:03"), "02")
        self.mode[0] = "home"; self.bus.emit("camera.mode_changed", {})
        self.assertEqual([self.tick("2027-01-09 8:04"), self.tick("2027-01-09 8:05")], ["2", ""])

    def test_interval_only_when_the_rest_holds(self):
        self.gpio.drive[22] = 0
        self.module({"triggers": ["interval:60", "gpio:22:HIGH"]})
        self.assertEqual([self.tick(seconds=s) for s in (59, 1)], ["", ""])
        self.gpio.drive[22] = 1                                                  # not at once, the next one is in a whole minute
        self.assertEqual([self.tick(seconds=s) for s in (1, 58, 1, 59, 1)], ["", "", "0", "", "0"])

    def test_mode_of_the_camera_is_asked_for_only_when_it_changes(self):
        self.module({"triggers": ["camera:home", "gpio:22:LOW"]})
        for i in range(5): self.tick(seconds=1)
        self.assertEqual(len(self.asked), 1)
        self.mode[0] = "home"; self.bus.emit("module.loaded", {"module": "camera"})
        self.assertEqual((self.tick(seconds=1), len(self.asked)), ("0", 2))

    def test_what_can_never_work_is_refused(self):
        m = self.module()
        def add(match, *triggers): m.add_rule("n", list(triggers), "camera:away", match)
        self.refused(add, ("all", "event:a", "event:b"), ("all", "time:7:00", "event:a"), ("all", "time:7:00", "time:8:00"), ("all", "camera:home", "camera:away"),
                     ("all", "gpio:22:HIGH", "gpio:22:LOW"), ("all", "between:1:00-2:00", "between:3:00-4:00"), text="nemůžou platit zároveň")
        self.refused(add, ("all", "time:7:00", "day:mon", "day:tue"), text="do jedné podmínky")
        self.refused(add, ("all", "day:mon"), ("any", "day:mon"), text="nestačí")
        self.refused(add, ("any", "day:mon", "time:7:00"), text="musí platit všechny")
        self.refused(add, *(("all", t) for t in ("between:7:00", "between:7:00-7:00", "between:7:00-25:00", "between:-", "between:")), text="Dobu zadej")
        self.refused(add, *(("all", "time:7:00", t) for t in ("day:", "day:monday", "day:mon,", "day:mon-", "day:8", "day:mon-fri-sun")), text="Dny zadej")
        self.refused(add, ("all", "camera:"), ("all", "camera:toggle"), text="Režim kamery")
        self.refused(add, ("all", "event:a", "xyz"), text="podmínka „xyz“")
        self.refused(add, ("all",), ("all", "", " "), text="Vyplň")
        self.refused(m.add_rule, ("n", "event:a", []), (" ", "event:a", "camera:away"), text="Vyplň")
        self.refused(m.add_rule, ("n", "event:a", ["camera:away", "xyz"]), text="akce „xyz“")
        self.assertEqual(m.list_rules(), [])
        add("all", "time:7:00", "day:sat-mon", "between:6:30–8:00", "camera:away", "gpio:22:high", "gpio:23:0"); add("any", "event:a", "event:b", "time:7:00")
        self.assertEqual(m._parse_days("sat-mon"), {5, 6, 0}); self.assertEqual(m._parse_days("Mon, wed-FRI"), {0, 2, 3, 4})

    def test_broken_rule_in_the_config(self):
        with self.assertLogs("rpicore.automation", "WARNING") as logged:
            self.module({"triggers": ["event:a", "event:b"]}, {"triggers": ["event:a", "nothing"], "match": "any"}, {"trigger": "event:a"}, {"trigger": None})
        self.assertEqual(len(logged.output), 3)
        self.assertEqual([self.event("a"), self.tick()], ["2", ""])
        self.m.update_rule("r1", "r1", ["event:a", "event:b"], "event:emit:do.1", "any")
        self.assertEqual(self.event("a"), "12")

    # ── actions ──

    def test_actions_one_after_another(self):
        calls, hold = [], threading.Event()
        self.addCleanup(hold.set)
        m = self.module({"trigger": "event:a", "actions": ["gpio:set:18:HIGH", "module:media:slow", "camera:away", "module:media:play_radio:http://x:80/y", "gpio:set:18:LOW"]})
        def call(d):
            calls.append((d["method"], d["args"]))
            if d["method"] == "slow": hold.wait(3); raise RuntimeError("no")
        self.bus.on("_core.call_module", call); self.bus.on("camera.set_mode", lambda d: calls.append(d["mode"]))
        self.bus.emit("a")
        self.assertTrue(wait_for(lambda: calls)); self.assertEqual((calls, self.gpio.drive), ([("slow", [])], {18: 1}))
        self.bus.emit("a")                                                      # it still runs
        hold.set(); self.assertTrue(wait_for(lambda: not m._running))
        self.assertEqual((calls, self.gpio.drive), ([("slow", []), "away", ("play_radio", ["http://x:80/y"])], {18: 0}))

    def test_values_for_functions(self):
        m = self.module(bus=manager()._bus)
        for good in ("module:media:set_volume:30", "module:network:pihole_disable", "module:network:pihole_disable:300", "module:camera:restart",
                     "module:media:play_radio:http://x:80/y"):
            m._check_action(good)
        self.refused(m._check_action, "module:media:set_volume", "module:media:set_volume:", "module:media:play_radio", text="potřebuje i hodnotu")
        self.refused(m._check_action, "module:camera:restart:5", "module:media:play:1", text="žádnou hodnotu nepotřebuje")
        self.refused(m._check_action, "module:nothing:play:1", "module:media:_send:1", "module:media:nothing:1", text="neexistuje")

    def test_own_event_does_not_run_the_rule_again(self):
        m = self.module({"trigger": "event:automation.rule_fired"}, {"trigger": "event:a"})
        self.assertEqual(self.event("a"), "01")
        m = self.module({"trigger": "event:automation.rule_fired"}, {"trigger": "event:a"}, {"trigger": "event:automation.*"})
        self.assertEqual(set(self.event("a")), set("012"))                      # they run each other, but it ends
        m.log.error.assert_not_called()

    # ── editing and saving ──

    def test_edited_rule(self):
        self.at(f"{FRIDAY} 6:00")
        m = self.module({"trigger": "time:7:00"}, {"trigger": "interval:600"})
        self.assertEqual(self.tick("7:00:05"), "01")
        new = m.update_rule("r0", " New ", ["time:7:00", "day:fri"], ["event:emit:do.0", "camera:away"])
        self.assertEqual((new["name"], new["triggers"], new["actions"], new["match"], new["fire_count"]),
                         ("New", ["time:7:00", "day:fri"], ["event:emit:do.0", "camera:away"], "all", 1))
        self.assertEqual(self.tick("7:00:30"), "")                              # it has already run this minute
        m.update_rule("r0", "New", "event:a", "event:emit:do.0")
        self.assertEqual([self.event("a"), self.tick("2027-01-15 7:00")], ["0", "1"])
        m.update_rule("r0", "New", "event:b", "event:emit:do.0")
        self.assertEqual([self.event("a"), self.event("b")], ["", "0"])
        m.update_rule("r1", "r1", "interval:60", "event:emit:do.1")             # counts from the change
        self.assertEqual([self.tick(seconds=59), self.tick(seconds=1)], ["", "1"])
        m.toggle_rule("r0", False); m.update_rule("r0", "New", "event:b", "event:emit:do.0")
        self.assertEqual((self.event("b"), m.list_rules()[0]["enabled"]), ("", False))
        m.remove_rule("r0"); self.assertEqual(self.bus.get_listeners().get("b"), None)
        self.refused(m.update_rule, ("r0", "n", "event:a", "camera:away"), text="už neexistuje")

    def test_saved_rules(self):
        m = self.module({"trigger": "time:7:00", "action": "camera:away", "last_fired": 5.0, "fire_count": 3, "enabled": False, "unknown": 1})
        self.assertEqual(m.list_rules()[0]["triggers"], ["time:7:00"])
        m.add_rule("Night", ["event:x", "between:22:00-6:00"], ["camera:away", "shell:true"])
        m.add_rule("Any", ["event:x", "event:y", "event:x"], "camera:away", "any")
        saved = json.loads(json.dumps(m._config["rules"]))
        self.assertEqual(saved[0], {"id": "r0", "name": "r0", "trigger": "time:7:00", "action": "camera:away", "enabled": False, "last_fired": 5.0, "fire_count": 3})
        self.assertEqual([saved[1][k] for k in ("trigger", "action", "triggers", "actions", "match")],
                         ["event:x & between:22:00-6:00", "camera:away + shell:true", ["event:x", "between:22:00-6:00"], ["camera:away", "shell:true"], "all"])
        self.assertEqual((saved[2]["trigger"], saved[2]["triggers"], "actions" in saved[2]), ("event:x | event:y", ["event:x", "event:y"], False))
        self.assertEqual(self.module(*saved).list_rules(), m.list_rules())

    def test_an_older_version_does_not_run_joined_conditions(self):
        """It knows only "trigger", so half of the conditions must not be enough there."""
        parse, num = A.AutomationModule._parse_hhmm, A.num
        for first in ("time:7:00", "interval:60", "gpio:22:HIGH", "event:a"):
            joined = A.Rule("i", "n", [first, "camera:away"], ["camera:home"]).to_dict()["trigger"]
            kind, _, spec = joined.partition(":")
            runs = {"time": parse(spec) is not None, "interval": num(spec, 1e12) < 1e12, "gpio": len(joined.split(":")) == 3, "event": spec == "a"}[kind]
            self.assertFalse(runs, joined)

    # ── what is offered ──

    def test_everything_offered_works(self):
        m = self.module(bus=manager()._bus)
        fill = lambda cmd: cmd.replace("{", "").replace("}", "")
        got = C.offer()
        self.assertGreater(len(got["conditions"]), 30); self.assertGreater(len(got["actions"]), 60)
        for c in got["conditions"]:
            with self.subTest(c["cmd"]): m._check_trigger(fill(c["cmd"]))
        for a in got["actions"]:
            with self.subTest(a["cmd"]): m._check_action(fill(a["cmd"]))
        root = Path(A.__file__).parents[2]
        source = "".join(p.read_text(encoding="utf-8") for p in root.rglob("*.py") if p.name != "commands.py")
        for name in [c["cmd"][6:] for c in got["conditions"] if c["cmd"].startswith("event:") and "{" not in c["cmd"]]:
            self.assertIn(f'"{name}"', source)
        for part in got.values():
            self.assertEqual(len({x["cmd"] for x in part}), len(part))
            for x in part:                                                       # a value to fill in has a text to show it in
                self.assertEqual("{" in x["cmd"], "%s" in x.get("say", ""), x["cmd"])

    def test_only_what_the_loaded_modules_can_do(self):
        mgr = manager(media={"auto_start": True, "radio_stations": [{"name": "Vltava", "url": "http://x"}, {"name": "A: B"}, "broken"]})
        mgr._loaded["media"] = mock.Mock(_config={"radio_stations": [{"name": "Vltava"}, {"name": "A: B"}, "broken", {}]})
        got = self.module(bus=mgr._bus).rule_commands()
        cmds = [a["cmd"] for a in got["actions"]]
        self.assertEqual([c for c in cmds if "play_radio" in c], ["module:media:play_radio:{Rádio}", "module:media:play_radio:Vltava", "module:media:play_radio:A: B"])
        self.assertFalse([c for c in cmds if c.startswith(("camera:", "module:fishfeeder:feed", "module:tailscale:connect"))])
        self.assertTrue({"module:camera:start", "shell:{uptime}", "gpio:set:{18}:HIGH"} <= set(cmds))
        self.assertEqual({c["group"] for c in got["conditions"]}, {"Čas", "Hudba", "Piny a tlačítka", "Systém"})

    def test_everything_offered_is_translated(self):
        en = {k.lower() for k in json.loads((I18N / "en.json").read_text(encoding="utf-8"))}
        offered = C.offer(None, ["X"])
        texts = {x[k] for part in offered.values() for x in part for k in ("group", "name", "say") if k in x}
        texts = {re.sub(r"( modul ).*", r"\1{}", t) for t in texts}                         # the names of modules have no other form
        source = Path(A.__file__).read_text(encoding="utf-8")
        errors = "".join(re.findall(r"raise ValueError\(.+?\)\n", source, re.S))
        texts |= {re.sub(r"\{[^{}]*\}", "{}", t) for t in re.findall(r'f?"([^"]+)"', errors)}
        self.assertEqual(sorted(t for t in texts if t.lower() not in en), [])


if __name__ == "__main__":
    unittest.main()
