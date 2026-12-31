"""DEX census for Thrift-generated classes in a LINE APK.

Parses classes*.dex directly (no apktool/jadx), finds Thrift struct/enum/
scheme/client candidates structurally, and reports opcode + invoke-signature
histograms and metadata survival rates (metaDataMap, _Fields, Signature
annotations, toString, ...). Output: JSON + human summary on stdout.
"""
import json
import struct
import sys
import zipfile
from collections import Counter, defaultdict
from functools import lru_cache
from pathlib import Path

# ---------------------------------------------------------------- opcodes
OPNAMES = {}
def _ops(start, names):
    """Build opcode->name table for a contiguous opcode range."""
    for i, n in enumerate(names.split()):
        OPNAMES[start + i] = n
_ops(0x00, "nop move move/from16 move/16 move-wide move-wide/from16 move-wide/16 "
           "move-object move-object/from16 move-object/16 move-result move-result-wide "
           "move-result-object move-exception return-void return return-wide return-object "
           "const/4 const/16 const const/high16 const-wide/16 const-wide/32 const-wide "
           "const-wide/high16 const-string const-string/jumbo const-class monitor-enter "
           "monitor-exit check-cast instance-of array-length new-instance new-array "
           "filled-new-array filled-new-array/range fill-array-data throw goto goto/16 "
           "goto/32 packed-switch sparse-switch cmpl-float cmpg-float cmpl-double "
           "cmpg-double cmp-long if-eq if-ne if-lt if-ge if-gt if-le if-eqz if-nez "
           "if-ltz if-gez if-gtz if-lez")
_ops(0x44, "aget aget-wide aget-object aget-boolean aget-byte aget-char aget-short "
           "aput aput-wide aput-object aput-boolean aput-byte aput-char aput-short "
           "iget iget-wide iget-object iget-boolean iget-byte iget-char iget-short "
           "iput iput-wide iput-object iput-boolean iput-byte iput-char iput-short "
           "sget sget-wide sget-object sget-boolean sget-byte sget-char sget-short "
           "sput sput-wide sput-object sput-boolean sput-byte sput-char sput-short "
           "invoke-virtual invoke-super invoke-direct invoke-static invoke-interface")
_ops(0x74, "invoke-virtual/range invoke-super/range invoke-direct/range "
           "invoke-static/range invoke-interface/range")
_ops(0x7b, "neg-int not-int neg-long not-long neg-float neg-double int-to-long "
           "int-to-float int-to-double long-to-int long-to-float long-to-double "
           "float-to-int float-to-long float-to-double double-to-int double-to-long "
           "double-to-float int-to-byte int-to-char int-to-short")
_ops(0x90, "add-int sub-int mul-int div-int rem-int and-int or-int xor-int shl-int "
           "shr-int ushr-int add-long sub-long mul-long div-long rem-long and-long "
           "or-long xor-long shl-long shr-long ushr-long add-float sub-float mul-float "
           "div-float rem-float add-double sub-double mul-double div-double rem-double")
_ops(0xb0, "add-int/2addr sub-int/2addr mul-int/2addr div-int/2addr rem-int/2addr "
           "and-int/2addr or-int/2addr xor-int/2addr shl-int/2addr shr-int/2addr "
           "ushr-int/2addr add-long/2addr sub-long/2addr mul-long/2addr div-long/2addr "
           "rem-long/2addr and-long/2addr or-long/2addr xor-long/2addr shl-long/2addr "
           "shr-long/2addr ushr-long/2addr add-float/2addr sub-float/2addr "
           "mul-float/2addr div-float/2addr rem-float/2addr add-double/2addr "
           "sub-double/2addr mul-double/2addr div-double/2addr rem-double/2addr")
_ops(0xd0, "add-int/lit16 rsub-int mul-int/lit16 div-int/lit16 rem-int/lit16 "
           "and-int/lit16 or-int/lit16 xor-int/lit16 add-int/lit8 rsub-int/lit8 "
           "mul-int/lit8 div-int/lit8 rem-int/lit8 and-int/lit8 or-int/lit8 xor-int/lit8 "
           "shl-int/lit8 shr-int/lit8 ushr-int/lit8")
