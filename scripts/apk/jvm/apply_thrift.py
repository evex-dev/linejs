"""Apply JVM-extracted schema to packages/types/thrift.ts.

Pipeline position (see sync_jvm.py):
  extract_all -> extract_rpc -> match_names -> apply_thrift

Rules, mirroring scripts/apk/'s non-destructive scope:
  - Only types reachable from RPC args/result roots are candidates;
    types no thrift field references are pruned.
  - Types whose name could not be resolved against the existing
    thrift.ts (and have no real name from toString / unobfuscated
    descriptor) are discarded. Fields referencing a discarded enum
    fall back to i32, a discarded struct to bare ttype 12.
  - Existing entries are merged additively only: existing field
    definitions are kept verbatim (hand-written code and published
    API names depend on them), candidate fields are added only for
    new fid+name, enum values only added. Enum renames not applied.
  - New resolved types are appended.
"""
import json
import os
import re
from collections import Counter
from pathlib import Path

WORKDIR = os.environ.get("JVM_WORKDIR", ".")
ROOT = Path(__file__).resolve().parents[3]
THRIFT_TS = ROOT / "packages/types/thrift.ts"

TTYPE = {"bool": 2, "byte": 3, "double": 4, "i16": 6, "i32": 8,
         "i64": 10, "string": 11, "binary": 11}


def desc_name(desc):
    """Descriptor -> fallback type name (e.g. Lb55/p; -> b55_p)."""
    return re.sub(r"[^A-Za-z0-9_]", "_", desc[1:-1].replace("/", "_")
                  .replace("$", "_"))


def parse_entries(text):
    """Top-level Thrift entries with spans: name -> (start, end, kind, body)."""
    entries = {}
    pat = re.compile(r"\n\t([A-Za-z0-9_$]+): ([\{\[])")
    pos = 0
    while True:
        m = pat.search(text, pos)
        if not m:
            break
        name, opener = m.group(1), m.group(2)
        closer = "}" if opener == "{" else "]"
        depth = 0
        i = m.end() - 1
        while i < len(text):
            if text[i] == opener:
                depth += 1
            elif text[i] == closer:
                depth -= 1
                if depth == 0:
                    break
            i += 1
        # entry span includes trailing comma
        end = i + 1
        if end < len(text) and text[end] == ",":
            end += 1
        entries[name] = (m.start() + 1, end,
                         "enum" if opener == "{" else "struct",
                         text[m.end() - 1:i + 1])
        pos = end
    return entries


def parse_enum_body(body):
    """Enum entry body -> {value: constant name}."""
    return {int(v): n for v, n in re.findall(r'"(-?\d+)": "([^"]+)"', body)}


def parse_struct_body(body):
    """Struct entry body -> {fid: raw field body text}."""
    fields = {}
    for fm in re.finditer(r"\{([^{}]*)\}", body):
        fb = fm.group(1)
        fid = re.search(r"fid: (\d+)", fb)
        if fid:
            fields[int(fid.group(1))] = fb
    return fields


def field_lines(fid, name, spec):
    """spec: list of (key, value) where value is int or str or True."""
    out = ["\t\t{", f"\t\t\tfid: {fid},", f'\t\t\tname: "{name}",']
    for key, val in spec:
        if val is True:
            out.append(f"\t\t\t{key}: true,")
        elif isinstance(val, int):
            out.append(f"\t\t\t{key}: {val},")
        else:
            out.append(f'\t\t\t{key}: "{val}",')
    out.append("\t\t},")
    return out


