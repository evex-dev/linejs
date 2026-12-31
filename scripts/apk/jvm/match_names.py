"""Resolve unnamed/obfuscated types by matching against linejs thrift.ts.

Matching: enum constant sets, struct (fid,name) field sets, then
propagation through field references and args/result pairs. Service
names from linejs service/*/mod.ts (class name + LINEStruct.<rpc>_args
usage), mapped to our package groups by RPC overlap.
Reads linejs source as text only; does not execute it.
"""
import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

LINEJS = Path(__file__).resolve().parents[3]
WORKDIR = os.environ.get("JVM_WORKDIR", ".")


def parse_thrift_ts():
    """Parse linejs thrift.ts as text into (enums, structs) dicts."""
    text = (LINEJS / "packages/types/thrift.ts").read_text(encoding="utf-8")
    enums = {}
    structs = {}
    # top-level entries: \tName: { ... }, or \tName: [ ... ],
    pos = 0
    pat = re.compile(r"\n\t([A-Za-z0-9_$]+): ([\{\[])")
    while True:
        m = pat.search(text, pos)
        if not m:
            break
        name, opener = m.group(1), m.group(2)
        closer = "}" if opener == "{" else "]"
        depth = 0
        i = m.end() - 1
        start = i
        while i < len(text):
            if text[i] == opener:
                depth += 1
            elif text[i] == closer:
                depth -= 1
                if depth == 0:
                    break
            i += 1
        body = text[start:i + 1]
        pos = i + 1
        if opener == "{":
            consts = {cname: int(val) for val, cname in
                      re.findall(r'"(-?\d+)": "([^"]+)"', body)}
            if consts:
                enums[name] = consts
        else:
            fields = []
            for fm in re.finditer(r"\{([^{}]*)\}", body):
                fb = fm.group(1)
                fid = re.search(r"fid: (\d+)", fb)
                fname = re.search(r'name: "([^"]+)"', fb)
                if not fid or not fname:
                    continue
                f = {"fid": int(fid.group(1)), "name": fname.group(1)}
                for key in ("struct", "list", "map", "key", "type"):
                    km = re.search(rf'{key}: (?:"([^"]+)"|(\d+))', fb)
                    if km:
                        f[key] = km.group(1) if km.group(1) else int(km.group(2))
                if "binary: true" in fb:
                    f["binary"] = True
                fields.append(f)
            structs[name] = fields
    return enums, structs


def parse_services():
    """Service class name/requestPath/RPC list from base/service/*/mod.ts."""
    services = {}
    for mod in sorted((LINEJS / "packages/linejs/base/service").glob("*/mod.ts")):
        text = mod.read_text(encoding="utf-8")
        cls = re.search(r"export class (\w+Service)\b", text)
        path = re.search(r'requestPath = "([^"]+)"', text)
        rpcs = sorted(set(re.findall(r"LINEStruct\.(\w+)_args\b", text)))
        if cls:
            services[cls.group(1)] = {
                "dir": mod.parent.name,
                "request_path": path.group(1) if path else None,
                "rpcs": rpcs,
            }
    return services


PLACEHOLDER = re.compile(r"^[A-Za-z]{1,4}\d*(_[A-Za-z0-9]+)?$|EnumC\d+|_C\d+[a-z]\d*$")


def is_placeholder(name):
    # linejs names derived from old obfuscated packages, e.g. Pb1_EnumC13015h6, AR0_g
    """True for linejs names derived from old obfuscated builds."""
    return bool(re.search(r"EnumC\d+", name)) or bool(
        re.fullmatch(r"[A-Z][a-z]?\d+_[A-Za-z0-9]+", name))


