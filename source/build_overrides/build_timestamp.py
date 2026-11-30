# wgodot-changes::file
# Use the source commit date for PDFium's PE header; no Chromium chrome/VERSION.
import os

print(os.environ["SOURCE_DATE_EPOCH"])