def main():
    """Prune, discard unresolved, merge into thrift.ts; see module docstring."""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--show-unresolved", action="store_true",
                    help="print discarded name-unresolved types")
    args = ap.parse_args()

    d = json.load(open(os.path.join(WORKDIR, "schema.json"),
              encoding="utf-8"))
    names = json.load(open(os.path.join(WORKDIR, "names.json"),
              encoding="utf-8"))
    resolved = names.get("resolved", {})
    structs = {r["desc"]: r for r in d["structs"]}
    enums = {e["desc"]: e for e in d["enums"]}

    # reachability from RPC args/result roots
    adj = {}
    for r in d["structs"]:
        s = set()
        for f in r["fields"]:
            s.update(re.findall(r"(?:struct|enum) (L[^;>]+;)",
                                f["read_type"]))
        adj[r["desc"]] = s
    roots = [r["desc"] for r in d["structs"]
             if (r.get("real_name") or "").endswith(("_args", "_result"))]
    seen = set()
    stack = list(roots)
    while stack:
        x = stack.pop()
        if x in seen:
            continue
        seen.add(x)
        stack.extend(adj.get(x, ()))
    pruned = [x for x in list(structs) + list(enums) if x not in seen]

    # name assignment
    real_counts = Counter(r["real_name"] for r in d["structs"]
                          if r.get("real_name"))

    def resolved_name(desc):
        """Resolved thrift.ts name for a descriptor, or None if unresolved."""
        r = structs.get(desc)
        if r:
            if r.get("real_name") and real_counts[r["real_name"]] == 1:
                return r["real_name"]
            if desc in resolved:
                return resolved[desc]["name"]
            return r.get("real_name")  # duplicate: handled by caller
        e = enums.get(desc)
        if e:
            if desc in resolved:
                return resolved[desc]["name"]
            simple = desc[1:-1].rsplit("/", 1)[-1]
            pkg = desc[1:-1].rsplit("/", 1)[0]
            if len(pkg) > 12:
                return simple
        return None

    name_of = {}
    discarded = []
    for desc in sorted(seen):
        name = resolved_name(desc)
        if name is None:
            discarded.append(desc)
        else:
            name_of[desc] = name
    # duplicate names among candidates (same type in several packages,
    # e.g. createSession_args x6): one thrift.ts entry represents all;
    # the rest alias to it instead of being discarded
    by_name = {}
    aliased = []
    for desc, name in sorted(name_of.items()):
        if name in by_name:
            aliased.append(desc)
        else:
            by_name[name] = desc

    def ref_value(t):
        """Type string -> (key, value, binary) for struct/list/map slots."""
        t = t.strip()
        if t in TTYPE:
            return TTYPE[t], t == "binary"
        # nested container: thrift.ts can only record the element ttype
        for kw, tt in (("list<", 15), ("set<", 14), ("map<", 13)):
            if t.startswith(kw):
                return tt, False
        m = re.fullmatch(r"(?:struct|enum) (L[^;>]+;)", t)
        if m:
            desc = m.group(1)
            if desc in name_of:
                return name_of[desc], False
            # discarded: enum -> i32, struct -> bare ttype 12
            return (8 if desc in enums else 12), False
        raise ValueError(t)

    def field_spec(f):
        """Extracted field -> thrift.ts field spec [(key, value), ...]."""
        t = f["read_type"].strip()
        for kw in ("list", "set"):
            if t.startswith(kw + "<") and t.endswith(">"):
                val, binary = ref_value(t[len(kw) + 1:-1])
                # TField ttype is authoritative for set (14) vs list (15);
                # the read trace cannot distinguish them
                kw = {14: "set", 15: "list"}.get(f["ttype"], kw)
                spec = [(kw, val)]
                if binary:
                    spec.append(("binary", True))
                return spec
        if t.startswith("map<") and t.endswith(">"):
            inner = t[4:-1]
            depth = 0
            for i, ch in enumerate(inner):
                if ch == "<":
                    depth += 1
                elif ch == ">":
                    depth -= 1
                elif ch == "," and depth == 0:
                    kval, _ = ref_value(inner[:i])
                    vval, _ = ref_value(inner[i + 1:])
                    return [("map", vval), ("key", kval)]
            raise ValueError(t)
        if t in TTYPE:
            spec = [("type", TTYPE[t])]
            if t == "binary":
                spec.append(("binary", True))
            return spec
        val, _ = ref_value(t)
        if isinstance(val, str):
            return [("struct", val)]
        return [("type", val)]

    text = THRIFT_TS.read_text(encoding="utf-8")
    entries = parse_entries(text)
    stats = Counter()
    replacements = []  # (start, end, new_text)
    additions = []

    # gen_typedef.ts hardcodes these aliases in line_types.ts header;
    # adding a type with the same name would conflict on export
    alias_names = {"Operation", "ContactRelation"}
    for name, desc in sorted(by_name.items()):
        if name in alias_names and name not in entries:
            stats["types-skipped-alias-conflict"] += 1
            continue
        if desc in enums:
            consts = {c["fields"]["value"]: c["name"]
                      for c in enums[desc]["constants"]}
            if name in entries:
                start, end, kind, body = entries[name]
                if kind != "enum":
                    stats["kind-mismatch"] += 1
                    continue
                existing = parse_enum_body(body)
                merged = dict(existing)
                added = 0
                for v, n in consts.items():
                    if v not in merged:
                        merged[v] = n
                        added += 1
                if added:
                    lines = [f"\t{name}: {{"]
                    for v in sorted(merged):
                        lines.append(f'\t\t"{v}": "{merged[v]}",')
                    lines.append("\t},")
                    replacements.append((start, end, "\n".join(lines)))
                    stats["enum-values-added"] += added
                    stats["enums-updated"] += 1
            else:
                lines = [f"\t{name}: {{"]
                for v in sorted(consts):
                    lines.append(f'\t\t"{v}": "{consts[v]}",')
                lines.append("\t},")
                additions.append("\n".join(lines))
                stats["enums-added"] += 1
        else:
            r = structs[desc]
            cand = {}
            for f in r["fields"]:
                # field referencing a discarded struct type is dropped
                # (bare ttype 12 cannot be represented in thrift.ts);
                # an existing field with the same fid is kept by the merge
                refs = re.findall(r"struct (L[^;>]+;)", f["read_type"])
                if any(x not in name_of for x in refs):
                    stats["fields-dropped-discarded-ref"] += 1
                    continue
                # nested containers cannot be represented in thrift.ts
                # (gen_typedef leaves $E/$K/$V unsubstituted)
                if re.search(r"(?:list|set|map)<(?:list|set|map)<|"
                             r", (?:list|set|map)<", f["read_type"]):
                    stats["fields-dropped-nested-container"] += 1
                    continue
                cand[f["fid"]] = field_lines(f["fid"], f["name"],
                                             field_spec(f))
            if name in entries:
                start, end, kind, body = entries[name]
                if kind != "struct":
                    stats["kind-mismatch"] += 1
                    continue
                existing = parse_struct_body(body)
                # parse_struct_body is keyed by fid: rewriting an entry
                # with a duplicate fid would silently drop a field
                if len(existing) != len(re.findall(r"\bfid:", body)):
                    stats["structs-skipped-duplicate-fid"] += 1
                    continue
                existing_names = set()
                for fb in existing.values():
                    nm = re.search(r'name: "([^"]+)"', fb)
                    if nm:
                        existing_names.add(nm.group(1))
                # Additive only, like scripts/apk/: existing field
                # definitions are kept verbatim (hand-written code and
                # published API names depend on them); candidate fields
                # are added only for new fid+name.
                lines = [f"\t{name}: ["]
                changed = False
                cand_by_fid = {f["fid"]: f for f in r["fields"]
                               if f["fid"] in cand}
                for fid in sorted(set(existing) | set(cand)):
                    if fid in existing:
                        lines.append("\t\t{" + existing[fid] + "\t\t},")
                    elif cand_by_fid[fid]["name"] in existing_names:
                        stats["fields-skipped-duplicate-name"] += 1
                    else:
                        lines.append("\n".join(cand[fid]))
                        stats["fields-added"] += 1
                        changed = True
                lines.append("\t],")
                if changed:
                    replacements.append((start, end, "\n".join(lines)))
                    stats["structs-updated"] += 1
            else:
                lines = [f"\t{name}: ["]
                for fid in sorted(cand):
                    lines.append("\n".join(cand[fid]))
                lines.append("\t],")
                additions.append("\n".join(lines))
                stats["structs-added"] += 1

    stats["pruned-unreferenced"] = len(pruned)
    stats["discarded-unresolved"] = len(discarded)
    stats["aliased-duplicates"] = len(aliased)
    report = {"stats": dict(stats), "discarded": discarded,
              "pruned": pruned}
    with open(os.path.join(WORKDIR, "apply_report.json"), "w",
              encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1)
    print(json.dumps(dict(stats), indent=1))
    if args.show_unresolved:
        print(f"unresolved discarded ({len(discarded)}):")
        for desc in discarded:
            if desc in structs:
                r = structs[desc]
                print(f"  {desc} {r.get('real_name') or '(unnamed)'}"
                      f" fields={[f['name'] for f in r['fields']]}")
            else:
                consts = [c["name"] for c in enums[desc]["constants"]]
                print(f"  {desc} enum constants={consts}")

    if args.dry_run:
        print("(dry-run: thrift.ts untouched)")
        return

    for start, end, new_text in sorted(replacements, reverse=True):
        text = text[:start] + new_text + text[end:]
    if additions:
        marker = "\n};\nexport function parseEnum"
        idx = text.rindex(marker)
        text = (text[:idx] + "\n" + "\n".join(additions) + text[idx:])
    THRIFT_TS.write_text(text, encoding="utf-8")
    print(f"wrote {THRIFT_TS} ({len(text)} bytes)")


if __name__ == "__main__":
    main()