_ops(0xfa, "invoke-polymorphic invoke-polymorphic/range invoke-custom "
           "invoke-custom/range const-method-handle const-method-type")

# instruction length in 16-bit units, by opcode
OPLEN = [1] * 256
for _op in list(range(0x02, 0x0a, 3)) + [0x13, 0x15, 0x16, 0x19, 0x1a, 0x1c, 0x1f,
                                        0x20, 0x22, 0x23, 0x29] + list(range(0x2d, 0x3e)) + \
           list(range(0x44, 0x6e)) + list(range(0x90, 0xb0)) + list(range(0xd0, 0xe3)) + [0xfe, 0xff]:
    OPLEN[_op] = 2
for _op in [0x03, 0x06, 0x09, 0x14, 0x17, 0x1b, 0x24, 0x25, 0x26, 0x2a, 0x2b, 0x2c] + \
           list(range(0x6e, 0x73)) + list(range(0x74, 0x79)) + [0xfc, 0xfd]:
    OPLEN[_op] = 3
OPLEN[0x18] = 5
OPLEN[0xfa] = OPLEN[0xfb] = 4

# opcodes whose unit[1] is a reference index, and what kind
REFKIND = {}
for _op in (0x1c, 0x1f, 0x20, 0x22, 0x23, 0x24, 0x25):
    REFKIND[_op] = "type"
REFKIND[0x1a] = "string"
for _op in range(0x52, 0x6e):
    REFKIND[_op] = "field"
for _op in list(range(0x6e, 0x73)) + list(range(0x74, 0x79)) + [0xfa, 0xfb]:
    REFKIND[_op] = "method"


def uleb(buf, off):
    """Read unsigned LEB128 at off; return (value, next offset)."""
    result = 0
    shift = 0
    while True:
        b = buf[off]
        off += 1
        result |= (b & 0x7f) << shift
        if not (b & 0x80):
            return result, off
        shift += 7


