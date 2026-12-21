"""Operator-only page extraction, assembly, and publication. Only the explicit translate action invokes a model."""
import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pymupdf
from scan_worker import Gateway, VISION_MODELS, load_env, setting, vision_model


def selection(spec, count):
    pages = set()
    for part in spec.split(","):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part.strip())
        if not m:
            raise ValueError("Use page numbers such as 1,3-5")
        start, end = int(m[1]), int(m[2] or m[1])
        if not 1 <= start <= end <= count:
            raise ValueError("Page outside document")
        pages.update(range(start, end + 1))
    return sorted(pages)


def checked(path, count):
    doc = pymupdf.open(path)
    if not doc.is_pdf or doc.needs_pass or doc.is_repaired or len(doc) != count:
        doc.close()
        raise ValueError(f"Expected {count} readable pages in {path}")
    return doc


def assemble(original, patch, pages, count, dest):
    with checked(original, count) as base, checked(patch, len(pages)) as changes:
        for i, page in enumerate(pages):
            if not changes[i].get_contents():
                raise ValueError(f"Empty replacement at page {page}")
            base.delete_page(page - 1)
            base.insert_pdf(changes, from_page=i, to_page=i, start_at=page - 1)
        base.save(dest, garbage=3, deflate=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("order")
    parser.add_argument("action", choices=["info", "prepare", "start", "translate", "assemble", "publish", "close", "reset"])
    parser.add_argument("--pages", help="override requested pages, e.g. 1,3-5")
    parser.add_argument("--reason")
    parser.add_argument("--dir", type=Path, default=Path.cwd())
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.order):
        parser.error("Invalid order")
    os.umask(0o077)
    load_env()
    gateway = Gateway(setting("GATEWAY_URL"), setting("SCAN_WORKER_TOKEN"))
    url = f"/worker/scan/{args.order}/optimization/"
    info = gateway.http.get(url + "info").raise_for_status().json()
    print(json.dumps(info, ensure_ascii=False))
    if args.action == "info":
        return
    if args.action in ("close", "start", "reset"):
        if args.action == "close" and not args.reason:
            parser.error("--reason required")
        print(gateway.http.post(url + args.action, json={"reason": args.reason}).raise_for_status().json())
        return

    root = args.dir / args.order
    manifest = root / "request.json"
    kinds = ["dual", "mono"] if info["output"] == "both" else [info["output"]]
    count = info["count"]
    if args.action == "prepare":
        pages = selection(args.pages or info["pages"], count)
        root.mkdir(mode=0o700, parents=True, exist_ok=False)
        for kind in ["source", *kinds]:
            path = root / f"{kind}.pdf"
            with gateway.http.stream("GET", url + kind) as res, path.open("xb") as f:
                res.raise_for_status()
                for chunk in res.iter_bytes():
                    f.write(chunk)
            with checked(path, count) as doc:
                if kind == "source":
                    doc.select([n - 1 for n in pages])
                    doc.save(root / "selected.pdf", garbage=4)
        manifest.write_text(json.dumps(dict(order=args.order, requested=info["requested"], pages=pages)))
        print(root / "selected.pdf", pages)
        return

    data = json.loads(manifest.read_text())
    if data["order"] != args.order or data["requested"] != info["requested"]:
        parser.error("Different application, prepare in a fresh directory")
    if args.action == "translate":
        if info["state"] != "processing" or info["engine"] not in VISION_MODELS:
            parser.error("Start a supported scan order first. Other engines require operator-supplied patches.")
        source = root / "selected.pdf"
        with checked(source, len(data["pages"])):
            pass
        subprocess.run([
            sys.executable, str(Path(__file__).with_name("scan_worker.py")), "process",
            str(source), str(root), "--output", info["output"], "--lang-in", info["lang_in"],
            "--lang-out", info["lang_out"], "--full-qa",
        ], env=dict(os.environ, VISION_MODEL=vision_model(info["engine"])), check=True)
        return
    paths = {kind: root / f"optimized-{kind}.pdf" for kind in kinds}
    if args.action == "assemble":
        for kind, dest in paths.items():
            assemble(root / f"{kind}.pdf", root / f"selected-{kind}.pdf", data["pages"], count, dest)
            print(dest)
        return
    for path in paths.values():
        with checked(path, count) as doc:
            for page in doc:
                page.get_pixmap(matrix=pymupdf.Matrix(.1, .1))
    gateway.upload(args.order, paths, action="optimization/publish")
    print("Published", args.order)


if __name__ == "__main__":
    main()
