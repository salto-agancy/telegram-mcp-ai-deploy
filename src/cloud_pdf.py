"""Resource-limited PDF text extraction child process."""

import resource
import sys
from io import BytesIO

from pypdf import PdfReader

MAX_BYTES = 2 * 1024 * 1024
MAX_TEXT = 16000
MAX_PAGES = 15


def main():
    memory = 192 * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    resource.setrlimit(resource.RLIMIT_CPU, (2, 3))
    raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        return
    pdf = PdfReader(BytesIO(raw))
    if pdf.is_encrypted:
        return
    fragments, remaining = [], MAX_TEXT
    for index in range(min(len(pdf.pages), MAX_PAGES)):
        text = (pdf.pages[index].extract_text() or "").strip()[:remaining]
        if text:
            fragments.append(f"[{index + 1}] {text}")
            remaining -= len(text)
        if not remaining:
            break
    if fragments:
        if len(pdf.pages) > MAX_PAGES or not remaining:
            fragments.append("[Preview limited to 15 pages and 16000 characters.]")
        sys.stdout.buffer.write("\n\n".join(fragments).encode())


if __name__ == "__main__":
    main()