class Dex:
    def __init__(self, name, data):
        """Parse DEX header and table offsets from raw bytes."""
        self.name = name
        self.data = data
        if data[:4] != b"dex\n":
            raise ValueError(f"{name}: not dex")
        u32 = lambda o: struct.unpack_from("<I", data, o)[0]
        self.string_ids_size, self.string_ids_off = u32(56), u32(60)
        self.type_ids_size, self.type_ids_off = u32(64), u32(68)
        self.proto_ids_size, self.proto_ids_off = u32(72), u32(76)
        self.field_ids_size, self.field_ids_off = u32(80), u32(84)
        self.method_ids_size, self.method_ids_off = u32(88), u32(92)
        self.class_defs_size, self.class_defs_off = u32(96), u32(100)
        self._str_cache = {}
        self._proto_cache = {}

    def string(self, idx):
        """String by string_ids index."""
        if idx >= self.string_ids_size:
            return f"<bad-string-{idx}>"
        s = self._str_cache.get(idx)
        if s is not None:
            return s
        off = struct.unpack_from("<I", self.data, self.string_ids_off + idx * 4)[0]
        _, p = uleb(self.data, off)
        end = self.data.index(b"\x00", p)
        s = self.data[p:end].decode("utf-8", "replace")
        if len(self._str_cache) < 200000:
            self._str_cache[idx] = s
        return s

    def type_name(self, idx):
        """Type descriptor by type_ids index."""
        if idx >= self.type_ids_size:
            return f"<bad-type-{idx}>"
        sidx = struct.unpack_from("<I", self.data, self.type_ids_off + idx * 4)[0]
        return self.string(sidx)

    def proto(self, idx):
        """-> (return_type, [param_types])"""
        if idx >= self.proto_ids_size:
            return "<bad-proto>", []
        if idx in self._proto_cache:
            return self._proto_cache[idx]
        off = self.proto_ids_off + idx * 12
        _, ret_idx, params_off = struct.unpack_from("<III", self.data, off)
        params = []
        if params_off:
            size = struct.unpack_from("<I", self.data, params_off)[0]
            for i in range(size):
                tidx = struct.unpack_from("<H", self.data, params_off + 4 + i * 2)[0]
                params.append(self.type_name(tidx))
        r = (self.type_name(ret_idx), params)
        self._proto_cache[idx] = r
        return r

    def field_ref(self, idx):
        """Field reference -> (class desc, name, type desc)."""
        if idx >= self.field_ids_size:
            return "<bad-field>", "<bad>", "<bad>"
        off = self.field_ids_off + idx * 8
        class_idx, type_idx, name_idx = struct.unpack_from("<HHI", self.data, off)
        return self.type_name(class_idx), self.type_name(type_idx), self.string(name_idx)

    def method_ref(self, idx):
        """Method reference -> (class desc, name, proto)."""
        if idx >= self.method_ids_size:
            return "<bad-method>", "<bad>", [], "V"
        off = self.method_ids_off + idx * 8
        class_idx, proto_idx, name_idx = struct.unpack_from("<HHI", self.data, off)
        ret, params = self.proto(proto_idx)
        return self.type_name(class_idx), self.string(name_idx), params, ret

    def type_list(self, off):
        """Type list at offset -> list of type descriptors."""
        if not off:
            return []
        size = struct.unpack_from("<I", self.data, off)[0]
        return [self.type_name(struct.unpack_from("<H", self.data, off + 4 + i * 2)[0])
                for i in range(size)]

    def class_defs(self):
        """All class_defs entries as dicts."""
        for i in range(self.class_defs_size):
            off = self.class_defs_off + i * 32
            (class_idx, access, super_idx, interfaces_off, source_idx,
             annotations_off, class_data_off, static_values_off) = \
                struct.unpack_from("<IIIIIIII", self.data, off)
            yield {
                "dex": self,
                "name": self.type_name(class_idx),
                "access": access,
                "super": self.type_name(super_idx) if super_idx != 0xFFFFFFFF else None,
                "interfaces": self.type_list(interfaces_off),
                "source": self.string(source_idx) if source_idx != 0xFFFFFFFF else None,
                "annotations_off": annotations_off,
                "class_data_off": class_data_off,
            }

    def class_data(self, off):
        """-> dict with static/instance fields, direct/virtual methods.
        Each field: (class,type,name,access); method: (class,name,params,ret,access,code_off)"""
        out = {"static_fields": [], "instance_fields": [],
               "direct_methods": [], "virtual_methods": []}
        if not off:
            return out
        buf = self.data
        p = off
        sizes = []
        for _ in range(4):
            v, p = uleb(buf, p)
            sizes.append(v)
        for key, count in zip(("static_fields", "instance_fields"), sizes[:2]):
            idx = 0
            for _ in range(count):
                diff, p = uleb(buf, p)
                access, p = uleb(buf, p)
                idx += diff
                out[key].append((*self.field_ref(idx), access))
        for key, count in zip(("direct_methods", "virtual_methods"), sizes[2:]):
            idx = 0
            for _ in range(count):
                diff, p = uleb(buf, p)
                access, p = uleb(buf, p)
                code_off, p = uleb(buf, p)
                idx += diff
                out[key].append((*self.method_ref(idx), access, code_off))
        return out

    def code_info(self, code_off):
        """Code item header (registers, ins, outs, tries, insns size)."""
        if not code_off:
            return None
        regs, ins, outs, tries = struct.unpack_from("<HHHH", self.data, code_off)
        insns_size = struct.unpack_from("<I", self.data, code_off + 12)[0]
        return {"regs": regs, "ins": ins, "outs": outs, "tries": tries,
                "insns_off": code_off + 16, "insns_size": insns_size}

    def instructions(self, code_off):
        """Yield (opcode, ref_index_or_None, raw_units_tuple_first2)."""
        info = self.code_info(code_off)
        if not info:
            return
        units = memoryview(self.data)[info["insns_off"]:
                                      info["insns_off"] + info["insns_size"] * 2]
        arr = units.cast("H")
        i = 0
        n = info["insns_size"]
        while i < n:
            unit = arr[i]
            if unit == 0x0100 and i + 1 < n:  # packed-switch payload
                i += 4 + 2 * arr[i + 1]
                continue
            if unit == 0x0200 and i + 1 < n:  # sparse-switch payload
                i += 2 + 4 * arr[i + 1]
                continue
            if unit == 0x0300 and i + 3 < n:  # fill-array-data payload
                width = arr[i + 1]
                size = arr[i + 2] | (arr[i + 3] << 16)
                i += 4 + (size * width + 1) // 2
                continue
            op = unit & 0xFF
            ref = None
            if op in REFKIND and i + 1 < n:
                ref = arr[i + 1]
            elif op == 0x1b and i + 2 < n:  # const-string/jumbo
                ref = arr[i + 1] | (arr[i + 2] << 16)
            yield op, ref
            i += OPLEN[op]

    def annotations(self, off):
        """-> (class_ann_types, [(field_idx, [ann_types])], [(method_idx, [ann_types])])"""
        if not off:
            return [], [], []
        buf = self.data
        class_off, fields_size, methods_size, params_size = \
            struct.unpack_from("<IIII", buf, off)
        p = off + 16
        field_anns = []
        for _ in range(fields_size):
            fidx, aoff = struct.unpack_from("<II", buf, p)
            p += 8
            field_anns.append((fidx, self._annotation_set(aoff)))
        method_anns = []
        for _ in range(methods_size):
            midx, aoff = struct.unpack_from("<II", buf, p)
            p += 8
            method_anns.append((midx, self._annotation_set(aoff)))
        return self._annotation_set(class_off), field_anns, method_anns

    def _annotation_set(self, off):
        """Annotation set at offset -> list of annotation dicts."""
        if not off:
            return []
        size = struct.unpack_from("<I", self.data, off)[0]
        out = []
        for i in range(size):
            item_off = struct.unpack_from("<I", self.data, off + 4 + i * 4)[0]
            # visibility byte, then encoded_annotation: type_idx uleb, size uleb, elements
            type_idx, _ = uleb(self.data, item_off + 1)
            out.append(self.type_name(type_idx))
        return out


