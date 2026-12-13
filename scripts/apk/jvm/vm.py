"""Minimal Dalvik partial-execution interpreter (prototype).

Executes generated-code-shaped methods (clinit, toString, Thrift scheme
read/write) against host stubs for JDK collections/StringBuilder/BitSet and
a mock TProtocol. Unknown values propagate; no native/IO exists in the VM.
"""
import re
import struct as _struct
import zipfile
from collections import defaultdict

from census import Dex, OPLEN, OPNAMES, REFKIND, sig, uleb


class Unknown:
    def __init__(self, reason=""):
        """Unknown value carrying the reason it could not be known."""
        self.reason = reason

    def __repr__(self):
        """Debug representation."""
        return f"<unknown:{self.reason}>"


class ClassRef:
    def __init__(self, desc):
        """Class literal value for a descriptor."""
        self.desc = desc

    def __repr__(self):
        """Debug representation."""
        return f"Class<{self.desc}>"

    def __eq__(self, other):
        """Equality by descriptor."""
        return isinstance(other, ClassRef) and other.desc == self.desc

    def __hash__(self):
        """Hash by descriptor."""
        return hash(("class", self.desc))


class Obj:
    _next_id = 1

    def __init__(self, desc, sentinel=False):
        """Heap object: descriptor, field dict, optional host payload."""
        self.desc = desc
        self.fields = {}          # (declaring_class, name, type) -> value
        self.host = None          # python dict/list/set/str-builder/bitset/bytes
        self.sentinel = sentinel
        self.mock = False
        self.id = Obj._next_id
        Obj._next_id += 1

    def __repr__(self):
        """Debug representation."""
        return f"<{self.desc}#{self.id}{' sentinel' if self.sentinel else ''}>"


class Array:
    def __init__(self, elem_type, items):
        """Array value: element type and item list."""
        self.elem_type = elem_type
        self.items = items

    def __repr__(self):
        """Debug representation."""
        return f"<array {self.elem_type} len={len(self.items)}>"


class VMThrow(Exception):
    def __init__(self, obj):
        """Java exception in flight, carrying the thrown object."""
        self.obj = obj


class VMError(Exception):
    pass


def s8(v):
    """Sign-extend to 8 bits."""
    return v - 256 if v >= 128 else v


def s16(v):
    """Sign-extend to 16 bits."""
    return v - 65536 if v >= 32768 else v


def s32(v):
    """Sign-extend to 32 bits."""
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v >= 0x80000000 else v


def s64(v):
    """Sign-extend to 64 bits."""
    v &= 0xFFFFFFFFFFFFFFFF
    return v - (1 << 64) if v >= (1 << 63) else v


