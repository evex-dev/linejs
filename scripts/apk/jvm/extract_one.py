"""Prototype: extract one Thrift struct schema by partial execution.

Usage: python3 extract_one.py [struct_descriptor]
Default target Liu8/pd; (22 fields: string/enum/i64/struct/bool/map/binary/
byte/list/i32) chosen from the census for type diversity.
"""
import sys
from collections import Counter, defaultdict

from census import sig
from vm import VM, Obj, Array, ClassRef, Unknown, build_protocol_labels

import os
APK = os.environ.get("JVM_APK", "base.apk")
TARGET = sys.argv[1] if len(sys.argv) > 1 else "Liu8/pd;"

TTYPE = {0: "STOP", 2: "bool", 3: "byte", 4: "double", 6: "i16", 8: "i32",
         10: "i64", 11: "string/binary", 12: "struct", 13: "map", 14: "set",
         15: "list"}


def find_candidates(vm):
    """Struct candidates and the TProtocol class, found structurally."""
    structs = {}
    for cd in vm.classes.values():
        data = vm.class_data(cd["name"])
        if not data:
            continue
        for m in data["direct_methods"]:
            if m[1] != "<clinit>" or not m[5]:
                continue
            for op, ref in cd["dex"].instructions(m[5]):
                if op in (0x70, 0x76) and ref is not None:
                    dc, dn, dp, dr = cd["dex"].method_ref(ref)
                    if dn == "<init>" and sig(dp, dr) == "(Ljava/lang/String;BS)V":
                        structs[cd["name"]] = cd
    # protocol class: most common single-object-param (Lx;)V on structs
    param_types = Counter()
    for name in structs:
        data = vm.class_data(name)
        for m in data["virtual_methods"] + data["direct_methods"]:
            if len(m[2]) == 1 and m[3] == "V" and m[2][0].startswith("L"):
                param_types[m[2][0]] += 1
    protocol = param_types.most_common(1)[0][0]
    return structs, protocol


def populate(vm, obj):
    """Fill instance fields with sentinel values so write/toString traverse."""
    for (decl, ftype, fname, _acc) in vm.instance_fields(obj.desc):
        key = (decl, fname, ftype)
        if ftype == "Z":
            obj.fields[key] = 1
        elif ftype in ("B", "S", "I", "J"):
            obj.fields[key] = -1  # all isset bits on
        elif ftype in ("F", "D"):
            obj.fields[key] = 1.5
        elif ftype == "Ljava/lang/String;":
            obj.fields[key] = "sentinel"
        elif ftype == "Ljava/nio/ByteBuffer;":
            o = vm.new_obj(ftype)
            o.host = b"\x01\x02\x03\x04"
            obj.fields[key] = o
        elif ftype == "Ljava/util/BitSet;":
            o = vm.new_obj(ftype)
            o.host = {"bits": set(), "all": True}
            obj.fields[key] = o
        elif ftype in ("Ljava/util/List;", "Ljava/util/ArrayList;",
                       "Ljava/util/LinkedList;"):
            o = vm.new_obj("Ljava/util/ArrayList;")
            o.host = [vm.sentinel()]
            obj.fields[key] = o
        elif ftype in ("Ljava/util/Set;", "Ljava/util/HashSet;", "Ljava/util/EnumSet;"):
            o = vm.new_obj("Ljava/util/HashSet;")
            o.host = [vm.sentinel()]
            obj.fields[key] = o
        elif ftype in ("Ljava/util/Map;", "Ljava/util/HashMap;",
                       "Ljava/util/EnumMap;"):
            o = vm.new_obj("Ljava/util/HashMap;")
            o.host = {vm.sentinel(): vm.sentinel()}
            obj.fields[key] = o
        elif ftype.startswith("["):
            obj.fields[key] = Array(ftype[1:], [1, 2, 3])
        elif ftype.startswith("L"):
            o = vm.sentinel(ftype) if ftype in getattr(vm, "struct_candidates", set()) \
                else vm.new_obj(ftype)
            # enum/struct/wrapper: set primitive fields nonzero
            for f in vm.instance_fields(ftype):
                if f[1] in ("B", "S", "I", "J", "Z"):
                    o.fields[(f[0], f[2], f[1])] = 1
                elif f[1] == "Ljava/lang/String;":
                    o.fields[(f[0], f[2], f[1])] = "sentinel"
            obj.fields[key] = o
    return obj


