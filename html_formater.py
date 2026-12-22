"""Minify HTML files from the command line while preserving preformatted content."""

import os
import argparse
import minify_html


def format_document(dir: str):
  """Recursively minify HTML files, preserving preformatted text and skipping symlinks."""
  for entry in os.scandir(dir):
    if entry.is_symlink():
      continue
    if entry.is_file():
      if not entry.name.lower().endswith(".html"): continue
      with open(entry.path, encoding="utf-8") as file:
        html = file.read()
      one_line = minify_html.minify(html, minify_css=True, minify_js=True)
      with open(entry.path, 'w', encoding="utf-8") as file:
        file.write(one_line)
    elif entry.is_dir():
      format_document(entry.path)


def main(argv=None):
  """Validate the directory argument and minify its HTML files."""
  parser = argparse.ArgumentParser(description="Minify HTML files in a directory, preserving preformatted text.")
  parser.add_argument("directory")
  args = parser.parse_args(argv)
  if not os.path.isdir(args.directory):
    parser.error("directory must be an existing directory")
  format_document(args.directory)


if __name__ == "__main__":
  main()
