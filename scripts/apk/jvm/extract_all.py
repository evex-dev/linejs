"""Extract all Thrift struct schemas by partial execution; measure success.

Output: schema-26.18.2.json + summary on stdout.
Per struct: clinit (TFields), toString (real name), standard scheme
read per fid + one sentinel write, read/write type agreement per field.
Also extracts Thrift enum constants.
"""
import json
import os
import re
import time
from collections import Counter

from extract_one import APK, TTYPE, find_candidates, parse_type, populate
WORKDIR = os.environ.get("JVM_WORKDIR", ".")

from vm import VM, Obj, build_protocol_labels


def tfields_of(vm, target):
    """TField triples from a struct class statics after <clinit>."""
    fields = []
    for (cls, name, ftype), v in vm.statics.items():
        if cls != target or not isinstance(v, Obj):
            continue
        by_type = {}
        for (c, n, t), val in v.fields.items():
            by_type.setdefault(t, []).append(val)
        if "Ljava/lang/String;" in by_type and "B" in by_type and "S" in by_type:
            fields.append((by_type["S"][0], by_type["Ljava/lang/String;"][0],
                           by_type["B"][0]))
    fields.sort()
    return fields


def make_mock(protocol, field_queue=None):
    """Mock TProtocol object with a scripted readFieldBegin queue."""
    mock = Obj(protocol)
    mock.mock = True
    mock.host = {"field_queue": list(field_queue or [])}
    return mock


def union_field_key(vm, tunion_class, name):
    """Exact Obj field key for a TUnion base field."""
    for (decl, ftype, fname, _acc) in vm.instance_fields(tunion_class):
        if fname == name:
            return (decl, fname, ftype)
    return (tunion_class, name, "Ljava/lang/Object;")


def fields_enum_constants(vm, target):
    """fid -> (constant Obj, enum desc) from the _Fields inner enum."""
    out = {}
    for inn in [n for n in vm.classes if n.startswith(target[:-1] + "$")]:
        icd = vm.classes[inn]
        if not (icd["access"] & 0x4000):
            continue
        try:
            vm.ensure_init(inn)
        except Exception:
            continue
        for (cls, name, ftype), v in vm.statics.items():
            if cls == inn and ftype == inn and isinstance(v, Obj):
                for (c, n, t), val in v.fields.items():
                    if n == "_thriftId":
                        out[val] = (v, inn)
    return out