def sig(params, ret):
    """Method signature string from (params, return type)."""
    return "(" + "".join(params) + ")" + ret


def package_of(desc):
    # Lcom/foo/Bar; -> com/foo ; LBar; -> (root)
    """Package part of a class descriptor."""
    inner = desc[1:-1] if desc.startswith("L") and desc.endswith(";") else desc
    return inner.rsplit("/", 1)[0] if "/" in inner else "(root)"


def short_of(desc):
    """Simple class name of a descriptor."""
    inner = desc[1:-1] if desc.startswith("L") and desc.endswith(";") else desc
    return inner.rsplit("/", 1)[-1]


def main(apk_path):
    """Census entry point: scan an APK and print/write the report."""
    zf = zipfile.ZipFile(apk_path)
    entries = zf.infolist()
    print(f"APK entries: {len(entries)}")
    for e in entries:
        if e.filename.endswith((".dex", ".apk")) or e.filename in ("AndroidManifest.xml",):
            print(f"  {e.filename}  {e.file_size/1048576:.1f} MB")
    dex_names = sorted(e.filename for e in entries
                       if re_match_dex(e.filename))
    print("dex files:", dex_names)

    dexes = []
    classes = {}          # descriptor -> class_def dict (first wins)
    dup_classes = 0
    total_methods = total_fields = 0
    for name in dex_names:
        data = zf.read(name)
        dex = Dex(name, data)
        dexes.append(dex)
        print(f"{name}: strings={dex.string_ids_size} types={dex.type_ids_size} "
              f"protos={dex.proto_ids_size} fields={dex.field_ids_size} "
              f"methods={dex.method_ids_size} classes={dex.class_defs_size}")
        total_methods += dex.method_ids_size
        total_fields += dex.field_ids_size
        for cd in dex.class_defs():
            if cd["name"] in classes:
                dup_classes += 1
                continue
            classes[cd["name"]] = cd
    print(f"total classes={len(classes)} (dup {dup_classes}) "
          f"method_refs={total_methods} field_refs={total_fields}")

    # ---- pass 1: scan every <clinit> for TField-ctor / enum-ctor patterns
    tfield_ctor_classes = Counter()   # declaring class of <init>(String;BS)V invokes
    struct_candidates = {}            # name -> cd
    enum_candidates = {}
    clinit_invoke_sigs = Counter()
    for cd in classes.values():
        data = cd["dex"].class_data(cd["class_data_off"])
        is_enum = bool(cd["access"] & 0x4000)
        for (mclass, mname, params, ret, access, code_off) in data["direct_methods"]:
            if mname != "<clinit>" or not code_off:
                continue
            dex = cd["dex"]
            for op, ref in dex.instructions(code_off):
                if op not in (0x70, 0x76) or ref is None:  # invoke-direct[/range]
                    continue
                dclass, dname, dparams, dret = dex.method_ref(ref)
                if dname != "<init>":
                    continue
                s = sig(dparams, dret)
                if s == "(Ljava/lang/String;BS)V":
                    tfield_ctor_classes[dclass] += 1
                    struct_candidates[cd["name"]] = cd
                    cd["_data"] = data
                elif s == "(Ljava/lang/String;II)V" and dclass == cd["name"] and is_enum:
                    enum_candidates[cd["name"]] = cd
                    cd["_data"] = data
    print("\nTField-ctor declaring classes:", tfield_ctor_classes.most_common(5))
    print(f"struct candidates (clinit invokes TField ctor): {len(struct_candidates)}")
    print(f"enum candidates (enum + own <init>(String;II)V): {len(enum_candidates)}")

    report = {
        "apk": str(apk_path), "dex_files": dex_names,
        "total_classes": len(classes),
        "tfield_ctor_classes": tfield_ctor_classes.most_common(5),
        "struct_candidates": len(struct_candidates),
        "enum_candidates": len(enum_candidates),
    }

    analyze_structs(struct_candidates, classes, report)
    analyze_enums(enum_candidates, classes, report)
    analyze_schemes_and_rw(struct_candidates, classes, report)
    analyze_clients(classes, report)
    analyze_thrift_lib(classes, report)

    out = Path(apk_path).with_suffix(".census.json")
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False, default=str),
                   encoding="utf-8")
    print(f"\nreport: {out}")


