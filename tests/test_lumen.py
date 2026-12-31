"""The Lumen tab: its keys, the picture and the library, over D-Bus and a socket."""

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from omarchy_voice import mobile_bridge  # noqa: E402

ONE = "org.mpris.MediaPlayer2.lumen.instance1"
TWO = "org.mpris.MediaPlayer2.lumen.instance2"


class LumenTabTests(unittest.TestCase):
    def press(self, command, players, answer="", code=0):
        """The reply to a key, and the busctl calls it made."""
        done = subprocess.CompletedProcess([], code, stdout=answer, stderr="")
        with mock.patch.object(mobile_bridge, "_mpris_players", return_value=players), \
             mock.patch.object(mobile_bridge, "_run", return_value=done) as run, \
             mock.patch.object(mobile_bridge, "write_log"), \
             mock.patch.object(mobile_bridge.shutil, "which", return_value="/usr/bin/busctl"):
            reply = mobile_bridge._quick_command(command)
        return reply, [c.args[0] for c in run.call_args_list]

    def test_every_key_on_the_tab_is_answered_locally(self):
        page = mobile_bridge._PWA_HTML
        tab = page.split('id="profile-lumen"', 1)[1].split("<!-- PROFILE", 1)[0]
        keys = [part.split('"', 1)[0] for part in tab.split('data-cmd="')[1:]]
        self.assertEqual(len(keys), 14)
        for key in keys:
            reply, _ = self.press(key, [])
            self.assertEqual(reply, "Lumen isn't open.", key)

    def test_levels_say_where_they_landed(self):
        reply, calls = self.press("lumen brightness down", [(ONE, "Paused")], '{"type":"i","data":[90]}')
        self.assertEqual(reply, "Video brightness 90%.")
        self.assertEqual(calls, [["busctl", "--user", "--json=short", "call", "--", ONE, "/org/mpris/MediaPlayer2",
                                  "com.omarchy.lumen.Control", "ChangeBrightness", "i", "-10"]])
        reply, _ = self.press("lumen volume up", [(ONE, "Playing")], '{"type":"i","data":[100]}')
        self.assertEqual(reply, "Lumen volume 100%.")

    def test_subtitles_say_what_happened(self):
        for answer, said in (("on", "Subtitles on."), ("off", "Subtitles off."),
                             ("none", "This video has no subtitles.")):
            reply, _ = self.press("lumen subtitles", [(ONE, "Playing")], json.dumps({'type': 's', 'data': [answer]}))
            self.assertEqual(reply, said)

    def test_the_player_and_a_films_page_are_styled_apart(self):
        page = mobile_bridge._PWA_HTML
        self.assertIn('<div class="lumen-where">', page)
        self.assertNotIn('<div class="lumen-about">', page)
        self.assertIn("about.className = 'lumen-about';", page)

    def test_automatic_levels_say_whether_they_are_on(self):
        for key, method, what in (("lumen auto volume", "ToggleAutoVolume", "Auto volume"),
                                  ("lumen auto brightness", "ToggleAutoBrightness", "Auto brightness")):
            for answer, said in (("true", f"{what} on."), ("false", f"{what} off."), ("", "Lumen didn't answer.")):
                reply, calls = self.press(key, [(ONE, "Playing")], '{"type":"b","data":[%s]}' % answer)
                self.assertEqual(reply, said)
                self.assertEqual(calls[-1][-1], method)
            # An older Lumen has no such thing.
            self.assertEqual(self.press(key, [(ONE, "Playing")], code=1)[0], "Lumen didn't answer.")

    def test_skipping_the_intro_says_whether_there_was_one(self):
        for answer, said in (("true", "Intro skipped."), ("false", "No intro is playing."), ("", "Lumen didn't answer.")):
            reply, calls = self.press("lumen skip intro", [(ONE, "Playing")], '{"type":"b","data":[%s]}' % answer)
            self.assertEqual(reply, said)
            self.assertEqual(calls[-1][-1], "SkipIntro")

    def test_fullscreen_says_which_way_it_went(self):
        for answer, said in (("true", "Lumen is fullscreen."), ("false", "Lumen is back in its window.")):
            reply, calls = self.press("lumen fullscreen", [(ONE, "Stopped")], '{"type":"b","data":[%s]}' % answer)
            self.assertEqual(reply, said)
            self.assertEqual(calls[-1][-1], "ToggleFullscreen")

    def test_the_playing_lumen_wins_and_other_players_are_left_alone(self):
        players = [("org.mpris.MediaPlayer2.spotify", "Playing"), (ONE, "Paused"), (TWO, "Playing")]
        reply, calls = self.press("lumen play pause", players)
        self.assertEqual(reply, "Paused.")
        self.assertEqual([c[5] for c in calls], [TWO])

    def test_a_failed_call_is_not_reported_as_done(self):
        for key in ("lumen play pause", "lumen subtitles", "lumen volume up", "lumen forward",
                    "lumen skip intro", "lumen fullscreen"):
            reply, _ = self.press(key, [(ONE, "Paused")], code=1)
            self.assertEqual(reply, "Lumen didn't answer.", key)

    def test_skipping_says_when_there_is_nowhere_to_go(self):
        reply, calls = self.press("lumen next", [(ONE, "Paused")], "b false\n")
        self.assertEqual(reply, "There is no next video.")
        self.assertEqual(len(calls), 1)
        reply, calls = self.press("lumen previous", [(ONE, "Paused")], "b true\n")
        self.assertEqual(reply, "Previous video.")
        self.assertEqual(calls[-1][-1], "Previous")

    def test_seeking_by_key_is_in_microseconds(self):
        reply, calls = self.press("lumen back", [(ONE, "Playing")])
        self.assertEqual(reply, "Back 10 seconds.")
        self.assertEqual(calls[-1][-3:], ["Seek", "x", "-10000000"])

    def test_the_monitor_brightness_key_is_untouched(self):
        self.assertIsNone(mobile_bridge._lumen_command("brightness up"))