def extract_struct(vm, protocol, target, fields, tunion_class=None):
    """Extract one struct/union: clinit, toString, scheme read/write per field."""
    result = {"desc": target, "fields": [], "stage": "ok"}
    cd = vm.classes[target]
    result["super"] = cd["super"]
    result["interfaces"] = cd["interfaces"]
    # toString real name
    data = vm.class_data(target)
    if any(m[1] == "toString" and m[2] == [] for m in
           data["virtual_methods"] + data["direct_methods"]):
        try:
            inst = populate(vm, vm.new_instance(target))
            s = vm.call(target, "toString", [], "Ljava/lang/String;", [inst])
            if isinstance(s, str) and "(" in s:
                result["real_name"] = s.split("(", 1)[0]
                result["to_string"] = s[:200]
        except Exception as e:
            result["to_string_error"] = f"{type(e).__name__}: {e}"
    # scheme classes (unions: scheme lives in TUnion base class inners)
    is_union = tunion_class is not None and cd["super"] == tunion_class
    result["union"] = is_union
    scheme_owner = tunion_class if is_union else target
    inners = [n for n in vm.classes if n.startswith(scheme_owner[:-1] + "$")]
    scheme_classes = []
    for inn in inners:
        idata = vm.class_data(inn)
        hits = [m for m in idata["virtual_methods"] + idata["direct_methods"]
                if len(m[2]) == 2 and m[2][0] == protocol and m[3] == "V"]
        if hits:
            scheme_classes.append((inn, hits))
    standard = None
    for inn, hits in scheme_classes:
        read_candidates = hits
        for read_m in read_candidates:
            vm.trace.clear()
            mock = make_mock(protocol,
                             [(fields[0][1], fields[0][2], fields[0][0])] if fields else [])
            try:
                vm.execute(vm.classes[inn]["dex"], inn, read_m,
                           [vm.new_obj(inn), mock, vm.new_instance(target)])
            except Exception:
                pass
            if any(e[0] == "readFieldBegin" for e in vm.trace):
                write_m = [m for m in hits if m is not read_m]
                standard = (inn, read_m, write_m[0] if write_m else None)
                break
        if standard:
            break
    if not standard:
        result["stage"] = "no-standard-scheme"
        result["scheme_classes"] = [n for n, _ in scheme_classes]
        for fid, name, ttype in fields:
            result["fields"].append({"fid": fid, "name": name, "ttype": ttype,
                                     "status": "no-scheme"})
        return result
    inn, read_m, write_m = standard
    result["scheme"] = inn
    if is_union and not result.get("real_name") and fields:
        try:
            consts = fields_enum_constants(vm, target)
            inst = vm.new_instance(target)
            const = consts.get(fields[0][0])
            if const is not None:
                inst.fields[union_field_key(vm, tunion_class, "setField_")] = const[0]
            inst.fields[union_field_key(vm, tunion_class, "value_")] = \
                vm.sentinel()
            s = vm.call(target, "toString", [], "Ljava/lang/String;", [inst])
            if isinstance(s, str):
                result["to_string"] = s[:200]
                m = re.match(r"<?([A-Za-z0-9_$]+)[\s:(]", s)
                if m:
                    result["real_name"] = m.group(1)
        except Exception as e:
            result["to_string_error"] = f"{type(e).__name__}: {e}"
    if not hasattr(vm, "scheme_direction"):
        vm.scheme_direction = {}
    vm.scheme_direction[(inn, read_m[1])] = "read"
    if write_m is not None:
        vm.scheme_direction[(inn, write_m[1])] = "write"
    # read per fid
    read_types = {}
    read_errors = {}
    for fid, name, ttype in fields:
        vm.trace.clear()
        mock = make_mock(protocol, [(name, ttype, fid)])
        try:
            vm.execute(vm.classes[inn]["dex"], inn, read_m,
                       [vm.new_obj(inn), mock, vm.new_instance(target)])
        except Exception as e:
            read_errors[fid] = f"{type(e).__name__}: {e}"
        events = list(vm.trace)
        starts = [i for i, e in enumerate(events) if e[0] == "readFieldBegin"]
        if starts:
            typ, _ = parse_type(events, starts[0] + 1)
            if typ != "?":
                read_types[fid] = typ
    # write: regular structs once with all fields sentinel; unions per field
    write_types = {}
    write_error = None
    if write_m is not None and is_union:
        fields_enum = fields_enum_constants(vm, target)
        for fid, name, ttype in fields:
            vm.trace.clear()
            mock = make_mock(protocol)
            inst = vm.new_instance(target)
            const = fields_enum.get(fid)
            if const is not None:
                inst.fields[union_field_key(vm, tunion_class, "setField_")] = const[0]
            inst.fields[union_field_key(vm, tunion_class, "value_")] = \
                vm.sentinel()
            try:
                vm.execute(vm.classes[inn]["dex"], inn, write_m,
                           [vm.new_obj(inn), mock, inst])
            except Exception as e:
                write_error = f"{type(e).__name__}: {e}"
            events = list(vm.trace)
            starts = [i for i, e in enumerate(events)
                      if e[0] == "writeFieldBegin"]
            if starts:
                typ, _ = parse_type(events, starts[0] + 1)
                if typ != "?":
                    write_types[fid] = typ
    elif write_m is not None:
        vm.trace.clear()
        mock = make_mock(protocol)
        try:
            inst = populate(vm, vm.new_instance(target))
            vm.execute(vm.classes[inn]["dex"], inn, write_m,
                       [vm.new_obj(inn), mock, inst])
        except Exception as e:
            write_error = f"{type(e).__name__}: {e}"
        events = list(vm.trace)
        i = 0
        while i < len(events):
            if events[i][0] == "writeFieldBegin":
                vals = {}
                for (c, n, t), val in events[i][4][0].fields.items():
                    vals[t] = val
                typ, i = parse_type(events, i + 1)
                write_types[vals.get("S")] = typ
            else:
                i += 1
    if write_error:
        result["write_error"] = write_error
    for fid, name, ttype in fields:
        r = read_types.get(fid)
        w = write_types.get(fid)
        if r is None or r == "?":
            status = "read-error" if fid in read_errors else "read-unknown-type"
        elif w is None:
            status = "read-only"
        elif r == w or re.sub(r"enum [^,>]+", "i32", r) == w:
            status = "ok"
        else:
            status = "diff"
        entry = {"fid": fid, "name": name, "ttype": ttype,
                 "read_type": r, "write_type": w, "status": status}
        if fid in read_errors:
            entry["error"] = read_errors[fid]
        result["fields"].append(entry)
    # union toString prints the (possibly obfuscated) class simple name;
    # that is not a recovered real name
    rn = result.get("real_name")
    if rn:
        simple = target[1:-1].rsplit("/", 1)[-1].rsplit("$", 1)[-1]
        pkg = target[1:-1].rsplit("/", 1)[0].rsplit("/", 1)[-1] \
            if "/" in target[1:-1] else ""
        if rn == simple and len(pkg) <= 4:
            result["real_name_obfuscated"] = rn
            del result["real_name"]
    if any(f["status"] != "ok" for f in result["fields"]):
        result["stage"] = "partial"
    return result