def re_match_dex(name):
    """True for classes*.dex entry names."""
    import re
    return re.fullmatch(r"classes\d*\.dex", name) is not None


def method_key(m):
    """Stable key for a method tuple."""
    return m[1], sig(m[2], m[3])


def scan_method(dex, code_off, op_hist, invoke_hist, invoke_class_hist):
    """Accumulate opcode/invoke stats; return instruction count."""
    n = 0
    for op, ref in dex.instructions(code_off):
        n += 1
        op_hist[OPNAMES.get(op, f"op_{op:02x}")] += 1
        if REFKIND.get(op) == "method" and ref is not None:
            dclass, dname, dparams, dret = dex.method_ref(ref)
            invoke_hist[f"{dname}{sig(dparams, dret)}"] += 1
            invoke_class_hist[dclass] += 1
    return n


def analyze_structs(cands, classes, report):
    """Report struct-candidate composition and metadata survival."""
    print("\n=== struct candidates ===")
    pkgs = Counter(package_of(n) for n in cands)
    print("top packages:", pkgs.most_common(10))
    supers = Counter(cd["super"] for cd in cands.values())
    print("top superclasses:", supers.most_common(5))
    ifaces = Counter()
    for cd in cands.values():
        for i in cd["interfaces"]:
            ifaces[i] += 1
    print("top interfaces:", ifaces.most_common(8))
    name_len = Counter(len(short_of(n)) for n in cands)
    print("short-name length dist:", sorted(name_len.items())[:12])
    print("source_file present:", sum(1 for cd in cands.values() if cd["source"]),
          "/", len(cands))

    tfield_class = report["tfield_ctor_classes"][0][0] if report["tfield_ctor_classes"] else None
    stats = Counter()
    static_field_types = Counter()
    method_names = Counter()
    clinit_ops, clinit_invokes, clinit_invoke_classes = Counter(), Counter(), Counter()
    clinit_insns = []
    field_ann_types, class_ann_types = Counter(), Counter()
    fields_with_sig = fields_total = 0
    for name, cd in cands.items():
        data = cd["_data"]
        sfields = data["static_fields"]
        for (_, ftype, fname, _) in sfields:
            static_field_types[ftype] += 1
        if any(ftype == "Ljava/util/Map;" for (_, ftype, _, _) in sfields):
            stats["has_static_Map_field (metaDataMap?)"] += 1
        if tfield_class and any(ftype == tfield_class for (_, ftype, _, _) in sfields):
            stats["has_static_TField_field"] += 1
        all_methods = data["direct_methods"] + data["virtual_methods"]
        names = {m[1] for m in all_methods}
        for mn in names:
            method_names[mn] += 1
        if "toString" in names:
            stats["has_toString"] += 1
        if "validate" in names:
            stats["has_validate"] += 1
        if "deepCopy" in names:
            stats["has_deepCopy"] += 1
        # annotations
        cann, fann, mann = cd["dex"].annotations(cd["annotations_off"])
        for t in cann:
            class_ann_types[t] += 1
        ann_by_field = dict(fann)
        fields_total += len(data["instance_fields"]) + len(sfields)
        for fidx, types in fann:
            for t in types:
                field_ann_types[t] += 1
            if "Ldalvik/annotation/Signature;" in types:
                fields_with_sig += 1
        # clinit scan
        for m in data["direct_methods"]:
            if m[1] == "<clinit>" and m[5]:
                clinit_insns.append(scan_method(cd["dex"], m[5], clinit_ops,
                                                clinit_invokes, clinit_invoke_classes))
                info = cd["dex"].code_info(m[5])
                if info and info["tries"]:
                    stats["clinit_has_try"] += 1
    # inner classes via prefix index (built once)
    inner_index = defaultdict(list)
    for n in classes:
        if "$" in n:
            inner_index[n.split("$")[0] + ";"].append(n)
    has_fields_enum = has_scheme = has_any_inner = 0
    inner_short_names = Counter()
    for name in cands:
        inners = inner_index.get(name, [])
        if inners:
            has_any_inner += 1
        for inn in inners:
            inner_short_names[short_of(inn).split("$")[-1]] += 1
            icd = classes[inn]
            if icd["access"] & 0x4000:
                has_fields_enum += 1
                break
    stats["has_any_inner_class"] = has_any_inner
    stats["has_inner_enum (_Fields?)"] = has_fields_enum
    print("stats:", dict(stats))
    print("top static field types:", static_field_types.most_common(10))
    print("top method names:", method_names.most_common(20))
    print("class annotation types:", class_ann_types.most_common(10))
    print("field annotation types:", field_ann_types.most_common(10))
    print(f"fields with Signature annotation: {fields_with_sig} / annotated-field-entries; "
          f"total fields in candidates: {fields_total}")
    print("inner class short names:", inner_short_names.most_common(15))
    if clinit_insns:
        clinit_insns.sort()
        print(f"clinit insns: n={len(clinit_insns)} median={clinit_insns[len(clinit_insns)//2]} "
              f"p95={clinit_insns[int(len(clinit_insns)*0.95)]} max={clinit_insns[-1]}")
    print("clinit opcodes:", clinit_ops.most_common(30))
    print("clinit distinct opcodes:", len(clinit_ops))
    print("clinit invoke sigs top:", clinit_invokes.most_common(25))
    print("clinit invoke classes top:", clinit_invoke_classes.most_common(15))
    report["structs"] = {
        "packages": pkgs.most_common(15), "superclasses": supers.most_common(8),
        "interfaces": ifaces.most_common(10), "stats": dict(stats),
        "static_field_types": static_field_types.most_common(15),
        "method_names": method_names.most_common(30),
        "class_annotations": class_ann_types.most_common(10),
        "field_annotations": field_ann_types.most_common(10),
        "fields_with_signature": fields_with_sig,
        "inner_short_names": inner_short_names.most_common(20),
        "clinit_opcodes": clinit_ops.most_common(40),
        "clinit_invoke_sigs": clinit_invokes.most_common(40),
        "clinit_invoke_classes": clinit_invoke_classes.most_common(20),
    }