def parse_type(events, i=0):
    """Parse one type from trace events starting at i. Return (type_str, next_i)."""
    prim = {"readBool": "bool", "writeBool": "bool",
            "readByte": "byte", "writeByte": "byte",
            "readDouble": "double", "writeDouble": "double",
            "readI16": "i16", "writeI16": "i16",
            "readI32": "i32", "writeI32": "i32",
            "readI64": "i64", "writeI64": "i64",
            "readString": "string", "writeString": "string",
            "readBinary": "binary", "writeBinary": "binary"}
    while i < len(events):
        ev = events[i]
        label = ev[0]
        if label in prim:
            # enum: readI32 followed by findByValue, or writeI32 preceded by getValue
            if label == "readI32" and i + 1 < len(events) \
                    and events[i + 1][0] == "enum-findByValue":
                return f"enum {events[i + 1][1]}", i + 2
            return prim[label], i + 1
        if label in ("nested-read", "nested-write"):
            return f"struct {ev[1]}", i + 1
        if label == "enum-findByValue":
            return f"enum {ev[1]}", i + 1
        if label.startswith(("readBegin:", "writeBegin:")):
            kind = label.split(":", 1)[1]
            if kind == "TMap":
                k, j = parse_type(events, i + 1)
                v, j = parse_type(events, j)
                return f"map<{k}, {v}>", skip_end(events, j)
            if kind in ("TListOrSet", "TSet"):
                # write side: TList/TSet object carries elem ttype; ttype 14=set 15=list
                container = "list"
                if len(ev) > 4 and ev[4] and isinstance(ev[4][0], Obj):
                    for (c, n, t), val in ev[4][0].fields.items():
                        if t == "B" and val in (14, 15):
                            container = TTYPE[val]
                inner, j = parse_type(events, i + 1)
                return f"{container}<{inner}>", skip_end(events, j)
            if kind == "TStructOrMessage":
                i += 1
                continue
            i += 1
            continue
        if label == "skip":
            return f"skip(ttype={ev[1]})", i + 1
        i += 1
    return "?", i


def skip_end(events, i):
    # consume one unlabeled ()V end event if present
    """Consume one trailing protocol end event if present."""
    if i < len(events) and events[i][0].startswith("protocol"):
        return i + 1
    return i