class VM:
    def __init__(self, apk_path):
        """Load all DEX files from the APK and index classes."""
        zf = zipfile.ZipFile(apk_path)
        names = sorted(e.filename for e in zf.infolist()
                       if re.fullmatch(r"classes\d*\.dex", e.filename))
        self.dexes = [Dex(n, zf.read(n)) for n in names]
        self.classes = {}
        for dex in self.dexes:
            for cd in dex.class_defs():
                self.classes.setdefault(cd["name"], cd)
        self._data_cache = {}
        self.statics = {}         # (class, name, type) -> value
        self.init_state = {}      # desc -> 'doing'|'done'|'failed'
        self.trace = []
        self.unknown_calls = []
        self.struct_candidates = set()
        self.protocol_class = None
        self.scheme_class_ref = None
        self.insn_count = 0
        self.max_insns = 2_000_000
        self.depth = 0
        self.max_depth = 200

    # ---------- class metadata ----------
    def class_data(self, desc):
        """Parsed class_data for a descriptor (cached), or None."""
        if desc not in self._data_cache:
            cd = self.classes.get(desc)
            self._data_cache[desc] = cd["dex"].class_data(cd["class_data_off"]) if cd else None
        return self._data_cache[desc]

    def hierarchy(self, desc):
        """Superclass chain of a descriptor, nearest first."""
        seen = []
        cur = desc
        while cur and cur not in seen:
            seen.append(cur)
            cd = self.classes.get(cur)
            cur = cd["super"] if cd else None
        return seen

    def all_interfaces(self, desc):
        """All interfaces implemented by a descriptor, transitively."""
        out = []
        for cls in self.hierarchy(desc):
            cd = self.classes.get(cls)
            if cd:
                for i in cd["interfaces"]:
                    if i not in out:
                        out.append(i)
                        out.extend(self.all_interfaces(i))
        return out

    def is_subtype(self, desc, target):
        """True if sub is a subtype of sup (class or interface)."""
        if desc == target:
            return True
        return target in self.hierarchy(desc) or target in self.all_interfaces(desc)

    def find_method(self, desc, name, params, ret):
        """Return (declaring_class, method_tuple, dex) or None."""
        for cls in self.hierarchy(desc) + self.all_interfaces(desc):
            data = self.class_data(cls)
            if not data:
                continue
            for m in data["direct_methods"] + data["virtual_methods"]:
                if m[1] == name and m[2] == params and m[3] == ret:
                    return cls, m, self.classes[cls]["dex"]
        return None

    def instance_fields(self, desc):
        """Instance fields of a class including inherited ones."""
        out = []
        for cls in reversed(self.hierarchy(desc)):
            data = self.class_data(cls)
            if data:
                out.extend(data["instance_fields"])
        return out

    # ---------- class initialization ----------
    def ensure_init(self, desc):
        """Run <clinit> lazily, once; failed inits stay failed."""
        if desc is None or not desc.startswith("L"):
            return
        state = self.init_state.get(desc)
        if state in ("done", "doing"):
            return
        if state == "failed":
            raise VMError(f"clinit previously failed: {desc}")
        cd = self.classes.get(desc)
        if not cd:
            self.init_state[desc] = "done"
            return
        if cd["super"]:
            self.ensure_init(cd["super"])
        self.init_state[desc] = "doing"
        if getattr(self, "debug_init", False):
            print("init", desc, "insns", self.insn_count)
        data = self.class_data(desc)
        for m in data["direct_methods"]:
            if m[1] == "<clinit>" and m[5]:
                try:
                    self.execute(cd["dex"], desc, m, [])
                except Exception:
                    self.init_state[desc] = "failed"
                    raise
        self.init_state[desc] = "done"

    # ---------- object creation ----------
    def new_obj(self, desc):
        """Allocate an object without running a constructor."""
        obj = Obj(desc)
        self.host_init(obj)
        return obj

    def host_init(self, obj):
        """Initialize the host payload for JDK collection/StringBuilder types."""
        d = obj.desc
        if d in ("Ljava/util/HashMap;", "Ljava/util/EnumMap;", "Ljava/util/LinkedHashMap;",
                 "Ljava/util/TreeMap;", "Ljava/util/Hashtable;",
                 "Ljava/util/concurrent/ConcurrentHashMap;"):
            obj.host = {}
        elif d in ("Ljava/util/ArrayList;", "Ljava/util/LinkedList;", "Ljava/util/Vector;",
                   "Ljava/util/Stack;"):
            obj.host = []
        elif d in ("Ljava/util/HashSet;", "Ljava/util/LinkedHashSet;", "Ljava/util/TreeSet;",
                   "Ljava/util/EnumSet;"):
            obj.host = []
        elif d in ("Ljava/lang/StringBuilder;", "Ljava/lang/StringBuffer;"):
            obj.host = []
        elif d == "Ljava/util/BitSet;":
            obj.host = {"bits": set(), "all": False}
        elif d == "Ljava/nio/ByteBuffer;":
            obj.host = b"\x00" * 4

    def new_instance(self, desc):
        """Create object and run no-arg ctor if present (isset BitSet etc)."""
        obj = self.new_obj(desc)
        found = self.find_method(desc, "<init>", [], "V")
        if found:
            cls, m, dex = found
            if cls == desc and m[5]:
                try:
                    self.ensure_init(desc)
                    self.execute(dex, cls, m, [obj])
                except Exception:
                    pass
        return obj

    def sentinel(self, desc="Ljava/lang/Object;"):
        """Generic sentinel object that adapts to casts and calls."""
        obj = Obj(desc, sentinel=True)
        self.host_init(obj)
        return obj

    # ---------- entry ----------
    def call(self, desc, name, params, ret, args):
        """Call a method by descriptor; args includes receiver if instance."""
        found = self.find_method(desc, name, params, ret)
        if not found:
            raise VMError(f"method not found {desc}->{name}{sig(params, ret)}")
        cls, m, dex = found
        self.ensure_init(cls)
        return self.execute(dex, cls, m, args)

    def execute(self, dex, declaring_class, method, args):
        """Execute one method body in the register machine."""
        mclass, mname, params, ret, access, code_off = method
        if not code_off:
            return self.default_value(ret)
        info = dex.code_info(code_off)
        regs = [None] * max(info["regs"], 1)
        # place args (receiver first if present in args) at the end
        slots = []
        for a in args:
            slots.append(a)
            # wide marker handled by caller via ('wide', value) tuples
        flat = []
        for a in slots:
            if isinstance(a, tuple) and len(a) == 2 and a[0] == "wide":
                flat.append(a[1])
                flat.append(a[1])
            else:
                flat.append(a)
        base = info["regs"] - len(flat)
        for i, v in enumerate(flat):
            if 0 <= base + i < len(regs):
                regs[base + i] = v
        units = memoryview(dex.data)[
            info["insns_off"]:info["insns_off"] + info["insns_size"] * 2].cast("H")
        tries = self._parse_tries(dex, code_off, info)
        pc = 0
        pending = None
        exception_obj = None
        self.depth += 1
        if self.depth > self.max_depth:
            self.depth -= 1
            raise VMError("call depth exceeded")
        try:
            while pc < info["insns_size"]:
                self.insn_count += 1
                if self.insn_count > self.max_insns:
                    raise VMError(f"instruction budget exceeded in {declaring_class}->{method[1]} pc={pc}")
                unit = units[pc]
                if unit in (0x0100, 0x0200, 0x0300):
                    pc += self._payload_len(units, pc)
                    continue
                op = unit & 0xFF
                length = OPLEN[op]
                try:
                    result = self._step(dex, declaring_class, method, regs, units, pc,
                                        op, pending, exception_obj)
                except IndexError as e:
                    raise VMError(f"index error in {declaring_class}->{method[1]} "
                                  f"pc={pc} op={op:#x} units={[hex(units[pc+i]) for i in range(min(4, info['insns_size']-pc))]} "
                                  f"regs={len(regs)} args={args}") from e
                except VMThrow as t:
                    handler = self._find_handler(tries, pc, t.obj)
                    if handler is None:
                        raise
                    exception_obj = t.obj
                    pc = handler
                    continue
                if result is not None and result[0] == "return":
                    return result[1]
                if result is not None and result[0] == "goto":
                    pc = result[1]
                    pending = result[2] if len(result) > 2 else pending
                    continue
                if result is not None and result[0] == "pending":
                    pending = result[1]
                pc += length
            return self.default_value(ret)
        finally:
            self.depth -= 1

    def _payload_len(self, units, pc):
        """Length in code units of a payload instruction."""
        unit = units[pc]
        if unit == 0x0100:
            return 4 + 2 * units[pc + 1]
        if unit == 0x0200:
            return 2 + 4 * units[pc + 1]
        width = units[pc + 1]
        size = units[pc + 2] | (units[pc + 3] << 16)
        return 4 + (size * width + 1) // 2

    def _parse_tries(self, dex, code_off, info):
        """Parse try/catch handler table of a code item."""
        if not info["tries"]:
            return []
        off = info["insns_off"] + info["insns_size"] * 2
        if info["insns_size"] % 2:
            off += 2
        tries = []
        for i in range(info["tries"]):
            start, count, handler_off = _struct.unpack_from("<IHH", dex.data, off + i * 8)
            tries.append([start, count, handler_off, None])
        handlers_off = off + info["tries"] * 8
        # parse handler list once, map offset -> handlers
        size, p = uleb(dex.data, handlers_off)
        handler_map = {}
        for _ in range(size):
            rel = p - handlers_off
            raw_size, p2 = self._sleb(dex.data, p)
            p = p2
            handlers = []
            for _ in range(abs(raw_size)):
                type_idx, p = uleb(dex.data, p)
                addr, p = uleb(dex.data, p)
                handlers.append((dex.type_name(type_idx), addr))
            if raw_size <= 0:
                addr, p = uleb(dex.data, p)
                handlers.append((None, addr))
            handler_map[rel] = handlers
        for t in tries:
            t[3] = handler_map.get(t[2], [])
        return tries

    @staticmethod
    def _sleb(buf, off):
        """Read signed LEB128 from a byte buffer."""
        result = 0
        shift = 0
        while True:
            b = buf[off]
            off += 1
            result |= (b & 0x7f) << shift
            shift += 7
            if not (b & 0x80):
                if b & 0x40:
                    result -= (1 << shift)
                return result, off

    def _find_handler(self, tries, pc, exc_obj):
        """Catch handler for an exception at a pc, or None."""
        for start, count, _, handlers in tries:
            if start <= pc < start + count:
                for type_desc, addr in handlers:
                    if type_desc is None:
                        return addr
                    if isinstance(exc_obj, Obj) and self.is_subtype(exc_obj.desc, type_desc):
                        return addr
        return None

    def default_value(self, ret):
        """Default value for a field/element type."""
        if ret == "V":
            return None
        if ret in ("Z", "B", "C", "S", "I", "J"):
            return 0
        if ret in ("F", "D"):
            return 0.0
        return None

    # ---------- operand decoding ----------
    @staticmethod
    def _regs35c(units, pc):
        """Register list of a 35c invoke instruction."""
        unit0 = units[pc]
        count = (unit0 >> 12) & 0xF
        g = (unit0 >> 8) & 0xF
        unit2 = units[pc + 2]
        regs = [unit2 & 0xF, (unit2 >> 4) & 0xF, (unit2 >> 8) & 0xF,
                (unit2 >> 12) & 0xF, g]
        return regs[:count]

    @staticmethod
    def _regs3rc(units, pc):
        """Register list of a 3rc invoke-range instruction."""
        count = (units[pc] >> 8) & 0xFF
        first = units[pc + 2]
        return list(range(first, first + count))

    def _args_from_regs(self, regs, reg_list, params, has_receiver):
        """Argument values from registers per the method proto (wide-aware)."""
        args = []
        idx = 0
        if has_receiver:
            args.append(regs[reg_list[0]])
            idx = 1
        for p in params:
            if idx >= len(reg_list):
                args.append(Unknown("missing arg reg"))
                continue
            v = regs[reg_list[idx]]
            if p in ("J", "D"):
                args.append(("wide", v))
                idx += 2
            else:
                args.append(v)
                idx += 1
        return args

    # ---------- single step ----------
    def _step(self, dex, declaring_class, method, regs, units, pc, op, pending,
              exception_obj):
        """Execute a single instruction; return next pc or a result marker."""
        unit = units[pc]
        hi = (unit >> 8) & 0xFF
        a_nib = hi & 0xF
        b_nib = (hi >> 4) & 0xF
        u1 = units[pc + 1] if pc + 1 < len(units) else 0

        # moves
        if op in (0x01, 0x04, 0x07):
            regs[a_nib] = regs[b_nib]
            return None
        if op in (0x02, 0x05, 0x08):
            regs[hi] = regs[u1]
            return None
        if op in (0x03, 0x06, 0x09):
            regs[u1] = regs[units[pc + 2]]
            return None
        if op in (0x0a, 0x0b, 0x0c):
            regs[hi] = pending
            return None
        if op == 0x0d:
            regs[hi] = exception_obj
            return None
        if op == 0x0e:
            return ("return", None)
        if op in (0x0f, 0x10, 0x11):
            return ("return", regs[hi])
        # consts
        if op == 0x12:
            v = b_nib - 16 if b_nib >= 8 else b_nib
            regs[a_nib] = v
            return None
        if op in (0x13, 0x16):
            regs[hi] = s16(u1)
            return None
        if op in (0x15, 0x19):
            regs[hi] = s32(u1 << 16) if op == 0x15 else s64(u1 << 48)
            return None
        if op in (0x14, 0x17):
            regs[hi] = s32(u1 | (units[pc + 2] << 16))
            return None
        if op == 0x18:
            v = 0
            for i in range(4):
                v |= units[pc + 1 + i] << (16 * i)
            regs[hi] = s64(v)
            return None
        if op == 0x1a:
            regs[hi] = dex.string(u1)
            return None
        if op == 0x1b:
            regs[hi] = dex.string(u1 | (units[pc + 2] << 16))
            return None
        if op == 0x1c:
            regs[hi] = ClassRef(dex.type_name(u1))
            return None
        if op in (0x1d, 0x1e, 0x00):
            return None
        if op == 0x1f:  # check-cast
            target = dex.type_name(u1)
            v = regs[hi]
            if isinstance(v, Obj) and v.sentinel:
                v.desc = target
                self.host_init(v)
            return None
        if op == 0x20:  # instance-of
            target = dex.type_name(u1)
            v = regs[b_nib]
            if v is None:
                regs[a_nib] = 0
            elif isinstance(v, Obj):
                regs[a_nib] = 1 if (v.sentinel or self.is_subtype(v.desc, target)) else 0
            elif isinstance(v, Array):
                regs[a_nib] = 1 if target in ("Ljava/lang/Object;", "Ljava/lang/Cloneable;",
                                              "Ljava/io/Serializable;") else 0
            elif isinstance(v, str):
                regs[a_nib] = 1 if self.is_subtype("Ljava/lang/String;", target) else 0
            else:
                regs[a_nib] = 0
            return None
        if op == 0x21:  # array-length
            v = regs[b_nib]
            regs[a_nib] = len(v.items) if isinstance(v, Array) else 0
            return None
        if op == 0x22:  # new-instance
            desc = dex.type_name(u1)
            self.ensure_init(desc)
            regs[hi] = self.new_obj(desc)
            return None
        if op == 0x23:  # new-array
            desc = dex.type_name(u1)
            size = regs[b_nib] if isinstance(regs[b_nib], int) else 0
            elem = desc[1:] if desc.startswith("[") else desc
            default = 0 if elem in "ZBSIJFD C".replace(" ", "") else None
            regs[a_nib] = Array(elem, [default] * max(0, size))
            return None
        if op in (0x24, 0x25):  # filled-new-array[/range]
            desc = dex.type_name(u1)
            reg_list = self._regs35c(units, pc) if op == 0x24 else self._regs3rc(units, pc)
            elem = desc[1:] if desc.startswith("[") else desc
            return ("pending", Array(elem, [regs[r] for r in reg_list]))
        if op == 0x26:  # fill-array-data
            offset = s32(u1 | (units[pc + 2] << 16))
            payload = pc + offset
            width = units[payload + 1]
            size = units[payload + 2] | (units[payload + 3] << 16)
            arr = regs[hi]
            if isinstance(arr, Array):
                data = dex.data
                base = info_off = None
                # byte offset of payload data: recompute from units view
                # units is a memoryview cast; get byte offset via payload index*2
                # relative to insns start -- handled by caller passing dex+code_off
                # Instead: read from the memoryview's underlying bytes if available.
                raw = units.tobytes()
                start = (payload + 4) * 2
                items = []
                for i in range(size):
                    chunk = raw[start + i * width:start + (i + 1) * width]
                    items.append(int.from_bytes(chunk, "little", signed=True))
                arr.items = items
            return None
        if op == 0x27:  # throw
            raise VMThrow(regs[hi])
        if op == 0x28:
            return ("goto", pc + s8(hi), pending)
        if op == 0x29:
            return ("goto", pc + s16(u1), pending)
        if op == 0x2a:
            return ("goto", pc + s32(u1 | (units[pc + 2] << 16)), pending)
        if op in (0x2b, 0x2c):  # packed/sparse switch
            offset = s32(u1 | (units[pc + 2] << 16))
            payload = pc + offset
            size = units[payload + 1]
            val = regs[hi]
            if not isinstance(val, int):
                return None
            if op == 0x2b:
                first_key = s32(units[payload + 2] | (units[payload + 3] << 16))
                idx = val - first_key
                if 0 <= idx < size:
                    t = payload + 4 + idx * 2
                    return ("goto", pc + s32(units[t] | (units[t + 1] << 16)), pending)
            else:
                for i in range(size):
                    k = payload + 2 + i * 2
                    key = s32(units[k] | (units[k + 1] << 16))
                    if key == val:
                        t = payload + 2 + size * 2 + i * 2
                        return ("goto", pc + s32(units[t] | (units[t + 1] << 16)), pending)
            return None
        if 0x2d <= op <= 0x31:  # cmp
            x, y = regs[u1 & 0xFF], regs[(u1 >> 8) & 0xFF]
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                regs[hi] = (x > y) - (x < y)
            else:
                regs[hi] = 0
            return None
        if 0x32 <= op <= 0x37:  # if-test 22t
            x, y = regs[a_nib], regs[b_nib]
            if isinstance(x, Unknown) or isinstance(y, Unknown):
                raise VMError(f"branch on unknown at pc={pc} in {declaring_class}")
            if self._cond(op - 0x32, x, y):
                return ("goto", pc + s16(u1), pending)
            return None
        if 0x38 <= op <= 0x3d:  # if-testz 21t
            x = regs[hi]
            if isinstance(x, Unknown):
                raise VMError(f"branch on unknown at pc={pc} in {declaring_class}: {x}")
            conds = [x == 0 or x is None, not (x == 0 or x is None),
                     isinstance(x, (int, float)) and x < 0,
                     isinstance(x, (int, float)) and x >= 0,
                     isinstance(x, (int, float)) and x > 0,
                     isinstance(x, (int, float)) and x <= 0]
            # object null checks: if-eqz/nez use identity with 0/None
            if op in (0x38, 0x39):
                is_zero = x is None or x == 0
                conds[0] = is_zero
                conds[1] = not is_zero
            if conds[op - 0x38]:
                return ("goto", pc + s16(u1), pending)
            return None
        if 0x44 <= op <= 0x51:  # aget/aput
            arr_reg, idx_reg = u1 & 0xFF, (u1 >> 8) & 0xFF
            arr = regs[arr_reg]
            idx = regs[idx_reg] if isinstance(regs[idx_reg], int) else 0
            if op <= 0x4a:  # aget
                if isinstance(arr, Array) and 0 <= idx < len(arr.items):
                    regs[hi] = arr.items[idx]
                elif op == 0x46:
                    regs[hi] = self.sentinel()
                else:
                    regs[hi] = 0
            else:  # aput
                if isinstance(arr, Array):
                    while len(arr.items) <= idx:
                        arr.items.append(None)
                    arr.items[idx] = regs[hi]
            return None
        if 0x52 <= op <= 0x5f:  # iget/iput
            fclass, ftype, fname = dex.field_ref(u1)
            key = (fclass, fname, ftype)
            if op <= 0x58:  # iget
                obj = regs[b_nib]
                regs[a_nib] = self._get_field(obj, key, ftype)
            else:
                obj = regs[b_nib]
                if isinstance(obj, Obj):
                    v = regs[a_nib]
                    if op == 0x5b and v == 0 and isinstance(v, int):
                        v = None
                    obj.fields[key] = v
            return None
        if 0x60 <= op <= 0x6d:  # sget/sput
            fclass, ftype, fname = dex.field_ref(u1)
            self.ensure_init(fclass)
            key = (fclass, fname, ftype)
            if op <= 0x66:
                regs[hi] = self.statics.get(key, self.default_value(ftype))
            else:
                v = regs[hi]
                if op == 0x69 and v == 0 and isinstance(v, int):
                    v = None
                self.statics[key] = v
            return None
        if op in (0x6e, 0x6f, 0x70, 0x71, 0x72, 0x74, 0x75, 0x76, 0x77, 0x78):
            return self._invoke(dex, declaring_class, regs, units, pc, op)
        if 0x7b <= op <= 0x8f:  # unop 12x
            regs[a_nib] = self._unop(op, regs[b_nib])
            return None
        if 0x90 <= op <= 0xaf:  # binop 23x
            x, y = regs[u1 & 0xFF], regs[(u1 >> 8) & 0xFF]
            regs[hi] = self._binop(op, x, y)
            return None
        if 0xb0 <= op <= 0xcf:  # binop/2addr
            regs[a_nib] = self._binop(op - 0x20, regs[a_nib], regs[b_nib])
            return None
        if 0xd0 <= op <= 0xd7:  # lit16
            regs[a_nib] = self._litop(op, regs[b_nib], s16(u1))
            return None
        if 0xd8 <= op <= 0xe2:  # lit8: 22b dest=AA, source=BB, lit=CC
            regs[hi] = self._litop(op - 8, regs[u1 & 0xFF], s8((u1 >> 8) & 0xFF))
            return None
        if op in (0xfa, 0xfb, 0xfc, 0xfd, 0xfe, 0xff):
            self.unknown_calls.append((OPNAMES.get(op, hex(op)), declaring_class))
            if op in (0xfa, 0xfb, 0xfc, 0xfd):
                return ("pending", Unknown(OPNAMES.get(op, "")))
            regs[hi] = Unknown(OPNAMES.get(op, ""))
            return None
        raise VMError(f"unimplemented opcode {op:#x} at pc={pc} in {declaring_class}")

    @staticmethod
    def _cond(kind, x, y):
        # eq ne lt ge gt le ; object identity for eq/ne
        """Evaluate a conditional-branch opcode on two values."""
        if kind == 0:
            return x is y or x == y
        if kind == 1:
            return not (x is y or x == y)
        if isinstance(x, (int, float)) and isinstance(y, (int, float)):
            return [x < y, x >= y, x > y, x <= y][kind - 2]
        return False

    def _get_field(self, obj, key, ftype):
        """Read an instance field with name-based fallback matching."""
        if isinstance(obj, Obj):
            if key in obj.fields:
                return obj.fields[key]
            # search same name/type under other declaring class
            for (c, n, t), v in obj.fields.items():
                if n == key[1] and t == key[2]:
                    return v
            for (c, n, t), v in obj.fields.items():
                if n == key[1]:
                    return v
            if obj.sentinel:
                return self.sentinel(ftype) if ftype.startswith("L") else 1
            return self.default_value(ftype)
        if isinstance(obj, Unknown):
            return Unknown("field of unknown")
        return self.default_value(ftype)

    def _unop(self, op, v):
        """Unary operation opcode evaluation."""
        if not isinstance(v, (int, float)):
            return Unknown("unop")
        table = {
            0x7b: lambda: s32(-int(v)), 0x7c: lambda: s32(~int(v)),
            0x7d: lambda: s64(-int(v)), 0x7e: lambda: s64(~int(v)),
            0x7f: lambda: -float(v), 0x80: lambda: -float(v),
            0x81: lambda: s64(int(v)), 0x82: lambda: float(v), 0x83: lambda: float(v),
            0x84: lambda: s32(int(v)), 0x85: lambda: float(v), 0x86: lambda: float(v),
            0x87: lambda: s32(int(v)), 0x88: lambda: s64(int(v)), 0x89: lambda: float(v),
            0x8a: lambda: s32(int(v)), 0x8b: lambda: s64(int(v)), 0x8c: lambda: float(v),
            0x8d: lambda: s8(int(v) & 0xFF), 0x8e: lambda: int(v) & 0xFFFF,
            0x8f: lambda: s16(int(v) & 0xFFFF),
        }
        return table[op]()

    def _binop(self, op, x, y):
        """Binary operation opcode evaluation (23x/12x forms)."""
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return Unknown("binop")
        kind = (op - 0x90) % 11 if op < 0xa6 else (op - 0xa6) % 5
        is_long = 0x9b <= op <= 0xa5
        is_float = op >= 0xa6
        if is_float:
            ops = [lambda: x + y, lambda: x - y, lambda: x * y,
                   lambda: x / y if y else float("inf"), lambda: x % y if y else float("nan")]
            return ops[(op - 0xa6) % 5]()
        xi, yi = int(x), int(y)
        if kind == 0:
            r = xi + yi
        elif kind == 1:
            r = xi - yi
        elif kind == 2:
            r = xi * yi
        elif kind == 3:
            if yi == 0:
                raise VMThrow(self.new_obj("Ljava/lang/ArithmeticException;"))
            r = abs(xi) // abs(yi)
            if (xi < 0) != (yi < 0):
                r = -r
        elif kind == 4:
            if yi == 0:
                raise VMThrow(self.new_obj("Ljava/lang/ArithmeticException;"))
            r = abs(xi) % abs(yi)
            if xi < 0:
                r = -r
        elif kind == 5:
            r = xi & yi
        elif kind == 6:
            r = xi | yi
        elif kind == 7:
            r = xi ^ yi
        elif kind == 8:
            r = xi << (yi & (63 if is_long else 31))
        elif kind == 9:
            r = xi >> (yi & (63 if is_long else 31))
        else:
            mask = (1 << 64) - 1 if is_long else 0xFFFFFFFF
            r = (xi & mask) >> (yi & (63 if is_long else 31))
        return s64(r) if is_long else s32(r)

    def _litop(self, op, x, lit):
        # op normalized to 0xd0..0xd7 range: add rsub mul div rem and or xor
        # lit8 shl/shr/ushr arrive as 0xd8.. mapped by caller to d0..; handle separately
        """Literal binary operation opcode evaluation (22b/22s forms)."""
        if not isinstance(x, int):
            return Unknown("litop")
        kind = op - 0xd0
        if kind == 0:
            r = x + lit
        elif kind == 1:
            r = lit - x
        elif kind == 2:
            r = x * lit
        elif kind == 3:
            if lit == 0:
                raise VMThrow(self.new_obj("Ljava/lang/ArithmeticException;"))
            r = abs(x) // abs(lit)
            if (x < 0) != (lit < 0):
                r = -r
        elif kind == 4:
            if lit == 0:
                raise VMThrow(self.new_obj("Ljava/lang/ArithmeticException;"))
            r = abs(x) % abs(lit)
            if x < 0:
                r = -r
        elif kind == 5:
            r = x & lit
        elif kind == 6:
            r = x | lit
        elif kind == 7:
            r = x ^ lit
        elif kind == 8:  # shl-int/lit8
            r = x << (lit & 31)
        elif kind == 9:  # shr-int/lit8
            r = x >> (lit & 31)
        elif kind == 10:  # ushr-int/lit8
            r = (x & 0xFFFFFFFF) >> (lit & 31)
        else:
            r = x
        return s32(r)

    # ---------- invoke ----------
    def _invoke(self, dex, declaring_class, regs, units, pc, op):
        """Invoke instruction dispatch (virtual/super/direct/static/interface)."""
        ref = units[pc + 1]
        dclass, dname, dparams, dret = dex.method_ref(ref)
        is_static = op in (0x71, 0x77)
        reg_list = (self._regs35c(units, pc) if op <= 0x72
                    else self._regs3rc(units, pc))
        args = self._args_from_regs(regs, reg_list, dparams, not is_static)
        receiver = None if is_static else args[0]
        plain_args = [a[1] if isinstance(a, tuple) else a for a in args]
        result = self.invoke(dclass, dname, dparams, dret, plain_args, is_static,
                             op, declaring_class)
        if dret != "V":
            return ("pending", result)
        return None

    def invoke(self, dclass, dname, dparams, dret, args, is_static, op=None,
               caller_class=None):
        """Invoke a method on a receiver, applying interceptions and stubs."""
        receiver = None if is_static else (args[0] if args else None)
        rest = args if is_static else args[1:]

        # mock protocol boundary
        if isinstance(receiver, Obj) and receiver.mock:
            return self.mock_protocol(receiver, dclass, dname, dparams, dret, rest)
        # direct scheme call for a nested struct: scheme.read/write(protocol, obj)
        if (not is_static and len(dparams) == 2 and isinstance(receiver, Obj)
                and receiver.desc.rsplit('$', 1)[0] + ';' in self.struct_candidates
                and isinstance(rest[0], Obj) and rest[0].mock
                and isinstance(rest[1], Obj)):
            # determine direction by method name relative to scheme pair:
            # caller context unknown; use trace of protocol ops is not available,
            # so label by whether the struct obj is being read into: both are
            # recorded as nested-struct with direction from dname mapping set
            # by driver in vm.scheme_read_names[(scheme_desc)] if present.
            direction = getattr(self, 'scheme_direction', {}).get(
                (receiver.desc, dname), 'write' if dname == 'a' else 'read')
            self.trace.append((f"nested-{direction}", rest[1].desc))
            return None
        # nested struct read/write interception
        if (not is_static and dname in ("read", "write") and len(dparams) == 1
                and isinstance(receiver, Obj)
                and receiver.desc in self.struct_candidates
                and isinstance(rest[0], Obj) and rest[0].mock):
            self.trace.append((f"nested-{dname}", receiver.desc))
            return None
        # enum findByValue
        if is_static and dname == "findByValue" and dparams == ["I"]:
            self.trace.append(("enum-findByValue", dclass))
            obj = self.new_obj(dclass)
            for f in self.instance_fields(dclass):
                if f[1] in ("I", "S", "B"):
                    obj.fields[(f[0], f[2], f[1])] = 1
            return obj
        # TProtocolUtil.skip(protocol, ttype)
        if (is_static and len(dparams) == 2 and isinstance(rest[0], Obj)
                and rest[0].mock and dparams[1] == "B"):
            self.trace.append(("skip", rest[1]))
            return None
        # host stubs
        stubbed, value = self.host_stub(dclass, dname, dparams, dret, receiver, rest,
                                        is_static)
        if stubbed:
            return value
        # sentinel receiver: adapt by method name
        if isinstance(receiver, Obj) and receiver.sentinel:
            return self.sentinel_call(receiver, dname, dparams, dret, rest)
        if isinstance(receiver, Unknown) or receiver is None and not is_static:
            if not is_static and receiver is None:
                raise VMThrow(self.new_obj("Ljava/lang/NullPointerException;"))
            return Unknown(f"invoke on unknown {dclass}->{dname}")
        # real method dispatch
        if is_static:
            self.ensure_init(dclass)
            found = self.find_method(dclass, dname, dparams, dret)
            target_desc = dclass
        elif op in (0x6f, 0x75):  # invoke-super: start at declaring class
            found = self.find_method(dclass, dname, dparams, dret)
            target_desc = dclass
        elif op in (0x70, 0x76):  # invoke-direct
            found = self.find_method(dclass, dname, dparams, dret)
            target_desc = dclass
        else:  # virtual/interface: receiver class
            target_desc = receiver.desc if isinstance(receiver, Obj) else dclass
            found = self.find_method(target_desc, dname, dparams, dret)
            if not found:
                found = self.find_method(dclass, dname, dparams, dret)
        if not found:
            self.unknown_calls.append((f"{dclass}->{dname}{sig(dparams, dret)}",
                                       caller_class))
            return self.default_value(dret) if dret in "ZBSIJFDV" else Unknown(
                f"no method {dclass}->{dname}")
        cls, m, mdex = found
        if m[4] & 0x400:  # abstract
            self.unknown_calls.append((f"abstract {cls}->{dname}", caller_class))
            return self.default_value(dret) if dret in "ZBSIJFDV" else Unknown("abstract")
        # rebuild args with wide markers
        call_args = []
        if not is_static:
            call_args.append(receiver)
        for p, v in zip(dparams, rest):
            call_args.append(("wide", v) if p in ("J", "D") else v)
        return self.execute(mdex, cls, m, call_args)

    def sentinel_call(self, receiver, dname, dparams, dret, rest):
        """Method call on a generic sentinel: adapt and return a sentinel."""
        if dname in ("read", "write") and rest and isinstance(rest[0], Obj) and rest[0].mock:
            self.trace.append((f"nested-{dname}", receiver.desc))
            return None
        if dname == "getValue":
            return 1
        if dname == "toString":
            return "sentinel"
        if dname == "equals":
            return 1
        if dname == "hashCode":
            return 1
        if dname == "size":
            return 1
        if dname == "iterator":
            it = self.new_obj("Ljava/util/ArrayList$Itr;")
            it.host = {"items": [self.sentinel()], "i": 0}
            return it
        if dname in ("entrySet", "keySet", "values"):
            s = self.new_obj("Ljava/util/HashSet;")
            entry = self.new_obj("Ljava/util/HashMap$Node;")
            entry.host = (self.sentinel(), self.sentinel())
            s.host = [entry]
            return s
        if dret in "ZBSIJ":
            return 1
        if dret in "FD":
            return 1.0
        if dret == "V":
            return None
        if dret == "Ljava/lang/String;":
            return "sentinel"
        return self.sentinel(dret if dret.startswith("L") else "Ljava/lang/Object;")

    # ---------- mock protocol ----------
    def mock_protocol(self, mock, dclass, dname, dparams, dret, rest):
        """Method call on the mock TProtocol: trace it, return scripted values."""
        s = sig(dparams, dret)
        label = PROTOCOL_LABELS.get(s, f"protocol{dname}{s}")
        self.trace.append((label, dname, s, [self.describe(a) for a in rest], list(rest)))
        script = mock.host or {}
        if label == "readFieldBegin":
            queue = script.get("field_queue", [])
            if queue:
                name, ttype, fid = queue.pop(0)
            else:
                name, ttype, fid = "", 0, 0
            obj = self.new_obj(dret)
            self._set_typed_fields(obj, [name, ttype, fid])
            return obj
        if label == "getScheme":
            return self.scheme_class_ref
        if dret == "V":
            return None
        if dret == "Z":
            return 1
        if dret in ("B", "S", "I", "J"):
            return 1
        if dret in ("F", "D"):
            return 1.5
        if dret == "Ljava/lang/String;":
            return "sentinel-string"
        if dret == "Ljava/nio/ByteBuffer;":
            obj = self.new_obj(dret)
            obj.host = b"\x01\x02\x03\x04"
            return obj
        if dret == "Ljava/util/BitSet;":
            obj = self.new_obj(dret)
            obj.host = {"bits": set(), "all": True}
            return obj
        if dret.startswith("L"):
            obj = self.new_obj(dret)
            # container/message begin: size-like int field = 1
            for f in self.instance_fields(dret):
                if f[1] == "I":
                    obj.fields[(f[0], f[2], f[1])] = 1
                elif f[1] == "Ljava/lang/String;":
                    obj.fields[(f[0], f[2], f[1])] = ""
                elif f[1] in ("B", "S"):
                    obj.fields[(f[0], f[2], f[1])] = 0
            return obj
        return self.default_value(dret)

    def _set_typed_fields(self, obj, values):
        """Populate primitive fields of an object with nonzero values."""
        fields = self.instance_fields(obj.desc)
        # assign by matching type order: str, byte, short for TField
        used = [False] * len(values)
        for f in fields:
            for i, v in enumerate(values):
                if used[i]:
                    continue
                if (f[1] == "Ljava/lang/String;" and isinstance(v, str)) or \
                   (f[1] in ("B", "S", "I") and isinstance(v, int)):
                    obj.fields[(f[0], f[2], f[1])] = v
                    used[i] = True
                    break

    def describe(self, v):
        """Short human-readable description of a VM value."""
        if isinstance(v, Obj):
            fields = {n: self.describe(val) for (c, n, t), val in v.fields.items()}
            return f"{v.desc}{fields if fields else ''}"
        if isinstance(v, Array):
            return f"array{len(v.items)}"
        if isinstance(v, ClassRef):
            return repr(v)
        return v

    # ---------- host stubs ----------
    def host_stub(self, dclass, dname, dparams, dret, receiver, rest, is_static):
        """JDK/Thrift boundary stubs; return (handled, value)."""
        s = sig(dparams, dret)
        # Object / Enum / Throwable basics (also for app subclasses via super call)
        if dname == "<init>" and dclass in ("Ljava/lang/Object;",):
            return True, None
        if dclass == "Ljava/lang/Enum;" and dname == "<init>":
            if isinstance(receiver, Obj) and len(rest) >= 2:
                receiver.fields[("Ljava/lang/Enum;", "name", "Ljava/lang/String;")] = rest[0]
                receiver.fields[("Ljava/lang/Enum;", "ordinal", "I")] = rest[1]
            return True, None
        if dname in ("name", "ordinal") and isinstance(receiver, Obj):
            cd = self.classes.get(receiver.desc)
            if cd and cd["super"] == "Ljava/lang/Enum;":
                key = ("Ljava/lang/Enum;", dname,
                       "Ljava/lang/String;" if dname == "name" else "I")
                if key in receiver.fields:
                    return True, receiver.fields[key]
        if dclass in ("Ljava/lang/Throwable;", "Ljava/lang/Exception;",
                      "Ljava/lang/RuntimeException;") or (
                dname == "<init>" and dparams in (["Ljava/lang/String;"], [])
                and isinstance(receiver, Obj)
                and self.is_subtype(receiver.desc, "Ljava/lang/Throwable;")):
            if dname == "<init>":
                if isinstance(receiver, Obj) and rest and isinstance(rest[0], str):
                    receiver.fields[("Ljava/lang/Throwable;", "detailMessage",
                                     "Ljava/lang/String;")] = rest[0]
                return True, None
            if dname == "getMessage" and isinstance(receiver, Obj):
                return True, receiver.fields.get(
                    ("Ljava/lang/Throwable;", "detailMessage", "Ljava/lang/String;"))
            if dname in ("fillInStackTrace",):
                return True, receiver
        # StringBuilder
        if dclass in ("Ljava/lang/StringBuilder;", "Ljava/lang/StringBuffer;"):
            if dname == "<init>":
                if isinstance(receiver, Obj):
                    receiver.host = [rest[0]] if rest and isinstance(rest[0], str) else []
                return True, None
            if isinstance(receiver, Obj):
                if receiver.host is None:
                    receiver.host = []
                if dname == "append":
                    receiver.host.append(self.stringify(rest[0]) if rest else "")
                    return True, receiver
                if dname == "toString":
                    return True, "".join(receiver.host)
                if dname == "length":
                    return True, sum(len(x) for x in receiver.host)
                if dname == "setLength":
                    return True, None
        # String statics / methods
        if dclass == "Ljava/lang/String;":
            if dname == "valueOf" and rest:
                return True, self.stringify(rest[0])
            if isinstance(receiver, str):
                if dname == "concat":
                    return True, receiver + self.stringify(rest[0])
                if dname == "equals":
                    return True, 1 if receiver == rest[0] else 0
                if dname == "length":
                    return True, len(receiver)
                if dname == "isEmpty":
                    return True, 1 if not receiver else 0
                if dname == "toString":
                    return True, receiver
                if dname == "hashCode":
                    return True, hash(receiver) & 0x7FFFFFFF
                if dname == "intern":
                    return True, receiver
            if dname == "<init>":
                return True, None
        # collections
        coll_classes = ("Ljava/util/HashMap;", "Ljava/util/EnumMap;",
                        "Ljava/util/LinkedHashMap;", "Ljava/util/TreeMap;",
                        "Ljava/util/Hashtable;",
                        "Ljava/util/concurrent/ConcurrentHashMap;",
                        "Ljava/util/ArrayList;", "Ljava/util/LinkedList;",
                        "Ljava/util/Vector;", "Ljava/util/Stack;",
                        "Ljava/util/HashSet;", "Ljava/util/LinkedHashSet;",
                        "Ljava/util/TreeSet;", "Ljava/util/EnumSet;")
        if dclass in coll_classes:
            if dname == "<init>":
                if isinstance(receiver, Obj):
                    self.host_init(receiver)
                    if rest and isinstance(rest[0], Obj) and rest[0].host is not None:
                        if isinstance(receiver.host, dict) and isinstance(rest[0].host, dict):
                            receiver.host.update(rest[0].host)
                        elif isinstance(receiver.host, list) and isinstance(rest[0].host, list):
                            receiver.host.extend(rest[0].host)
                return True, None
            if isinstance(receiver, Obj) and receiver.host is not None:
                return True, self.collection_call(receiver, dname, rest, dret)
        if dclass == "Ljava/util/Collections;":
            if dname.startswith("unmodifiable") and rest:
                return True, rest[0]
            if dname in ("emptyMap",):
                o = self.new_obj("Ljava/util/HashMap;"); return True, o
            if dname in ("emptyList", "emptySet"):
                o = self.new_obj("Ljava/util/ArrayList;"); return True, o
            if dname == "singletonList" and rest:
                o = self.new_obj("Ljava/util/ArrayList;"); o.host = [rest[0]]
                return True, o
            if dname == "singletonMap" and len(rest) >= 2:
                o = self.new_obj("Ljava/util/HashMap;"); o.host = {rest[0]: rest[1]}
                return True, o
            if dname == "singleton" and rest:
                o = self.new_obj("Ljava/util/HashSet;"); o.host = [rest[0]]
                return True, o
        if dclass == "Ljava/util/Arrays;":
            if dname == "asList" and rest and isinstance(rest[0], Array):
                o = self.new_obj("Ljava/util/ArrayList;")
                o.host = list(rest[0].items)
                return True, o
            if dname == "copyOf" and rest and isinstance(rest[0], Array):
                n = rest[1] if len(rest) > 1 and isinstance(rest[1], int) else len(rest[0].items)
                items = (rest[0].items + [None] * n)[:n]
                return True, Array(rest[0].elem_type, items)
            if dname == "equals":
                return True, 1
            if dname == "hashCode":
                return True, 1
            if dname == "toString":
                return True, "[]"
        if dclass == "Ljava/lang/System;" and dname == "arraycopy":
            src, spos, dst, dpos, length = rest
            if isinstance(src, Array) and isinstance(dst, Array):
                for i in range(length):
                    if dpos + i < len(dst.items) and spos + i < len(src.items):
                        dst.items[dpos + i] = src.items[spos + i]
            return True, None
        if dclass == "Ljava/util/EnumSet;" and dname == "allOf" and rest \
                and isinstance(rest[0], ClassRef):
            desc = rest[0].desc
            self.ensure_init(desc)
            o = self.new_obj("Ljava/util/HashSet;")
            o.host = [v for (c, n, t), v in self.statics.items()
                      if c == desc and t == desc and isinstance(v, Obj)]
            return True, o
        if isinstance(receiver, Obj) and receiver.host is not None and dname in (
                "iterator", "size", "isEmpty", "contains", "add", "remove", "clear",
                "get", "put", "containsKey", "entrySet", "keySet", "values", "toArray"):
            return True, self.collection_call(receiver, dname, rest, dret)
        # Iterator / Map.Entry host objects
        if isinstance(receiver, Obj) and isinstance(receiver.host, dict) \
                and "items" in receiver.host and dname in ("hasNext", "next", "remove"):
            items, i = receiver.host["items"], receiver.host["i"]
            if dname == "hasNext":
                return True, 1 if i < len(items) else 0
            if dname == "next":
                receiver.host["i"] = i + 1
                return True, items[i] if i < len(items) else self.sentinel()
            return True, None
        if isinstance(receiver, Obj) and isinstance(receiver.host, tuple) \
                and dname in ("getKey", "getValue"):
            return True, receiver.host[0 if dname == "getKey" else 1]
        # BitSet
        if dclass == "Ljava/util/BitSet;":
            if dname == "<init>":
                if isinstance(receiver, Obj):
                    receiver.host = {"bits": set(), "all": False}
                return True, None
            if isinstance(receiver, Obj) and isinstance(receiver.host, dict):
                bits, all_ = receiver.host["bits"], receiver.host["all"]
                if dname == "get":
                    return True, 1 if (all_ or rest[0] in bits) else 0
                if dname == "set":
                    if len(rest) > 1 and not rest[1]:
                        bits.discard(rest[0])
                    else:
                        bits.add(rest[0])
                    return True, None
                if dname == "clear":
                    bits.clear(); receiver.host["all"] = False
                    return True, None
                if dname in ("length", "cardinality"):
                    return True, 1024 if all_ else len(bits)
                if dname == "isEmpty":
                    return True, 0 if (all_ or bits) else 1
                if dname == "nextSetBit":
                    return True, rest[0] if all_ else min(
                        [b for b in bits if b >= rest[0]], default=-1)
        # ByteBuffer
        if dclass in ("Ljava/nio/ByteBuffer;", "Ljava/nio/Buffer;"):
            if dname == "wrap" and rest and isinstance(rest[0], Array):
                o = self.new_obj(dclass)
                o.host = bytes((x or 0) & 0xFF for x in rest[0].items)
                return True, o
            if dname == "allocate" and rest:
                o = self.new_obj(dclass)
                o.host = b"\x00" * max(0, rest[0] if isinstance(rest[0], int) else 0)
                return True, o
            if isinstance(receiver, Obj):
                if dname == "array":
                    return True, Array("B", list(receiver.host or b""))
                if dname in ("remaining", "capacity", "limit"):
                    return True, len(receiver.host or b"")
                if dname in ("duplicate", "slice", "asReadOnlyBuffer", "rewind",
                             "clear", "flip", "mark", "reset", "compact"):
                    return True, receiver
                if dname == "position":
                    return True, 0 if not rest else receiver
                if dname == "equals":
                    return True, 1 if receiver is rest[0] else 0
                if dname == "hashCode":
                    return True, 1
        # wrappers
        wrappers = ("Ljava/lang/Integer;", "Ljava/lang/Long;", "Ljava/lang/Boolean;",
                    "Ljava/lang/Double;", "Ljava/lang/Float;", "Ljava/lang/Byte;",
                    "Ljava/lang/Short;", "Ljava/lang/Character;")
        if dclass in wrappers:
            if dname == "valueOf" and rest:
                return True, rest[0]
            if dname.endswith("Value"):
                return True, receiver if isinstance(receiver, (int, float)) else 1
            if dname.startswith("parse") and rest and isinstance(rest[0], str):
                try:
                    return True, int(rest[0], 0)
                except ValueError:
                    return True, 0
            if dname == "<init>":
                return True, None
        if dclass == "Ljava/lang/Math;":
            if dname in ("max", "min") and len(rest) >= 2:
                return True, max(rest) if dname == "max" else min(rest)
            if dname == "abs" and rest:
                return True, abs(rest[0])
        if dclass == "Ljava/util/Objects;":
            if dname == "equals":
                return True, 1 if rest[0] is rest[1] or rest[0] == rest[1] else 0
            if dname == "requireNonNull":
                return True, rest[0]
            if dname == "hashCode":
                return True, 1
            if dname == "toString":
                return True, self.stringify(rest[0])
        if dclass == "Ljava/lang/Class;":
            if dname == "getName" and isinstance(receiver, ClassRef):
                return True, receiver.desc[1:-1].replace("/", ".")
            if dname == "getSimpleName" and isinstance(receiver, ClassRef):
                return True, receiver.desc[1:-1].rsplit("/", 1)[-1].rsplit("$", 1)[-1]
            if dname == "forName" and rest and isinstance(rest[0], str):
                return True, ClassRef("L" + rest[0].replace(".", "/") + ";")
            if dname == "isInstance":
                return True, 1
        if dname == "getClass" and receiver is not None:
            if isinstance(receiver, Obj):
                return True, ClassRef(receiver.desc)
            if isinstance(receiver, str):
                return True, ClassRef("Ljava/lang/String;")
            if isinstance(receiver, Array):
                return True, ClassRef("[" + receiver.elem_type)
        if dclass == "Ljava/lang/Object;":
            if dname == "equals":
                return True, 1 if receiver is rest[0] else 0
            if dname == "hashCode":
                return True, receiver.id if isinstance(receiver, Obj) else 1
            if dname == "toString":
                return True, self.stringify(receiver)
            if dname == "clone":
                return True, receiver
        # Kotlin intrinsics no-ops
        if dclass.startswith("Lkotlin/jvm/internal/Intrinsics;"):
            if dret == "V":
                return True, None
            if dret == "Z":
                return True, 1
            return True, rest[0] if rest else None
        return False, None

    def collection_call(self, receiver, dname, rest, dret):
        """Collection/Map host-object method implementation."""
        host = receiver.host
        if isinstance(host, dict):
            if dname == "put":
                old = host.get(rest[0])
                host[rest[0]] = rest[1]
                return old
            if dname == "get":
                return host.get(rest[0])
            if dname == "containsKey":
                return 1 if rest[0] in host else 0
            if dname == "containsValue":
                return 1 if rest[0] in host.values() else 0
            if dname == "remove":
                return host.pop(rest[0], None)
            if dname == "size":
                return len(host)
            if dname == "isEmpty":
                return 1 if not host else 0
            if dname == "clear":
                host.clear(); return None
            if dname == "putAll" and isinstance(rest[0], Obj) and isinstance(rest[0].host, dict):
                host.update(rest[0].host); return None
            if dname in ("entrySet", "keySet", "values"):
                o = self.new_obj("Ljava/util/HashSet;")
                if dname == "entrySet":
                    entries = []
                    for k, v in host.items():
                        e = self.new_obj("Ljava/util/HashMap$Node;")
                        e.host = (k, v)
                        entries.append(e)
                    o.host = entries
                elif dname == "keySet":
                    o.host = list(host.keys())
                else:
                    o.host = list(host.values())
                return o
            if dname == "equals":
                return 1 if receiver is rest[0] else 0
            if dname == "hashCode":
                return 1
            if dname == "toString":
                return "{}"
        if isinstance(host, list):
            if dname == "add":
                if len(rest) == 1:
                    host.append(rest[0]); return 1
                host.insert(rest[0], rest[1]); return None
            if dname == "addAll":
                if isinstance(rest[0], Obj) and isinstance(rest[0].host, list):
                    host.extend(rest[0].host)
                return 1
            if dname == "get":
                return host[rest[0]] if 0 <= rest[0] < len(host) else self.sentinel()
            if dname == "set":
                old = host[rest[0]] if 0 <= rest[0] < len(host) else None
                while len(host) <= rest[0]:
                    host.append(None)
                host[rest[0]] = rest[1]
                return old
            if dname == "size":
                return len(host)
            if dname == "isEmpty":
                return 1 if not host else 0
            if dname == "contains":
                return 1 if rest[0] in host else 0
            if dname == "remove":
                if isinstance(rest[0], int) and 0 <= rest[0] < len(host):
                    return host.pop(rest[0])
                if rest[0] in host:
                    host.remove(rest[0]); return 1
                return 0
            if dname == "clear":
                host.clear(); return None
            if dname == "iterator":
                it = self.new_obj("Ljava/util/ArrayList$Itr;")
                it.host = {"items": list(host), "i": 0}
                return it
            if dname == "toArray":
                return Array("Ljava/lang/Object;", list(host))
            if dname == "equals":
                return 1 if receiver is rest[0] else 0
            if dname == "hashCode":
                return 1
            if dname == "toString":
                return "[]"
        return self.default_value(dret) if dret in "ZBSIJFDV" else Unknown(
            f"collection {dname}")

    def stringify(self, v):
        """Java String.valueOf semantics for StringBuilder appends."""
        if v is None:
            return "null"
        if isinstance(v, str):
            return v
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, Obj):
            # enum name if present
            name = v.fields.get(("Ljava/lang/Enum;", "name", "Ljava/lang/String;"))
            if name:
                return name
            return f"{v.desc}@{v.id}"
        if isinstance(v, Array):
            return f"array[{len(v.items)}]"
        return str(v)


