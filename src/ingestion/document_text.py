"""Read local, size-limited resume documents without opening external links."""

import shutil
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

from defusedxml.ElementTree import fromstring


def document_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".txt":
        text = path.read_text(encoding="utf-8-sig")
    elif ext == ".docx":
        with ZipFile(path) as archive:
            info = archive.getinfo("word/document.xml")
            if info.file_size > 8 * 1024 * 1024:
                raise ValueError("Document is too large")
            root = fromstring(archive.read(info))
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        text = "\n".join(
            "".join(n.text or "" for n in p.iter(ns + "t")) for p in root.iter(ns + "p")
        )
    elif ext == ".doc":
        if not path.read_bytes().startswith(bytes.fromhex("D0CF11E0A1B11AE1")):
            raise ValueError("Invalid Word file")
        prefix = Path(sys.prefix)
        binary = shutil.which("antiword") or str(prefix / "bin/antiword")
        if not Path(binary).is_file():
            raise FileNotFoundError("Install antiword or export as DOCX")
        env = {"LANG": "C.UTF-8"}
        if (prefix / "share/antiword").is_dir():
            env["ANTIWORDHOME"] = str(prefix / "share/antiword")
        text = subprocess.run(
            [binary, "-m", "UTF-8.txt", "-w", "0", str(path.resolve())],
            env=env,
            capture_output=True,
            check=True,
            timeout=8,
        ).stdout.decode()
    else:
        raise ValueError("Unsupported document")
    if "\x00" in text or len(text) > 500_000:
        raise ValueError("Invalid text or document too long")
    return text
