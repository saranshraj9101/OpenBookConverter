"""Resumable, bounded PDF-to-Markdown batch conversion."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time

import pymupdf
import requests


SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
 source TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, pages INTEGER,
 status TEXT, error TEXT, updated REAL
);
CREATE TABLE IF NOT EXISTS pages (
 source TEXT, page INTEGER, status TEXT, chars INTEGER, method TEXT,
 attempts INTEGER, sha256 TEXT, error TEXT, elapsed REAL,
 PRIMARY KEY(source,page)
);
"""


def connect(path: Path):
    db = sqlite3.connect(path, timeout=60)
    db.executescript(SCHEMA)
    return db


def ocr(image: bytes, timeout: int, retries: int, ext: str = "jpg"):
    key = os.environ.get("OCR_API_KEY")
    base = os.environ.get("OCR_BASE_URL", "").rstrip("/")
    if not key or not base:
        raise RuntimeError("Set OCR_API_KEY and OCR_BASE_URL")
    last = None
    for attempt in range(retries + 1):
        try:
            response = requests.post(
                base + "/ocr",
                headers={"Authorization": "Bearer " + key},
                files={"file": ("page." + ext, image, "image/png" if ext == "png" else "image/jpeg")},
                timeout=timeout,
            )
            response.raise_for_status()
            data = response.json()
            if data.get("status") != "success" or not data.get("pages"):
                raise RuntimeError("OCR response lacks a successful page")
            blocks = data["pages"][0].get("text_blocks", [])
            text = "\n".join(str(b["value"]) for b in blocks if b.get("value"))
            if not text.strip():
                raise RuntimeError("OCR returned no text")
            scores = [b.get("confidence") for b in blocks if isinstance(b.get("confidence"), (int, float))]
            return text, sum(scores) / len(scores) if scores else None
        except (requests.RequestException, ValueError, KeyError, RuntimeError) as exc:
            last = exc
            if attempt < retries:
                time.sleep(min(8, 2 ** attempt))
    raise RuntimeError(f"OCR failed after {retries + 1} attempts: {last}")


def extract_page(src: Path, number: int, part: Path, assets: Path, min_chars: int, dpi: int, timeout: int, retries: int):
    began = time.monotonic()
    try:
        with pymupdf.open(src) as doc:
            page = doc[number]
            native = page.get_text("text", sort=True).strip()
            if len(native) >= min_chars:
                body, method, confidence = native, "native", None
            else:
                embedded = page.get_images(full=True)
                rendered = None
                image_ext = "jpg"
                if len(embedded) == 1:
                    xref = embedded[0][0]
                    image_data = doc.extract_image(xref)
                    rects = page.get_image_rects(xref)
                    coverage = max((r.get_area() / page.rect.get_area() for r in rects), default=0)
                    ext = image_data.get("ext", "").lower()
                    if ext in {"jpg", "jpeg", "png"} and coverage >= 0.8:
                        rendered = image_data["image"]
                        image_ext = "png" if ext == "png" else "jpg"
                if rendered is None:
                    rendered = page.get_pixmap(dpi=dpi, alpha=False).tobytes("jpg")
                body, confidence = ocr(rendered, timeout, retries, image_ext)
                method = "ocr"
            if len(body.strip()) < 2:
                raise RuntimeError("Extracted content is empty")
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            header = f"<!-- page={number + 1} method={method} sha256={digest}"
            if confidence is not None:
                header += f" confidence={confidence:.3f}"
            content = header + " -->\n\n" + body + "\n"
            image_links = []
            if method == "ocr":
                assets.mkdir(parents=True, exist_ok=True)
                image = assets / f"page-{number+1:06d}.{image_ext}"
                image.write_bytes(rendered)
                image_links.append(f"![Page {number+1} scan]({assets.relative_to(part.parent.parent.parent).as_posix()}/{image.name})")
            else:
                for index, info in enumerate(page.get_images(full=True), 1):
                    try:
                        image_data = doc.extract_image(info[0])
                        assets.mkdir(parents=True, exist_ok=True)
                        image = assets / f"page-{number+1:06d}-{index}.{image_data['ext']}"
                        image.write_bytes(image_data["image"])
                        image_links.append(f"![Page {number+1} image {index}]({assets.relative_to(part.parent.parent.parent).as_posix()}/{image.name})")
                    except Exception as exc:
                        raise RuntimeError(f"Image extraction failed on page {number+1}: {exc}") from exc
            if image_links:
                content += "\n" + "\n".join(image_links) + "\n"
            part.parent.mkdir(parents=True, exist_ok=True)
            temp = part.with_suffix(".tmp")
            temp.write_text(content, encoding="utf-8")
            os.replace(temp, part)
            return number, "done", len(body), method, digest, "", time.monotonic() - began
    except Exception as exc:
        return number, "failed", 0, "", "", repr(exc), time.monotonic() - began


def book_paths(source: Path, output: Path, src: Path):
    rel = src.relative_to(source) if source.is_dir() else Path(src.name)
    directory = output / rel.parent
    final = directory / (rel.stem + ".md")
    parts = directory / ".page_cache" / (rel.stem + "-" + hashlib.sha1(str(rel).encode()).hexdigest()[:10])
    assets = directory / ".assets" / (rel.stem + "-" + hashlib.sha1(str(rel).encode()).hexdigest()[:10])
    return final, parts, assets