def record(kind, data):
    return kind + len(data).to_bytes(4, "big") + data


class LumenServerTests(unittest.TestCase):
    """The feed and the library, through the real server."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for patch in (mock.patch.dict(os.environ, XDG_RUNTIME_DIR=self.dir.name),
                      mock.patch.object(mobile_bridge, "write_log"),
                      mock.patch.object(mobile_bridge.BridgeHandler, "token", "good")):
            patch.start()
            self.addCleanup(patch.stop)
        self.server = mobile_bridge.BridgeServer(("127.0.0.1", 0), mobile_bridge.BridgeHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def players(self, *players):
        patch = mock.patch.object(mobile_bridge, "_lumen_player", return_value=players[0] if players else None)
        patch.start()
        self.addCleanup(patch.stop)

    def ask(self, method, path, body=None, token="good"):
        link = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(link.close)
        link.request(method, path, json.dumps(body) if body is not None else None, {"X-Token": token})
        return link.getresponse()

    def test_nothing_is_shown_without_the_token(self):
        self.players((ONE, "Playing"))
        for method, path in (("GET", "/lumen/feed"), ("GET", "/lumen/library"), ("GET", "/lumen/cards?keys=" + "a" * 16), ("POST", "/lumen")):
            self.assertEqual(self.ask(method, path, {}, token="bad").status, 401, path)

    def test_the_feed_says_when_lumen_is_closed(self):
        self.players()
        self.assertEqual(self.ask("GET", "/lumen/feed").read()[5:], b'{"open": false, "message": ""}')

    def test_a_lumen_without_a_feed_asks_to_be_reopened(self):
        self.players((ONE, "Playing"))
        self.assertIn(b"open it again", self.ask("GET", "/lumen/feed").read())

    def lumen(self):
        """A socket such as Lumen's, and the bridge's end of it once it connects."""
        self.players((ONE, "Playing"))
        listener = socket.socket(socket.AF_UNIX)
        listener.settimeout(5)
        self.addCleanup(listener.close)
        listener.bind(f"{self.dir.name}/lumen-1.sock")
        listener.listen()
        answer = self.ask("GET", "/lumen/feed")
        lumen, _ = listener.accept()
        self.addCleanup(lumen.close)
        return lumen, answer

    def test_the_feed_passes_on_state_and_frames_whole(self):
        lumen, answer = self.lumen()
        picture = os.urandom(150000)
        sent = record(b"S", b'{"title": "A Film"}') + record(b"F", picture)
        # Cut where a record's header is.
        lumen.sendall(sent[:2])
        time.sleep(0.05)
        lumen.sendall(sent[2:])
        lumen.close()
        self.assertEqual(answer.read(), record(b"S", b'{"title": "A Film", "open": true}') + record(b"F", picture))

    def test_a_length_that_is_nonsense_ends_the_feed(self):
        lumen, answer = self.lumen()
        lumen.sendall(b"F\xff\xff\xff\xff")
        self.assertEqual(answer.read(), b"")

    def test_the_library_keeps_paths_off_the_phone(self):
        self.players()
        shelf = {"videos": [{"id": "abc1", "title": "A Film", "label": "A Film", "group": "Films",
                             "path": "/home/me/Films/it's.mkv"}]}
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(shelf), stderr="")
        with mock.patch.object(mobile_bridge, "_run", return_value=done), \
             mock.patch.object(mobile_bridge.shutil, "which", return_value="/usr/bin/lumen"), \
             mock.patch("omarchy_voice.tools._launch_in_session", return_value=None), \
             mock.patch.object(mobile_bridge, "_popen") as started:
            listed = json.loads(self.ask("GET", "/lumen/library").read())
            self.assertEqual(listed, {"videos": [{"id": "abc1", "title": "A Film", "label": "A Film", "group": "Films"}]})
            # With no Lumen open, choosing one opens it.
            answer = json.loads(self.ask("POST", "/lumen", {"action": "play", "id": "abc1"}).read())
            self.assertEqual(answer, {"ok": True, "reply": "Opening A Film."})
            self.assertEqual(started.call_args.args[0], ["lumen", "/home/me/Films/it's.mkv"])
            # Only what is in the library, never a path.
            for bad in ("abc2", "/etc/passwd", "--help", None, 7):
                self.assertFalse(json.loads(self.ask("POST", "/lumen", {"action": "play", "id": bad}).read())["ok"], bad)
            self.assertEqual(started.call_count, 1)

    def test_the_library_comes_as_cards_too(self):
        cards = [{"key": "a" * 16, "kind": "series", "title": "Show", "count": 2, "cards": []}]
        self.players()
        shelf = {"videos": [{"id": "abc1", "title": "Show", "label": "S01E01", "group": "Show", "path": "/home/me/s.mkv"}], "shelf": cards,
                 "version": "0.2.0"}
        done = subprocess.CompletedProcess([], 0, stdout=json.dumps(shelf), stderr="")
        with mock.patch.object(mobile_bridge, "_run", return_value=done), \
             mock.patch.object(mobile_bridge.shutil, "which", return_value="/usr/bin/lumen"):
            answer = self.ask("GET", "/lumen/library").read()
        self.assertEqual(json.loads(answer)["shelf"], cards)
        self.assertEqual(json.loads(answer)["version"], "0.2.0")
        self.assertNotIn(b"/home/me", answer)

    def fake_lumen(self, script):
        """A `lumen` on the PATH that runs this, and the file it writes to."""
        command = Path(self.dir.name) / "lumen"
        command.write_text("#!/bin/bash\n" + script)
        command.chmod(0o755)
        patch = mock.patch.dict(os.environ, PATH=f"{self.dir.name}:{os.environ['PATH']}", OUT=f"{self.dir.name}/out")
        patch.start()
        self.addCleanup(patch.stop)
        return Path(self.dir.name) / "out"

    def test_posters_are_passed_on_as_they_come(self):
        out = self.fake_lumen('echo "$@" > "$OUT"; printf "C\\0\\0\\0\\1x"; sleep 0.3; printf "C\\0\\0\\0\\1y"')
        one, two = "0123456789abcdef", "f" * 16
        began = time.monotonic()
        answer = self.ask("GET", f"/lumen/cards?keys={one}.{two}")
        self.assertEqual(answer.status, 200)
        self.assertEqual(answer.read(6), record(b"C", b"x"))
        self.assertLess(time.monotonic() - began, 0.3)
        self.assertEqual(answer.read(), record(b"C", b"y"))
        self.assertEqual(out.read_text(), f"--cards {one} {two}\n")

    def test_only_cards_can_be_asked_for(self):
        out = self.fake_lumen('echo "$@" > "$OUT"')
        for bad in ("", "--help", "../../etc/passwd", "A" * 16, "a" * 15, "a" * 17, "a" * 16 + ".", "a" * 16 + "%0a", ".".join(["a" * 16] * 61)):
            self.assertEqual(self.ask("GET", "/lumen/cards?keys=" + bad).status, 400, bad)
            self.assertEqual(self.ask("GET", "/lumen/cards?about=" + (bad or "%20")).status, 400, bad)
        self.assertEqual(self.ask("GET", "/lumen/cards").status, 400)
        self.assertEqual(self.ask("GET", "/lumen/cards?about=" + ".".join(["a" * 16] * 2)).status, 400)
        self.assertFalse(out.exists())

    def test_the_page_of_a_card_is_passed_on(self):
        out = self.fake_lumen('echo "$@" > "$OUT"; printf "A\\0\\0\\0\\2{}"')
        self.assertEqual(self.ask("GET", "/lumen/cards?about=" + "a" * 16).read(), b"A\0\0\0\2{}")
        self.assertEqual(out.read_text().split(), ["--about", "a" * 16])
        self.assertEqual(self.ask("GET", "/lumen/cards?about=" + "a" * 16, token="bad").status, 401)

    def test_looking_away_stops_lumen(self):
        out = self.fake_lumen('echo $$ > "$OUT"; printf "C\\0\\0\\0\\1x"; exec sleep 30')
        link = socket.create_connection(("127.0.0.1", self.server.server_port), timeout=5)
        link.sendall(b"GET /lumen/cards?keys=" + b"a" * 16 + b" HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Token: good\r\n\r\n")
        seen = b""
        while not seen.endswith(b"x"):
            seen += link.recv(4096)
        pid = int(out.read_text())
        os.kill(pid, 0)
        link.close()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and Path(f"/proc/{pid}").exists():
            time.sleep(0.02)
        self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_without_lumen_there_are_no_posters(self):
        with mock.patch.dict(os.environ, PATH=self.dir.name):
            self.assertEqual(self.ask("GET", "/lumen/cards?keys=" + "a" * 16).status, 503)
        # Nor does that use up a turn.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and mobile_bridge._LUMEN_CARDS._value != 4:
            time.sleep(0.02)
        self.assertEqual(mobile_bridge._LUMEN_CARDS._value, 4)

    def edit(self, what, value="", card="0123456789abcdef"):
        return json.loads(self.ask("POST", "/lumen", {"action": "edit", "card": card, "what": what, "value": value}).read())

    def test_a_card_is_changed_without_a_window(self):
        out = self.fake_lumen('printf "%s\\n" "$#" "$@" >> "$OUT"')
        self.players()
        card = "0123456789abcdef"
        for what, value, passed in (("watched", "", ""), ("rename", "  It's $HOME\n; \x00a `film`  ", "It's $HOME ; a `film`"),
                                    ("rename", "", ""), ("rename", "--help", "--help"), ("rate", 4.25, "4.2"), ("rate", 0, "0.0"),
                                    ("unrate", "ignored", ""), ("poster", "", "")):
            out.unlink(missing_ok=True)
            self.assertEqual(self.edit(what, value), {"ok": True, "reply": ""}, what)
            self.assertEqual(out.read_text().split("\n")[:-1], ["4", "--edit", card, what, passed])
        self.assertEqual(self.edit("trash"), {"ok": True, "reply": "Moved to the trash."})

    def test_the_open_lumen_changes_its_own_cards(self):
        self.players((ONE, "Playing"))
        for answer, done in (("true", True), ("false", False)):
            res = subprocess.CompletedProcess([], 0, stdout='{"type":"b","data":[%s]}' % answer, stderr="")
            with mock.patch.object(mobile_bridge.subprocess, "run", return_value=res) as run:
                self.assertEqual(self.edit("rename", "-5")["ok"], done)
            command = run.call_args.args[0]
            self.assertEqual(command[4:6], ["--", ONE])
            self.assertEqual(command[-5:], ["Edit", "sss", "0123456789abcdef", "rename", "-5"])

    def test_only_what_the_menu_has_can_be_done_to_a_card(self):
        out = self.fake_lumen('echo "$@" >> "$OUT"')
        self.players()
        for card in ("", "../../etc", "0123456789ABCDEF", "0" * 17, None, 7, ["0" * 16]):
            self.assertFalse(self.edit("trash", card=card)["ok"], card)
        for what, value in (("burn", ""), (None, ""), (["trash"], ""), ("rename", 5), ("rename", "x" * 201), ("rename", None),
                            ("rate", 5.1), ("rate", -1), ("rate", "3"), ("rate", True), ("rate", None)):
            self.assertFalse(self.edit(what, value)["ok"], (what, value))
        self.assertFalse(out.exists())

    def test_a_change_that_failed_says_so(self):
        self.fake_lumen("exit 1")
        self.players()
        for what in mobile_bridge._LUMEN_EDITS:
            answer = self.edit(what, 3 if what == "rate" else "")
            self.assertEqual(answer, {"ok": False, "reply": mobile_bridge._LUMEN_EDITS[what]})

    def test_a_change_leaves_the_sandbox_and_the_name_out_of_the_log(self):
        self.players()
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(mobile_bridge.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
             mock.patch("omarchy_voice.tools._in_service_sandbox", return_value=True), \
             mock.patch.object(mobile_bridge, "write_log") as log, \
             mock.patch.object(mobile_bridge.subprocess, "run", return_value=done) as run:
            self.assertTrue(self.edit("rename", "Private ${HOME}")["ok"])
        command = run.call_args.args[0]
        self.assertEqual(command[0], "systemd-run")
        self.assertIn("--expand-environment=no", command)
        self.assertEqual(command[command.index("--") + 1:], ["/usr/bin/lumen", "--edit", "0123456789abcdef", "rename", "Private ${HOME}"])
        self.assertNotIn("Private", str(log.call_args_list))

    def test_lumen_opens_without_choosing_a_video(self):
        self.players()
        with mock.patch.object(mobile_bridge.shutil, "which", return_value="/usr/bin/lumen") as which, \
             mock.patch("omarchy_voice.tools._launch_in_session", return_value=None), \
             mock.patch.object(mobile_bridge, "_popen") as started:
            def tap():
                return json.loads(self.ask("POST", "/lumen", {"action": "open"}).read())
            self.assertEqual(tap(), {"ok": True, "reply": "Opening Lumen."})
            self.assertEqual(started.call_args.args[0], ["lumen"])
            # One is enough.
            self.players((ONE, "Stopped"))
            self.assertEqual(tap(), {"ok": True, "reply": "Lumen is already open."})
            self.players()
            which.return_value = None
            self.assertEqual(tap(), {"ok": False, "reply": "Lumen isn't installed."})
            self.assertEqual(started.call_count, 1)

    def test_sliding_sends_a_level(self):
        self.players((ONE, "Playing"))
        done = subprocess.CompletedProcess([], 0, stdout='{"type":"i","data":[35]}', stderr="")
        with mock.patch.object(mobile_bridge, "_run", return_value=done) as run:
            def slide(what, percent):
                return json.loads(self.ask("POST", "/lumen", {"action": "level", "what": what, "percent": percent}).read())
            for what, method in (("volume", "SetVolume"), ("brightness", "SetBrightness")):
                self.assertEqual(slide(what, 35), {"ok": True, "reply": ""})
                self.assertEqual(run.call_args.args[0][-3:], [method, "i", "35"])
            for what, percent in (("volume", -1), ("volume", 201), ("volume", "5"), ("volume", True), ("Quit", 5), (None, 5), (["volume"], 5)):
                self.assertFalse(slide(what, percent)["ok"], (what, percent))
            self.assertEqual(run.call_count, 2)

    def test_scrubbing_sends_a_place_in_the_video(self):
        self.players((ONE, "Playing"))
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(mobile_bridge, "_run", return_value=done) as run:
            self.assertTrue(json.loads(self.ask("POST", "/lumen", {"action": "seek", "ms": 61000.5}).read())["ok"])
            self.assertEqual(run.call_args.args[0][-3:], ["SeekTo", "x", "61000"])
            for bad in (-1, "5", None, True, 1e30):
                self.assertFalse(json.loads(self.ask("POST", "/lumen", {"action": "seek", "ms": bad}).read())["ok"], bad)
            self.assertEqual(run.call_count, 1)

    def test_a_finger_on_the_strip_is_passed_on_quickly(self):
        self.players((ONE, "Playing"))
        mobile_bridge._LUMEN_HELD["until"] = 0.0
        done = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(mobile_bridge.subprocess, "run", return_value=done) as run:
            def send(**what):
                return json.loads(self.ask("POST", "/lumen", what).read())
            for action, method in (("scrub", "ScrubTo"), ("scrubbed", "ScrubEnd")):
                self.assertEqual(send(action=action, ms=61000), {"ok": True, "reply": ""})
                self.assertEqual(run.call_args.args[0][-3:], [method, "x", "61000"])
            self.assertTrue(send(action="pictures", times=[0, 40], tolerance=13)["ok"])
            self.assertEqual(run.call_args.args[0][-6:], ["Pictures", "axx", "2", "0", "40", "13"])
            self.assertEqual(run.call_count, 3)
            for times, tolerance in (([], 0), ([1] * 41, 0), (["1"], 0), ([-1], 0), ([True], 0), ([1], None), (7, 0), ([1], 1.5)):
                self.assertFalse(send(action="pictures", times=times, tolerance=tolerance)["ok"], (times, tolerance))
            self.assertFalse(send(action="scrub", ms="5")["ok"])
            self.assertEqual(run.call_count, 3)
            # Another Lumen may be open since; it is looked for once more.
            run.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="gone")
            self.assertIn("didn't answer", send(action="scrub", ms=5)["reply"])
            self.assertEqual(run.call_count, 5)


if __name__ == "__main__":
    unittest.main()
