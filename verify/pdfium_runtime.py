"""PDFium calls in this process must run on one thread at a time."""

from threading import RLock

PDFIUM_LOCK = RLock()