def main():
    """Resolve names against thrift.ts; write names.json."""
    lj_enums, lj_structs = parse_thrift_ts()
    lj_services = parse_services()
    print(f"linejs: {len(lj_structs)} structs, {len(lj_enums)} enums, "
          f"{len(lj_services)} services")
    for svc, info in lj_services.items():
        print(f"  {svc} path={info['request_path']} rpcs={len(info['rpcs'])}")

    d = json.load(open(os.path.join(WORKDIR, "schema.json"),
              encoding="utf-8"))
    rpc = json.load(open(os.path.join(WORKDIR, "rpc.json"),
              encoding="utf-8"))

    resolved = {}  # desc -> {name, source, detail}

    # --- enum matching by constant set ---
    lj_enum_by_set = defaultdict(list)
    for name, consts in lj_enums.items():
        lj_enum_by_set[frozenset(consts.items())].append(name)
    enum_stats = Counter()
    for e in d["enums"]:
        consts = {c["name"]: c["fields"]["value"] for c in e["constants"]}
        cands = lj_enum_by_set.get(frozenset(consts.items()), [])
        if len(cands) == 1:
            resolved[e["desc"]] = {"name": cands[0], "source": "enum-exact"}
            enum_stats["exact"] += 1
        elif len(cands) > 1:
            enum_stats["exact-ambiguous"] += 1
        else:
            # best Jaccard
            best, best_j = None, 0
            cs = set(consts.items())
            for name, lc in lj_enums.items():
                ls = set(lc.items())
                j = len(cs & ls) / len(cs | ls) if cs | ls else 0
                if j > best_j:
                    best, best_j = name, j
            if best_j >= 0.8:
                resolved[e["desc"]] = {"name": best, "source": "enum-jaccard",
                                       "jaccard": round(best_j, 3)}
                enum_stats["jaccard"] += 1
            else:
                enum_stats["unmatched"] += 1
    print("enum match", dict(enum_stats))

    # --- struct matching by (fid,name) set ---
    lj_struct_by_set = defaultdict(list)
    for name, fields in lj_structs.items():
        lj_struct_by_set[frozenset((f["fid"], f["name"]) for f in fields)].append(name)
    struct_stats = Counter()
    for r in d["structs"]:
        fset = frozenset((f["fid"], f["name"]) for f in r["fields"])
        cands = lj_struct_by_set.get(fset, [])
        # prefer candidate equal to our real_name
        if r.get("real_name") in cands:
            cands = [r["real_name"]]
        if len(cands) == 1:
            resolved[r["desc"]] = {"name": cands[0], "source": "struct-exact"}
            struct_stats["exact"] += 1
        elif len(cands) > 1:
            struct_stats["exact-ambiguous"] += 1
        else:
            best, best_j = None, 0
            for name, fields in lj_structs.items():
                ls = {(f["fid"], f["name"]) for f in fields}
                if not ls and not fset:
                    continue
                j = len(fset & ls) / len(fset | ls) if fset | ls else 0
                if j > best_j:
                    best, best_j = name, j
            if best_j >= 0.8:
                resolved[r["desc"]] = {"name": best, "source": "struct-jaccard",
                                       "jaccard": round(best_j, 3)}
                struct_stats["jaccard"] += 1
            else:
                struct_stats["unmatched"] += 1
    print("struct match", dict(struct_stats))

    # --- propagation through field references ---
    # For matched struct pair, linejs field struct/list/map reference name
    # is a candidate name for our referenced desc at same fid.
    votes = defaultdict(Counter)
    bydesc = {r["desc"]: r for r in d["structs"]}
    for r in d["structs"]:
        m = resolved.get(r["desc"])
        if not m or m["name"] not in lj_structs:
            continue
        lj_fields = {f["fid"]: f for f in lj_structs[m["name"]]}
        for f in r["fields"]:
            lf = lj_fields.get(f["fid"])
            if not lf or lf["name"] != f["name"]:
                continue
            refs = re.findall(r"(?:struct|enum) (L[^;>]+;)", f["read_type"])
            lj_refs = [lf[k] for k in ("struct", "list", "map", "key")
                       if isinstance(lf.get(k), str)]
            if len(refs) == 1 and len(lj_refs) == 1:
                votes[refs[0]][lj_refs[0]] += 1
    prop = 0
    for desc, counter in votes.items():
        name, n = counter.most_common(1)[0]
        if desc not in resolved:
            resolved[desc] = {"name": name, "source": "propagation",
                              "votes": n}
            prop += 1
    print("propagation added", prop)

    # --- rpc-anchored matching: args/result struct name is known from RPC ---
    # linejs names them <rpc>_args or <Service>_<rpc>_args. Anchor on that,
    # verify field-set compatibility, then propagate field references.
    anchored = 0
    for group, methods in rpc["services"].items():
        for m in methods:
            for desc_key, suffix in (("args_desc", "_args"),
                                     ("result_desc", "_result")):
                desc = m.get(desc_key)
                if not desc or desc in resolved:
                    continue
                cands = [n for n in lj_structs
                         if n == m["name"] + suffix
                         or n.endswith("_" + m["name"] + suffix)]
                r = bydesc[desc]
                fset = {(f["fid"], f["name"]) for f in r["fields"]}
                good = []
                for n in cands:
                    ls = {(f["fid"], f["name"]) for f in lj_structs[n]}
                    j = len(fset & ls) / len(fset | ls) if fset | ls else 1
                    if j >= 0.5:
                        good.append((j, n))
                if good:
                    good.sort(reverse=True)
                    resolved[desc] = {"name": good[0][1],
                                      "source": "rpc-anchor",
                                      "jaccard": round(good[0][0], 3)}
                    anchored += 1
    print("rpc-anchored added", anchored)

    # second propagation round with anchored structs; votes also
    # disambiguate exact-ambiguous enums/structs
    votes2 = defaultdict(Counter)
    for r in d["structs"]:
        m = resolved.get(r["desc"])
        if not m or m["name"] not in lj_structs:
            continue
        lj_fields = {f["fid"]: f for f in lj_structs[m["name"]]}
        for f in r["fields"]:
            lf = lj_fields.get(f["fid"])
            if not lf or lf["name"] != f["name"]:
                continue
            refs = re.findall(r"(?:struct|enum) (L[^;>]+;)", f["read_type"])
            lj_refs = [lf[k] for k in ("struct", "list", "map", "key")
                       if isinstance(lf.get(k), str)]
            if len(refs) == 1 and len(lj_refs) == 1:
                votes2[refs[0]][lj_refs[0]] += 1
    prop2 = 0
    for desc, counter in votes2.items():
        name, n = counter.most_common(1)[0]
        if desc not in resolved:
            resolved[desc] = {"name": name, "source": "propagation2",
                              "votes": n}
            prop2 += 1
    print("propagation2 added", prop2)

    # --- service naming by RPC overlap ---
    # our package group -> rpc names; linejs service -> rpc names
    group_rpcs = {g: {m["name"] for m in methods}
                  for g, methods in rpc["services"].items()
                  if not g.startswith("Square")}
    service_names = {}
    for group, names in group_rpcs.items():
        best, best_n = None, 0
        for svc, info in lj_services.items():
            n = len(names & set(info["rpcs"]))
            if n > best_n:
                best, best_n = svc, n
        if best and best_n >= 2:
            service_names[group] = {"name": best, "overlap": best_n,
                                    "group_methods": len(names),
                                    "request_path": lj_services[best]["request_path"]}
    print("service names", json.dumps(service_names, indent=1))

    # unnamed inventory
    unnamed_structs = [r for r in d["structs"] if not r.get("real_name")]
    unnamed_resolved = [r for r in unnamed_structs if r["desc"] in resolved]
    print(f"unnamed structs {len(unnamed_structs)}, resolved "
          f"{len(unnamed_resolved)}: "
          f"{[(r['desc'], resolved[r['desc']]['name']) for r in unnamed_resolved]}")
    enum_named = sum(1 for e in d["enums"]
                     if e["desc"] in resolved
                     and not is_placeholder(resolved[e["desc"]]["name"]))
    enum_placeholder = sum(1 for e in d["enums"]
                           if e["desc"] in resolved
                           and is_placeholder(resolved[e["desc"]]["name"]))
    print(f"enums resolved real-name {enum_named}, placeholder {enum_placeholder}, "
          f"unresolved {len(d['enums']) - enum_named - enum_placeholder}")

    with open(os.path.join(WORKDIR, "names.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"resolved": resolved, "service_names": service_names},
                  fh, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
