"""Test safe HTML formatter imports, preserved whitespace, and symlink handling."""

import importlib
import pytest


def test_formatter_imports_without_command_arguments_and_preserves_pre(tmp_path, monkeypatch):
  """Verify formatter imports are safe and minification preserves preformatted text."""
  monkeypatch.setattr("sys.argv", ["html_formater.py"])
  formatter = importlib.import_module("html_formater")
  html = tmp_path / "sample.html"
  html.write_text("<html><body><pre>line one\n  line two</pre> <p>Text</p></body></html>")
  formatter.main([str(tmp_path)])
  
  assert "line one\n  line two" in html.read_text()
  with pytest.raises(SystemExit) as missing:
    formatter.main([str(tmp_path / "missing")])
  assert missing.value.code == 2


def test_formatter_does_not_follow_symlinks(tmp_path):
  """Verify formatting a directory leaves linked external HTML files untouched."""
  from html_formater import format_document
  source = tmp_path / "source"
  source.mkdir()
  target = tmp_path / "outside.html"
  original = "<html>  <body> keep content </body>  </html>"
  target.write_text(original)
  (source / "link.html").symlink_to(target)
  format_document(str(source))
  assert target.read_text() == original