def main():
    """One-struct extraction/validation driver (descriptor as argv[1])."""
    vm = VM(APK)
    structs, protocol = find_candidates(vm)
    vm.struct_candidates = set(structs)
    vm.protocol_class = protocol
    labels = build_protocol_labels(vm, protocol)
    print(f"structs={len(structs)} protocol={protocol}")
    print("protocol labels:", labels)
    print(f"\ntarget: {TARGET}")
    cd = vm.classes[TARGET]
    print("super:", cd["super"], "interfaces:", cd["interfaces"])
    data = vm.class_data(TARGET)
    print("instance fields:", [(f[1], f[2]) for f in data["instance_fields"]])

    # ---- clinit
    vm.ensure_init(TARGET)
    print("\n--- clinit static fields ---")
    tfields = []
    for (cls, name, ftype), v in sorted(vm.statics.items()):
        if cls != TARGET:
            continue
        print(f"  {name}: {ftype} = {vm.describe(v)}")
        if isinstance(v, Obj) and v.fields and \
                any(t == "S" for (c, n, t) in v.fields):
            vals = {n: val for (c, n, t), val in v.fields.items()}
            if "a" in vals or len(vals) == 3:
                tfields.append(vals)
    # TField objects: (String name, byte ttype, short fid) by field type order
    fields = []
    for (cls, name, ftype), v in vm.statics.items():
        if cls != TARGET or not isinstance(v, Obj):
            continue
        by_type = {}
        for (c, n, t), val in v.fields.items():
            by_type.setdefault(t, []).append(val)
        if "Ljava/lang/String;" in by_type and "B" in by_type and "S" in by_type:
            fields.append((by_type["S"][0], by_type["Ljava/lang/String;"][0],
                           by_type["B"][0]))
    fields.sort()
    print("TFields (fid, name, ttype):", [(f, n, TTYPE.get(t, t)) for f, n, t in fields])

    # _Fields enum constants
    inners = [n for n in vm.classes if n.startswith(TARGET[:-1] + "$")]
    print("inner classes:", inners)
    for inn in inners:
        icd = vm.classes[inn]
        if icd["access"] & 0x4000:
            vm.ensure_init(inn)
            consts = []
            for (cls, name, ftype), v in vm.statics.items():
                if cls == inn and isinstance(v, Obj) and ftype == inn:
                    vals = {n: val for (c, n, t), val in v.fields.items()}
                    consts.append((name, vals))
            print(f"_Fields enum {inn}:")
            for name, vals in consts:
                print(f"  {name}: {vals}")

    # ---- toString
    inst = populate(vm, vm.new_obj(TARGET))
    vm.trace.clear()
    result = vm.call(TARGET, "toString", [], "Ljava/lang/String;", [inst])
    print("\n--- toString ---")
    print(result)

    # ---- scheme classes
    scheme_classes = []
    for inn in inners:
        idata = vm.class_data(inn)
        hits = [m for m in idata["virtual_methods"] + idata["direct_methods"]
                if len(m[2]) == 2 and m[2][0] == protocol
                and m[3] == "V"]
        if hits:
            scheme_classes.append((inn, hits))
    print("\nscheme classes:", [(n, [m[1] for m in h]) for n, h in scheme_classes])

    def make_mock(field_queue=None):
        """Mock TProtocol object with a scripted readFieldBegin queue."""
        mock = Obj(protocol)
        mock.mock = True
        mock.host = {"field_queue": list(field_queue or [])}
        return mock

    # identify standard scheme: read trace contains readFieldBegin
    standard = None
    for inn, hits in scheme_classes:
        read_m = [m for m in hits if m[1] == "b"] or hits[:1]
        vm.trace.clear()
        mock = make_mock([(fields[0][1], fields[0][2], fields[0][0])] if fields else [])
        scheme_obj = vm.new_obj(inn)
        try:
            vm.execute(vm.classes[inn]["dex"], inn, read_m[0],
                       [scheme_obj, mock, vm.new_obj(TARGET)])
        except Exception as e:
            print(f"  scheme {inn} read probe failed: {e}")
            continue
        labels_seen = [e[0] for e in vm.trace]
        print(f"  scheme {inn} read probe events: {labels_seen}")
        if "readFieldBegin" in labels_seen:
            standard = (inn, hits)
    if not standard:
        print("standard scheme not identified")
        return
    inn, hits = standard
    read_m = [m for m in hits if m[1] == "b"][0]
    write_m = [m for m in hits if m[1] == "a"][0]
    print(f"standard scheme: {inn} read={read_m[1]} write={write_m[1]}")

    # ---- read per fid
    print("\n--- scheme read (per fid) ---")
    read_types = {}
    for fid, name, ttype in fields:
        vm.trace.clear()
        mock = make_mock([(name, ttype, fid)])
        inst = vm.new_obj(TARGET)
        vm.execute(vm.classes[inn]["dex"], inn, read_m,
                   [vm.new_obj(inn), mock, inst])
        events = list(vm.trace)
        # type events between first readFieldBegin and second (STOP)
        start = next(i for i, e in enumerate(events) if e[0] == "readFieldBegin")
        typ, _ = parse_type(events, start + 1)
        read_types[fid] = typ
        set_fields = {n: vm.describe(v) for (c, n, t), v in inst.fields.items()}
        print(f"  fid={fid} {name} ttype={TTYPE.get(ttype, ttype)} -> {typ}"
              f"   instance fields set: {set_fields}")

    # ---- write once
    print("\n--- scheme write (all fields sentinel) ---")
    vm.trace.clear()
    mock = make_mock()
    inst = populate(vm, vm.new_obj(TARGET))
    vm.execute(vm.classes[inn]["dex"], inn, write_m, [vm.new_obj(inn), mock, inst])
    events = list(vm.trace)
    for e in events:
        print("  ", e[:4])
    write_types = {}
    i = 0
    while i < len(events):
        if events[i][0] == "writeFieldBegin":
            tfield_obj = events[i][4][0]
            vals = {}
            for (c, n, t), val in tfield_obj.fields.items():
                vals[t] = val
            fid = vals.get("S")
            typ, i = parse_type(events, i + 1)
            write_types[fid] = typ
        else:
            i += 1

    print("\n--- summary ---")
    for fid, name, ttype in fields:
        r, w = read_types.get(fid), write_types.get(fid)
        mark = "OK " if r == w or (r and r.startswith("enum") and w == "i32") else "DIFF"
        print(f"  {mark} fid={fid} {name}: ttype={TTYPE.get(ttype, ttype)} "
              f"read={r} write={w}")
    print(f"\ninsns executed: {vm.insn_count}, unknown calls: {len(vm.unknown_calls)}")
    for u in vm.unknown_calls[:20]:
        print("  unknown:", u)


if __name__ == "__main__":
    main()
