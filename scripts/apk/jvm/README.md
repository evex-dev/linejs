# APK → linejs Thrift sync (Dalvik partial execution)

Alternative to `scripts/apk/sync_from_apk.ts` that needs no apktool/jadx/Java.
Instead of decompiling to smali and pattern-matching the generated code, it
**executes** that code in a small Dalvik interpreter (`vm.py`, Python stdlib
only) against mock boundaries:

- `<clinit>` → TField triples, `_Fields`, enum constants
- `toString()` with sentinel fields → real struct/field names
- `StandardScheme.read/write` against a mock `TProtocol` → exact field type
  trees (nested containers, `binary` vs `string`, enum/struct identity),
  cross-checked read vs write for every field
- unions via the `TUnion` base scheme (`setField_`/`value_` per field)

Measured on LINE 26.18.2 `base.apk`: 2,877/2,877 structs, 7,051/7,051 fields,
373 enums, ~4 minutes.

## Pipeline

```sh
python3 scripts/apk/jvm/sync_jvm.py --fetch          # latest APK, then sync
python3 scripts/apk/jvm/sync_jvm.py --apk apks/jp.naver.line.android/<version>/base.apk
python3 scripts/apk/jvm/sync_jvm.py --apk <base.apk> --dry-run [--show-unresolved]
```

1. **fetch** (optional) — reuses `scripts/fetch_line_apk.py`.
2. **extract** (`extract_all.py`) — partial execution of every
   struct/union/enum → `schema.json` in the work dir (`apks/jvm/<version>/`).
3. **RPC catalog** (`extract_rpc.py`) — `<rpc>_args`/`<rpc>_result` pairing,
   cross-checked against every `TServiceClient` send/recv call site.
4. **name resolution** (`match_names.py`) — against the existing
   `packages/types/thrift.ts`: enum constant sets, struct `(fid, name)` sets,
   field-reference propagation, and args/result-anchored tracing.
   Service names come from RPC overlap with `base/service/*/mod.ts`.
5. **apply** (`apply_thrift.py`) — same non-destructive scope as
   `scripts/apk/`:
   - types not reachable from RPC args/result roots (nothing references
     them from a thrift field) are pruned;
   - types whose name stays unresolved are discarded (fields referencing
     a discarded enum fall back to `i32`, a discarded struct to bare
     ttype 12);
   - existing entries merge additively (new fields/enum values added,
     same-fid definitions rewritten from bytecode, existing-only
     fields/values kept, enum renames not applied);
   - new resolved types are appended.
6. **regenerate** `line_types.ts` + `struct.ts` with the same generators
   `scripts/apk/` uses. Format/type-check/test afterwards with the usual
   pnpm commands.

Intermediate JSON (`schema.json`, `rpc.json`, `names.json`,
`apply_report.json`) lands in the work dir under `apks/` (gitignored).

## Files

| file              | role                                                          |
| ----------------- | ------------------------------------------------------------- |
| `sync_jvm.py`     | orchestrator: fetch → extract → resolve → apply → regenerate  |
| `census.py`       | DEX parser (tables, class data, instructions)                 |
| `vm.py`           | Dalvik interpreter + host stubs + mock `TProtocol`            |
| `extract_one.py`  | candidate detection, sentinel population, trace → type parser |
| `extract_all.py`  | all struct/union/enum extraction                              |
| `extract_rpc.py`  | RPC method catalog from args/result + call sites              |
| `match_names.py`  | name resolution against existing `thrift.ts`                  |
| `apply_thrift.py` | prune + discard unresolved + merge into `thrift.ts`           |

## Comparison with scripts/apk/ (smali pipeline)

|              | `scripts/apk/`                                               | `scripts/apk/jvm/` (this)                                                             |
| ------------ | ------------------------------------------------------------ | ------------------------------------------------------------------------------------- |
| Requirements | apktool, Java 17+, Node 24+ (jadx optional)                  | Python 3 stdlib only (Node/pnpm only for regen/fmt/test)                              |
| Intermediate | smali tree, ~1.3 GB                                          | JSON, ~3 MB                                                                           |
| Method       | pattern-match `<clinit>` register state + `read()` shapes    | execute `<clinit>`/`toString`/scheme read+write in a Dalvik VM                        |
| Field types  | inferred; `binary` vs `string` not distinguished             | exact type trees from mock-`TProtocol` traces, read/write cross-checked per field     |
| Identity     | canonical name / RPC string / field-name Jaccard, tier-gated | `toString` real names + member comparison + args/result tracing                       |
| Unresolved   | reported, held by gates                                      | pruned if unreferenced, discarded if name-unresolved (`--show-unresolved` lists them) |

Counts (LINE 26.18.2 `base.apk`): the smali pipeline's `thrift.ts` held
2,520 structs / 323 enums before this pipeline ran; partial execution
extracted 2,877 structs / 7,051 fields / 373 enums / 595 RPC methods and
the apply added 903 structs, 4 enums, 76 fields and 20 enum values.

Runtime (this VM, 1.5 CPU, LINE 26.18.2 `base.apk`, dry-run): the smali
pipeline took **11m48s** end to end (apktool 2.7.0 + OpenJDK 21;
decompile the bulk of it, ~1.2 GB smali tree; extracted 1,197 structs /
254 enums by its structural detection). This pipeline's full dry-run
(extract → RPC → resolve → apply report) measured:

| APK     | structs | fields | enums | RPC | dry-run |
| ------- | ------: | -----: | ----: | --: | ------: |
| 14.4.6  |   2,443 |  6,033 |   314 | 555 |   3m46s |
| 26.18.2 |   2,877 |  7,051 |   373 | 595 |   5m07s |
| 26.19.2 |   2,881 |  7,051 |   373 | 596 |   5m22s |

All three extracted at 100% struct/field success. Against the
26.18.2-synced `thrift.ts`, 26.19.2 would add 4 structs, 5 fields and
2 enum values (dry-run).