# protocol signature -> label (signatures measured on LINE 26.18.2; the
# declaring class/method names are obfuscated, signatures are stable)
PROTOCOL_LABELS = {}


def build_protocol_labels(vm, protocol_class):
    """Map protocol method signatures to semantic labels by shape."""
    data = vm.class_data(protocol_class)
    methods = [(m[1], m[2], m[3]) for m in data["direct_methods"] + data["virtual_methods"]]
    # value classes by ctor shape
    # TField (String,B,S) fields; TList/TSet (B,I); TMap (B,B,I); TStruct/TMessage rest
    labels = {}
    for name, params, ret in methods:
        s = sig(params, ret)
        if params == ["Z"] and ret == "V":
            labels[s] = "writeBool"
        elif params == ["B"] and ret == "V":
            labels[s] = "writeByte"
        elif params == ["D"] and ret == "V":
            labels[s] = "writeDouble"
        elif params == ["S"] and ret == "V":
            labels[s] = "writeI16"
        elif params == ["I"] and ret == "V":
            labels[s] = "writeI32"
        elif params == ["J"] and ret == "V":
            labels[s] = "writeI64"
        elif params == ["Ljava/lang/String;"] and ret == "V":
            labels[s] = "writeString"
        elif params == ["Ljava/nio/ByteBuffer;"] and ret == "V":
            labels[s] = "writeBinary"
        elif params == [] and ret == "Ljava/nio/ByteBuffer;":
            labels[s] = "readBinary"
        elif params == [] and ret == "Z":
            labels[s] = "readBool"
        elif params == [] and ret == "B":
            labels[s] = "readByte"
        elif params == [] and ret == "D":
            labels[s] = "readDouble"
        elif params == [] and ret == "S":
            labels[s] = "readI16"
        elif params == [] and ret == "I":
            labels[s] = "readI32"
        elif params == [] and ret == "J":
            labels[s] = "readI64"
        elif params == [] and ret == "Ljava/lang/String;":
            labels[s] = "readString"
        elif params == [] and ret == "Ljava/lang/Class;":
            labels[s] = "getScheme"
        elif len(params) == 1 and params[0].startswith("L") and ret == "V" \
                and params[0] in vm.classes and not (vm.classes[params[0]]["access"] & 0x200):
            labels[s] = "writeBegin:" + classify_value_class(vm, params[0])
        elif params == [] and ret.startswith("L") and ret in vm.classes \
                and not (vm.classes[ret]["access"] & 0x200):
            labels[s] = "readBegin:" + classify_value_class(vm, ret)
        elif params == ["I"] and ret == "Ljava/util/BitSet;":
            labels[s] = "readBitSet"
        elif params == ["Ljava/util/BitSet;", "I"] and ret == "V":
            labels[s] = "writeBitSet"
    # readFieldBegin is the readBegin whose class has (String,B,S) fields
    for s, lab in list(labels.items()):
        if lab == "readBegin:TField":
            labels[s] = "readFieldBegin"
        elif lab == "writeBegin:TField":
            labels[s] = "writeFieldBegin"
    PROTOCOL_LABELS.clear()
    PROTOCOL_LABELS.update(labels)
    return labels


def classify_value_class(vm, desc):
    """Classify a TField/TList/TMap/TSet/TStruct value class by shape."""
    fields = vm.instance_fields(desc)
    types = [f[1] for f in fields]
    if types == ["Ljava/lang/String;", "B", "S"]:
        return "TField"
    if types == ["B", "B", "I"]:
        return "TMap"
    if types == ["B", "I"]:
        return "TListOrSet"
    if types == ["Ljava/lang/String;", "B", "I"]:
        return "TSet"
    if not types:
        return "TStructOrMessage"
    return desc
