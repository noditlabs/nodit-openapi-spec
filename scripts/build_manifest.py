#!/usr/bin/env python3
"""Write reference/manifest.json with the nodit-docs-migration manifest generator, then check it against reference/.

Usage:
    python3 scripts/build_manifest.py <docs_checkout> <reference_dir> --previous <manifest.json>
                                      [--allow-new-key-path GLOB ...] [--out PATH]

The manifest is not built here. <docs_checkout> (the docs release tag that scripts/sync-reference.sh cloned and
rebuilt) has scripts/build_manifest.py, the generator of the docs' own root manifest.json. This script runs that
generator on the checkout, so the docs repository and this repository get their manifest from one piece of code and
the same release produces the same file in both places. Key layout rules (which directory becomes which nodeApi key,
e.g. TON api-v2 -> nodeApi.tonApiV2) live only in the docs generator.

The generator reads the docs' published api-spec/ tree; reference/ is the English build of the same release with the
same chains/<chain>/<dir>/... layout. The gates below check that every file the manifest names is in reference/.

Gates (any failure -> exit code 1, nothing written):
    M1 key-path parity with --previous: the set of key paths (chain ids, service API keys and array items normalized)
       and the value type at each path must be equal in both directions. A key path that is new on purpose (a new
       nodeApi key the Nodit MCP server was changed to read) passes only when it matches an --allow-new-key-path glob,
       e.g. '/chains/*/nodeApi/ton*'. Paths that disappear always fail.
    M2 every file the manifest points to exists in <reference_dir> with exactly that case, and the manifest lists the
       same chains as <reference_dir>/chains
The generator's own gates (M3-M6: services vs per-chain files, families, unkeyed chain directories) run in step 1.
"""
from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import fnmatch
import importlib.util
import json
import os
import subprocess
import tempfile
from pathlib import Path

# nodeApi keys whose directory is fixed in the generator's code rather than in its NODE_SUBDIRS / NODE_GROUPS tables
BASE_NODE_DIRS = {"apis": "node-api", "evmJsonrpc": "node-api"}


def key_paths(o, prefix="", out=None, norm_keys=()):
    out = {} if out is None else out
    if isinstance(o, dict):
        out[prefix or "/"] = "object"
        for k, v in o.items():
            seg = "*" if prefix in norm_keys else k
            key_paths(v, f"{prefix}/{seg}", out, norm_keys)
    elif isinstance(o, list):
        out[prefix] = "array"
        for v in o:
            key_paths(v, f"{prefix}[]", out, norm_keys)
    else:
        out[prefix] = type(o).__name__
    return out


def manifest_paths(m):
    norm = {"/chains"} | {f"/services/{s}/apis" for s in (m.get("services") or {})}
    return key_paths(m, "", None, norm)


def load_generator(docs: Path):
    gen = docs / "scripts" / "build_manifest.py"
    if not gen.is_file():
        sys.exit(f"build_manifest: {gen} not found. The docs release must include scripts/build_manifest.py "
                 "(nodit-docs-migration v2.0.0-beta.20 or later).")
    spec = importlib.util.spec_from_file_location("docs_build_manifest", gen)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return gen, mod


def node_key_dirs(mod) -> dict:
    """nodeApi key -> directory under chains/<chain>, from the generator's own tables."""
    dirs = dict(BASE_NODE_DIRS)
    for sub, key in getattr(mod, "NODE_SUBDIRS", ()):
        dirs[key] = sub
    for groups in getattr(mod, "NODE_GROUPS", {}).values():
        for sub, key, _exclude in groups:
            dirs[key] = sub
    return dirs


def exists_exact(ref: Path, p: Path) -> bool:
    cur = ref
    for part in p.relative_to(ref).parts:
        if not cur.is_dir() or part not in os.listdir(cur):
            return False
        cur = cur / part
    return cur.is_file()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("docs_checkout")
    ap.add_argument("reference_dir")
    ap.add_argument("--previous", required=True, help="manifest.json whose key layout must be kept")
    ap.add_argument("--allow-new-key-path", action="append", default=[], metavar="GLOB",
                    help="M1: accept new key paths matching this glob (repeatable)")
    ap.add_argument("--out")
    a = ap.parse_args(argv)

    docs, ref = Path(a.docs_checkout).resolve(), Path(a.reference_dir)
    gen, mod = load_generator(docs)

    # 1. run the docs generator on the checkout (its own gates run here)
    with tempfile.TemporaryDirectory() as tmp:
        out_tmp = Path(tmp) / "manifest.json"
        r = subprocess.run([sys.executable, str(gen), "--out", str(out_tmp)], cwd=docs,
                           env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        if r.returncode != 0:
            sys.exit(f"build_manifest: the docs generator failed (exit {r.returncode}); manifest not written")
        text = out_tmp.read_text(encoding="utf-8")
    manifest = json.loads(text)
    errors = []

    # M1 key-path parity
    prev = json.loads(Path(a.previous).read_text(encoding="utf-8"))
    pp, np_ = manifest_paths(prev), manifest_paths(manifest)
    allowed_new = []
    for p in sorted(set(pp) - set(np_)):
        errors.append(f"M1: key path missing vs previous manifest: {p}")
    for p in sorted(set(np_) - set(pp)):
        if any(fnmatch.fnmatchcase(p, g) for g in a.allow_new_key_path):
            allowed_new.append(p)
        else:
            errors.append(f"M1: key path not in previous manifest: {p} (pass --allow-new-key-path if the Nodit MCP "
                          "server reads it)")
    for p in sorted(set(pp) & set(np_)):
        if pp[p] != np_[p]:
            errors.append(f"M1: value type at {p}: previous {pp[p]}, new {np_[p]}")

    # M2 chain set and referenced files
    chain_dirs = {d.lower(): d for d in os.listdir(ref / "chains") if (ref / "chains" / d).is_dir()}
    if set(chain_dirs) != set(manifest["chains"]):
        errors.append(f"M2: chains differ (only reference: {sorted(set(chain_dirs) - set(manifest['chains']))}, "
                      f"only manifest: {sorted(set(manifest['chains']) - set(chain_dirs))})")
    key_dirs = node_key_dirs(mod)
    for cid, e in manifest["chains"].items():
        cdir = chain_dirs.get(cid)
        if cdir is None:
            continue
        for key, val in e["nodeApi"].items():
            if key in ("supported", "websocketApis"):
                continue
            sub = key_dirs.get(key)
            if sub is None:
                errors.append(f"M2: {cid} nodeApi.{key}: no directory rule in the docs generator")
                continue
            for s in (val if key == "apis" else val.get("apis", [])):
                if not exists_exact(ref, ref / "chains" / cdir / sub / f"{s}.yaml"):
                    errors.append(f"M2: missing chains/{cdir}/{sub}/{s}.yaml")
        for s in {x.split("/")[0] for x in e["web3DataApi"].get("apis", [])}:
            if not exists_exact(ref, ref / "chains" / cdir / "web3-data-api" / f"{s}.yaml"):
                errors.append(f"M2: missing chains/{cdir}/web3-data-api/{s}.yaml")

    if errors:
        print("\n".join(errors[:200]), file=sys.stderr)
        print(f"build_manifest: {len(errors)} gate failure(s); manifest not written", file=sys.stderr)
        sys.exit(1)
    Path(a.out or ref / "manifest.json").write_text(text, encoding="utf-8")
    print(json.dumps({"summary": manifest["summary"], "keyPaths": len(np_), "allowedNewKeyPaths": allowed_new}))


if __name__ == "__main__":
    main()