def analyze_enums(cands, classes, report):
    """Report enum-candidate composition."""
    print("\n=== enum candidates ===")
    pkgs = Counter(package_of(n) for n in cands)
    print("top packages:", pkgs.most_common(10))
    ifaces = Counter()
    method_names = Counter()
    ops, invokes, invoke_classes = Counter(), Counter(), Counter()
    for cd in cands.values():
        for i in cd["interfaces"]:
            ifaces[i] += 1
        for m in cd["_data"]["direct_methods"] + cd["_data"]["virtual_methods"]:
            method_names[m[1]] += 1
        for m in cd["_data"]["direct_methods"]:
            if m[1] == "<clinit>" and m[5]:
                scan_method(cd["dex"], m[5], ops, invokes, invoke_classes)
    print("top interfaces:", ifaces.most_common(8))
    print("top method names:", method_names.most_common(15))
    print("clinit opcodes:", ops.most_common(20))
    print("clinit invoke sigs:", invokes.most_common(15))
    report["enums"] = {"packages": pkgs.most_common(15),
                       "interfaces": ifaces.most_common(10),
                       "method_names": method_names.most_common(20),
                       "clinit_opcodes": ops.most_common(30),
                       "clinit_invoke_sigs": invokes.most_common(25)}


def analyze_schemes_and_rw(struct_cands, classes, report):
    """Report scheme/read/write method shapes and opcode profile."""
    print("\n=== read/write + scheme ===")
    # protocol param type: most common single-object-param (Lx;)V method on structs
    param_types = Counter()
    for cd in struct_cands.values():
        for m in cd["_data"]["virtual_methods"] + cd["_data"]["direct_methods"]:
            if len(m[2]) == 1 and m[3] == "V" and m[2][0].startswith("L"):
                param_types[m[2][0]] += 1
    print("struct (Lx;)V param types:", param_types.most_common(10))
    protocol = param_types.most_common(1)[0][0] if param_types else None
    print("guessed TProtocol:", protocol)
    if protocol and protocol in classes:
        pcd = classes[protocol]
        pdata = pcd["dex"].class_data(pcd["class_data_off"])
        print(f"protocol class: access={pcd['access']:#x} super={pcd['super']} "
              f"interfaces={pcd['interfaces']}")
        ms = [(m[1], sig(m[2], m[3])) for m in
              pdata["direct_methods"] + pdata["virtual_methods"]]
        print(f"protocol methods ({len(ms)}):", ms[:60])
        report["protocol"] = {"class": protocol, "methods": ms}

    # read/write methods on structs: (Lprotocol;)V
    rw_ops, rw_invokes, rw_classes = Counter(), Counter(), Counter()
    rw_count = 0
    rw_insns = []
    rw_names = Counter()
    for cd in struct_cands.values():
        for m in cd["_data"]["virtual_methods"] + cd["_data"]["direct_methods"]:
            if protocol and m[2] == [protocol] and m[3] == "V" and m[5]:
                rw_count += 1
                rw_names[m[1]] += 1
                rw_insns.append(scan_method(cd["dex"], m[5], rw_ops, rw_invokes, rw_classes))
    print(f"struct read/write-like methods: {rw_count}, names: {rw_names.most_common(10)}")
    if rw_insns:
        rw_insns.sort()
        print(f"rw insns median={rw_insns[len(rw_insns)//2]} max={rw_insns[-1]}")
    print("rw opcodes:", rw_ops.most_common(30))
    print("rw distinct opcodes:", len(rw_ops))
    print("rw invoke sigs top:", rw_invokes.most_common(40))
    print("rw invoke classes top:", rw_classes.most_common(15))

    # scheme classes: inner classes of structs with methods (Lprotocol;Lstruct;)V
    inner_index = defaultdict(list)
    for n in classes:
        if "$" in n:
            inner_index[n.split("$")[0] + ";"].append(n)
    scheme_ops, scheme_invokes, scheme_classes_hist = Counter(), Counter(), Counter()
    scheme_count = scheme_methods = 0
    scheme_insns = []
    for name in struct_cands:
        for inn in inner_index.get(name, []):
            icd = classes[inn]
            idata = icd["dex"].class_data(icd["class_data_off"])
            hits = [m for m in idata["virtual_methods"] + idata["direct_methods"]
                    if protocol and len(m[2]) == 2 and m[2][0] == protocol and m[3] == "V"]
            if hits:
                scheme_count += 1
                for m in hits:
                    if m[5]:
                        scheme_methods += 1
                        scheme_insns.append(scan_method(
                            icd["dex"], m[5], scheme_ops, scheme_invokes,
                            scheme_classes_hist))
    print(f"scheme-like inner classes: {scheme_count}, methods scanned: {scheme_methods}")
    if scheme_insns:
        scheme_insns.sort()
        print(f"scheme insns median={scheme_insns[len(scheme_insns)//2]} "
              f"p95={scheme_insns[int(len(scheme_insns)*0.95)]} max={scheme_insns[-1]}")
    print("scheme opcodes:", scheme_ops.most_common(35))
    print("scheme distinct opcodes:", len(scheme_ops))
    print("scheme invoke sigs top:", scheme_invokes.most_common(50))
    print("scheme invoke classes top:", scheme_classes_hist.most_common(15))
    report["rw"] = {"protocol": protocol, "methods": rw_count,
                    "names": rw_names.most_common(10),
                    "opcodes": rw_ops.most_common(40),
                    "invoke_sigs": rw_invokes.most_common(50),
                    "invoke_classes": rw_classes.most_common(20)}
    report["schemes"] = {"classes": scheme_count, "methods": scheme_methods,
                         "opcodes": scheme_ops.most_common(40),
                         "invoke_sigs": scheme_invokes.most_common(60),
                         "invoke_classes": scheme_classes_hist.most_common(20)}


