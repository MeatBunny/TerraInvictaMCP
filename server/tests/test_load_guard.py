"""What the server does with the DLL's campaign_loading refusal.

  python3 -m unittest discover -s server/tests

A refused verb was not run, so the refusal says nothing about templates or
about whether a campaign exists. The failures guarded here are the ones that
read it as an answer: a modcheck that reports every entry of a mod MISSING, an
observe that reports the main menu, and a main_menu that returns early.
"""
import itertools
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SERVER_DIR = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)
# Arms the guard that fails any case which would dial a running game.
import _offline                                     # noqa: E402,F401
import _fixtures                                    # noqa: E402
import bridge                                       # noqa: E402
import compose                                      # noqa: E402
import modcheck                                     # noqa: E402
import tools                                        # noqa: E402

REFUSAL = "campaign_loading: a campaign is loading or unloading"
SERVED = ("ping", "version", "verbs")
SRC = os.path.join(SERVER_DIR, "..", "src")


class LoadingBridge:
    """modcheck's view of a DLL. The first `answers` guarded calls succeed and
    every later one is refused, the way a load that starts mid-run does it."""

    BridgeError = bridge.BridgeError

    def __init__(self, answers=0):
        self.answers = answers
        self.guarded = []

    def send(self, req, timeout=None, port=None):
        cmd = req["cmd"]
        if cmd == "version":
            data = {"mod": "x", "game": "x", "crashed": False}
        elif cmd == "verbs":
            data = {"verbs": [{"name": n} for n in (
                "query.enums", "query.template", "query.localize",
                "query.templateDupes", "mods.list", "harmony.patches")]}
        else:
            self.guarded.append(cmd)
            if len(self.guarded) > self.answers:
                return {"id": req["id"], "ok": False, "error": REFUSAL}
            data = {"enums": {}, "classes": {}}
        return {"id": req["id"], "ok": True, "data": data}


def polls(*answers, scene=compose.START_SCENE):
    """A bridge.call that plays query.time answers in order, last one held.
    `version` names the active scene; None plays a DLL that does not."""
    left = list(answers)

    def call(verb, args=None, **kw):
        if verb == "query.time":
            answer = left.pop(0) if len(left) > 1 else left[0]
            if isinstance(answer, Exception):
                raise answer
            return answer
        if verb == "version" and scene:
            return {"mod": "x", "scene": scene}
        return {}
    return call


class BridgeCallTest(unittest.TestCase):
    def _call(self, error):
        with mock.patch.object(bridge, "send", return_value={
                "id": 1, "ok": False, "error": error}):
            bridge.call("query.template")

    def test_the_refusal_has_its_own_type(self):
        with self.assertRaises(bridge.CampaignLoading):
            self._call(REFUSAL)

    def test_other_errors_do_not(self):
        for text in ("no campaign", "no template class campaign_loading"):
            with self.assertRaises(bridge.VerbError) as got:
                self._call(text)
            self.assertNotIsInstance(got.exception, bridge.CampaignLoading)


class ModcheckTest(_fixtures.ModcheckTestCase):
    def test_every_check_stops_on_the_first_refusal(self):
        # The locale check asks the engine only about entries a mod adds.
        self.add_mod("M", files={"TIOrgTemplate.json": [
            {"dataName": "Org_New", "friendlyName": "New"}]})
        for check in ("all", "merge", "refs", "locale", "conflicts"):
            with self.subTest(check=check):
                modcheck.ENUMS = modcheck.EnumTable()
                fake = LoadingBridge()
                with self.assertRaises(bridge.CampaignLoading):
                    modcheck.run(fake, check=check)
                self.assertEqual(len(fake.guarded), 1)

    def test_the_tool_names_the_load_and_no_mod(self):
        modcheck.ENUMS = modcheck.EnumTable()
        with mock.patch.object(tools, "bridge", LoadingBridge()), \
                self.assertRaises(compose.ToolError) as got:
            tools.modcheck_tool({"check": "merge"})
        self.assertIn("not a finding about any mod", str(got.exception))
        self.assertIn(REFUSAL, str(got.exception))


class MidSweepBridge(LoadingBridge):
    """A merge check in progress: every entry it answers for is MISSING, so each
    answered read leaves a verdict behind."""

    def send(self, req, timeout=None, port=None):
        reply = LoadingBridge.send(self, req, timeout, port)
        if reply["ok"] and req["cmd"] == "mods.list":
            reply["data"] = {"useMods": True, "dll": [], "templates": {
                "folders": {}, "files": [
                    {"mod": "M", "file": "TIOrgTemplate.json"}]}}
        elif reply["ok"] and req["cmd"] == "query.template":
            reply = {"id": req["id"], "ok": False, "error": "no such entry"}
        return reply


