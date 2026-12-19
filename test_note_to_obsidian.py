"""ネットワークや実際の Vault を使わない同期テスト。"""

import contextlib
import io
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import unquote

import yaml

import note_to_obsidian as sync


class SyncTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory(prefix="test vault "))
        self.vault = Path(tmp)
        self.history = self.vault / ".note_sync" / "state.json"
        self.request = self.enterContext(patch.object(sync, "request_get"))

    def run_cli(self, *args):
        with (
            patch.object(sys, "argv", ["note_to_obsidian.py", "--user", "example", *args]),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return sync.main()

    def test_vault_required_even_with_config(self):
        config = self.vault / "settings.yaml"
        config.write_text(yaml.safe_dump({"vault": str(self.vault)}), encoding="utf-8")
        for args in [(), ("--vault", ""), ("--vault", " ")]:
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.run_cli("--config", str(config), *args)
            self.assertEqual(error.exception.code, 2)
        self.request.assert_not_called()
        self.assertFalse(self.history.exists())

    def test_unreadable_history_stops_before_fetch(self):
        self.history.parent.mkdir()
        for raw in [bytes(512), b"[]", b'{"abc": null}']:
            self.history.write_bytes(raw)
            with self.assertRaises(SystemExit) as error:
                self.run_cli("--vault", str(self.vault))
            self.assertEqual(error.exception.code, 2)
            self.assertEqual(self.history.read_bytes(), raw)
        self.request.assert_not_called()

    def test_sync_with_spaces_and_linked_image(self):
        self.request.return_value.content = b"sample"
        self.request.return_value.text = """
            <meta property="og:image" content="https://example.org/cover.jpg">
            <meta property="article:published_time" content="2025-05-10T12:00:00+09:00">
            <h1>テスト</h1>
            <article>
              <a href="https://example.org/full"><img src="https://example.org/a.jpg"></a>
              <p>画像の直後の本文</p>
              <figure><img src="https://example.org/b.jpg"><figcaption>図 1</figcaption></figure>
              <a href="https://example.org/file.pdf">資料</a>
            </article>
        """
        args = ("--vault", str(self.vault), "--config", str(self.vault / "rules.yaml"))
        with (
            patch.object(sync, "discover_rss_url", return_value=None),
            patch.object(sync, "fetch_article_urls_via_api", return_value=["https://note.com/example/n/nabc"]),
            patch.object(sync, "crawl_article_urls_from_home", return_value=[]),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(self.run_cli(*args), 0)
            with patch.object(sync, "process_article") as process:
                self.assertEqual(self.run_cli(*args), 0)
                process.assert_not_called()

        entry = sync.load_state(self.history)["abc"]
        article = self.vault / entry["saved_path"]
        self.assertEqual(article.parent, self.vault / "NotesFromNote" / "2025")
        text = article.read_text(encoding="utf-8")
        self.assertNotIn(str(self.vault), text)
        self.assertFalse(Path(entry["saved_path"]).is_absolute())
        meta = yaml.safe_load(text.split("---")[1])
        self.assertEqual(meta["note_user"], "example")
        self.assertEqual(meta["cover_image"], "NotesFromNote/_assets/abc/cover.jpg")
        self.assertTrue((self.vault / meta["cover_image"]).is_file())
        self.assertIn("画像の直後の本文", text)
        links = re.findall(r"\]\((\.\./_assets/[^)]+)\)", text)
        self.assertEqual(len(links), 3, text)
        for link in links:
            self.assertTrue((article.parent / unquote(link)).is_file())