def analyze_clients(classes, report):
    """Report TServiceClient subclasses and RPC caller sites."""
    print("\n=== service clients ===")
    # TServiceClient: class under org/apache/thrift with exactly two
    # (Ljava/lang/String;Lx;)V methods
    tsc_candidates = []
    for name, cd in classes.items():
        if not name.startswith("Lorg/apache/thrift/"):
            continue
        data = cd["dex"].class_data(cd["class_data_off"])
        hits = [m for m in data["direct_methods"] + data["virtual_methods"]
                if len(m[2]) == 2 and m[2][0] == "Ljava/lang/String;"
                and m[2][1].startswith("L") and m[3] == "V"]
        if len(hits) == 2:
            tsc_candidates.append((name, [(m[1], sig(m[2], m[3])) for m in hits]))
    print("TServiceClient candidates:", tsc_candidates)
    if not tsc_candidates:
        report["clients"] = {"tsc": None}
        return
    tsc = tsc_candidates[0][0]
    clients = {n: cd for n, cd in classes.items() if cd["super"] == tsc}
    print(f"client classes extending it: {len(clients)}")
    print("client packages:", Counter(package_of(n) for n in clients).most_common(10))
    print("client short names sample:", [short_of(n) for n in list(clients)[:20]])
    ops, invokes, invoke_classes = Counter(), Counter(), Counter()
    methods_total = rpc_pattern = 0
    for cd in clients.values():
        data = cd["dex"].class_data(cd["class_data_off"])
        for m in data["virtual_methods"] + data["direct_methods"]:
            if m[1] in ("<init>", "<clinit>") or not m[5]:
                continue
            methods_total += 1
            before = invokes.copy()
            scan_method(cd["dex"], m[5], ops, invokes, invoke_classes)
    print(f"client methods scanned: {methods_total}")
    print("client opcodes:", ops.most_common(25))
    print("client invoke sigs top:", invokes.most_common(30))
    print("client invoke classes top:", invoke_classes.most_common(15))
    report["clients"] = {"tsc": tsc, "tsc_methods": tsc_candidates[0][1],
                         "count": len(clients), "methods": methods_total,
                         "packages": Counter(package_of(n) for n in clients).most_common(10),
                         "opcodes": ops.most_common(35),
                         "invoke_sigs": invokes.most_common(40),
                         "invoke_classes": invoke_classes.most_common(20)}


def analyze_thrift_lib(classes, report):
    """Report the shaded Thrift library classes."""
    print("\n=== org/apache/thrift classes ===")
    lib = {n: cd for n, cd in classes.items() if n.startswith("Lorg/apache/thrift/")}
    print(f"count: {len(lib)}")
    pkgs = Counter(package_of(n) for n in lib)
    print("packages:", pkgs.most_common(20))
    names = sorted(short_of(n) for n in lib)
    print("class short names:", names[:120])
    report["thrift_lib"] = {"count": len(lib), "packages": pkgs.most_common(20),
                            "names": names}


if __name__ == "__main__":
    main(sys.argv[1])
