#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pikepdf>=9", "pillow>=10"]
# ///
"""Copy a folder tree into a new folder with all embedded metadata removed.

Design rules, in order of priority:

1. The input is never written to. Every file is opened read-only.
2. Fail closed. A file only reaches the output folder after an independent
   check (ExifTool plus a structural PDF scan) finds no metadata left in it.
   Unknown formats and files that cannot be verified are left out and listed.
3. Content is preserved and proven: image pixels and PDF page content streams
   are compared before and after.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pikepdf
from PIL import Image, ImageOps
from pikepdf import Array, Dictionary, Name, Stream

STAGING_DIR = ".em-verificacao"
FIXED_MTIME = 946684800  # 2000-01-01T00:00:00Z, applied to every output file

# Tags ExifTool may still report on a clean file. They describe the file
# structure (dimensions, encoding), not its origin. Anything else is residue.
ALLOWED_TAGS = {
    "ExifTool": {"ExifToolVersion"},
    "File": {
        "FileType", "FileTypeExtension", "MIMEType", "ImageWidth", "ImageHeight",
        "EncodingProcess", "BitsPerSample", "ColorComponents", "YCbCrSubSampling",
    },
    "JFIF": {"JFIFVersion", "ResolutionUnit", "XResolution", "YResolution"},
    "Adobe": {"DCTEncodeVersion", "APP14Flags0", "APP14Flags1", "ColorTransform"},
    "PNG": {
        "ImageWidth", "ImageHeight", "BitDepth", "ColorType", "Compression",
        "Filter", "Interlace", "Gamma", "SRGBRendering", "Palette", "Transparency",
        "SignificantBits", "AnimationFrames", "AnimationPlays",
    },
    "PNG-pHYs": {"PixelsPerUnitX", "PixelsPerUnitY", "PixelUnits"},
    # The last five are viewer and accessibility settings stored in the catalog.
    "PDF": {"PDFVersion", "Linearized", "PageCount", "PageMode", "PageLayout",
            "Language", "TaggedPDF", "HasXFA"},
}
ALLOWED_GROUPS = {"System", "Composite", "PNG-cHRM"}  # filesystem or derived values

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_KEEP = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM",
            b"sRGB", b"sBIT", b"pHYs", b"acTL", b"fcTL", b"fdAT"}

PDF_META_KEYS = ("/Metadata", "/PieceInfo", "/LastModified", "/Thumb")
PDF_ANNOT_KEYS = ("/T", "/M", "/CreationDate", "/NM")


class CleanError(Exception):
    """The file could not be cleaned with certainty, so it must be left out."""


# --------------------------------------------------------------------------
# JPEG and PNG: lossless removal at the container level
# --------------------------------------------------------------------------

def strip_jpeg(data: bytes, keep_icc: bool = False) -> bytes:
    """Drop every APPn/COM segment except the ones needed to decode colors.

    The compressed image data is copied byte for byte, so there is no quality
    loss. Anything after the end-of-image marker is discarded too.
    """
    if data[:2] != b"\xff\xd8":
        raise CleanError("não é um JPEG válido")
    out = bytearray(b"\xff\xd8")
    i, n = 2, len(data)
    while True:
        if i >= n or data[i] != 0xFF:
            raise CleanError("JPEG corrompido ou truncado")
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            raise CleanError("JPEG corrompido ou truncado")
        marker = data[i]
        i += 1
        if marker == 0xD9:
            out += b"\xff\xd9"
            return bytes(out)
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            out += bytes((0xFF, marker))
            continue
        length = int.from_bytes(data[i:i + 2], "big")
        if length < 2 or i + length > n:
            raise CleanError("JPEG corrompido ou truncado")
        payload = data[i + 2:i + length]
        segment = bytes((0xFF, marker)) + data[i:i + length]
        i += length

        if marker == 0xE0 and payload.startswith(b"JFIF\0") and len(payload) >= 14:
            # Keep the JFIF header but without its optional embedded thumbnail.
            out += b"\xff\xe0\x00\x10" + payload[:12] + b"\x00\x00"
        elif marker == 0xEE and payload.startswith(b"Adobe"):
            out += segment
        elif marker == 0xE2 and payload.startswith(b"ICC_PROFILE\0") and keep_icc:
            out += segment
        elif 0xE0 <= marker <= 0xEF or marker == 0xFE:
            pass  # EXIF, XMP, IPTC, MPF, maker data, comments: all removed
        else:
            out += segment

        if marker == 0xDA:  # entropy-coded scan data runs until the next marker
            j = i
            while True:
                j = data.find(b"\xff", j)
                if j < 0 or j + 1 >= n:
                    raise CleanError("JPEG corrompido ou truncado")
                nxt = data[j + 1]
                if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                    j += 2
                elif nxt == 0xFF:
                    j += 1
                else:
                    break
            out += data[i:j]
            i = j


def strip_png(data: bytes, keep_icc: bool = False) -> bytes:
    """Keep only the chunks needed to render the image."""
    if not data.startswith(PNG_SIGNATURE):
        raise CleanError("não é um PNG válido")
    out = bytearray(PNG_SIGNATURE)
    i, n = len(PNG_SIGNATURE), len(data)
    while i + 12 <= n:
        length = int.from_bytes(data[i:i + 4], "big")
        ctype = data[i + 4:i + 8]
        end = i + 12 + length
        if end > n:
            break
        if ctype in PNG_KEEP or (ctype == b"iCCP" and keep_icc):
            out += data[i:end]
        if ctype == b"IEND":
            return bytes(out)
        i = end
    raise CleanError("PNG corrompido ou truncado")


def clean_image(src: Path, dst: Path, kind: str, keep_icc: bool) -> list[str]:
    notes: list[str] = []
    data = src.read_bytes()
    with Image.open(io.BytesIO(data)) as im:
        orientation = im.getexif().get(0x0112, 1)
        if orientation in range(2, 9):
            # Without the EXIF orientation tag the picture would show sideways,
            # so the rotation is applied to the pixels themselves.
            rotated = ImageOps.exif_transpose(im)
            buf = io.BytesIO()
            if kind == "jpeg":
                rotated.save(buf, "JPEG", quality=95, subsampling=0)
                notes.append("imagem regravada (qualidade 95) para aplicar a rotação que estava no EXIF")
            else:
                rotated.save(buf, "PNG")
                notes.append("rotação que estava no EXIF aplicada aos pixels")
            data = buf.getvalue()
        if "icc_profile" in im.info and not keep_icc:
            notes.append("perfil de cor ICC removido, as cores podem mudar levemente")

    cleaned = strip_jpeg(data, keep_icc) if kind == "jpeg" else strip_png(data, keep_icc)

    with Image.open(io.BytesIO(data)) as a, Image.open(io.BytesIO(cleaned)) as b:
        if a.size != b.size or a.mode != b.mode or a.tobytes() != b.tobytes():
            raise CleanError("os pixels mudaram após a limpeza")
    dst.write_bytes(cleaned)
    return notes


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------

def _single_filter(obj) -> object | None:
    flt = obj.get("/Filter")
    if isinstance(flt, Array):
        return flt[0] if len(flt) == 1 else "chain" if len(flt) else None
    return flt


def _is_signature(value) -> bool:
    return isinstance(value, Dictionary) and (
        "/ByteRange" in value or value.get("/Type") == Name.Sig)


def _iter_dicts(pdf: pikepdf.Pdf):
    for obj in pdf.objects:
        if isinstance(obj, (Dictionary, Stream)):
            yield obj


def _iter_annots(pdf: pikepdf.Pdf):
    for page in pdf.pages:
        for annot in page.obj.get("/Annots", []):
            if isinstance(annot, Dictionary) and annot.get("/Subtype") != Name.Widget:
                yield annot


def pdf_findings(pdf: pikepdf.Pdf) -> list[str]:
    """List every metadata carrier found in an open PDF. Empty means clean."""
    found: Counter[str] = Counter()
    if "/Info" in pdf.trailer:
        found["dicionário de informações do documento (Info)"] += 1
    for key in ("/Perms", "/DSS"):
        if key in pdf.Root:
            found[f"dados de assinatura no catálogo ({key})"] += 1
    for obj in _iter_dicts(pdf):
        if "/XFA" in obj:
            found["formulário XFA, que pode carregar metadados próprios"] += 1
        for key in PDF_META_KEYS:
            if key in obj:
                found[f"chave {key}"] += 1
        if obj.get("/Type") == Name.Metadata:
            found["bloco XMP"] += 1
        if _is_signature(obj) or _is_signature(obj.get("/V")):
            found["assinatura digital (contém o certificado de quem assinou)"] += 1
        if "/EF" in obj or obj.get("/Type") == Name.Filespec:
            found["arquivo anexado dentro do PDF"] += 1
        if isinstance(obj, Stream) and obj.get("/Subtype") == Name.Image:
            flt = _single_filter(obj)
            if flt == Name.DCTDecode:
                raw = obj.read_raw_bytes()
                try:
                    if strip_jpeg(raw) != raw:
                        found["imagem JPEG interna com metadados próprios"] += 1
                except CleanError:
                    found["imagem JPEG interna que não pôde ser inspecionada"] += 1
            elif flt == Name.JPXDecode or flt == "chain":
                found["imagem interna em formato que não pôde ser inspecionado"] += 1
    for annot in _iter_annots(pdf):
        if any(key in annot for key in PDF_ANNOT_KEYS):
            found["anotação com autor ou data"] += 1
    return [f"{label} ({count}x)" if count > 1 else label for label, count in found.items()]


def page_digests(pdf: pikepdf.Pdf) -> list[str]:
    digests = []
    for page in pdf.pages:
        contents = page.obj.get("/Contents")
        if contents is None:
            parts = []
        elif isinstance(contents, Array):
            parts = [c.read_bytes() for c in contents]
        else:
            parts = [contents.read_bytes()]
        digests.append(hashlib.sha256(b"\n".join(parts)).hexdigest())
    return digests


def clean_pdf(src: Path, dst: Path) -> list[str]:
    notes: list[str] = []
    try:
        pdf = pikepdf.open(src)
    except pikepdf.PasswordError:
        raise CleanError("PDF protegido por senha")
    with pdf:
        pages_before = page_digests(pdf)
        old_id = bytes(pdf.trailer["/ID"][0]) if "/ID" in pdf.trailer else None
        for key in ("/Info", "/ID"):
            if key in pdf.trailer:
                del pdf.trailer[key]
        for key in ("/Perms", "/DSS"):
            if key in pdf.Root:
                del pdf.Root[key]

        signed = False
        for obj in _iter_dicts(pdf):
            for key in PDF_META_KEYS:
                if key in obj:
                    del obj[key]
            if _is_signature(obj.get("/V")):
                del obj["/V"]
                signed = True
            if "/SigFlags" in obj:
                del obj["/SigFlags"]
            if isinstance(obj, Stream) and obj.get("/Subtype") == Name.Image:
                if _single_filter(obj) == Name.DCTDecode:
                    raw = obj.read_raw_bytes()
                    stripped = strip_jpeg(raw)
                    if stripped != raw:
                        obj.write(stripped, filter=Name.DCTDecode,
                                  decode_parms=obj.get("/DecodeParms"))
        for annot in _iter_annots(pdf):
            for key in PDF_ANNOT_KEYS:
                if key in annot:
                    del annot[key]
        if signed:
            notes.append("assinatura digital removida: qualquer alteração já a invalidaria "
                         "e ela carrega o certificado de quem assinou")

        # A full rewrite drops unreferenced objects, which is what removes old
        # revisions left behind by incremental saves.
        pdf.save(dst, encryption=False, deterministic_id=True,
                 fix_metadata_version=False, linearize=False)

    with pikepdf.open(dst) as out:
        residue = pdf_findings(out)
        if residue:
            raise CleanError("não foi possível limpar: " + "; ".join(residue))
        if page_digests(out) != pages_before:
            raise CleanError("o conteúdo das páginas mudou após a limpeza")
        if old_id is not None and bytes(out.trailer["/ID"][0]) == old_id:
            raise CleanError("o identificador original do documento permaneceu")
    return notes


# --------------------------------------------------------------------------
# Independent verification with ExifTool
# --------------------------------------------------------------------------

def exif_read(paths: list[Path]) -> dict[str, dict]:
    if not paths:
        return {}
    proc = subprocess.run(
        ["exiftool", "-j", "-G1", "-a", "-u", "-charset", "filename=utf8", "-@", "-"],
        input="\n".join(str(p) for p in paths), capture_output=True, text=True)
    try:
        entries = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        entries = []
    return {entry.get("SourceFile", ""): entry for entry in entries}


def unexpected_tags(tags: dict, keep_icc: bool) -> dict[str, str]:
    residue = {}
    for key, value in tags.items():
        group, _, name = key.partition(":")
        if key == "SourceFile" or group in ALLOWED_GROUPS:
            continue
        if name in ALLOWED_TAGS.get(group, ()):
            continue
        if keep_icc and group.startswith("ICC"):
            continue
        residue[key] = str(value)
    return residue


# --------------------------------------------------------------------------
# Folder processing
# --------------------------------------------------------------------------

@dataclass
class Item:
    rel: Path
    kind: str | None = None
    out_rel: Path | None = None
    status: str = "pendente"  # limpo | falha | nao_suportado | ignorado
    reason: str = ""
    before: dict[str, str] = field(default_factory=dict)
    before_pdf: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def detect_kind(path: Path) -> str | None:
    with open(path, "rb") as fh:
        head = fh.read(1024)
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(PNG_SIGNATURE):
        return "png"
    if b"%PDF-" in head:
        return "pdf"
    return None


def scan(root: Path) -> list[Item]:
    items = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        here = Path(dirpath)
        for name in list(dirnames):
            if (here / name).is_symlink():
                dirnames.remove(name)
                items.append(Item((here / name).relative_to(root), status="ignorado",
                                  reason="link simbólico"))
        for name in sorted(filenames):
            path = here / name
            item = Item(path.relative_to(root))
            if path.is_symlink() or not path.is_file():
                item.status, item.reason = "ignorado", "link simbólico ou arquivo especial"
            elif name.startswith("."):
                item.status, item.reason = "ignorado", "arquivo oculto do sistema"
            else:
                item.kind = detect_kind(path)
                if item.kind is None:
                    item.status, item.reason = "nao_suportado", "formato sem limpeza garantida"
            items.append(item)
    return items


def assign_output_names(items: list[Item], rename: bool) -> None:
    counters: Counter[Path] = Counter()
    ext = {"jpeg": ".jpg", "png": ".png", "pdf": ".pdf"}
    for item in items:
        if item.kind is None:
            continue
        if rename:
            counters[item.rel.parent] += 1
            item.out_rel = item.rel.parent / f"arquivo-{counters[item.rel.parent]:03d}{ext[item.kind]}"
        else:
            item.out_rel = item.rel


def run(src_root: Path, out_root: Path, keep_icc: bool, rename: bool) -> list[Item]:
    items = scan(src_root)
    assign_output_names(items, rename)
    todo = [it for it in items if it.kind]

    before = exif_read([src_root / it.rel for it in todo])
    staging = out_root / STAGING_DIR
    staged: list[Item] = []
    for it in todo:
        src = src_root / it.rel
        it.before = unexpected_tags(before.get(str(src), {}), keep_icc)
        tmp = staging / it.out_rel
        tmp.parent.mkdir(parents=True, exist_ok=True)
        try:
            if it.kind == "pdf":
                try:
                    with pikepdf.open(src) as pdf:
                        it.before_pdf = pdf_findings(pdf)
                except pikepdf.PdfError:
                    pass
                it.notes = clean_pdf(src, tmp)
            else:
                it.notes = clean_image(src, tmp, it.kind, keep_icc)
            staged.append(it)
        except Exception as exc:  # any doubt means the file stays out
            tmp.unlink(missing_ok=True)
            it.status = "falha"
            it.reason = str(exc) if isinstance(exc, CleanError) else f"erro ao processar: {exc}"

    after = exif_read([staging / it.out_rel for it in staged])
    for it in staged:
        tmp = staging / it.out_rel
        tags = after.get(str(tmp))
        residue = unexpected_tags(tags, keep_icc) if tags else {"verificação": "ExifTool não leu o arquivo"}
        if residue:
            tmp.unlink(missing_ok=True)
            it.status = "falha"
            it.reason = "metadados restantes após a limpeza: " + ", ".join(sorted(residue))
            continue
        final = out_root / it.out_rel
        final.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, final)
        os.utime(final, (FIXED_MTIME, FIXED_MTIME))
        it.status = "limpo"
    shutil.rmtree(staging, ignore_errors=True)
    return items


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

STATUS_LABEL = {"limpo": "LIMPO", "falha": "FALHA", "nao_suportado": "NÃO COPIADO", "ignorado": "IGNORADO"}

REPORT_CSS = """
:root{--bg:#f7f7f5;--card:#fff;--ink:#1c1c1a;--mute:#6b6b66;--line:#e2e2dc;--ok:#1a7f4b;--bad:#b3261e;--warn:#8a6100}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#1f1f1d;--ink:#ecece8;--mute:#9a9a93;--line:#33332f;--ok:#5fd397;--bad:#ff8a80;--warn:#e6b84d}}
body{margin:0;padding:32px 20px;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,system-ui,sans-serif}
main{max-width:920px;margin:0 auto}h1{font-size:26px;margin:0 0 4px}p.sub{color:var(--mute);margin:0 0 24px}
.totals{display:flex;flex-wrap:wrap;gap:12px;margin-bottom:28px}
.totals div{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 18px;min-width:120px}
.totals b{display:block;font-size:26px}
details{background:var(--card);border:1px solid var(--line);border-radius:10px;margin-bottom:8px;padding:10px 14px}
summary{cursor:pointer;display:flex;gap:12px;align-items:baseline;flex-wrap:wrap}
.tag{font-size:11px;font-weight:700;letter-spacing:.04em}.limpo{color:var(--ok)}.falha{color:var(--bad)}.nao_suportado,.ignorado{color:var(--warn)}
.path{font-family:ui-monospace,Menlo,monospace;font-size:13px;word-break:break-all;flex:1}.count{color:var(--mute);font-size:13px}
table{border-collapse:collapse;width:100%;margin-top:10px;font-size:13px}td{border-top:1px solid var(--line);padding:4px 8px 4px 0;vertical-align:top;word-break:break-word}
td:first-child{font-family:ui-monospace,Menlo,monospace;white-space:nowrap;color:var(--mute)}
ul{margin:8px 0 0;padding-left:20px}.warnbox{border:1px solid var(--warn);border-radius:10px;padding:10px 14px;margin-bottom:24px}
"""


def write_report(path: Path, items: list[Item], src_root: Path, out_root: Path) -> None:
    esc = html.escape
    counts = Counter(it.status for it in items)
    removed = sum(len(it.before) + len(it.before_pdf) for it in items if it.status == "limpo")
    rows = []
    for it in items:
        found = len(it.before) + len(it.before_pdf)
        body = []
        if it.reason:
            body.append(f"<p>{esc(it.reason)}</p>")
        if it.out_rel and it.out_rel != it.rel and it.status == "limpo":
            body.append(f"<p>Salvo como <code>{esc(str(it.out_rel))}</code></p>")
        if it.notes or it.before_pdf:
            body.append("<ul>" + "".join(f"<li>{esc(x)}</li>" for x in it.before_pdf + it.notes) + "</ul>")
        if it.before:
            cells = "".join(f"<tr><td>{esc(k)}</td><td>{esc(v[:200])}</td></tr>" for k, v in sorted(it.before.items()))
            body.append(f"<table>{cells}</table>")
        count = f"{found} metadados encontrados" if it.kind else ""
        rows.append(
            f'<details><summary><span class="tag {it.status}">{STATUS_LABEL[it.status]}</span>'
            f'<span class="path">{esc(str(it.rel))}</span><span class="count">{count}</span></summary>'
            f'{"".join(body)}</details>')
    path.write_text(f"""<!doctype html><html lang="pt-BR"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Relatório de limpeza de metadados</title>
<style>{REPORT_CSS}</style><main>
<h1>Relatório de limpeza de metadados</h1>
<p class="sub">Origem: {esc(str(src_root))}<br>Destino: {esc(str(out_root))}</p>
<div class="warnbox">Este relatório mostra os valores que foram removidos, então ele próprio é sensível.
Ele fica fora da pasta limpa de propósito. Não o envie junto com os arquivos.</div>
<div class="totals"><div><b>{counts['limpo']}</b>limpos e verificados</div><div><b>{removed}</b>metadados removidos</div>
<div><b>{counts['falha']}</b>falhas</div><div><b>{counts['nao_suportado']}</b>não copiados</div></div>
{"".join(rows)}</main></html>""", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Copia uma pasta para uma nova pasta removendo os metadados de PDFs e imagens.")
    parser.add_argument("entrada", type=Path, help="pasta original (nunca é modificada)")
    parser.add_argument("saida", type=Path, help="pasta nova que receberá as cópias limpas")
    parser.add_argument("--renomear", action="store_true",
                        help="troca os nomes dos arquivos por arquivo-001, arquivo-002...")
    parser.add_argument("--manter-icc", action="store_true",
                        help="mantém o perfil de cor ICC das imagens (cores fiéis, menos privacidade)")
    args = parser.parse_args()

    if shutil.which("exiftool") is None:
        print("ExifTool não encontrado. Instale com: brew install exiftool", file=sys.stderr)
        return 2
    src_root, out_root = args.entrada.resolve(), args.saida.resolve()
    if not src_root.is_dir():
        print(f"A pasta de entrada não existe: {src_root}", file=sys.stderr)
        return 2
    if src_root == out_root or src_root in out_root.parents or out_root in src_root.parents:
        print("A pasta de saída não pode ficar dentro da entrada, nem o contrário.", file=sys.stderr)
        return 2
    if out_root.exists() and (not out_root.is_dir() or any(out_root.iterdir())):
        print(f"A saída já existe e não está vazia: {out_root}", file=sys.stderr)
        return 2
    out_root.mkdir(parents=True, exist_ok=True)

    items = run(src_root, out_root, args.manter_icc, args.renomear)
    report = out_root.parent / f"{out_root.name}-relatorio.html"
    write_report(report, items, src_root, out_root)

    for it in items:
        if it.status == "limpo":
            detail = f"{len(it.before) + len(it.before_pdf)} metadados removidos"
        else:
            detail = it.reason
        print(f"{STATUS_LABEL[it.status]:<12} {it.rel}  ({detail})")
        for note in it.notes:
            print(f"{'':<12}   aviso: {note}")
    counts = Counter(it.status for it in items)
    print(f"\n{counts['limpo']} limpos e verificados, {counts['falha']} falhas, "
          f"{counts['nao_suportado']} não copiados, {counts['ignorado']} ignorados.")
    print(f"Pasta limpa: {out_root}\nRelatório:   {report}")
    return 0 if counts["falha"] == 0 and counts["nao_suportado"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