def process_book(src: Path, source: Path, output: Path, db, args):
    final, parts, assets = book_paths(source, output, src)
    stat = src.stat()
    previous = db.execute("SELECT size,mtime_ns,pages,status FROM books WHERE source=?", (str(src),)).fetchone()
    try:
        with pymupdf.open(src) as doc:
            total = min(len(doc), args.limit_pages) if args.limit_pages else len(doc)
    except Exception as exc:
        db.execute("INSERT INTO books VALUES(?,?,?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET status=excluded.status,error=excluded.error,updated=excluded.updated", (str(src),stat.st_size,stat.st_mtime_ns,0,"failed",repr(exc),time.time()))
        db.commit()
        print(json.dumps({"book":str(src),"status":"failed_open","error":repr(exc)}),flush=True)
        return
    unchanged = previous and previous[:3] == (stat.st_size, stat.st_mtime_ns, total)
    if unchanged and previous[3] == "done" and final.exists() and final.stat().st_size > 0:
        return
    if previous and not unchanged:
        db.execute("DELETE FROM pages WHERE source=?", (str(src),))
    db.execute("INSERT INTO books VALUES(?,?,?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET size=excluded.size,mtime_ns=excluded.mtime_ns,pages=excluded.pages,status=excluded.status,error='',updated=excluded.updated", (str(src),stat.st_size,stat.st_mtime_ns,total,"running","",time.time()))
    db.commit()
    ready = set()
    if unchanged:
        for n,status,digest in db.execute("SELECT page,status,sha256 FROM pages WHERE source=?",(str(src),)):
            p = parts / f"{n+1:06d}.md"
            if status == "done" and p.exists() and digest and digest in p.read_text(encoding="utf-8"):
                ready.add(n)
    jobs = [n for n in range(total) if n not in ready]
    for pass_number in range(2):
        if not jobs: break
        failed_jobs = []
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(extract_page,src,n,parts/f"{n+1:06d}.md",assets,args.min_chars,args.dpi,args.timeout,args.retries) for n in jobs]
            for future in as_completed(futures):
                n,status,chars,method,digest,error,elapsed = future.result()
                db.execute("INSERT INTO pages VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(source,page) DO UPDATE SET status=excluded.status,chars=excluded.chars,method=excluded.method,attempts=pages.attempts+1,sha256=excluded.sha256,error=excluded.error,elapsed=excluded.elapsed",(str(src),n,status,chars,method,1,digest,error,elapsed))
                db.commit()
                if status == "failed": failed_jobs.append(n)
        jobs = failed_jobs
        if jobs: time.sleep(3 * (pass_number + 1))
    counts = dict(db.execute("SELECT status,count(*) FROM pages WHERE source=? GROUP BY status",(str(src),)))
    if counts.get("done",0) == total:
        final.parent.mkdir(parents=True,exist_ok=True)
        temp = final.with_suffix(".md.tmp")
        with temp.open("w",encoding="utf-8") as out:
            out.write(f"# {src.stem}\n\n")
            for n in range(total):
                out.write(f"\n\n<!-- PAGE {n+1} -->\n\n")
                out.write((parts/f"{n+1:06d}.md").read_text(encoding="utf-8"))
        os.replace(temp,final)
        status="done"
    else:
        status="partial"
    db.execute("UPDATE books SET status=?,updated=? WHERE source=?",(status,time.time(),str(src)))
    db.commit()
    print(json.dumps({"book":str(src),"pages":total,"done":counts.get("done",0),"failed":counts.get("failed",0),"status":status}),flush=True)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--source",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--workers",type=int,default=12)
    parser.add_argument("--dpi",type=int,default=180)
    parser.add_argument("--min-chars",type=int,default=30)
    parser.add_argument("--timeout",type=int,default=120)
    parser.add_argument("--retries",type=int,default=2)
    parser.add_argument("--limit-books",type=int,default=0)
    parser.add_argument("--limit-pages",type=int,default=0)
    args=parser.parse_args()
    if not 1 <= args.workers <= 32: parser.error("workers must be between 1 and 32")
    args.output.mkdir(parents=True,exist_ok=True)
    db=connect(args.output/"batch_manifest.sqlite")
    source=args.source.resolve()
    output=args.output.resolve()
    if source.is_dir() and output.is_relative_to(source): parser.error("output must be outside source")
    pdfs=sorted(source.rglob("*.pdf")) if source.is_dir() else [source]
    if args.limit_books: pdfs=pdfs[:args.limit_books]
    for i,src in enumerate(pdfs,1):
        process_book(src,source,output,db,args)
        if i % 25 == 0:
            print(json.dumps({"books_seen":i,"books_total":len(pdfs)}),flush=True)
    print(json.dumps({"books":db.execute("SELECT status,count(*) FROM books GROUP BY status").fetchall(),"pages":db.execute("SELECT status,count(*) FROM pages GROUP BY status").fetchall()}),flush=True)


if __name__ == "__main__": main()
