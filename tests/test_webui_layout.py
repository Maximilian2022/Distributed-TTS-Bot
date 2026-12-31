import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VOID = {"input", "br", "img", "meta", "link", "hr", "source", "wbr", "col"}


class _Outline(HTMLParser):
    """ログイン後の画面について、各 id がどのタブ・サブタブの中にあるかを調べる"""

    def __init__(self):
        super().__init__()
        self.stack = []
        self.mismatched = []
        self.location = {}
        self.ids = []
        self.buttons = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        node_id = a.get("id")
        if node_id:
            self.ids.append(node_id)
            self.location[node_id] = [i for _, i in self.stack if i and i.startswith(("tab-", "subtab-"))]
        if "sub-tab-btn" in (a.get("class") or "").split():
            tab = next(i for _, i in self.stack if i and i.startswith("tab-"))
            self.buttons.append((tab, a["data-subtab"]))
        if tag not in VOID:
            self.stack.append((tag, node_id))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if not self.stack or self.stack[-1][0] != tag:
            self.mismatched.append((self.getpos(), tag))
            return
        self.stack.pop()


class TestWebUiLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = (ROOT / "src/web/templates/index.html").read_text(encoding="utf-8")
        start = html.index('<nav class="tabs-nav">')
        cls.body = html[start:html.index("`);", start)]
        cls.js = (ROOT / "src/web/static/app.js").read_text(encoding="utf-8")
        cls.outline = _Outline()
        cls.outline.feed(cls.body)

    def test_markup_is_balanced_and_ids_are_unique(self):
        self.assertEqual(self.outline.mismatched, [])
        self.assertEqual(self.outline.stack, [])
        ids = self.outline.ids
        self.assertEqual({i for i in ids if ids.count(i) > 1}, set())

    def test_every_button_opens_a_page_and_is_reachable_by_url(self):
        mapping = dict(
            (key, (parent, subtab))
            for key, parent, subtab in re.findall(
                r'"([\w-]+)": \{ parent: "([\w-]+)", subtab: "([\w-]+)" \}', self.js
            )
        )
        panes = {i[len("subtab-"):]: loc[0] for i, loc in self.outline.location.items() if i.startswith("subtab-")}
        buttons = {sub: tab for tab, sub in self.outline.buttons}
        self.assertEqual(buttons, panes)
        for sub, tab in buttons.items():
            self.assertEqual(mapping.get(sub), (tab[len("tab-"):], sub))
        # 以前の URL も使える
        for old in ("dict", "ng", "words", "config", "server", "bots", "system", "credentials", "infrastructure", "voice"):
            self.assertIn(mapping[old][1], panes)

    def test_cards_are_on_the_expected_page(self):
        expected = {
            "speakers-container": "voice",
            "my-voice-clone-card": "my-voice-clone",
            "user-dict-card": "my-dict",
            "common-dict-card": "common-dict",
            "voice-share-policy-card": "server-voices",
            "custom-voices-card": "server-voices",
            "config-standby-card": "bots",
            "manager-nodes-card": "bots",
            "worker-nodes-card": "workers",
            "tier-routing-card": "workers",
            "host-bot-metrics-card": "system",
            "playback-latency-card": "system",
            "worker-logs-card": "logs",
            "models-updater-card": "models",
            "cache-explorer-card": "cache",
        }
        for card, page in expected.items():
            self.assertEqual(self.outline.location[card][-1], f"subtab-{page}", card)

    def test_all_server_settings_stay_in_one_form(self):
        form = self.body[self.body.index("saveBotConfig(event)"):]
        form = form[:form.index("</form>")]
        saver = self.js[self.js.index("async function saveBotConfig"):]
        saver = saver[:saver.index("const payload = {")]
        for field in set(re.findall(r'getElementById\("(cfg-[\w-]+)"\)', saver)):
            self.assertIn(f'id="{field}"', form)
        jumps = re.findall(r'data-jump="([\w-]+)"', self.body)
        self.assertEqual(jumps, re.findall(r'<section class="card settings-group" id="([\w-]+)"', form))


if __name__ == "__main__":
    unittest.main()