def extract_enums(vm):
    """Extract all Thrift enums by executing their <clinit>."""
    enums = []
    for cd in vm.classes.values():
        if not (cd["access"] & 0x4000):
            continue
        if not any(i.startswith("Lorg/apache/thrift/") for i in cd["interfaces"]):
            continue
        data = vm.class_data(cd["name"])
        if not any(m[1] == "<init>" and m[2] == ["Ljava/lang/String;", "I", "I"]
                   for m in data["direct_methods"]):
            continue  # _Fields enums have (String,int,short,String)
        desc = cd["name"]
        entry = {"desc": desc, "constants": []}
        try:
            vm.ensure_init(desc)
            for (cls, name, ftype), v in sorted(vm.statics.items()):
                if cls == desc and ftype == desc and isinstance(v, Obj):
                    vals = {n: val for (c, n, t), val in v.fields.items()
                            if isinstance(val, (int, str))}
                    entry["constants"].append({"name": name, "fields": vals})
            entry["status"] = "ok" if entry["constants"] else "no-constants"
        except Exception as e:
            entry["status"] = "error"
            entry["error"] = f"{type(e).__name__}: {e}"
        enums.append(entry)
    return enums


def main():
    """Extract every struct/union/enum from JVM_APK into schema.json."""
    t0 = time.time()
    vm = VM(APK)
    structs, protocol = find_candidates(vm)
    vm.struct_candidates = set(structs)
    vm.protocol_class = protocol
    build_protocol_labels(vm, protocol)
    print(f"structs={len(structs)} protocol={protocol} "
          f"index={time.time()-t0:.1f}s", flush=True)

    # expand candidates: empty structs have no TField in clinit, so the
    # TField-based detection missed them. Add all TBase implementers and
    # TUnion subclasses (interfaces/superclass taken from candidate stats).
    from collections import Counter as _Counter
    iface_counter = _Counter(i for n in structs
                             for i in vm.classes[n]["interfaces"])
    tbase_iface = iface_counter.most_common(1)[0][0]
    super_counter = _Counter(vm.classes[n]["super"] for n in structs
                             if vm.classes[n]["super"] not in
                             ("Ljava/lang/Object;", protocol))
    tunion_class = super_counter.most_common(1)[0][0]
    expanded = {cd["name"] for cd in vm.classes.values()
                if (tbase_iface in cd["interfaces"] or cd["super"] == tunion_class)
                and not cd["name"].startswith("Lorg/apache/thrift/")}
    print(f"TBase={tbase_iface} TUnion={tunion_class} "
          f"candidates {len(structs)} -> expanded {len(expanded)}", flush=True)
    structs = {n: vm.classes[n] for n in expanded}
    vm.struct_candidates = set(structs)
    # standard scheme base class for mock getScheme()
    scheme_bases = _Counter()
    tuple_bases = set()
    for n in list(structs)[:400]:
        for inn in [x for x in vm.classes if x.startswith(n[:-1] + "$")]:
            idata = vm.class_data(inn)
            hits = [m for m in idata["virtual_methods"] + idata["direct_methods"]
                    if len(m[2]) == 2 and m[2][0] == protocol and m[3] == "V"]
            if not hits:
                continue
            base = vm.classes[inn]["super"]
            scheme_bases[base] += 1
            for m in hits:
                if not m[5]:
                    continue
                for op, ref in vm.classes[inn]["dex"].instructions(m[5]):
                    if op in (0x6e, 0x72) and ref is not None:
                        dc, dn, dp, dr = vm.classes[inn]["dex"].method_ref(ref)
                        if dp == ["I"] and dr == "Ljava/util/BitSet;":
                            tuple_bases.add(base)
    standard_bases = [b for b, _ in scheme_bases.most_common()
                      if b not in tuple_bases]
    if standard_bases:
        from vm import ClassRef
        vm.scheme_class_ref = ClassRef(standard_bases[0])
        print(f"scheme bases={dict(scheme_bases)} tuple={tuple_bases} "
              f"standard={standard_bases[0]}", flush=True)

    results = []
    stage_counter = Counter()
    field_counter = Counter()
    error_counter = Counter()
    for idx, target in enumerate(sorted(structs)):
        vm.insn_count = 0
        vm.max_insns = 500_000
        vm.unknown_calls.clear()
        try:
            vm.ensure_init(target)
            fields = tfields_of(vm, target)
            res = extract_struct(vm, protocol, target, fields, tunion_class)
        except Exception as e:
            res = {"desc": target, "stage": "clinit-error", "fields": [],
                   "error": f"{type(e).__name__}: {e}"}
        res["unknown_calls"] = len(vm.unknown_calls)
        results.append(res)
        stage_counter[res["stage"]] += 1
        for f in res["fields"]:
            field_counter[f["status"]] += 1
            if "error" in f:
                error_counter[re.sub(r"0x[0-9a-f]+|\d+", "N", f["error"])[:120]] += 1
        if "error" in res:
            error_counter[re.sub(r"0x[0-9a-f]+|\d+", "N", res["error"])[:120]] += 1
        if (idx + 1) % 250 == 0:
            print(f"  {idx+1}/{len(structs)} {time.time()-t0:.0f}s "
                  f"stages={dict(stage_counter)}", flush=True)

    enums = extract_enums(vm)
    enum_counter = Counter(e["status"] for e in enums)
    real_names = sum(1 for r in results if r.get("real_name"))
    summary = {
        "structs_total": len(results),
        "stages": dict(stage_counter),
        "fields_total": sum(field_counter.values()),
        "field_status": dict(field_counter),
        "real_name_recovered": real_names,
        "enums_total": len(enums),
        "enum_status": dict(enum_counter),
        "top_errors": error_counter.most_common(20),
        "elapsed_sec": round(time.time() - t0, 1),
    }
    with open(os.path.join(WORKDIR, "schema.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"summary": summary, "structs": results, "enums": enums},
                  fh, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    # examples of non-ok
    shown = 0
    for r in results:
        if r["stage"] != "ok" and shown < 15:
            bad = [f for f in r["fields"] if f["status"] != "ok"][:3]
            print(r["desc"], r.get("real_name"), r["stage"],
                  r.get("error", ""), bad)
            shown += 1


if __name__ == "__main__":
    main()