class MidSweepTest(_fixtures.ModcheckTestCase):
    # The enum table and the mod list are read before the first template.
    BEFORE = 2

    def setUp(self):
        _fixtures.ModcheckTestCase.setUp(self)
        self.add_mod("M", files={"TIOrgTemplate.json": [
            {"dataName": "Org_New%d" % n, "friendlyName": "New"}
            for n in range(4)]})

    def test_a_load_that_starts_mid_sweep_leaves_no_verdict(self):
        fake = MidSweepBridge(answers=self.BEFORE + 2)
        found = []
        real = modcheck._finding

        def record(**kw):
            found.append(kw)
            return real(**kw)

        with mock.patch.object(modcheck, "_finding", record), \
                mock.patch.object(tools, "bridge", fake), \
                self.assertRaises(compose.ToolError) as got:
            tools.modcheck_tool({"check": "merge"})
        # Two entries were read and judged, the third read was refused, and the
        # fourth was never sent.
        self.assertEqual(fake.guarded.count("query.template"), 3)
        self.assertEqual(
            len([f for f in found if f.get("verdict") == "MISSING"]), 2)
        # The caller gets the refusal and none of those two.
        self.assertNotIn("MISSING", str(got.exception))
        self.assertNotIn("Org_New", str(got.exception))
        self.assertIn("without a verdict", str(got.exception))

    def test_the_same_sweep_with_no_load_reports_them(self):
        out = modcheck.run(MidSweepBridge(answers=99), check="merge")
        missing = [v for v in out["checks"]["merge"]["verdicts"]
                   if v.get("verdict") == "MISSING"]
        self.assertEqual(len(missing), 4)


class ComposeTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(compose._time, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        saved = dict(compose._RUN)
        self.addCleanup(compose._RUN.update, saved)

    def _play(self, *answers, **kw):
        patcher = mock.patch.object(bridge, "call", polls(*answers, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_observe_reports_the_load(self):
        self._play(bridge.CampaignLoading(REFUSAL))
        report = compose._observe({})
        self.assertIs(report["campaign"], False)
        self.assertIs(report["campaignLoading"], True)
        self.assertIn("retry observe", report["next"])

    def test_observe_at_the_menu_is_unchanged(self):
        self._play(bridge.VerbError("no campaign"))
        report = compose._observe({})
        self.assertNotIn("campaignLoading", report)
        self.assertIn("main menu", report["next"])
        self.assertIn("modcheck work from here", report["next"])

    # No campaign answers and the start screen is not up: a load that died, a
    # game that is still starting, and a DLL that does not name the scene.
    NOT_THE_MENU = ((compose.CAMPAIGN_SCENE, "did not finish"),
                    ("Boot", "just started"), (None, "did not say"))

    def test_observe_names_the_menu_only_when_it_is_up(self):
        for scene, says in self.NOT_THE_MENU:
            with self.subTest(scene=scene):
                self._play(bridge.VerbError("no campaign"), scene=scene)
                report = compose._observe({})
                self.assertIs(report["campaign"], False)
                self.assertIn(says, report["next"])
                self.assertNotIn("main menu", report["next"])
                self.assertNotIn("work from here", report["next"])
                if scene == compose.CAMPAIGN_SCENE:
                    self.assertIn("game_stop", report["next"])

    def test_main_menu_claims_the_start_screen_only_when_it_is_up(self):
        self._play(bridge.VerbError("no campaign"))
        self.assertIn("already up", compose.main_menu({})["note"])
        for scene, says in self.NOT_THE_MENU:
            with self.subTest(scene=scene):
                self._play(bridge.VerbError("no campaign"), scene=scene)
                out = compose.main_menu({})
                self.assertIs(out["campaign"], False)
                self.assertIn(says, out["note"])
                self.assertNotIn("campaign_new answers", out["note"])

    def test_main_menu_whose_unload_died_says_to_restart(self):
        self._play({"date": "2070-01-01"}, bridge.CampaignLoading(REFUSAL),
                   bridge.VerbError("no campaign"),
                   scene=compose.CAMPAIGN_SCENE)
        with self.assertRaises(compose.ToolError) as got:
            compose.main_menu({})
        self.assertIn("did not finish", str(got.exception))
        self.assertIn("game_stop", str(got.exception))

    def test_the_campaign_wait_polls_through_it(self):
        up = {"date": "2070-01-01"}
        self._play(bridge.CampaignLoading(REFUSAL),
                   bridge.CampaignLoading(REFUSAL), up)
        self.assertEqual(compose._wait_campaign(60), up)

    def test_main_menu_waits_for_the_unload_to_finish(self):
        progress = mock.Mock()
        self._play({"date": "2070-01-01"}, bridge.CampaignLoading(REFUSAL),
                   bridge.VerbError("no campaign"))
        out = compose.main_menu({}, progress)
        self.assertIs(out["campaign"], False)
        self.assertEqual(progress.call_count, 2)

    def test_main_menu_during_a_load_is_refused(self):
        self._play(bridge.CampaignLoading(REFUSAL))
        with self.assertRaises(bridge.CampaignLoading):
            compose.main_menu({})

    def test_a_smoke_test_does_not_kill_a_load_it_did_not_start(self):
        self._play(bridge.CampaignLoading(REFUSAL))
        with mock.patch.object(compose, "game_stop") as stop, \
                self.assertRaises(bridge.CampaignLoading):
            compose.smoke_test({"scenario": "S"})
        stop.assert_not_called()

    def _campaign_new(self, *answers):
        with mock.patch.object(bridge, "call", side_effect=answers) as call:
            try:
                return compose.campaign_new({}), call.call_count
            except bridge.VerbError as e:
                return e, call.call_count

    def test_campaign_new_waits_out_an_unload(self):
        reply, calls = self._campaign_new(
            bridge.CampaignLoading(REFUSAL), bridge.CampaignLoading(REFUSAL),
            {"loading": True})
        self.assertEqual(reply, {"loading": True, "handoffRetries": 2})
        self.assertEqual(calls, 3)

    def test_campaign_new_at_its_bound_does_not_claim_the_load(self):
        error, calls = self._campaign_new(
            *[bridge.CampaignLoading(REFUSAL)] * compose.HANDOFF_TRIES)
        self.assertEqual(calls, compose.HANDOFF_TRIES)
        self.assertIsInstance(error, bridge.CampaignLoading)
        self.assertIn("this call started no campaign", str(error))
        self.assertIn("main_menu", str(error))
        self.assertIn(REFUSAL, str(error))

    def _sweep(self, loaded, started):
        """smoke_test over two scenarios; both lists are per scenario."""
        patches = {
            "_campaign_loaded": mock.Mock(side_effect=loaded),
            "campaign_new": mock.Mock(side_effect=started),
            "_wait_campaign": mock.Mock(return_value={}),
            "advance": mock.Mock(return_value={"stopReason": "reached",
                                               "daysAdvanced": 1}),
            "main_menu": mock.Mock(return_value={}),
            "game_stop": mock.Mock(return_value={}),
            "game_start": mock.Mock(return_value={}),
            "_log_marks": mock.Mock(return_value={}),
        }
        self._play({})
        scenarios = {"categories": [{"name": "Scenario", "options": [
            {"dataName": "A"}, {"dataName": "B"}]}]}
        with mock.patch.multiple(compose, **patches), \
                mock.patch.object(bridge, "call", return_value=scenarios):
            return compose.smoke_test({"days": 1})["results"], patches

    def test_a_later_scenario_that_finds_a_load_relaunches(self):
        # The load is the sweep's own by then: a scenario that never came up.
        rows, used = self._sweep(
            [False, bridge.CampaignLoading(REFUSAL)], [{}, {}])
        self.assertEqual(used["game_stop"].call_count, 1)
        self.assertEqual(used["game_start"].call_count, 1)
        self.assertNotIn("relaunchedBecause", rows[0])
        self.assertIn(REFUSAL, rows[1]["relaunchedBecause"])
        self.assertIn("advance", rows[1])

    def test_a_later_scenario_that_is_refused_is_a_row(self):
        rows, _ = self._sweep(
            [False, False], [{}, bridge.CampaignLoading(REFUSAL)])
        self.assertIn("advance", rows[0])
        self.assertIn(REFUSAL, rows[1]["error"])
        self.assertEqual(rows[1]["reached"], "campaign.new")


class SelftestTest(unittest.TestCase):
    def _report(self, version):
        def call(verb, args=None, **kw):
            return version if verb == "version" else {}
        with mock.patch.object(bridge, "call", call), \
                mock.patch.object(bridge, "verbs", return_value=set()):
            return compose.selftest({})["loadGuard"]

    def test_a_dll_without_the_guard_is_named(self):
        self.assertIn("MISSING", self._report({"mod": "x"}))
        self.assertIn("can crash the game", self._report({"mod": "x"}))

    def test_a_dll_with_it_is_present(self):
        self.assertEqual("present", self._report(
            {"mod": "x", "loadGuard": {"loading": False}}))


@unittest.skipUnless(os.path.isdir(SRC), "no DLL source beside the server")
class SourceAgreementTest(unittest.TestCase):
    """The two halves of the contract that live in different languages."""

    @staticmethod
    def _read(name):
        with open(os.path.join(SRC, name), encoding="utf-8") as f:
            return f.read()

    def test_the_token_is_the_one_the_dll_sends(self):
        token = re.search(r'const string Token = "([^"]+)"',
                          self._read("LoadGuard.cs")).group(1)
        self.assertEqual(token, bridge.LOADING_TOKEN)

    def test_the_served_verbs_are_the_reviewed_ones(self):
        body = re.search(r"served =\s*new HashSet<string>\([^)]*\) \{([^}]*)\}",
                         self._read("LoadGuard.cs")).group(1)
        self.assertEqual(sorted(re.findall(r'"([^"]+)"', body)),
                         sorted(SERVED))

    def test_the_guard_runs_before_any_verb(self):
        execute = self._read("Verbs.cs").split(
            "public static string Execute", 1)[1]
        self.assertLess(execute.index("LoadGuard.Serves"),
                        execute.index("HasCampaign"))
        self.assertLess(execute.index("LoadGuard.Serves"),
                        execute.index("verb.fn("))

    @classmethod
    def _code(cls, name):
        """The file with its comments gone and its strings emptied."""
        return re.sub(
            r'//[^\n]*|/\*.*?\*/|@"(?:[^"]|"")*"|"(?:\\.|[^"\\\n])*"'
            r"|'(?:\\.|[^'\\\n])+'",
            lambda m: '""' if m.group(0)[0] in "@\"'" else "",
            cls._read(name), flags=re.S)

    @classmethod
    def _body(cls, name, signature):
        """One method or property of the class, on one line."""
        code = cls._code(name)
        assert code.count(signature) == 1, signature
        found = re.search(re.escape(signature) + r"\s*\n {8}\{(.*?)\n {8}\}",
                          code, re.S)
        return " ".join(found.group(1).split())

    # Every engine method that loads a scene or tears a campaign down, and the
    # menu buttons that end in one.
    LOADS = re.compile(
        r"\b(LoadScene(?:Async)?|LoadSolarSystemScene|ClearGameData|CleanupData"
        r"|GotoView|LoadSaveFile(?:Path)?|OnLaunch\w*CampaignClicked"
        r"|OnStartSkirmishModeClicked|ContinueGame|OnConfirmExit)\b")

    def test_every_load_a_verb_starts_goes_through_launch(self):
        # An engine call made outside Launch can throw and leave the guard shut.
        launched, outside = [], []
        for name in sorted(os.listdir(SRC)):
            if not name.endswith(".cs"):
                continue
            for line in self._code(name).splitlines():
                for call in self.LOADS.finditer(line):
                    if " Launch(" in line[:call.start()]:
                        launched.append(call.group(1))
                    else:
                        outside.append((name, line.strip()))
        self.assertEqual(sorted(launched), [
            "GotoView", "LoadSaveFilePath", "OnLaunchLongCampaignClicked"])
        # ui.view switches between two views of a campaign that is up.
        self.assertEqual(outside,
                         [("Ui.cs", "try { viewMgr.GotoView(target); }")])
        self.assertEqual(
            set(re.findall(r"return ([^;]+);",
                           self._body("Ui.cs", "static ViewType ParseView("
                                               "string wanted)"))),
            {"ViewType.SolarSystem", "ViewType.PoliticalMap"})

    def test_launch_tells_the_guard_however_the_call_ends(self):
        self.assertEqual(
            self._body("Verbs.cs", "static void Launch(Action engineCall)"),
            "bool threw = true; try { engineCall(); threw = false; } "
            "finally { loadGuard.Launched(ReadLoad(), threw); }")

    def test_the_guard_steps_on_every_frame(self):
        self.assertIn("Verbs.Tick();", self._body(
            "Main.cs", "static void OnUpdate(UnityModManager.ModEntry modEntry, "
                       "float delta)"))
        self.assertTrue(self._body("Verbs.cs", "public static void Tick()")
                        .startswith("try { TickLoadGuard(); }"))
        self.assertTrue(self._body("Verbs.cs", "static void TickLoadGuard()")
                        .startswith("bool loading = CampaignLoading;"))
        self.assertEqual(
            self._body("Verbs.cs", "static bool CampaignLoading"),
            "get { return loadGuard.Step(ReadLoad()); }")

    def test_each_field_of_the_reading_has_its_engine_member(self):
        body = self._body("Verbs.cs", "static LoadGuard.Reading ReadLoad()")
        self.assertEqual(re.findall(r"\br\.(\w+) = ([^;]+);", body), [
            ("unloading", "GameControl.gameStartedUnloading"),
            ("loaded", "GameControl.loadcycle100"),
            ("crashed", "GameControl.handlingException"),
            ("finishedFrame", "GameControl.frameFinishedLoading"),
            ("frame", "Time.frameCount"),
            ("now", "RealTime()"),
            ("hasStates", "true"),
            ("scene", "LoadGuard.Scene.Campaign"),
            ("hasStates", "Safe<bool>(delegate { return "
                          "GameStateManager.GlobalValues() != null"),
            ("scene", "LoadGuard.Scene.StartScreen"),
            ("launching", "startMenu != null && "
                          "(Launching(startMenu.loadingScreen) || "
                          "Launching(LoadMenuScreen(startMenu)))"),
        ])
        # The one early return, and the scene each branch belongs to.
        self.assertEqual(re.findall(r"if \(([^{;]*)\) (?:return r|\{ r\.scene"
                                    r" = LoadGuard\.Scene\.\w+);", body), [
            "r.loaded && !r.unloading", "scene == SolarSystemScene",
            "scene == StartScreenScene"])
        fields = re.search(r"struct Reading\s*\{(.*?)\}",
                           self._code("LoadGuard.cs"), re.S).group(1)
        self.assertEqual(
            set(re.findall(r"public \w+ (\w+);", fields)),
            set(re.findall(r"\br\.(\w+) = ", body)))

    def test_the_scene_names_are_the_ones_the_server_reads(self):
        source = self._read("Ui.cs")
        for name, value in (("StartScreenScene", compose.START_SCENE),
                            ("SolarSystemScene", compose.CAMPAIGN_SCENE)):
            self.assertIn('const string %s = "%s";' % (name, value), source)
        self.assertIn('o["scene"] = ActiveSceneName();',
                      self._read("Verbs.cs"))


# Reads one operation a line and prints what the guard answers. `new` is a fresh
# guard; the rest carry one reading.
DRIVER = """
using System;
using System.Globalization;
using TerraInvictaMCP;
static class Driver
{
    static void Main()
    {
        var guard = new LoadGuard();
        Console.WriteLine(LoadGuard.BoundSeconds.ToString(
            CultureInfo.InvariantCulture) + " " + LoadGuard.CrashedSeconds.ToString(
            CultureInfo.InvariantCulture));
        string line;
        while ((line = Console.ReadLine()) != null)
        {
            string[] f = line.Split(' ');
            if (f[0] == "new") guard = new LoadGuard();
            else
            {
                var r = new LoadGuard.Reading();
                r.scene = (LoadGuard.Scene)Enum.Parse(typeof(LoadGuard.Scene), f[1]);
                r.unloading = f[2] == "1";
                r.loaded = f[3] == "1";
                r.hasStates = f[4] == "1";
                r.launching = f[5] == "1";
                r.crashed = f[6] == "1";
                r.finishedFrame = int.Parse(f[7]);
                r.now = float.Parse(f[8], CultureInfo.InvariantCulture);
                r.frame = int.Parse(f[9]);
                if (f[0] == "step") guard.Step(r);
                else guard.Launched(r, f[0] == "threw");
            }
            Console.WriteLine((guard.Open ? 1 : 0) + " " + guard.Timeouts);
        }
    }
}
"""

COMPILER = shutil.which("mcs")
RUNTIME = shutil.which("mono")
# Set where these tests have to run, so that a missing compiler is a failure and
# not a skip.
REQUIRED = os.environ.get("TI_REQUIRE_GUARD_TESTS") == "1"


@unittest.skipUnless(REQUIRED or (os.path.isdir(SRC) and COMPILER and RUNTIME),
                     "needs the DLL source, mcs and mono")
class LoadGuardTest(unittest.TestCase):
    """The DLL's own decision, compiled from its source and fed plain values.

    Compiled rather than mirrored in Python: a mirror pinned to the C# text
    shows that the text did not change, and says nothing about what it does.
    LoadGuard.cs refers to no game assembly, so any machine with Mono runs it.
    """

    @classmethod
    def setUpClass(cls):
        if not (os.path.isdir(SRC) and COMPILER and RUNTIME):
            raise AssertionError("TI_REQUIRE_GUARD_TESTS is set, and the DLL "
                                 "source, mcs or mono is missing")
        cls.dir = tempfile.mkdtemp(prefix="ti-loadguard-")
        driver = os.path.join(cls.dir, "driver.cs")
        cls.exe = os.path.join(cls.dir, "driver.exe")
        with open(driver, "w") as f:
            f.write(DRIVER)
        done = subprocess.run(
            [COMPILER, "-out:" + cls.exe, driver,
             os.path.join(SRC, "LoadGuard.cs")],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if done.returncode:
            shutil.rmtree(cls.dir, True)
            raise AssertionError(done.stdout.decode("utf-8", "replace"))
        cls.bound, cls.crashed_bound = [
            float(v) for v in cls._drive([])[0].split()]

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, True)

    @classmethod
    def _drive(cls, lines):
        done = subprocess.run(
            [RUNTIME, cls.exe], input="".join(l + "\n" for l in lines).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if done.returncode:
            raise AssertionError(done.stderr.decode("utf-8", "replace"))
        return done.stdout.decode().splitlines()

    @staticmethod
    def line(op="step", scene="Campaign", unloading=0, loaded=0, states=1,
             launching=0, crashed=0, stamp=0, now=0.0, frame=100):
        return "%s %s %d %d %d %d %d %d %s %d" % (
            op, scene, unloading, loaded, states, launching, crashed, stamp, now,
            frame)

    def play(self, *steps):
        """[(open, timeouts)] after each step of one sequence. Steps are 1 s
        apart and one frame apart from frame 100, unless they say otherwise. A
        stamp under 100 is a load from before the sequence."""
        lines = [self.line(**dict({"now": float(n), "frame": 100 + n}, **s))
                 for n, s in enumerate(steps)]
        return [tuple(int(v) for v in row.split())
                for row in self._drive(lines)[1:]]

    def expect(self, *pairs):
        """Each pair is (what the frame is, open afterwards, reading)."""
        got = self.play(*[reading for _name, _open, reading in pairs])
        for (name, want, _reading), (is_open, _timeouts) in zip(pairs, got):
            self.assertEqual(bool(is_open), want, name)

    # ------------------------------------------------------------ the table

    def test_the_first_reading_of_every_combination(self):
        # Each row follows an idle start screen that carries the earlier state of
        # the crash latch, so the row is the first sign of a load or no sign.
        lines, wants, rows = [], [], []
        for scene in ("Other", "StartScreen", "Campaign"):
            for u, l, s, c, crash, before in itertools.product((0, 1), repeat=6):
                if scene == "StartScreen":
                    sign = c
                elif scene == "Campaign":
                    sign = u or not l
                else:
                    sign = u
                rows.append((scene, u, l, s, c, crash, before))
                wants.append(int(bool(sign)))
                lines += ["new",
                          self.line(scene="StartScreen", crashed=before),
                          self.line(scene=scene, unloading=u, loaded=l, states=s,
                                    launching=c, crashed=crash, now=1.0)]
        got = [int(row.split()[0]) for row in self._drive(lines)[1:]][2::3]
        self.assertEqual(len(rows), 192)
        for row, want, answer in zip(rows, wants, got):
            self.assertEqual(answer, want, row)

    def test_every_exit_against_every_standing_sign(self):
        # The window is open and its sign keeps standing. Each row changes one
        # thing, or nothing.
        standing = {
            "launching": dict(scene="StartScreen", launching=1),
            "unloading": dict(unloading=1, loaded=0, scene="Other"),
            "building": dict(loaded=0),
            "cleared": dict(unloading=1, loaded=0, states=0),
        }
        for name, sign in standing.items():
            for before in (0, 1):
                base = dict(sign, crashed=before)
                changes = {
                    "nothing": (base, True),
                    "stamp": (dict(base, stamp=102), False),
                    "old stamp": (dict(base, stamp=101), True),
                    "loaded": (dict(base, loaded=1), False),
                    "crash": (dict(base, crashed=1), True),
                    "gone": (dict(scene="StartScreen", crashed=before), False),
                }
                for change, (reading, want) in changes.items():
                    with self.subTest(sign=name, crashed=before, change=change):
                        got = self.play(
                            dict(scene="StartScreen", crashed=before),
                            base, base, reading, reading)
                        self.assertEqual([bool(o) for o, _ in got],
                                         [False, True, True, want, want])

    # -------------------------------------------------- loads that go right

    def test_a_new_campaign_is_guarded_from_launch_to_loaded(self):
        menu = dict(scene="StartScreen")
        self.expect(
            ("menu", False, menu),
            ("launched", True, dict(menu, op="ok", launching=1)),
            ("scene loading", True, dict(menu, launching=1)),
            ("scene up", True, dict(loaded=0, states=0)),
            ("states created", True, dict(loaded=0)),
            ("visualizers", True, dict(loaded=0)),
            ("loaded", False, dict(loaded=1)),
            ("stamped", False, dict(loaded=1, stamp=107)))

    def test_a_load_inside_a_campaign_has_no_gap(self):
        self.expect(
            ("playing", False, dict(loaded=1, stamp=50)),
            ("teardown", True, dict(op="ok", unloading=1, loaded=1, stamp=50)),
            ("cleared", True, dict(loaded=0, stamp=50)),
            ("new scene", True, dict(loaded=0, states=0, stamp=50)),
            ("states created", True, dict(loaded=0, stamp=50)),
            ("loaded", False, dict(loaded=1, stamp=50)),
            ("stamped", False, dict(loaded=1, stamp=106)))

    def test_the_stamp_of_the_load_before_does_not_end_this_one(self):
        for stamp in (102, 103):
            # The engine's copy of the frame number can be the older one.
            with self.subTest(stamp=stamp):
                up = dict(loaded=1, stamp=50)
                self.expect(
                    ("menu", False, dict(scene="StartScreen", stamp=50)),
                    ("building", True, dict(loaded=0, stamp=50)),
                    ("frame F, end: loaded", True, dict(loaded=0, stamp=50)),
                    ("F+1: the request", False, up),
                    ("F+1: saves.load is served", True,
                     dict(up, op="ok", unloading=1, frame=103)),
                    ("F+1: the tick", True, dict(up, unloading=1, frame=103)),
                    # CompleteInit of the first load has run by now.
                    ("F+2", True,
                     dict(up, unloading=1, stamp=stamp, frame=104)),
                    ("F+3: cleared", True,
                     dict(loaded=0, stamp=stamp, frame=105)),
                    ("the second load is up", False,
                     dict(loaded=1, stamp=stamp, frame=300)))

    def test_a_stamp_later_than_the_window_ends_it_under_a_stuck_flag(self):
        stuck = dict(unloading=1, loaded=1, crashed=1)
        self.expect(
            ("menu", False, dict(stuck, scene="StartScreen")),
            ("cleared", True, dict(stuck, states=0)),
            ("states created", True, stuck),
            ("finished", False, dict(stuck, stamp=103)))

    def test_a_return_to_the_menu_is_guarded_until_the_menu_is_up(self):
        self.expect(
            ("playing", False, dict(loaded=1, stamp=50)),
            ("teardown", True, dict(op="ok", unloading=1, loaded=1, stamp=50)),
            ("cleared", True, dict(loaded=0, stamp=50)),
            ("menu", False, dict(scene="StartScreen", stamp=50)))

    # -------------------------------------------------- launches that throw

    def test_campaign_new_that_throws_ends_its_window(self):
        stuck = dict(scene="StartScreen", launching=1)
        self.expect(
            ("menu", False, dict(scene="StartScreen")),
            ("threw", False, dict(stuck, op="threw")),
            ("screen stays up", False, stuck),
            ("still", False, stuck),
            ("a load that works", True, dict(stuck, op="ok")),
            ("scene up", True, dict(loaded=0)),
            ("loaded", False, dict(loaded=1)))

    def test_main_menu_that_throws_ends_its_window(self):
        stuck = dict(unloading=1, loaded=1, stamp=50)
        self.expect(
            ("playing", False, dict(loaded=1, stamp=50)),
            ("threw", False, dict(stuck, op="threw")),
            ("campaign still up", False, stuck),
            ("second try works", True, dict(stuck, op="ok")),
            ("cleared", True, dict(loaded=0, stamp=50)),
            ("menu", False, dict(scene="StartScreen", stamp=50)))

    def test_a_teardown_that_runs_on_after_a_throw_is_guarded(self):
        self.expect(
            ("playing", False, dict(loaded=1)),
            ("threw", False, dict(op="threw", unloading=1, loaded=1)),
            ("cleared", True, dict(loaded=0)))

    # ------------------------------------------------ a teardown that dies

    def test_a_dead_teardown_does_not_shut_the_next_campaign_out(self):
        # The flags stick in a process whose crash latch is already up, so the
        # latch shows nothing and only the stamp can.
        stuck = dict(unloading=1, loaded=1, crashed=1, stamp=50)
        self.expect(
            ("playing", False, dict(loaded=1, crashed=1, stamp=50)),
            ("teardown", True, stuck),
            ("it died", True, stuck),
            ("menu", False, dict(stuck, scene="StartScreen")),
            ("launch", True, dict(stuck, scene="StartScreen", launching=1)),
            ("scene up", True, stuck),
            ("cleared", True, dict(stuck, states=0)),
            ("states created", True, stuck),
            ("finished", False, dict(stuck, stamp=108)),
            ("playing", False, dict(stuck, stamp=108)),
            # A person starts the second teardown: no flag goes up.
            ("second teardown", False, dict(stuck, stamp=108)),
            ("its clear", True, dict(stuck, loaded=0, unloading=0, stamp=108)))

    # ------------------------------------------------- a crash during a load

    def test_a_crash_before_the_states_exist_does_not_end_the_load(self):
        # Something logs an exception in the first frames of the scene, and the
        # LoadGame coroutine runs on.
        bad = dict(loaded=0, crashed=1)
        self.expect(
            ("menu", False, dict(scene="StartScreen")),
            ("scene up", True, dict(loaded=0, states=0)),
            ("an exception is logged", True, dict(bad, states=0)),
            ("cleared", True, dict(bad, states=0)),
            ("states created", True, bad),
            ("loaded", False, dict(bad, loaded=1)))

    def test_a_teardown_that_dies_after_its_clear_guards_the_next_load(self):
        # Both flags stay up and the states are gone already, so the clear in the
        # next scene raises no sign.
        stuck = dict(unloading=1, loaded=1, crashed=1, stamp=50)
        self.expect(
            ("playing", False, dict(loaded=1, stamp=50)),
            ("teardown", True, dict(op="ok", unloading=1, loaded=1, stamp=50)),
            ("cleared, then it died", True, dict(stuck, states=0)),
            ("the next scene clears", True, dict(stuck, states=0)),
            ("states created", True, stuck),
            ("finished", False, dict(stuck, stamp=105)))

    def test_a_crash_leaves_the_window_the_short_bound(self):
        self.assertLess(self.crashed_bound, self.bound)
        short = int(self.crashed_bound / 10)
        # A window 200 s old, then the crash.
        steps = [dict(loaded=0, now=10.0 * n) for n in range(20)]
        steps += [dict(loaded=0, crashed=1, now=10.0 * n)
                  for n in range(20, 20 + short + 2)]
        got = self.play(*steps)
        self.assertEqual(got[20 + short - 1], (1, 0))
        self.assertEqual(got[20 + short:], [(0, 1)] * 2)

    def test_a_crash_near_the_full_bound_does_not_extend_it(self):
        count = int(self.bound / 50)
        got = self.play(*[dict(loaded=0, crashed=int(n >= count - 1),
                               now=50.0 * n) for n in range(count + 1)])
        self.assertEqual(got[count - 1:], [(1, 0), (0, 1)])

    def test_a_new_sign_after_a_crash_sets_the_full_bound(self):
        past = int(self.crashed_bound / 50) + 2
        steps = [dict(scene="StartScreen", launching=1),
                 dict(scene="StartScreen", launching=1, crashed=1)]
        steps += [dict(loaded=0, crashed=1)] * past
        got = self.play(*[dict(s, now=50.0 * n) for n, s in enumerate(steps)])
        self.assertEqual(got, [(1, 0)] * len(steps))

    # -------------------------------------------------------- the time bound

    def test_the_bound_ends_a_window_nothing_else_ends(self):
        count = int(self.bound / 50)
        got = self.play(*[dict(loaded=0, now=50.0 * n)
                          for n in range(count + 3)])
        self.assertEqual(got[count - 1], (1, 0))
        self.assertEqual(got[count:], [(0, 1)] * 3)

    def test_a_clock_that_jumps_does_not_end_a_load(self):
        got = self.play(dict(loaded=0, now=0.0), dict(loaded=0, now=36000.0),
                        dict(loaded=0, now=36001.0))
        self.assertEqual(got, [(1, 0)] * 3)

    def test_each_new_sign_starts_the_count_again(self):
        long = int(self.bound / 50) - 1
        launch = [dict(scene="StartScreen", launching=1)] * long
        build = [dict(loaded=0)] * long
        steps = [dict(s, now=50.0 * n) for n, s in enumerate(launch + build)]
        self.assertEqual(self.play(*steps), [(1, 0)] * len(steps))

    def test_the_bound_outlasts_the_servers_own_wait(self):
        self.assertGreaterEqual(self.bound, 3 * compose.CAMPAIGN_WAIT)


if __name__ == "__main__":
    unittest.main()
