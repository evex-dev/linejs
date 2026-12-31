"""Extract RPC service definitions from args/result structs + send/recv sites.

Method signature reconstruction (standard thrift codegen shape):
  params  = fields of <rpc>_args
  return  = field 0 'success' of <rpc>_result, or void if absent
  throws  = fields >=1 of <rpc>_result
Pairing: same RPC name + same package. Cross-checked against every
TServiceClient send/recv call site in the APK (const-string RPC name +
new-instance of the args/result struct in the same method).
Service grouping is by args package (square services keep their real
names from the class descriptor); other service names are placeholders.
"""
import json
import os
import re
from collections import Counter, defaultdict

WORKDIR = os.environ.get("JVM_WORKDIR", ".")

from vm import VM

TSERVICE_CLIENT = "Lorg/apache/thrift/o;"


def pkg(desc):
    """Package part of a class descriptor."""
    body = desc[1:-1]
    return body.rsplit("/", 1)[0] if "/" in body else ""


def main():
    """Pair args/result structs into RPC methods; cross-check call sites."""
    d = json.load(open(os.path.join(WORKDIR, "schema.json"),
              encoding="utf-8"))
    bydesc = {r["desc"]: r for r in d["structs"]}
    args = {}
    results = {}
    for r in d["structs"]:
        rn = r.get("real_name") or ""
        if rn.endswith("_args"):
            args[(rn[:-5], pkg(r["desc"]))] = r
        elif rn.endswith("_result"):
            results[(rn[:-7], pkg(r["desc"]))] = r

    # scan send/recv sites
    vm = VM(os.environ.get("JVM_APK", "base.apk"))
    site_pairs = set()
    site_methods = 0
    for cd in vm.classes.values():
        dex = cd["dex"]
        data = vm.class_data(cd["name"])
        for meth in data["direct_methods"] + data["virtual_methods"]:
            if not meth[5]:
                continue
            invokes = []
            strings = set()
            news = []
            for op, ref in dex.instructions(meth[5]):
                if op in (0x6e, 0x6f, 0x70, 0x71, 0x72, 0x74, 0x75, 0x76,
                          0x77, 0x78):
                    dc, dn, dp, dr = dex.method_ref(ref)
                    if dc == TSERVICE_CLIENT and dp == [
                            "Ljava/lang/String;", "Lorg/apache/thrift/e;"]:
                        invokes.append(dn)
                elif op in (0x1a, 0x1b):
                    strings.add(dex.string(ref))
                elif op == 0x22:
                    news.append(dex.type_name(ref))
            if not invokes:
                continue
            site_methods += 1
            for t in news:
                r = bydesc.get(t)
                if not r:
                    continue
                rn = r.get("real_name") or ""
                for suffix in ("_args", "_result"):
                    if rn.endswith(suffix) and rn[:-len(suffix)] in strings:
                        site_pairs.add((rn[:-len(suffix)], t))

    services = defaultdict(list)
    unpaired = []
    keys = sorted(set(args) | set(results))
    for name, package in keys:
        a = args.get((name, package))
        r = results.get((name, package))
        if a is None or r is None:
            unpaired.append((name, package,
                             a["desc"] if a else None,
                             r["desc"] if r else None))
        # service name
        desc = (a or r)["desc"]
        m = re.search(r"/(\w+Service)\$\w+_(?:args|result);$", desc)
        if m:
            svc = m.group(1)
        else:
            svc = "Service_" + re.sub(r"[^A-Za-z0-9_]", "_", package)
        params = [{"fid": f["fid"], "name": f["name"], "type": f["read_type"]}
                  for f in sorted(a["fields"], key=lambda f: f["fid"])] if a else []
        ret = None
        throws = []
        if r:
            for f in sorted(r["fields"], key=lambda f: f["fid"]):
                if f["fid"] == 0:
                    ret = f["read_type"]
                else:
                    throws.append({"fid": f["fid"], "name": f["name"],
                                   "type": f["read_type"]})
        services[svc].append({
            "name": name,
            "package": package,
            "args_desc": a["desc"] if a else None,
            "result_desc": r["desc"] if r else None,
            "params": params,
            "return": ret,
            "throws": throws,
            "site_confirmed": bool(
                (a and (name, a["desc"]) in site_pairs) or
                (r and (name, r["desc"]) in site_pairs)),
        })

    summary = {
        "rpc_methods": sum(len(v) for v in services.values()),
        "services": len(services),
        "service_sizes": {k: len(v) for k, v in
                          sorted(services.items(), key=lambda kv: -len(kv[1]))},
        "unpaired": unpaired,
        "site_methods": site_methods,
        "site_pairs": len(site_pairs),
        "site_confirmed_methods": sum(
            1 for v in services.values() for m in v if m["site_confirmed"]),
    }
    with open(os.path.join(WORKDIR, "rpc.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"summary": summary,
                   "services": {k: sorted(v, key=lambda m: m["name"])
                                for k, v in sorted(services.items())}},
                  fh, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
