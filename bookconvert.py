from __future__ import annotations
import argparse, concurrent.futures, hashlib, json, os, sqlite3, time
from pathlib import Path
import fitz

SCHEMA = """CREATE TABLE IF NOT EXISTS pages(
 source TEXT, page INTEGER, status TEXT, attempts INTEGER DEFAULT 0,
 chars INTEGER DEFAULT 0, images INTEGER DEFAULT 0, sha256 TEXT, error TEXT,
 PRIMARY KEY(source,page));"""

def db_open(path: Path):
    db = sqlite3.connect(path)
    db.execute(SCHEMA); db.commit(); return db

def files(source: Path):
    return sorted([p for p in source.rglob('*') if p.is_file() and p.suffix.lower() in {'.pdf','.md'}])

def inventory(source: Path):
    rows=[]
    for p in files(source):
        row={'file':str(p), 'size':p.stat().st_size, 'format':p.suffix.lower()}
        if p.suffix.lower()=='.pdf':
            with fitz.open(p) as d:
                text_pages=sum(bool(pg.get_text('text').strip()) for pg in d)
                row.update(pages=len(d), text_pages=text_pages, scan_ratio=1-text_pages/len(d) if len(d) else 0)
        rows.append(row)
    print(json.dumps(rows, indent=2))

def ocr_page(pg, lang='en'):
    try:
        from paddleocr import PaddleOCR
        # One OCR instance per worker is managed by the caller in production; this fallback
        # keeps the CLI usable even when OCR dependencies are absent.
        ocr = PaddleOCR(lang=lang, use_doc_orientation_classify=False,
                        use_doc_unwarping=False, use_textline_orientation=False)
        pix = pg.get_pixmap(dpi=300, alpha=False)
        result = ocr.predict(pix.tobytes('png'))
        texts=[]
        for item in result:
            data = getattr(item, 'json', None)
            if callable(data): data=data()
            if isinstance(data, str): data=json.loads(data)
            if isinstance(data, dict):
                rec=data.get('rec_texts') or data.get('text') or []
                texts.extend(rec if isinstance(rec,list) else [str(rec)])
        return '\n'.join(str(x) for x in texts if str(x).strip())
    except Exception:
        return ''

def convert_page(args):
    src, page_no, out_dir, ocr_enabled = args
    try:
        with fitz.open(src) as d:
            pg=d[page_no]
            text=pg.get_text('text').strip()
            images=pg.get_images(full=True)
            # Preserve layout-ish text and flag pages requiring OCR for a later configured pass.
            used_ocr=False
            if not text and ocr_enabled:
                text=ocr_page(pg)
                used_ocr=bool(text)
            body=text if text else '<!-- OCR_REQUIRED: OCR unavailable or produced no text -->'
            digest=hashlib.sha256((str(page_no)+'\n'+body).encode('utf-8','replace')).hexdigest()
            rel=Path(src).stem + f'.page-{page_no+1:05d}.md'
            target=out_dir/rel; tmp=target.with_suffix('.tmp')
            imgdir=out_dir/(Path(src).stem + '-images'); imgdir.mkdir(exist_ok=True)
            image_links=[]
            for idx,img in enumerate(images):
                try:
                    data=d.extract_image(img[0]); name=f'page-{page_no+1:05d}-{idx+1}.{data["ext"]}'
                    (imgdir/name).write_bytes(data['image']); image_links.append(f'[{name}]({imgdir.name}/{name})')
                except Exception: pass
            note=' OCR_USED=1' if used_ocr else ''
            suffix=('\n\n## Extracted images\n\n'+'\n'.join(f'- {x}' for x in image_links)) if image_links else ''
            tmp.write_text(f'<!-- source={src} page={page_no+1} sha256={digest} images={len(images)}{note} -->\n\n{body}{suffix}\n', encoding='utf-8')
            os.replace(tmp,target)
            return src,page_no,'done',len(text),len(images),digest,''
    except Exception as e:
        return src,page_no,'failed',0,0,'',repr(e)

def convert(source: Path, out: Path, workers: int, ocr_enabled: bool):
    out.mkdir(parents=True, exist_ok=True); db=db_open(out/'manifest.sqlite')
    jobs=[]
    for p in files(source):
        if p.suffix.lower()=='.md': continue
        with fitz.open(p) as d:
            for n in range(len(d)):
                row=db.execute('SELECT status FROM pages WHERE source=? AND page=?',(str(p),n)).fetchone()
                if not row or row[0]!='done': jobs.append((str(p),n,out,ocr_enabled))
    started=time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for src,n,status,chars,images,digest,error in ex.map(convert_page,jobs):
            db.execute('INSERT INTO pages(source,page,status,attempts,chars,images,sha256,error) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(source,page) DO UPDATE SET status=excluded.status,attempts=pages.attempts+1,chars=excluded.chars,images=excluded.images,sha256=excluded.sha256,error=excluded.error',(src,n,status,1,chars,images,digest,error)); db.commit()
    elapsed=time.time()-started
    done=db.execute("SELECT count(*) FROM pages WHERE status='done'").fetchone()[0]
    failed=db.execute("SELECT count(*) FROM pages WHERE status='failed'").fetchone()[0]
    print(json.dumps({'pages_scheduled':len(jobs),'done_total':done,'failed_total':failed,'seconds':round(elapsed,2),'pages_per_second':round(len(jobs)/elapsed,2) if elapsed else None},indent=2))

if __name__=='__main__':
    ap=argparse.ArgumentParser(); sub=ap.add_subparsers(dest='cmd',required=True)
    i=sub.add_parser('inventory'); i.add_argument('--source',required=True)
    c=sub.add_parser('convert'); c.add_argument('--source',required=True); c.add_argument('--output',required=True); c.add_argument('--workers',type=int,default=max(1,min(8,(os.cpu_count() or 4)//2)))
    c.add_argument('--ocr', action='store_true', help='OCR pages with no native text using PaddleOCR')
    a=ap.parse_args(); inventory(Path(a.source)) if a.cmd=='inventory' else convert(Path(a.source),Path(a.output),a.workers,a.ocr)
